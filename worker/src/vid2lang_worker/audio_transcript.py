"""**Parts.** At most `PART_SECONDS` long (the gateway refuses over 900 s) and overlapping by
`OVERLAP_SECONDS`, so a sentence cut by one part's edge is whole in the next. A last part that
would be a few seconds long is folded into the one before it.

**Times.** The gateway adds the part's `start` to every time in its answer, so a segment comes
back in absolute seconds of the original. **This module never adds the offset again**, and it
checks every timed answer fell inside the part it asked for -- a second addition would put the
words a part-length too late, and the check is what would show it.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import router as r
from .log import get
from .transcript import (
    MIN_RECORDED_DROP_WORDS,
    Segment,
    Transcript,
    TranscriptUnavailable,
    filter_hallucinations,
)
from .validation import Check, Validation, check_segment_lengths

log = get("audio_transcript")

SOURCE = "audio_transcript"

MIME_BY_SUFFIX = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav"}

#: Under the gateway's 900 s ceiling with room for the tail folded into the last part.
PART_SECONDS = 840.0
OVERLAP_SECONDS = 10.0
#: A final part shorter than this is folded into the one before it (840 + 30 = 870 < 900).
MIN_TAIL_SECONDS = 30.0

#: The shortest run of identical words trusted as "the same speech heard twice".
MIN_MATCH_WORDS = 5
#: How far outside the overlap a word may sit and still be looked at for a match, seconds.
SEAM_SLACK_SECONDS = 2.0
#: A matched run must be at the same absolute time in both parts, to within this. The same
#: speech is at the same place in the original whichever part heard it.
MATCH_TIME_TOLERANCE_SECONDS = 4.0
#: Words looked at on each side of a seam when a part has no times to bound the search.
UNTIMED_WINDOW_WORDS = 80

#: A timed answer may sit this far outside the part before it is called wrongly offset.
OUTSIDE_PART_SLACK_SECONDS = 2.0

PAID_CAP_FACTOR = 1.15
POLL_DEADLINE_SECONDS = 50 * 60
POLL_WAIT_SECONDS = 45


class PartFailed(TranscriptUnavailable):
    """A part could not be transcribed, so the transcript cannot be. Carries what was spent."""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        part: int | None = None,
        refusal: dict[str, Any] | None = None,
        paid_option: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason, message)
        self.part = part
        self.refusal = refusal
        self.paid_option = paid_option


# --------------------------------------------------------------------------------- parts


#: What a report says when the words were transcribed by a model whose times are whole seconds.
COARSE_TIMING_NOTE = (
    "the times of this transcript are whole seconds (OpenRouter's transcription model), so a "
    "line can be up to about a second off where it is read against the video"
)


def plan_parts(total: float) -> list[tuple[float, float]]:
    """The `(start, end)` of each part, overlapping, none over `PART_SECONDS + MIN_TAIL_SECONDS`."""
    if total <= 0:
        return []
    spans: list[tuple[float, float]] = []
    start = 0.0
    while True:
        end = min(start + PART_SECONDS, total)
        if total - end < MIN_TAIL_SECONDS:
            end = total
        spans.append((round(start, 3), round(end, 3)))
        if end >= total:
            return spans
        start = end - OVERLAP_SECONDS


def cut_part(source: Path, start: float, end: float, dest: Path) -> None:
    """One part, mono 16 kHz MP3 (speech, a sixth the bytes of the 128 k stereo download)."""
    try:
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(source),
                "-vn", "-ac", "1", "-ar", "16000", "-acodec", "libmp3lame", "-b:a", "64k",
                str(dest),
            ],
            capture_output=True,
            timeout=900,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise TranscriptUnavailable(
            "transcription_failed", f"could not cut audio part {start:.0f}-{end:.0f}: {error}"
        ) from error
    if not dest.is_file() or dest.stat().st_size == 0:
        raise TranscriptUnavailable(
            "transcription_failed", f"no audio came out of part {start:.0f}-{end:.0f}"
        )


def part_request_id(
    video_id: str, attempt: int | str, start: float, end: float, digest: str
) -> str:
    """One id per part. The span and the audio's own digest are in it, because a different cut must
    be a new ask, and the id is cut at 128 characters, so what distinguishes comes first."""
    fingerprint = hashlib.sha256(
        json.dumps([video_id, attempt, round(start, 3), round(end, 3), digest]).encode()
    ).hexdigest()[:20]
    return r.request_id("audio", f"a{attempt}", f"{start:g}-{end:g}", video_id[:24], fingerprint)


# ------------------------------------------------------------------------------ the words

_NON_WORD = re.compile(r"[^\w]", re.UNICODE)


def _norm(word: str) -> str:
    return _NON_WORD.sub("", word.casefold())


def _words(segments: list[Segment]) -> list[str]:
    return [w for s in segments for w in s.text.split()]


def _interpolate(segment: Segment, fraction: float) -> float:
    if segment.end_seconds is None:
        return segment.start_seconds
    return segment.start_seconds + fraction * (segment.end_seconds - segment.start_seconds)


def split_at(segments: list[Segment], n: int) -> tuple[list[Segment], list[Segment]]:
    """Split a segment list after its first `n` words, cutting a segment in two where it falls
    (the new edge is interpolated by word count -- a word's own time is not known)."""
    left: list[Segment] = []
    right: list[Segment] = []
    seen = 0
    for segment in segments:
        words = segment.text.split()
        count = len(words)
        if seen + count <= n:
            left.append(segment)
        elif seen >= n:
            right.append(segment)
        else:
            cut = n - seen
            edge = _interpolate(segment, cut / count)
            left.append(
                Segment(segment.start_seconds, " ".join(words[:cut]), edge, segment.speaker)
            )
            right.append(
                Segment(edge, " ".join(words[cut:]), segment.end_seconds, segment.speaker)
            )
        seen += count
    return left, right


def _time_of_word(segments: list[Segment], index: int) -> float | None:
    """Interpolated time of the `index`th word, or None when it is past the end."""
    seen = 0
    for segment in segments:
        count = len(segment.text.split())
        if index < seen + count:
            return _interpolate(segment, (index - seen) / max(count, 1))
        seen += count
    return None


@dataclass
class PartTranscript:
    index: int
    start: float
    end: float
    segments: list[Segment]
    timed: bool
    record: dict[str, Any] = field(default_factory=dict)


def join_seam(
    left: list[Segment],
    right: list[Segment],
    *,
    left_timed: bool,
    right_timed: bool,
    zone_start: float,
    zone_end: float,
) -> tuple[list[Segment], list[Segment], dict[str, Any]]:
    """The two sides of one seam with the doubled speech taken out, and a note of how.

    `left` is everything joined so far, `right` the next part; the overlap is
    `[zone_start, zone_end]` in absolute seconds. Returns `(left, right, note)`; the caller
    concatenates. `method` is `text` (a matched run of words), `time` (the middle of the
    overlap) or `none` (nothing to cut by: both kept whole, which can double words).
    """
    timed = left_timed and right_timed
    left_words, right_words = _words(left), _words(right)
    if timed:
        a_first = next(
            (
                sum(len(s.text.split()) for s in left[:i])
                for i, s in enumerate(left)
                if (s.end_seconds if s.end_seconds is not None else s.start_seconds)
                > zone_start - SEAM_SLACK_SECONDS
            ),
            len(left_words),
        )
        b_last = len(right_words)
        seen = 0
        for s in right:
            if s.start_seconds >= zone_end + SEAM_SLACK_SECONDS:
                b_last = seen
                break
            seen += len(s.text.split())
    else:
        a_first = max(0, len(left_words) - UNTIMED_WINDOW_WORDS)
        b_last = min(len(right_words), UNTIMED_WINDOW_WORDS)

    a_norm = [_norm(w) for w in left_words[a_first:]]
    b_norm = [_norm(w) for w in right_words[:b_last]]
    match = difflib.SequenceMatcher(None, a_norm, b_norm, autojunk=False).find_longest_match(
        0, len(a_norm), 0, len(b_norm)
    )
    # Words that normalise to nothing ("-", "&") are not evidence of anything.
    solid = sum(1 for w in a_norm[match.a : match.a + match.size] if w)
    if match.size >= MIN_MATCH_WORDS and solid >= MIN_MATCH_WORDS:
        a_at, b_at = a_first + match.a, match.b
        agrees = True
        if timed:
            ta, tb = _time_of_word(left, a_at), _time_of_word(right, b_at)
            agrees = ta is None or tb is None or abs(ta - tb) <= MATCH_TIME_TOLERANCE_SECONDS
        if agrees:
            a_cut, b_cut = a_at + match.size, b_at + match.size
            new_left, _dropped_left = split_at(left, a_cut)
            _dropped_right, new_right = split_at(right, b_cut)
            return (
                new_left,
                new_right,
                {
                    "method": "text",
                    "matchedWords": match.size,
                    "droppedWordsLeft": len(left_words) - a_cut,
                    "droppedWordsRight": b_cut,
                },
            )
    if timed:
        boundary = (zone_start + zone_end) / 2

        def mid(s: Segment) -> float:
            end = s.end_seconds if s.end_seconds is not None else s.start_seconds
            return (s.start_seconds + end) / 2

        kept_left = [s for s in left if mid(s) < boundary]
        kept_right = [s for s in right if mid(s) >= boundary]
        return (
            kept_left,
            kept_right,
            {
                "method": "time",
                "matchedWords": match.size if match.size else 0,
                "droppedWordsLeft": len(left_words) - len(_words(kept_left)),
                "droppedWordsRight": len(right_words) - len(_words(kept_right)),
            },
        )
    return left, right, {"method": "none", "matchedWords": match.size, "droppedWordsLeft": 0,
                         "droppedWordsRight": 0}


def merge_parts(parts: list[PartTranscript]) -> tuple[list[Segment], list[dict[str, Any]]]:
    """All parts' segments in order, the overlaps taken out once. Returns `(segments, seams)`."""
    if not parts:
        return [], []
    out = list(parts[0].segments)
    out_timed = parts[0].timed
    seams: list[dict[str, Any]] = []
    for previous, part in zip(parts, parts[1:], strict=False):
        zone_start, zone_end = part.start, previous.end
        left, right, note = join_seam(
            out,
            part.segments,
            left_timed=out_timed,
            right_timed=part.timed,
            zone_start=zone_start,
            zone_end=zone_end,
        )
        note["between"] = [previous.index, part.index]
        seams.append(note)
        out = [*left, *right]
        out_timed = out_timed and part.timed
    return out, seams


# ------------------------------------------------------------------------------ one part


@dataclass
class Deps:
    gateway: r.Router
    #: `(path, key) -> (object path, signed link)`.
    upload: Callable[[Path, str], tuple[str, str]]
    delete: Callable[[str], Any]
    allow_paid: bool = False
    #: `(cap) -> (allowed, why)`: may the month take up to `cap` more?
    month_allows: Callable[[float], tuple[bool, str]] = lambda cap: (False, "no ledger")
    #: `(cost, model, part index)`: write a paid part's bill where the month counts it.
    record_spend: Callable[..., None] = lambda cost, model, index, ledgered=False: None
    cut: Callable[[Path, float, float, Path], None] = cut_part
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


def paid_cap_usd(budget_usd: float) -> float:
    """The measured budget plus 15%, rounded up to the cent (the gateway takes cents)."""
    return math.ceil(budget_usd * PAID_CAP_FACTOR * 100 - 1e-9) / 100


def _to_segments(job: r.Answer, start: float, end: float) -> tuple[list[Segment], bool]:
    """The job's segments as ours, and whether they are timed. Raises on a wrong offset."""
    raw = job.segments
    if not raw:
        # No speech: `[]` with `timed: false` is how the gateway says it, and an empty part has
        # no times to be wrong about -- it must not count as an untimed part, or hold up a seam.
        return [], True
    usable = (
        job.timed is not False
        and all(item.get("start") is not None for item in raw)
    )
    if not usable:
        text = " ".join(str(item["text"]).strip() for item in raw)
        return [Segment(start_seconds=start, end_seconds=end, text=text)], False
    segments = [
        Segment(
            start_seconds=float(item["start"]),
            end_seconds=float(item["end"]) if item.get("end") is not None else None,
            text=str(item["text"]).strip(),
        )
        for item in raw
    ]
    low = min(s.start_seconds for s in segments)
    high = max(
        (s.end_seconds if s.end_seconds is not None else s.start_seconds) for s in segments
    )
    if low < start - OUTSIDE_PART_SLACK_SECONDS or high > end + OUTSIDE_PART_SLACK_SECONDS:
        raise PartFailed(
            "transcription_failed",
            f"the answer's times ({low:.1f}-{high:.1f} s) fall outside the part it was asked "
            f"for ({start:.1f}-{end:.1f} s): an offset applied twice, or a wrong clock",
        )
    return segments, True


def _typed_failure(job: r.Answer, index: int) -> PartFailed:
    detail = " ".join(
        x for x in (f"status {job.backend_status}", f"reason {job.reason}" if job.reason else "",
                    job.error or "") if x
    )
    message = f"part {index}: {detail}"
    if job.refusal_kind or job.reason == "refused":
        refusal = {"kind": job.refusal_kind, "detail": job.refusal_detail}
        return PartFailed(
            "transcription_refused",
            f"part {index}: refused on content grounds ({job.refusal_kind}): "
            f"{job.refusal_detail or 'no detail'}"[:600],
            part=index,
            refusal=refusal,
        )
    return PartFailed(
        "transcription_failed", message[:600], part=index, paid_option=job.paid_option
    )


def ask_part(
    deps: Deps,
    path: Path,
    index: int,
    start: float,
    end: float,
    *,
    video_id: str,
    attempt: int | str,
) -> PartTranscript:
    """One part: upload, (free measure,) ask, poll, read. Deletes the upload whatever happens."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    object_path, url = deps.upload(path, f"{video_id}-{index}-{digest}")
    began = deps.clock()
    router = deps.gateway
    mime = MIME_BY_SUFFIX.get(path.suffix)
    #: OpenRouter prices a part by the seconds it holds, so it needs the part's end; without it
    #: the measure fails and the paid route is "not on offer".
    media = r.Media(
        kind=r.MODALITY_AUDIO, url=url, start_s=start, end_s=end, mime=mime
    )
    need = r.Need(modalities_in=(r.MODALITY_AUDIO,), modality_out=r.OUT_TRANSCRIPT)
    try:
        cap: float | None = None
        measured: r.Estimate | None = None
        paid_why = "paid not allowed"
        if deps.allow_paid:
            try:
                measured = router.measure(
                    r.Ask(
                        prompt="",
                        need=need,
                        spend=r.Spend(allow_paid=True),
                        request_id="",
                        media=media,
                    )
                )
                cap = paid_cap_usd(measured.budget_usd)
                if cap > r.MAX_CAP_USD:
                    paid_why = f"cap ${cap:.2f} is over the ${r.MAX_CAP_USD:.0f} ceiling"
                    cap = None
                else:
                    allowed, why = deps.month_allows(cap)
                    if allowed:
                        paid_why = "ok"
                    else:
                        paid_why = why
                        cap = None
            except r.RouterError as error:
                paid_why = f"the free measure failed: {str(error)[:160]}"
                cap = None
        if cap is None:
            raise PartFailed(
                "transcription_failed",
                f"part {index}: nothing may transcribe this: the paid route is closed "
                f"({paid_why})",
                part=index,
            )
        rid = part_request_id(video_id, attempt, start, end, digest)
        log.info("audio part %d (%.0f-%.0f s): asking, cap $%.2f", index, start, end, cap)
        job = router.ask(
            r.Ask(
                prompt="",
                need=need,
                spend=r.Spend(allow_paid=True, ceiling_usd=cap),
                request_id=rid,
                media=media,
            )
        )
        log.info("audio part %d: job %s (%s)", index, job.handle, job.backend_status)
        deadline = deps.clock() + POLL_DEADLINE_SECONDS
        while not job.finished and job.handle and deps.clock() < deadline:
            job = router.read(job, POLL_WAIT_SECONDS)
        wall = deps.clock() - began
        if not job.finished:
            raise PartFailed(
                "transcription_failed",
                f"part {index} did not finish inside {POLL_DEADLINE_SECONDS // 60} minutes",
                part=index,
            )
        cost = float(job.cost_usd or 0.0)
        if cost:
            # Recorded the moment it is known, before anything below can raise. When the
            # backend already wrote it to the user's own ledger the record says so
            # (`usage.ledgeredUsd`), and the owner's pot does not count it a second time.
            if job.ledgered:
                deps.record_spend(cost, job.model, index, ledgered=True)
            else:
                deps.record_spend(cost, job.model, index)
        if job.status != "done":
            raise _typed_failure(job, index)
        if job.over_cap or job.usage.get("incomplete") or job.measured.get("incomplete"):
            log.warning(
                "audio part %d answered over its cap or incomplete: %s", index, job.backend_status
            )
        segments, timed = _to_segments(job, start, end)
        coarse = r.NOTE_TIMES_COARSE in job.notes
        record = {
            "index": index,
            "start": round(start, 3),
            "end": round(end, 3),
            "answeredBy": job.answered_by.channel,
            "model": job.model,
            "timed": timed,
            "schemaOk": job.schema_ok,
            "repaired": job.repaired,
            "segments": len(segments),
            "words": len(_words(segments)),
            "costUsd": round(cost, 6),
            "jobId": job.handle,
            "requestId": rid,
            "wallSeconds": round(wall, 1),
            "measuredBudgetUsd": measured.budget_usd if measured else None,
            **({"timing": "coarse"} if coarse else {}),
        }
        return PartTranscript(index, start, end, segments, timed, record)
    finally:
        try:
            deps.delete(object_path)
        except Exception:  # noqa: BLE001 - a leaked object is logged by the deleter; do not mask
            log.warning("could not delete %s", object_path, exc_info=True)


# ------------------------------------------------------------------------- the transcript


def model_label(records: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for record in records:
        name = str(record.get("model") or record.get("answeredBy") or "a model")
        counts[name] = counts.get(name, 0) + 1
    return ", ".join(name if n == 1 else f"{name} x{n}" for name, n in counts.items())


def transcribe(
    audio_path: Path,
    deps: Deps,
    *,
    video_id: str,
    attempt: int | str = 1,
    duration: float,
    language: str | None = None,
    workdir: Path,
) -> Transcript:
    """The whole transcript of one audio file. Raises `PartFailed` if any part cannot be had."""
    spans = plan_parts(duration)
    log.info("%s: %.0f s of audio in %d part(s): %s", video_id, duration, len(spans),
             ", ".join(f"{s:.0f}-{e:.0f}" for s, e in spans))
    results: list[PartTranscript] = []
    for index, (start, end) in enumerate(spans):
        piece = workdir / f"part-{index}.mp3"
        deps.cut(audio_path, start, end, piece)
        result = ask_part(deps, piece, index, start, end, video_id=video_id, attempt=attempt)
        piece.unlink(missing_ok=True)
        log.info("audio part %d answered by %s: %d words, %s, %.0f s, $%.4f", index,
                 result.record["model"] or result.record["answeredBy"], result.record["words"],
                 "timed" if result.timed else "UNTIMED", result.record["wallSeconds"],
                 result.record["costUsd"])
        results.append(result)

    joined, seams = merge_parts(results)
    spoken = [
        SimpleNamespace(start=s.start_seconds, end=s.end_seconds if s.end_seconds is not None
                        else s.start_seconds, text=s.text)
        for s in joined
        if s.text.strip()
    ]
    # A line said twice is kept; 3+ identical in a row is a loop (see LOOP_RUN_MIN_SEGMENTS).
    segments, dropped, recorded = filter_hallucinations(spoken)
    if dropped:
        log.info("dropped %d hallucinated segment(s) from %s: %s", len(dropped), video_id,
                 "; ".join(t[:60] for t in dropped[:3]))

    records = [r.record for r in results]
    cost = round(sum(float(r.get("costUsd") or 0.0) for r in records), 6)
    transcription = {
        "via": "openrouter",
        "parts": records,
        "seams": seams,
        "costUsd": cost,
        "paid": cost > 0,
        "untimedParts": [r["index"] for r in records if not r["timed"]],
        "droppedByFilter": len(dropped),
    }
    coarse_parts = [r["index"] for r in records if r.get("timing") == "coarse"]
    if coarse_parts:
        # Whole-second words are accepted (the report says so); they are not re-asked or failed.
        transcription["timing"] = "coarse"
        transcription["timingNote"] = COARSE_TIMING_NOTE
    label = model_label(records)
    if not segments:
        return Transcript(
            source="none_no_speech",
            segments=[],
            language=None,
            detail=f"The audio ask ({label}) reported no speech in {duration:.0f} s of audio.",
            validation=Validation(
                manual_accepted=False,
                checks=[Check("speech", False,
                              f"the audio ask ({label}) returned no speech in "
                              f"{duration:.0f} s; this is the model's reading, not a voice "
                              "detector's")],
                note="no speech in the audio",
            ),
            transcription=transcription,
        )

    length_check, census = check_segment_lengths(segments)
    checks = [length_check]
    if recorded:
        checks.append(
            Check("dropped_segments", True,
                  f"{len(recorded)} dropped segment(s) of {MIN_RECORDED_DROP_WORDS}+ words are "
                  "recorded below with the test that dropped each one")
        )
    return Transcript(
        source=SOURCE,
        segments=segments,
        language=language,
        detail=f"transcribed from the audio, {len(records)} part(s): {label}; ${cost:.4f}",
        validation=Validation(
            manual_accepted=False,
            checks=checks,
            dropped=recorded,
            dropped_total=len(recorded),
            long_segments=census,
            # The report prints a validation `note`; a new check name would be a new word for
            # the shared schema to learn.
            note=COARSE_TIMING_NOTE if coarse_parts else None,
        ),
        transcription=transcription,
    )


# ------------------------------------------------------------------------------ the wiring

#: Under `gateway-media/`, the prefix `storage.lifecycle.json` deletes at a day old, so a
#: part whose delete failed does not live on as a working signed link.
UPLOAD_PREFIX = "gateway-media"
UPLOAD_LINK_HOURS = 6


def build_deps(
    config: Any,
    db: Any,
    storage: Any,
    video_id: str,
    route: Callable[[], r.Router | None],
) -> Deps:
    """The real collaborators: the gateway, our bucket, the month's ledger."""
    from datetime import UTC, datetime

    from .tasks import delete_handoff_object

    router = route()
    if router is None:
        raise TranscriptUnavailable(
            "transcription_failed",
            "transcription needs an inference connection, and this task has none: connect "
            "OpenRouter first",
        )

    def upload(path: Path, key: str) -> tuple[str, str]:
        object_path = f"{UPLOAD_PREFIX}/audio-{video_id}/{key}{path.suffix.lower()}"
        storage.upload_file(path, object_path, MIME_BY_SUFFIX[path.suffix.lower()])
        return object_path, storage.signed_url(object_path, hours=UPLOAD_LINK_HOURS)

    def month_allows(cap: float) -> tuple[bool, str]:
        return True, "the user's own monthly cap is checked by the backend"

    def record_spend(
        cost: float, model: str | None, index: int, ledgered: bool = False
    ) -> None:
        # The same ledger translation writes to: a `runs` document the month sum already
        # reads (`stage: done`, engine `gemini`). Never fatal: the bill is also on the part's
        # record in the transcript, and a bookkeeping write must not cost the transcript.
        try:
            now = datetime.now(UTC)
            db.collection("videos").document(video_id).collection("runs").document(
                f"audio-{now.strftime('%Y%m%dT%H%M%S%f')}-{index}"
            ).set(
                {
                    "engine": "gemini",
                    "kind": "audio_transcript",
                    "stage": "done",
                    "startedAt": now,
                    "model": model,
                    "usage": {
                        "estimatedCostUsd": cost,
                        **({"ledgeredUsd": cost} if ledgered else {}),
                    },
                    "error": None,
                    "failureKind": None,
                }
            )
        except Exception:  # noqa: BLE001
            log.error("could not record $%.4f of audio spend for %s part %d", cost, video_id,
                      index, exc_info=True)

    return Deps(
        gateway=router,
        upload=upload,
        delete=lambda path: delete_handoff_object(storage, path),
        allow_paid=True,
        month_allows=month_allows,
        record_spend=record_spend,
    )


def transcriber_for(
    config: Any,
    db: Any,
    storage: Any,
    video_id: str,
    attempt: int | str,
    route: Callable[[], r.Router | None],
):
    """A `Transcriber` (see `transcript.Transcriber`) that asks the audio route."""
    import tempfile

    from . import media as media_module

    built: list[Deps] = []

    def collaborators() -> Deps:
        if not built:
            built.append(build_deps(config, db, storage, video_id, route))
        return built[0]

    def ready() -> None:
        """Raise now, before any audio is fetched, if there is nothing to ask.

        Built here, kept, and used by the transcription that follows, so a task is routed once.
        """
        collaborators()

    def transcriber(audio: Path, auto: Transcript | None, language: str | None) -> Transcript:
        deps = collaborators()
        duration = float(media_module.probe(audio)["durationSeconds"])
        log.info("%s: transcribing %.0f s of audio", video_id, duration)
        with tempfile.TemporaryDirectory(prefix="vid2lang-audio-") as tmp:
            return transcribe(
                audio,
                deps,
                video_id=video_id,
                attempt=attempt,
                duration=duration,
                language=language,
                workdir=Path(tmp),
            )

    transcriber.ready = ready  # type: ignore[attr-defined]
    return transcriber
