"""The time-ranged eyes endpoint, worker side (step D): one `eyes_range` task, one request.

A request is a span of 2-300 s of a video, described as `eyes.v1`: shots, movers, events,
on-screen text, and sound where the route that answered can be credited with hearing. It is not
a report: there is no run document, no job, and the document it writes is
`eyesRequests/{eyesId}`, which Functions created and which the worker only ever updates.

The rules the stored document keeps, each of which has a test:

* **Every write is fenced.** It is conditional on the document's `attempt` still being the
  task's, read in the same transaction, and a superseded or already-terminal attempt writes
  nothing. Every write also bumps `generation`.
* **A failure is typed where it happens** and `retryable` is never written (Functions derives
  it). Nothing is derived from message text; an error no one typed is `invalid_output`.
* **Paid money is written down as it lands** to `eyesSpend/{eyesId}__{attempt}`, rewritten after
  every paid window, and the month's cap check counts it (`budget.eyes_window_verdict`).
* **An undelivered field is absent**, named in `partial.missing`, never an empty list.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.cloud import firestore

from . import budget, eyes_v1
from . import router as r
from .eyes import EyesError
from .log import get

log = get("eyes_range")

EYES_REQUESTS = "eyesRequests"
EYES_SPEND = "eyesSpend"

#: `timed_out` is retryable.
UNIT_DEADLINE_SECONDS = r.POLL_DEADLINE_SECONDS

def _v1_pricing() -> dict[str, float]:
    """The paid range's price, from the one place it is defined (`EYES_V1` in pricing.ts)."""
    from .gemini_file import SCHEMA_DIR

    path = SCHEMA_DIR / "pricing.json"
    return json.loads(path.read_text(encoding="utf-8"))["eyesV1"]


_V1 = _v1_pricing()


def paid_pieces(span_seconds: float) -> list[float]:
    """The paid asks a span is made of: pieces of at most `paidPieceSeconds`."""
    pieces: list[float] = []
    left = max(0.0, span_seconds)
    while left > 1e-9:
        piece = min(_V1["paidPieceSeconds"], left)
        pieces.append(piece)
        left -= piece
    return pieces


def estimate_v1_overview_usd(duration_seconds: float) -> float:
    """`estimateEyesV1OverviewUsd`: one static ask over the file, output priced at its ceiling."""
    o = _V1["overview"]
    return o["fixedUsd"] + o["outputUsd"] + o["usdPerSecond"] * max(0.0, duration_seconds)


def v1_overview_cap_usd(duration_seconds: float) -> float:
    """`eyesV1OverviewCapUsd`, to the cent as the TypeScript rounds it."""
    return round(estimate_v1_overview_usd(duration_seconds) * _V1["overview"]["capFactor"], 2)


def estimate_v1_usd(span_seconds: float) -> float:
    """`estimateEyesV1Usd`: the sum over pieces. Not `eyes.estimate_cost_usd`, the report's."""
    return sum(_V1["fixedUsd"] + _V1["usdPerSecond"] * p for p in paid_pieces(span_seconds))


def v1_cap_usd(span_seconds: float) -> float:
    """`eyesV1CapUsd`: one piece cap per piece."""
    return round(len(paid_pieces(span_seconds)) * _V1["pieceCapUsd"], 2)


#: The size of one sub-window.
PAID_UNIT_SECONDS = _V1["paidPieceSeconds"]

#: Said, before anything is downloaded, when no backend exists for the request's user.
NO_CONNECTION = (
    "There is no inference connection for this request: connect OpenRouter first, then ask "
    "again. Nothing was downloaded."
)

#: The most a paid unit may think and answer in. Counts thinking, which on a busy minute took
#: half of 16,384 and cut the answer off: measured 2026-12-18, 8,275 visible + 8,109 thinking
#: at 16,384 (unusable, billed $0.2779); at 32,768 the same minute finished on 10,423 + 8,559.
PAID_MAX_OUTPUT_TOKENS = 32768
#: Frames a second on a paid range piece (pricing.json `eyesV1.fps`).
PAID_FPS = float(_V1["fps"])
#: The sound ask is small: a list of sounds and a list of music spans.
SOUND_MAX_OUTPUT_TOKENS = 8192
SOUND_CAP_USD = 0.3

OVERVIEW_MAX_SECONDS = 3600
OVERVIEW_MAX_BYTES = 400 * 1024**2
#: The answer is an arc, parts and a cast: small. Counts thinking.
OVERVIEW_MAX_OUTPUT_TOKENS = 16384

#: Keyframe search: how far before the asked start to look for the keyframe the cut will use.
KEYFRAME_LOOKBACK_SECONDS = 30.0
#: A range that ends this far past the file is "beyond the video". Containers round.
END_TOLERANCE_SECONDS = 0.5


# ---------------------------------------------------------------------------------- errors


class Superseded(Exception):  # noqa: N818 - a signal, not a failure
    """This attempt is no longer the document's: stop and write nothing more."""


class RangeFailure(Exception):  # noqa: N818 - names the request's own outcome
    """The request fails with a typed reason. `windows` are indexes into `windows[]`."""

    def __init__(self, reason: str, message: str, windows: list[int] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.windows = windows or []
        #: Extra fields for the failure document (`paidOption` on `inference_unavailable`).
        self.extra: dict[str, Any] = {}


# ---------------------------------------------------------------------------------- request


@dataclass
class Params:
    """`eyesRequests/{id}.request`, read once."""

    kind: str
    video_id: str
    storage_path: str | None
    owns_media: bool
    start: float
    end: float
    grain: str
    allow_paid: bool
    max_cost_usd: float | None
    duration_seconds: float | None

    @classmethod
    def from_doc(cls, request: dict[str, Any]) -> Params:
        source = request.get("source") or {}
        start, end = request.get("start"), request.get("end")
        if request.get("mode") == "overview":
            start, end = 0.0, 0.0
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            raise RangeFailure("invalid_output", "the request carries no start and end")
        return cls(
            kind=str(source.get("kind")),
            video_id=str(source.get("videoId")),
            storage_path=source.get("storagePath"),
            owns_media=bool(source.get("ownsMedia")),
            start=float(start),
            end=float(end),
            grain=str(request.get("grain") or "shot"),
            allow_paid=bool(request.get("allowPaid")),
            max_cost_usd=(
                float(request["maxCostUsd"])
                if isinstance(request.get("maxCostUsd"), (int, float))
                else None
            ),
            duration_seconds=(
                float(request["durationSeconds"])
                if isinstance(request.get("durationSeconds"), (int, float))
                else None
            ),
        )


# ---------------------------------------------------------------------------------- the store

#: Tests replace this with a pass-through: a fake transaction cannot run Firestore's retry.
transactional = firestore.transactional


class Store:
    """Fenced writes to one request document, and the attempt's spend document."""

    def __init__(
        self, db: Any, eyes_id: str, attempt: int, billed_to_uid: str | None = None
    ) -> None:
        self.db = db
        self.eyes_id = eyes_id
        self.attempt = attempt
        #: The user whose own means pay for this request, for a task that names one. Written on
        #: the spend document so the owner's pot skips it; absent for the owner's own tasks.
        self.billed_to_uid = billed_to_uid or None
        self.ref = db.collection(EYES_REQUESTS).document(eyes_id)
        self.spend_id = f"{eyes_id}__{attempt}"

    def _fenced(self, allowed: tuple[str, ...], build: Callable[[dict[str, Any]], dict[str, Any]]):
        transaction = self.db.transaction()
        store = self

        @transactional
        def apply(tx: Any) -> dict[str, Any]:
            snapshot = store.ref.get(transaction=tx)
            data = snapshot.to_dict() or {}
            if data.get("attempt") != store.attempt or data.get("status") not in allowed:
                raise Superseded(
                    f"{store.eyes_id}: attempt {store.attempt} is not current "
                    f"(doc attempt {data.get('attempt')}, status {data.get('status')})"
                )
            fields = build(data)
            fields["generation"] = firestore.Increment(1)
            fields["updatedAt"] = firestore.SERVER_TIMESTAMP
            tx.update(store.ref, fields)
            return data

        return apply(transaction)

    def claim(self) -> dict[str, Any] | None:
        """Mark the attempt running and return the document, or None when it is not ours."""
        try:
            data = self._fenced(
                ("queued", "running"),
                lambda d: {"status": "running"}
                | ({"startedAt": firestore.SERVER_TIMESTAMP} if not d.get("startedAt") else {}),
            )
        except Superseded as error:
            log.warning("not claiming %s attempt %s: %s", self.eyes_id, self.attempt, error)
            return None
        log.info("claimed %s attempt %s (generation %s)", self.eyes_id, self.attempt,
                 data.get("generation"))
        return data

    def write(self, fields: dict[str, Any]) -> None:
        self._fenced(("running",), lambda _d: dict(fields))

    def done(self, fields: dict[str, Any]) -> None:
        self._fenced(
            ("running",),
            lambda _d: {**fields, "status": "done", "finishedAt": firestore.SERVER_TIMESTAMP},
        )
        windows = fields.get("windows") or []
        log.info(
            "done %s: %d windows (%d pending), $%.4f, warnings %s",
            self.eyes_id, len(windows),
            sum(1 for w in windows if w.get("status") == "pending"),
            sum(float(w.get("costUsd") or 0) for w in windows),
            [w.get("code") for w in fields.get("warnings") or []],
        )

    def fail(self, fields: dict[str, Any]) -> None:
        self._fenced(
            ("running",),
            lambda _d: {**fields, "status": "failed", "finishedAt": firestore.SERVER_TIMESTAMP},
        )
        failure = fields.get("failure") or {}
        log.warning("failed %s: %s: %s", self.eyes_id, failure.get("reason"),
                    str(failure.get("message"))[:200])

    def record_spend(
        self, owner_uid: str, paid_usd: float, uncertain: bool, ledgered_usd: float = 0.0
    ) -> None:
        """Rewrite (not increment) this attempt's spend: a crash leaves the last figure known.

        `ledgeredUsd` is written only when something was ledgered to a user, so every document
        an owner's request writes is byte-identical to what it was.
        """
        self.db.collection(EYES_SPEND).document(self.spend_id).set(
            {
                "eyesId": self.eyes_id,
                "attempt": self.attempt,
                "ownerUid": owner_uid,
                "month": budget.eyes_month(),
                "paidUsd": round(paid_usd, 6),
                **({"ledgeredUsd": round(ledgered_usd, 6)} if ledgered_usd > 0 else {}),
                **({"billedToUid": self.billed_to_uid} if self.billed_to_uid else {}),
                "billUncertain": uncertain,
                "updatedAt": firestore.SERVER_TIMESTAMP,
            }
        )


# ---------------------------------------------------------------------------------- size

#: Firestore refuses a document over 1 MiB (1,048,576 bytes). The guard is under it with room
#: for the fields Functions adds and for the estimate below being an estimate.
MAX_DOCUMENT_BYTES = 900_000


def firestore_size_bytes(value: Any) -> int:
    """Firestore's own storage-size rules, applied to a value we are about to write.

    Strings are UTF-8 length + 1, numbers 8, booleans and null 1, a map the sum of its field
    names (UTF-8 + 1) and values, an array the sum of its values; the document adds 32 and its
    name. JSON length is not a safe stand-in: a document dense in numbers (times) is bigger in
    Firestore than as text.
    """
    if isinstance(value, bool) or value is None:
        return 1
    if isinstance(value, (int, float)):
        return 8
    if isinstance(value, str):
        return len(value.encode("utf-8")) + 1
    if isinstance(value, dict):
        return sum(
            len(str(k).encode("utf-8")) + 1 + firestore_size_bytes(v) for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return sum(firestore_size_bytes(v) for v in value)
    return 16  # a timestamp or sentinel


def guard_document_size(body: dict[str, Any]) -> None:
    """Fail typed, before any write, if the result would not fit a document.

    Never a partial write: half of an answer would read as a complete description.
    """
    size = firestore_size_bytes(body) + 32
    if size > MAX_DOCUMENT_BYTES:
        raise RangeFailure(
            "invalid_output",
            f"the answer would be {size:,} bytes, over the {MAX_DOCUMENT_BYTES:,} a request "
            "document may hold; ask a shorter range or the shot grain",
        )


# ---------------------------------------------------------------------------------- media


@dataclass
class Clip:
    path: Path
    #: Where the clip really begins on the video's timeline, and whether that was measured.
    start: float
    exact: bool
    length: float


def probe_duration(path: Path) -> float:
    from .media import probe

    return float(probe(path)["durationSeconds"])


def keyframe_at_or_before(path: Path, start: float) -> float | None:
    """The last video keyframe at or before `start`, read from the packets, or None.

    The cut is made at this exact keyframe, so the clip's real start is known rather than
    guessed from a rounded offset. `force_keyframes_at_cuts` is never used: it re-encodes.
    """
    lo = max(0.0, start - KEYFRAME_LOOKBACK_SECONDS)
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-read_intervals", f"{lo:.3f}%{start + 0.05:.3f}",
                "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path),
            ],
            capture_output=True, text=True, timeout=300, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("keyframe probe failed for %s: %s", path.name, error)
        return None
    best: float | None = None
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or "K" not in parts[1]:
            continue
        try:
            at = float(parts[0])
        except ValueError:
            continue
        if at <= start + 0.001 and (best is None or at > best):
            best = at
    return best


def cut_clip(source: Path, start: float, end: float, dest: Path) -> Clip:
    """A stream-copy cut of `[start, end]`, beginning at the keyframe at or before `start`."""
    keyframe = keyframe_at_or_before(source, start)
    begin = keyframe if keyframe is not None else start
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", "-ss", f"{begin:.3f}", "-i", str(source),
                "-t", f"{max(0.1, end - begin):.3f}", "-c", "copy",
                "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(dest),
            ],
            capture_output=True, text=True, timeout=600, check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RangeFailure(
            "fetch_failed", f"could not cut {start:.1f}-{end:.1f} s from the file: {error}"
        ) from error
    return Clip(
        path=dest,
        start=begin,
        exact=keyframe is not None,
        length=probe_duration(dest),
    )


def download_failure_reason(error: BaseException) -> str:
    """`video_unavailable` when yt-dlp itself called the failure expected, else `fetch_failed`.

    Typed on the exception, not its words: yt-dlp marks the failures it knows are settled (a
    private, removed or locked video) `expected`, and the transient ones (a throttled 403)
    are not. The first is not worth retrying, the second is.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        info = getattr(current, "exc_info", None)
        inner = info[1] if isinstance(info, tuple) and len(info) > 1 else None
        for candidate in (current, inner):
            if candidate is not None and getattr(candidate, "expected", False) is True:
                return "video_unavailable"
        current = current.__cause__ or current.__context__
    return "fetch_failed"


# ---------------------------------------------------------------------------------- prompt


def format_seconds(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def next_mover_number(known: list[dict[str, Any]]) -> int:
    highest = 0
    for mover in known:
        found = re.search(r"(\d+)$", str(mover.get("id") or ""))
        if found:
            highest = max(highest, int(found.group(1)))
    return highest + 1


#: What the span prompt says about times, and what a link to the whole video needs it to say: a
#: link is not a clip that starts at the span's start, so every time is read from the video's
#: own start. Exact phrases, and a missing one is an error rather than a prompt that contradicts
#: itself (the prompt is generated from `packages/shared`, and a rewording must not pass here).
_SPAN_TIMES = (
    "Every time you give is in seconds measured from the start of that span, not from the "
    "start of the video.",
    "Every time you give is in seconds from the start of the whole video (absolute), not from "
    "the start of the span.",
)
_SPAN_SHOTS = (
    "Shots run in order from 0 to {duration}",
    "Shots run in order from {start} to {end}",
)


def build_prompt(
    prompts: dict[str, str],
    length: float,
    known: list[dict[str, Any]],
    no_transcript: bool,
    grain: str = "shot",
    *,
    start: float = 0.0,
    absolute_times: bool = False,
) -> str:
    """System + the span `start..length` (a clip is described from its own start, so 0) + extras.

    `absolute_times` is the link route: the span is `start..length` of the whole video and the
    answer's times are seconds of that video, not of the span.
    """
    user = prompts["eyesV1User"]
    if absolute_times:
        for old, new in (_SPAN_TIMES, _SPAN_SHOTS):
            if old not in user:
                raise RangeFailure(
                    "invalid_output", f"the eyes prompt no longer says {old[:40]!r}"
                )
            user = user.replace(old, new)
    user = user.replace("{start}", format_seconds(start)).replace("{end}", format_seconds(length))
    user = user.replace("{duration}", format_seconds(length))
    parts = [prompts["eyesV1System"], user]
    if grain == "beat":
        parts.append(prompts["eyesV1BeatGrain"])
    if known:
        listing = "\n".join(
            f"- {m['id']}: {m.get('label')} ({m.get('look')})" for m in known
        )
        parts.append(
            prompts["eyesV1KnownMovers"]
            .replace("{movers}", listing)
            .replace("{next_id}", str(next_mover_number(known)))
        )
    if no_transcript:
        parts.append(prompts["eyesV1NoTranscript"])
    return "\n\n".join(parts)


def sound_credited(way: str | None) -> bool:
    """Whether an answer may be asked about sound: not when it was made from still frames."""
    return way != "frames"


def rebase_transcript(
    lines: list[dict[str, Any]], clip_start: float, length: float
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in lines:
        a = max(0.0, float(line["start"]) - clip_start)
        b = min(length, float(line["end"]) - clip_start)
        if b < a:
            continue
        out.append({"start": round(a, 3), "end": round(b, 3), "text": line["text"]})
    return out


# ---------------------------------------------------------------------------------- the ask


@dataclass
class Asked:
    """One finished gateway ask, with what was billed."""

    job: Any
    usage_usd: float
    uncertain: bool = False

    @property
    def ledgered_usd(self) -> float:
        """What of `usage_usd` the backend wrote to the user's own ledger (OpenRouter), else 0."""
        return self.usage_usd if getattr(self.job, "ledgered", False) is True else 0.0


def ask_request_id(
    kind: str,
    eyes_id: str,
    attempt: int,
    index: int,
    start: float,
    end: float,
) -> str:
    """The id of one ask. Every ask of a request must have its own, and a re-run of the same request
    and attempt must reproduce it: the spend ledger is keyed on it.

    `kind` (picture, sound or overview), the attempt and the span come first, readable, where
    the 128-character truncation cannot reach them; the eyes id (an unbounded string)
    is cut for reading and carried whole in a digest of everything that distinguishes the ask,
    so two long ids that share a prefix still differ.
    """
    digest = hashlib.sha256(
        json.dumps(
            [kind, eyes_id, attempt, index, round(start, 3), round(end, 3)]
        ).encode()
    ).hexdigest()[:20]
    return r.request_id(
        "eyes-range", kind, f"a{attempt}", f"{start:g}-{end:g}", eyes_id[:24], digest
    )


def ask_gateway(
    gateway: r.Router,
    *,
    prompt: str,
    uri: str,
    length: float,
    schema: dict[str, Any],
    cap_usd: float,
    request_key: tuple[Any, ...],
    transcript: list[dict[str, Any]],
    max_output_tokens: int = PAID_MAX_OUTPUT_TOKENS,
    fps: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    media: r.Media | None = None,
) -> Asked:
    """One ask, polled to its end. Raises the typed failure for anything that is not an answer.

    The ask is **static**, low resolution, at `fps` (a range unit sends `PAID_FPS`, 10, because
    1 fps read 1 of 10 events of 0.1 s and 10 fps read 10 of 10; sound and an overview send 1,
    since neither reads frames for their time): a bounded mode, measured on this schema
    (2026-12-18). Agentic is not used because its bill is not bounded by its estimate (1.1x and
    2.75x of the flat estimate on two reports) and has never been measured on an `eyes.v1`
    answer. `max_output_tokens` is sent so a busy unit finishes.
    """
    job = gateway.ask(
        r.Ask(
            prompt=prompt,
            need=r.Need(
                level=r.LEVEL_BEST,
                modalities_in=(r.MODALITY_TEXT, r.MODALITY_VIDEO),
                modality_out=r.OUT_JSON,
                #: Only a range unit reads time off the pictures (it sends more than 1 fps);
                #: sound and an overview do not, and asking them for tight time would only make
                #: the frames way sample twice as hard for nothing.
                time=(
                    r.Time(precision_s=1.0, frame_exact=r.FRAME_EXACT_PREFERRED)
                    if fps > 1.0
                    else None
                ),
            ),
            spend=r.Spend(allow_paid=True, ceiling_usd=cap_usd),
            media=media
            if media is not None
            else r.Media(
                kind=r.MODALITY_VIDEO,
                url=uri,
                start_s=0.0,
                end_s=length,
                resolution="low",
                fps=fps,
                transcript=transcript,
            ),
            request_id=ask_request_id(*request_key),
            output_schema=schema,
            max_output_tokens=max_output_tokens,
        )
    )
    deadline = time.monotonic() + UNIT_DEADLINE_SECONDS
    while not job.finished and job.handle and time.monotonic() < deadline:
        job = gateway.read(job, 45)
    if not job.finished:
        raise RangeFailure("timed_out", "the window did not finish inside the job deadline")

    if job.refusal_kind in r.CONTENT_REFUSALS:
        raise RangeFailure(f"blocked_{job.refusal_kind}", str(job.refusal_detail or "blocked"))
    if job.declined:
        reason = job.reason or "no reason"
        if r.is_held_reason(reason):
            raise Declined(f"OpenRouter refused the ask on spend: {reason}", held=True)
        raise Declined(f"OpenRouter refused the ask: {reason}")
    if not job.answer:
        detail = (
            f"status {job.backend_status}, reason {job.reason}, {job.error or 'no error text'}"
        )
        raise RangeFailure("invalid_output", f"the gateway returned no output ({detail})"[:300])
    return Asked(job=job, usage_usd=float(job.cost_usd or 0.0))


class Declined(Exception):  # noqa: N818 - a refusal is a value, not a fault
    """The ask was refused. `held` is a spend refusal."""

    def __init__(self, message: str, held: bool = False) -> None:
        super().__init__(message)
        self.held = held


# ---------------------------------------------------------------------------------- the run


@dataclass
class Unit:
    start: float
    end: float


def plan_units(start: float, end: float, size: float) -> list[Unit]:
    units: list[Unit] = []
    at = start
    while at < end - 1e-6:
        stop = min(end, at + size)
        #: A tail under 2 s is folded into the unit before it rather than asked alone.
        if end - stop < 2.0:
            stop = end
        units.append(Unit(round(at, 3), round(stop, 3)))
        at = stop
    return units


@dataclass
class Deps:
    """Everything the run touches outside Firestore, injectable."""

    storage: Any
    gateway: r.Router | None
    prompts: dict[str, str]
    range_schema: dict[str, Any]
    sound_schema: dict[str, Any]
    overview_schema: dict[str, Any]
    fetch_source: Callable[[Params, Path], Path]
    upload: Callable[[Path, str], tuple[str, str]]
    delete_object: Callable[[str], None]
    transcript: Callable[[str], dict[str, Any] | None]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


@dataclass
class Progress:
    windows: list[dict[str, Any]] = field(default_factory=list)
    answers: list[eyes_v1.RangeAnswer] = field(default_factory=list)
    sounds: list[dict[str, Any]] = field(default_factory=list)
    sound_missing: bool = False
    known: list[dict[str, Any]] = field(default_factory=list)
    paid_usd: float = 0.0
    #: The part of `paid_usd` a user's own ledger already holds. Not the owner's pot.
    ledgered_usd: float = 0.0
    uncertain: bool = False
    #: The unit being asked, so a window stopped past its budget can be recorded as what it is.
    current: Unit | None = None


def paid_option(db: Any, start: float, end: float) -> dict[str, Any]:
    """What the paid route would cost, written on `inference_unavailable`."""
    span = end - start
    cap_total = v1_cap_usd(span)
    try:
        spent = budget.spent_this_month_usd(db, "gemini")
        limit = budget.cap_for(db, "gemini")
        month = {"spentUsd": round(spent, 4), "limitUsd": limit}
        #: What the ledger binds on is the LAST ask: every earlier piece has been billed (its
        #: estimate), and only the one being admitted is held at its cap. The sum of every cap
        #: is a ceiling nobody reaches. (`paidWouldPass` in functions/src/lib/eyesApi.ts.)
        before = sum(
            _V1["fixedUsd"] + _V1["usdPerSecond"] * piece for piece in paid_pieces(span)[:-1]
        )
        would_pass = spent + before + _V1["pieceCapUsd"] <= limit
    except Exception as error:  # noqa: BLE001 - the figure is advice, not a gate
        log.warning("paidOption could not read the month: %s", error)
        month, would_pass = None, None
    return {
        "estimatedCostUsd": round(estimate_v1_usd(span), 4),
        "capUsd": round(cap_total, 4),
        "month": month,
        "wouldPass": would_pass,
    }


def paid_option_overview(db: Any, duration: float) -> dict[str, Any]:
    cap = v1_overview_cap_usd(duration)
    try:
        spent = budget.spent_this_month_usd(db, "gemini")
        limit = budget.cap_for(db, "gemini")
        month = {"spentUsd": round(spent, 4), "limitUsd": limit}
        would_pass = spent + cap <= limit
    except Exception as error:  # noqa: BLE001 - advice, not a gate
        log.warning("paidOption could not read the month: %s", error)
        month, would_pass = None, None
    return {
        "estimatedCostUsd": round(estimate_v1_overview_usd(duration), 4),
        "capUsd": cap,
        "month": month,
        "wouldPass": would_pass,
    }


def request_ceiling(cap: float, params: Params, progress: Progress) -> float:
    """The most the next paid ask may be admitted at: its cap, held to what `maxCostUsd` leaves
    of this request's own ceiling after the paid asks already billed."""
    if params.max_cost_usd is None:
        return cap
    return max(0.0, min(cap, params.max_cost_usd - progress.paid_usd))


def self_failure(
    db: Any,
    params: Params,
    *,
    held: bool,
    why: str | None = None,
    overview: float | None = None,
) -> RangeFailure:
    """`spend_held` when the paid route was allowed and closed, else `inference_unavailable` with
    what it would cost, so a person can choose to allow it."""
    if held:
        return RangeFailure(
            "spend_held",
            (why or "the month's cap or this request's ceiling holds the paid route")[:300],
        )
    failure = RangeFailure(
        "inference_unavailable", (why or "the request does not allow a paid ask")[:300]
    )
    failure.extra["paidOption"] = (
        paid_option(db, params.start, params.end)
        if overview is None
        else paid_option_overview(db, overview)
    )
    return failure


def run(
    db: Any,
    task_payload: dict[str, Any],
    deps: Deps,
    *,
    overview: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    uid: str | None = None,
) -> None:
    """One `eyes_range` task from claim to a terminal write.

    Returns normally for a request that is finished, failed or superseded: a failure is the
    request's outcome, written to its document, and not a failure of the task. Only a bug (an
    exception nobody typed) leaves the task to the daemon, which fails it; that request is
    then failed here first, as `invalid_output`, so it never stays `running`.
    """
    eyes_id = str(task_payload.get("eyesId") or "")
    attempt = task_payload.get("attempt")
    if not eyes_id or not isinstance(attempt, int):
        log.error("eyes_range task has no eyesId/attempt: %r", task_payload)
        return
    store = Store(db, eyes_id, attempt, billed_to_uid=uid)
    doc = store.claim()
    if doc is None:
        return
    owner = str(doc.get("ownerUid") or "")
    progress = Progress()
    work = Path(tempfile.mkdtemp(prefix=f"eyes-{eyes_id[:8]}-"))
    try:
        try:
            params = Params.from_doc(doc.get("request") or {})
            if deps.gateway is None:
                #: Nothing can answer, so nothing is fetched: a cloud download of a video no
                #: backend will be asked about is minutes of egress and an honest failure late.
                raise RangeFailure("inference_unavailable", NO_CONNECTION)
            if overview:
                _run_overview(db, store, params, owner, deps, progress, work, sleep)
            else:
                _run_request(db, store, params, owner, deps, progress, work, sleep)
        except Superseded as error:
            log.warning("stopping: %s", error)
        except RangeFailure as failure:
            _write_failure(store, failure, progress)
        except EyesError as error:
            #: The model's answer did not validate, after the checks in `eyes_v1`: typed, and
            #: retryable, because a second ask may answer properly. Not a bug.
            _write_failure(store, RangeFailure("invalid_output", str(error)[:300]), progress)
        except Exception as error:  # noqa: BLE001 - nothing may leave a request running
            log.exception("eyes_range %s failed untyped", eyes_id)
            with contextlib.suppress(Superseded):
                _write_failure(
                    store,
                    RangeFailure("invalid_output", f"{type(error).__name__}: {str(error)[:200]}"),
                    progress,
                )
            raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def pot_usd(progress: Progress) -> float:
    """This attempt's paid spend as the owner's pot counts it: the ledgered part comes off."""
    return budget.pot_share_usd(progress.paid_usd, progress.ledgered_usd)


def _account(
    store: Store,
    owner: str,
    progress: Progress,
    usd: float,
    *,
    uncertain: bool = False,
    ledgered: float = 0.0,
) -> None:
    progress.paid_usd += usd
    progress.ledgered_usd += ledgered
    progress.uncertain = progress.uncertain or uncertain
    if usd > 0 or uncertain:
        store.record_spend(owner, progress.paid_usd, progress.uncertain, progress.ledgered_usd)


def _write_failure(store: Store, failure: RangeFailure, progress: Progress) -> None:
    body: dict[str, Any] = {
        "reason": failure.reason,
        "message": failure.message[:500],
        "windows": failure.windows,
        **failure.extra,
    }
    store.fail({"failure": body, "windows": progress.windows})


#: A failure reason that keeps the answered pieces when it stops a request partway, and the
#: warning code that says so.
PARTWAY_STOPS = {
    "spend_held": "spend_held_partway",
    "inference_unavailable": "inference_unavailable_partway",
}


def _run_request(
    db: Any,
    store: Store,
    params: Params,
    owner: str,
    deps: Deps,
    progress: Progress,
    work: Path,
    sleep: Callable[[float], None],
) -> None:
    try:
        source = deps.fetch_source(params, work)
    except RangeFailure as failure:
        if not link_allowed(params, deps, failure):
            raise
        log.info("%s: no file (%s); asking through the link", store.eyes_id, failure.message)
        _run_request_by_link(db, store, params, owner, deps, progress, sleep, failure)
        return
    duration = probe_duration(source)
    if params.end > duration + END_TOLERANCE_SECONDS:
        raise RangeFailure(
            "range_beyond_video",
            f"the range ends at {params.end:.1f} s and the video is {duration:.1f} s long",
        )
    end = min(params.end, duration)
    transcript = deps.transcript(params.video_id) if params.kind == "youtube" else None

    pending = plan_units(params.start, end, PAID_UNIT_SECONDS)
    unasked: list[Unit] = []
    stop_reason = ""
    while pending:
        unit = pending.pop(0)
        index = len(progress.windows)
        try:
            _run_unit(db, store, params, owner, deps, progress, work, source, transcript,
                      unit, index, sleep)
        except RangeFailure as failure:
            if failure.reason not in PARTWAY_STOPS or not progress.answers:
                raise
            stop_reason = failure.reason
            unasked = [unit, *pending]
            break

    _finish_range(store, progress, end, unasked, stop_reason)


def _finish_range(
    store: Store, progress: Progress, end: float, unasked: list[Unit], stop_reason: str
) -> None:
    """Merge what was answered into the request's result and write it."""
    answer = eyes_v1.merge_answers(progress.answers)
    result: dict[str, Any] = answer.result()
    missing = list(answer.missing)
    if progress.sounds:
        result["sound"] = {
            "events": [e for s in progress.sounds for e in s["events"]],
            "music": [m for s in progress.sounds for m in s["music"]],
        }
    elif progress.sound_missing:
        missing.append("sound")
    coverage = answer.coverage
    warnings = list(answer.warnings)
    if unasked:
        first = len(progress.windows)
        progress.windows.extend(
            {
                "start": u.start,
                "end": u.end,
                "status": "pending",
                "route": None,
                "costUsd": 0.0,
                "billUncertain": False,
                "madeFrom": {},
            }
            for u in unasked
        )
        coverage = {
            "complete": False,
            "gaps": [
                *coverage["gaps"],
                {"start": eyes_v1.r1(unasked[0].start), "end": eyes_v1.r1(end)},
            ],
            "droppedEntries": coverage["droppedEntries"],
        }
        why = (
            "The month's cap or this request's ceiling stopped the paid route"
            if stop_reason == "spend_held"
            else "The paid route was not offered"
        )
        warnings.append(
            {
                "code": PARTWAY_STOPS[stop_reason],
                "message": (
                    f"{why} after {first} of {first + len(unasked)} pieces: "
                    f"{eyes_v1.r1(unasked[0].start)} to "
                    f"{eyes_v1.r1(end)} s was not asked."
                ),
                "windows": list(range(first, first + len(unasked))),
            }
        )
    body: dict[str, Any] = {
        "windows": progress.windows,
        "result": result,
        "coverage": coverage,
        "warnings": warnings,
        "partial": (
            {"missing": missing, "reason": "the model did not return " + ", ".join(missing)}
            if missing
            else None
        ),
        "failure": None,
    }
    guard_document_size(body)
    store.done(body)


# ------------------------------------------------------------------------------ the link route
#
#   * **The whole video is billed.** The ask is priced for the length of the video, not the
#     window, and the request is refused in words, with the price, before anything is asked, when
#     that does not fit.
#   * **Times are asked for in the video's own seconds** (the prompt says so) and read back as
#     absolute, then clamped to the window as for any clip. Nothing measured says how exact they
#     are, so `precisionSeconds` is null.
#   * **Each window says `way: "link"`**, so how often this happens can be counted. No sound ask
#     is made: there is no clip to send, and the result says sound was not returned.

#: Only this many pieces: each piece is billed for the whole video again.
LINK_MAX_PIECES = 10

#: Seconds of the video either side of an inner boundary that an OpenRouter piece is also shown
#: (and then trimmed back to its own span: `eyes_v1.trim_to_span`). A cut half a second before
#: the end of a piece was missed by the piece it ended and, on the next piece's side, belonged
#: to no one (live check 2026-12-19, the Chaplin cut at 99.52 s of a 70-100 s clip, missed
#: twice).
OVERLAP_SECONDS = 1.5


def context_for(unit: Unit, first: float, last: float) -> tuple[float, float]:
    """How much of the video to show either side of `unit`: some at an inner boundary, none at
    the request's own edges (`first`, `last`), which are not boundaries between two pieces."""
    return (
        min(OVERLAP_SECONDS, max(0.0, unit.start - first)),
        min(OVERLAP_SECONDS, max(0.0, last - unit.end)),
    )
LINK_URL = "https://www.youtube.com/watch?v={}"
#: A piece's cap is its estimate plus this, because the prompt grows by the movers already known.
LINK_CAP_MARGIN = 1.5


def link_allowed(params: Params, deps: Deps, failure: RangeFailure) -> bool:
    if failure.reason != "fetch_failed" or params.kind != "youtube" or not params.allow_paid:
        return False
    return deps.gateway is not None


def _link_media(
    params: Params, start: float, end: float, duration: float, lines: list[dict[str, Any]]
) -> r.Media:
    return r.Media(
        kind=r.MODALITY_VIDEO,
        url=LINK_URL.format(params.video_id),
        start_s=start,
        end_s=end,
        duration_s=duration,
        transcript=lines,
    )


def _link_price(
    gateway: r.Router,
    params: Params,
    start: float,
    end: float,
    duration: float,
    pieces: int,
    why: str,
) -> float:
    """What one piece is estimated at, for the whole video; refuses in words when it will not fit.

    Checked against this request's own ceiling (`maxCostUsd`) for every piece together, before
    anything is asked. The user's monthly cap is the backend's to check, ask by ask, and a refusal
    from it arrives with its own figures.
    """
    try:
        per_piece = gateway.measure(
            r.Ask(
                prompt="",
                need=r.Need(
                    level=r.LEVEL_BEST,
                    modalities_in=(r.MODALITY_TEXT, r.MODALITY_VIDEO),
                    modality_out=r.OUT_JSON,
                    time=r.Time(precision_s=1.0, frame_exact=r.FRAME_EXACT_PREFERRED),
                ),
                spend=r.Spend(allow_paid=True),
                request_id="",
                media=_link_media(params, start, end, duration, []),
                max_output_tokens=PAID_MAX_OUTPUT_TOKENS,
            )
        ).estimated_cost_usd
    except r.RouterError as error:
        raise RangeFailure(
            "fetch_failed", f"{why} The link route cannot be priced: {error}"[:300]
        ) from error
    total = per_piece * pieces
    if params.max_cost_usd is not None and total > params.max_cost_usd:
        raise RangeFailure(
            "spend_held",
            f"The download failed, and asking through the link bills the whole "
            f"{duration:.0f} s video for each of {pieces} piece(s): about ${total:.2f}, over "
            f"this request's ${params.max_cost_usd:.2f} limit. Upload the file instead.",
        )
    return float(per_piece)


def _run_request_by_link(
    db: Any,
    store: Store,
    params: Params,
    owner: str,
    deps: Deps,
    progress: Progress,
    sleep: Callable[[float], None],
    failure: RangeFailure,
) -> None:
    why = f"The download failed ({failure.message[:120]})."
    duration = params.duration_seconds
    if not duration or duration <= 0:
        raise RangeFailure(
            "fetch_failed",
            f"{why} Asking through the link needs the video's length, which this request does "
            "not carry. Upload the file instead.",
        )
    if params.end > duration + END_TOLERANCE_SECONDS:
        raise RangeFailure(
            "range_beyond_video",
            f"the range ends at {params.end:.1f} s and the video is {duration:.1f} s long",
        )
    end = min(params.end, duration)
    units = plan_units(params.start, end, PAID_UNIT_SECONDS)
    if len(units) > LINK_MAX_PIECES:
        raise RangeFailure(
            "fetch_failed",
            f"{why} Asking through the link takes at most {LINK_MAX_PIECES} pieces of "
            f"{PAID_UNIT_SECONDS:.0f} s and this range is {len(units)}. Upload the file instead.",
        )
    per_piece = _link_price(
        deps.gateway, params, units[0].start, units[0].end, duration, len(units), why
    )
    transcript = deps.transcript(params.video_id)
    for index, unit in enumerate(units):
        progress.current = unit
        head, tail = context_for(unit, params.start, end)
        shown_start, shown_end = unit.start - head, unit.end + tail
        lines = r.transcript_lines(transcript, shown_start, shown_end)
        prompt = build_prompt(
            deps.prompts, shown_end, progress.known, no_transcript=not lines,
            grain=params.grain, start=shown_start, absolute_times=True,
        )
        cap = request_ceiling(per_piece * LINK_CAP_MARGIN, params, progress)
        verdict = budget.eyes_window_verdict(
        db, store.spend_id, pot_usd(progress), cap, billed_to_uid=store.billed_to_uid
    )
        if cap < per_piece or not verdict.allowed:
            raise self_failure(
                db, params, held=True,
                why=f"a piece through the link is estimated at ${per_piece:.2f} and the "
                f"ceiling left for it is ${cap:.2f}",
            )
        try:
            asked = ask_gateway(
                deps.gateway,
                prompt=prompt,
                uri="",
                length=shown_end - shown_start,
                schema=deps.range_schema,
                cap_usd=cap,
                request_key=("link", store.eyes_id, store.attempt, index, unit.start, unit.end),
                transcript=lines,
                fps=PAID_FPS,
                sleep=sleep,
                media=_link_media(params, shown_start, shown_end, duration, lines),
            )
        except Declined as declined:
            raise self_failure(db, params, held=True, why=str(declined)) from declined
        job = asked.job
        _account(store, owner, progress, asked.usage_usd, ledgered=asked.ledgered_usd)
        answer = eyes_v1.parse_range_answer(
            job.answer,
            shown_start,
            shown_end,
            clip_start=0.0,
            offset_exact=False,
            way=job.way,
            fps=None,
            grain=params.grain,
            known_movers=[m["id"] for m in progress.known],
            window=index,
        )
        if head or tail:
            answer = eyes_v1.trim_to_span(
                answer, unit.start, unit.end, closed_end=tail == 0, window=index
            )
        progress.answers.append(answer)
        progress.known.extend(answer.movers)
        progress.windows.append(
            {
                "start": unit.start,
                "end": unit.end,
                "status": "done",
                "route": "paid",
                "costUsd": round(asked.usage_usd, 6),
                "billUncertain": asked.uncertain,
                "madeFrom": {
                    "answeredBy": job.answered_by.channel,
                    "modelSurface": "openrouter",
                    "way": "link",
                    "saw": job.saw,
                    "fps": None,
                    "model": job.model,
                    "modelIsDefault": False,
                    "transcriptLines": len(lines),
                    "clip": {"startSeconds": 0.0, "offsetExact": False},
                },
            }
        )
        log.info(
            "%s piece %d [%s-%s] by link, answered by %s $%.4f",
            store.eyes_id, index, unit.start, unit.end, job.model, asked.usage_usd,
        )
        store.write({"windows": progress.windows})
    progress.sound_missing = True
    _finish_range(store, progress, end, [], "")


def _run_overview_by_link(
    db: Any,
    store: Store,
    params: Params,
    owner: str,
    deps: Deps,
    progress: Progress,
    sleep: Callable[[float], None],
    failure: RangeFailure,
) -> None:
    why = f"The download failed ({failure.message[:120]})."
    duration = params.duration_seconds
    if not duration or duration <= 0:
        raise RangeFailure(
            "fetch_failed",
            f"{why} Asking through the link needs the video's length, which this request does "
            "not carry. Upload the file instead.",
        )
    per_piece = _link_price(deps.gateway, params, 0.0, duration, duration, 1, why)
    transcript = deps.transcript(params.video_id)
    lines = r.transcript_lines(transcript, 0.0, duration)
    user = deps.prompts["eyesV1OverviewUser"].replace("{duration}", format_seconds(duration))
    prompt = "\n\n".join(
        [deps.prompts["eyesV1System"], user]
        + ([deps.prompts["eyesV1NoTranscript"]] if not lines else [])
    )
    progress.current = Unit(0.0, duration)
    cap = request_ceiling(per_piece * LINK_CAP_MARGIN, params, progress)
    verdict = budget.eyes_window_verdict(
        db, store.spend_id, pot_usd(progress), cap, billed_to_uid=store.billed_to_uid
    )
    if cap < per_piece or not verdict.allowed:
        raise self_failure(
            db, params, held=True,
            why=f"an overview through the link is estimated at ${per_piece:.2f} and the "
            f"ceiling left for it is ${cap:.2f}",
            overview=duration,
        )
    try:
        asked = ask_gateway(
            deps.gateway,
            prompt=prompt,
            uri="",
            length=duration,
            schema=deps.overview_schema,
            cap_usd=cap,
            request_key=("link-overview", store.eyes_id, store.attempt, 0, 0.0, duration),
            transcript=lines,
            max_output_tokens=OVERVIEW_MAX_OUTPUT_TOKENS,
            sleep=sleep,
            media=_link_media(params, 0.0, duration, duration, lines),
        )
    except Declined as declined:
        raise self_failure(
            db, params, held=True, why=str(declined), overview=duration
        ) from declined
    job = asked.job
    _account(store, owner, progress, asked.usage_usd, ledgered=asked.ledgered_usd)
    overview, _repairs = eyes_v1.parse_overview_answer(
        job.answer, duration, way=job.way, fps=job.fps
    )
    progress.windows.append(
        {
            "start": 0.0,
            "end": round(duration, 1),
            "status": "done",
            "route": "paid",
            "costUsd": round(asked.usage_usd, 6),
            "billUncertain": False,
            "madeFrom": {
                "answeredBy": job.answered_by.channel,
                "modelSurface": "openrouter",
                "way": "link",
                "saw": job.saw,
                "fps": None,
                "model": job.model,
                "modelIsDefault": False,
                "transcriptLines": len(lines),
                "clip": {"startSeconds": 0.0, "offsetExact": False},
            },
        }
    )
    body: dict[str, Any] = {
        "windows": progress.windows,
        "result": {"overview": overview},
        "coverage": {"complete": True, "gaps": [], "droppedEntries": 0},
        "warnings": [],
        "partial": None,
        "failure": None,
    }
    guard_document_size(body)
    store.done(body)


def _run_overview(
    db: Any,
    store: Store,
    params: Params,
    owner: str,
    deps: Deps,
    progress: Progress,
    work: Path,
    sleep: Callable[[float], None],
) -> None:
    """One ask over the whole file: an arc, parts, turns, an ending and a cast."""
    too_long = "too_long_for_overview"
    if params.duration_seconds is not None and params.duration_seconds > OVERVIEW_MAX_SECONDS:
        raise RangeFailure(
            too_long,
            f"the video is {params.duration_seconds:.0f} s; an overview takes "
            f"{OVERVIEW_MAX_SECONDS:.0f}",
        )
    if deps.gateway is None:
        raise RangeFailure(
            "inference_unavailable", "no OpenRouter account is connected, and it is what answers this"
        )
    try:
        source = deps.fetch_source(params, work)
    except RangeFailure as failure:
        if not link_allowed(params, deps, failure):
            raise
        log.info("%s: no file (%s); asking through the link", store.eyes_id, failure.message)
        _run_overview_by_link(db, store, params, owner, deps, progress, sleep, failure)
        return
    duration = probe_duration(source)
    size = source.stat().st_size
    if duration > OVERVIEW_MAX_SECONDS or size > OVERVIEW_MAX_BYTES:
        raise RangeFailure(
            too_long,
            f"the file is {duration:.0f} s and {size / 1024**2:.0f} MB; an overview takes "
            f"{OVERVIEW_MAX_SECONDS} s and {OVERVIEW_MAX_BYTES // 1024**2} MB",
        )
    progress.current = Unit(0.0, duration)
    transcript = deps.transcript(params.video_id) if params.kind == "youtube" else None
    lines = r.transcript_lines(transcript, 0.0, duration)
    user = deps.prompts["eyesV1OverviewUser"].replace("{duration}", format_seconds(duration))
    prompt = "\n\n".join(
        [deps.prompts["eyesV1System"], user]
        + ([deps.prompts["eyesV1NoTranscript"]] if not lines else [])
    )
    object_path, uri = deps.upload(source, f"{store.eyes_id}-overview")
    try:
        cap = v1_overview_cap_usd(duration)
        use_paid = False
        if params.allow_paid:
            ceiling = request_ceiling(cap, params, progress)
            verdict = budget.eyes_window_verdict(
                db, store.spend_id, pot_usd(progress), ceiling, billed_to_uid=store.billed_to_uid
            )
            if ceiling > 0 and verdict.allowed:
                use_paid, cap = True, ceiling
        if not use_paid:
            raise self_failure(db, params, held=params.allow_paid, overview=duration)
        try:
            asked = ask_gateway(
                deps.gateway,
                prompt=prompt,
                uri=uri,
                length=duration,
                schema=deps.overview_schema,
                cap_usd=cap,
                request_key=("overview", store.eyes_id, store.attempt, 0, 0.0, duration),
                transcript=lines,
                max_output_tokens=OVERVIEW_MAX_OUTPUT_TOKENS,
                sleep=sleep,
            )
        except Declined as declined:
            raise self_failure(
                db, params, held=params.allow_paid, why=str(declined), overview=duration
            ) from declined
        job = asked.job
        _account(
            store, owner, progress, asked.usage_usd, ledgered=asked.ledgered_usd
        )
        overview, _repairs = eyes_v1.parse_overview_answer(
            job.answer, duration, way=job.way, fps=job.fps
        )
        progress.windows.append(
            {
                "start": 0.0,
                "end": round(duration, 1),
                "status": "done",
                "route": "paid",
                "costUsd": round(asked.usage_usd, 6),
                "billUncertain": False,
                "madeFrom": {
                    "answeredBy": job.answered_by.channel,
                    "modelSurface": "openrouter",
                    "way": job.way,
                    "saw": job.saw,
                    "fps": job.fps,
                    "model": job.model,
                    "modelIsDefault": False,
                    "transcriptLines": len(lines),
                    "clip": {"startSeconds": 0.0, "offsetExact": True},
                },
            }
        )
        whole = Clip(path=source, start=0.0, exact=True, length=duration)
        _ask_sound(
            db, store, params, owner, deps, progress, Unit(0.0, duration), whole, uri, 0, job, sleep
        )
        heard = eyes_v1.heard_from_sound(
            {
                "events": [e for s in progress.sounds for e in s["events"]],
                "music": [m for s in progress.sounds for m in s["music"]],
            }
            if progress.sounds
            else None
        )
        if heard:
            overview["heard"] = heard
    finally:
        deps.delete_object(object_path)
    body: dict[str, Any] = {
        "windows": progress.windows,
        "result": {"overview": overview},
        "coverage": {"complete": True, "gaps": [], "droppedEntries": 0},
        "warnings": [],
        "partial": None,
        "failure": None,
    }
    guard_document_size(body)
    store.done(body)


def _run_unit(
    db: Any,
    store: Store,
    params: Params,
    owner: str,
    deps: Deps,
    progress: Progress,
    work: Path,
    source: Path,
    transcript: dict[str, Any] | None,
    unit: Unit,
    index: int,
    sleep: Callable[[float], None],
) -> None:
    progress.current = unit
    if deps.gateway is None:
        raise RangeFailure(
            "inference_unavailable", "no OpenRouter account is connected, and it is what answers this"
        )
    head, tail = context_for(unit, params.start, params.end)
    shown_start, shown_end = unit.start - head, unit.end + tail
    clip = cut_clip(source, shown_start, shown_end, work / f"unit-{index}.mp4")
    lines = rebase_transcript(
        r.transcript_lines(transcript, shown_start, shown_end), clip.start, clip.length
    )
    prompt = build_prompt(
        deps.prompts, clip.length, progress.known, no_transcript=not lines, grain=params.grain
    )
    object_path, uri = deps.upload(clip.path, f"{store.eyes_id}-{index}")
    try:
        cap = v1_cap_usd(clip.length)
        use_paid = False
        if params.allow_paid:
            ceiling = request_ceiling(cap, params, progress)
            verdict = budget.eyes_window_verdict(
                db, store.spend_id, pot_usd(progress), ceiling, billed_to_uid=store.billed_to_uid
            )
            if ceiling > 0 and verdict.allowed:
                use_paid, cap = True, ceiling
        if not use_paid:
            raise self_failure(db, params, held=params.allow_paid)
        try:
            asked = ask_gateway(
                deps.gateway,
                prompt=prompt,
                uri=uri,
                length=clip.length,
                schema=deps.range_schema,
                cap_usd=cap,
                request_key=("picture", store.eyes_id, store.attempt, index, unit.start, unit.end),
                transcript=lines,
                fps=PAID_FPS,
                sleep=sleep,
            )
        except Declined as declined:
            raise self_failure(db, params, held=params.allow_paid, why=str(declined)) from declined
        job = asked.job
        _account(
            store, owner, progress, asked.usage_usd, ledgered=asked.ledgered_usd
        )
        way = job.way
        answer = eyes_v1.parse_range_answer(
            job.answer,
            shown_start,
            shown_end,
            clip_start=clip.start,
            offset_exact=clip.exact,
            way=way,
            fps=job.fps,
            grain=params.grain,
            known_movers=[m["id"] for m in progress.known],
            window=index,
        )
        if head or tail:
            answer = eyes_v1.trim_to_span(
                answer, unit.start, unit.end, closed_end=tail == 0, window=index
            )
        progress.answers.append(answer)
        progress.known.extend(answer.movers)
        window = {
            "start": unit.start,
            "end": unit.end,
            "status": "done",
            "route": "paid",
            "costUsd": round(asked.usage_usd, 6),
            "billUncertain": asked.uncertain,
            "madeFrom": {
                "answeredBy": job.answered_by.channel,
                "modelSurface": "openrouter",
                "way": job.way,
                "saw": job.saw,
                "fps": job.fps,
                "model": job.model,
                "modelIsDefault": False,
                "transcriptLines": len(lines),
                "clip": {"startSeconds": round(clip.start, 3), "offsetExact": clip.exact},
            },
        }
        progress.windows.append(window)
        log.info(
            "%s unit %d [%s-%s] answered by %s way=%s fps=%s $%.4f",
            store.eyes_id, index, unit.start, unit.end, job.model, job.way, job.fps,
            asked.usage_usd,
        )
        _ask_sound(db, store, params, owner, deps, progress, unit, clip, uri, index, job, sleep)
        store.write({"windows": progress.windows})
    finally:
        deps.delete_object(object_path)


def _ask_sound(
    db: Any,
    store: Store,
    params: Params,
    owner: str,
    deps: Deps,
    progress: Progress,
    unit: Unit,
    clip: Clip,
    uri: str,
    index: int,
    range_job: Any,
    sleep: Callable[[float], None],
) -> None:
    """The second ask, of the same clip, only on a route credited with hearing it."""
    if not sound_credited(range_job.way):
        log.info("%s unit %d: no sound ask (way %s is not credited with hearing)",
                 store.eyes_id, index, range_job.way)
        return
    cap = SOUND_CAP_USD
    ceiling = request_ceiling(cap, params, progress)
    verdict = budget.eyes_window_verdict(
        db, store.spend_id, pot_usd(progress), ceiling, billed_to_uid=store.billed_to_uid
    )
    if ceiling < cap or not verdict.allowed:
        progress.sound_missing = True
        return
    prompt = (
        deps.prompts["eyesV1System"]
        + "\n\n"
        + deps.prompts["eyesV1SoundUser"]
        .replace("{start}", "0")
        .replace("{end}", format_seconds(clip.length))
    )
    try:
        asked = ask_gateway(
            deps.gateway,
            prompt=prompt,
            uri=uri,
            length=clip.length,
            schema=deps.sound_schema,
            cap_usd=cap,
            request_key=("sound", store.eyes_id, store.attempt, index, unit.start, unit.end),
            transcript=[],
            max_output_tokens=SOUND_MAX_OUTPUT_TOKENS,
            sleep=sleep,
        )
        _account(
            store, owner, progress, asked.usage_usd, ledgered=asked.ledgered_usd
        )
        progress.windows[-1]["costUsd"] = round(
            progress.windows[-1]["costUsd"] + asked.usage_usd, 6
        )
        log.info(
            "%s unit %d: sound answered by %s way=%s $%.4f",
            store.eyes_id, index, asked.job.model, asked.job.way, asked.usage_usd,
        )
        progress.sounds.append(
            eyes_v1.parse_sound_answer(
                asked.job.answer,
                unit.start,
                unit.end,
                window=index,
                clip_start=clip.start,
                offset_exact=clip.exact,
                way=asked.job.way,
                fps=asked.job.fps,
            )
        )
    except (RangeFailure, Declined, EyesError) as error:
        log.warning("sound ask for window %d did not answer: %s", index, error)
        progress.sound_missing = True


# ---------------------------------------------------------------------------------- wiring


def build_deps(
    config: Any, db: Any, route: Callable[[], r.Router | None]
) -> Deps:
    """The real collaborators: Storage, the gateway, yt-dlp and the handoff bucket.

    `route` is the task's own routing (`routing.router_for`): the router its user may use.
    """
    from . import gemini_file
    from .render import load_prompts, load_schema
    from .storage import storage_for
    from .tasks import delete_handoff_object

    storage = storage_for(config)

    def fetch_source(params: Params, work: Path) -> Path:
        #: **Known cost, left for later:** a YouTube source is downloaded WHOLE (480p) and cut
        #: locally, so a 30 s range of a two-hour video downloads the two hours. A sectioned
        #: download from the keyframe before `start` (yt-dlp `download_ranges`) would cut that
        #: to the span; it needs the keyframe time first (ffprobe on the stream URL) and was
        #: not built for v1. The cost is egress and minutes, never dollars: the gateway is
        #: only ever sent the cut clip.
        if params.kind == "upload":
            if not params.storage_path:
                raise RangeFailure("fetch_failed", "the upload has no storage path")
            suffix = Path(params.storage_path).suffix or ".mp4"
            try:
                return storage.download_to(params.storage_path, work / f"upload{suffix}")
            except Exception as error:  # noqa: BLE001 - any read failure is a fetch failure
                raise RangeFailure(
                    "fetch_failed", f"could not read the uploaded file: {str(error)[:200]}"
                ) from error
        try:
            return gemini_file.download(params.video_id, work, attempts=3, purpose="eyes")
        except Exception as error:  # noqa: BLE001 - typed by `download_failure_reason`
            raise RangeFailure(
                download_failure_reason(error), f"could not fetch the video: {str(error)[:300]}"
            ) from error

    def upload(path: Path, key: str) -> tuple[str, str]:
        object_path, uri, _type = gemini_file.upload_for_gateway(path, storage, "eyes-range", key)
        return object_path, uri

    return Deps(
        storage=storage,
        gateway=route(),
        prompts=load_prompts(),
        range_schema=load_schema("eyes-v1"),
        sound_schema=load_schema("eyes-v1-sound"),
        overview_schema=load_schema("eyes-v1-overview"),
        fetch_source=fetch_source,
        upload=upload,
        delete_object=lambda path: delete_handoff_object(storage, path),
        transcript=lambda video_id: storage.read_transcript(video_id),
    )
