"""The local copy of the corpus, so it stays greppable offline.

The README promised this from the beginning and it did not exist. `mirror_path` was written,
tested, and never called: reports are rendered by a Cloud Function straight to the bucket, so
the worker never sees one and there was no write path to hang a mirror on. A sixteen-video
batch finished with nothing on disk.

So the mirror pulls rather than being written to. Firestore's `reports` collection is the
index — not a bucket listing, because the collection already knows which run is current for
each video and engine, and a listing would have to work that out from filenames.

Layout is `{channel}/{title}.{engine}.md`, matching the zip the Reports page produces, so
there is one convention rather than two. Run history stays in the bucket: the mirror holds
the current report for each video and engine and nothing else, because a directory with
seven versions of the same talk in it is not greppable, it is archaeology.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .log import get
from .render import safe_dir_name

log = get("mirror")

#: What was written last time, so an unchanged report is not fetched again. Kept beside the
#: mirror rather than in Firestore: it describes this machine's disk, not the corpus.
MANIFEST = ".vid2lang-mirror.json"


@dataclass
class Result:
    written: int = 0
    unchanged: int = 0
    failed: int = 0
    removed: int = 0

    def __str__(self) -> str:
        base = f"{self.written} written, {self.unchanged} unchanged, {self.failed} failed"
        return f"{base}, {self.removed} superseded" if self.removed else base


def safe_file_name(name: str) -> str:
    """A filename every filesystem will accept, with the same rules as the directory.

    Returns "" rather than "unknown" for a name with nothing usable in it, so the caller can
    fall back to the video id. "unknown" as a filename would collide: every untitled video in
    a channel would overwrite the last.
    """
    if not name.strip():
        return ""
    safe = safe_dir_name(name)
    return "" if safe == "unknown" else safe


def relative_path(
    channel: str, title: str, video_id: str, engine: str, disambiguate: bool = False
) -> str:
    """`{channel}/{title}.{engine}.md`, matching the zip download.

    With `disambiguate`, the video id goes in too: `{title}.{videoId}.{engine}.md`. That is
    for the case below, where two reports would otherwise want the same filename.
    """
    folder = safe_dir_name(channel or "") or "unknown"
    stem = safe_file_name(title or "") or video_id
    if disambiguate and stem != video_id:
        stem = f"{stem}.{video_id}"
    return f"{folder}/{stem}.{engine}.md"


@dataclass(frozen=True)
class Entry:
    """One report, in the terms the naming rule needs and nothing more."""

    key: str
    channel: str
    title: str
    video_id: str
    engine: str


def resolve_paths(entries: list[Entry]) -> dict[str, str]:
    """Map each report's key to a filename no other report wants.

    Title and channel do not identify a video, and this mirror was writing as though they
    did. Two uploads both called `upload_test` produced one file: each pass rewrote it as the
    other report, the manifest recorded whichever ran last, and the next sync saw a change —
    so the mirror rewrote that path on every pass forever, and one of the two reports was
    never on disk at all. A channel that reuploads a talk under the same title does the same.

    When a name is contested, *every* claimant takes the longer form rather than only the
    losers. Awarding the short name to one of them would make it depend on iteration order,
    and would leave a file whose name implies it is the only report of that title.
    """
    counts: dict[str, int] = {}
    for entry in entries:
        plain = relative_path(entry.channel, entry.title, entry.video_id, entry.engine)
        counts[plain] = counts.get(plain, 0) + 1

    resolved: dict[str, str] = {}
    for entry in entries:
        plain = relative_path(entry.channel, entry.title, entry.video_id, entry.engine)
        resolved[entry.key] = relative_path(
            entry.channel,
            entry.title,
            entry.video_id,
            entry.engine,
            disambiguate=counts[plain] > 1,
        )
    return resolved


def _refuse_emulator_in_the_real_mirror(root: Path) -> None:
    """Never mirror an emulator's `reports` into the operator's real directory.

    `config` already moves the default aside, so this is the backstop for everything that
    does not come through it — a test that spawns the worker, a script, a future caller that
    passes a root directly. It is deliberately at the point that does the damage rather than
    at the point that chooses the path, because the choosing happened correctly for three
    months and the damage still occurred: a Functions test spawned the worker with
    `FIRESTORE_EMULATOR_HOST` set and nothing else, so the worker read one fixture report and
    saved a one-entry manifest over the real 228-entry one. The next real sweep then reported
    `228 written, 0 unchanged, 1 superseded`, every six minutes, and the only visible symptom
    was a removal line naming a video nobody recognised.

    Raising rather than skipping. A silent skip here would leave a mirror that quietly stops
    updating, which is the same class of bug one layer along.
    """
    from .config import DEFAULT_REPORT_MIRROR

    if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
        return
    if root.resolve() != DEFAULT_REPORT_MIRROR.expanduser().resolve():
        return
    raise RuntimeError(
        f"refusing to mirror an emulator's reports into {root}: that would replace the "
        "manifest of the real mirror with this emulator's. Set VID2LANG_REPORT_MIRROR to a "
        "throwaway path for this process."
    )


def _load_manifest(root: Path) -> dict[str, str]:
    path = root / MANIFEST
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        # A corrupt manifest costs one redundant sync, not a failure.
        log.warning("could not read %s; treating every report as new", path)
        return {}


def _save_manifest(root: Path, manifest: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


def sync(db: Any, storage: Any, root: Path) -> Result:
    """Bring the local mirror in step with the `reports` collection."""
    root = root.expanduser()
    _refuse_emulator_in_the_real_mirror(root)
    manifest = _load_manifest(root)
    result = Result()
    seen: dict[str, str] = {}

    # Read the collection once and name everything before writing anything: a filename here
    # depends on what the *other* reports are called, so it cannot be decided one row at a
    # time. Tens to low hundreds of documents, already streamed in full below.
    rows = []
    for doc in db.collection("reports").stream():
        data = doc.to_dict() or {}
        engine = data.get("engine")
        video_id = data.get("videoId")
        source = data.get("latestStoragePath") or data.get("storagePath")
        if not (engine and video_id and source):
            continue
        rows.append((doc.id, data, engine, video_id, source))

    # An empty result set is never a reason to forget what we wrote — and this has to be
    # decided *here*, before a single write or removal.
    #
    # The manifest is a complete statement of the mirror's contents, and the removal loop
    # below deletes every manifest entry that no current report claims. So a read that came
    # back empty does not merely save an empty manifest: it **deletes every mirrored file
    # first**, and the next sweep rewrites all of them. That is what `228 written, 0
    # unchanged` with no orphan beside it means, and it happened on 2026-12-15 at 11:01:44.
    #
    # Nothing legitimate produces this. Two hundred and twenty-eight reports do not vanish
    # between two sweeps five minutes apart, and if they genuinely were deleted, destroying
    # the local copies is still not the right answer — they are a human's grep-able archive,
    # not a cache. A failed read, a client pointed somewhere unexpected and a
    # half-initialised process all look identical from here, and all three are better served
    # by keeping what is on disk and making a noise.
    if not rows and manifest:
        log.error(
            "the reports read returned nothing while the manifest holds %d entries at %s; "
            "treating that as a failed read rather than as %d deletions, and leaving the "
            "mirror alone",
            len(manifest),
            root,
            len(manifest),
        )
        result.failed += 1
        return result

    # The translated title where there is one, matching the zip the Reports page produces. A
    # directory of Chinese filenames is not greppable by someone reading English reports, and
    # the original survives in every file's front matter.
    names = resolve_paths(
        [
            Entry(
                key=doc_id,
                channel=data.get("channel", ""),
                title=data.get("titleTranslated") or data.get("title", ""),
                video_id=video_id,
                engine=engine,
            )
            for doc_id, data, engine, video_id, _source in rows
        ]
    )

    for doc_id, data, _engine, _video_id, source in rows:
        relative = names[doc_id]
        generated = str(data.get("generatedAt") or "")
        seen[relative] = generated

        target = root / relative
        if manifest.get(relative) == generated and target.is_file():
            result.unchanged += 1
            continue

        try:
            markdown = storage.read_text(source)
        except Exception:  # noqa: BLE001 - one unreadable report must not stop the sync
            log.warning("could not read %s", source, exc_info=True)
            result.failed += 1
            continue

        if markdown is None:
            log.warning("nothing stored at %s", source)
            result.failed += 1
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown, encoding="utf-8")
        result.written += 1

    # A file this mirror wrote, that no current report claims any more, is a rename's
    # leftover. Removing it is safe in one narrow sense and only that one: the manifest is
    # the record of what *we* wrote, so nothing a person put in this directory themselves is
    # ever a candidate. Anything not in the manifest is left strictly alone, which is the
    # rule that made this directory safe to write into in the first place.
    #
    # It earns its keep on a rename. Translating three titles renamed three files, and
    # without this the mirror would hold both names with identical content — which is the
    # archaeology this directory exists not to be.
    for relative in manifest:
        if relative in seen:
            continue
        stale = root / relative
        if not stale.is_file():
            continue
        try:
            stale.unlink()
            result.removed += 1
            log.info("removed %s, superseded by a rename", relative)
        except OSError:
            log.warning("could not remove the superseded %s", relative, exc_info=True)

    _save_manifest(root, seen)
    return result
