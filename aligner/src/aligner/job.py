"""The Cloud Run job entry point: one execution per video, not per part.

**Why one execution for every part of a video.** A job execution pays container start-up before it
does any work, and aligning one part is seconds of compute. One execution per part would spend
most of its life starting. The job therefore takes a manifest naming every part of one video,
aligns them in sequence in a single execution, and writes one result object.

**There is no HTTP surface here, and that is the point.** A Cloud Run job is started through the
Cloud Run Admin API by an identity holding `run.jobs.run`; it does not listen on a port and cannot
be reached by an anonymous caller at all. §7's "refuses unauthenticated calls" is therefore not a
statement this file can make true or false -- it is a statement about the deploy, which is why
`deploy/job.yaml` is in the repo and asserted by a test rather than described in prose.

Input and output are GCS objects named by environment variables, because a job's arguments are
fixed at deploy time and its per-execution inputs are overrides.
"""

from __future__ import annotations

#: **Before anything heavy is imported.** The gap between an execution's `startTime` and its
#: first application log covers three things at once -- image pull, container start, and the
#: imports -- and nothing in between logs, so they cannot be separated after the fact. Two runs
#: of near-identical images measured 176.1 s and 116.8 s for that gap, so it is not even stable
#: enough to characterise from one sample. This stamp is the boundary: everything before it is
#: pull plus container start, everything from here to `loading the alignment model` is imports.
import time as _time

_PROCESS_START = _time.time()

import logging
import os
import sys
from dataclasses import asdict, dataclass
from typing import Any

from .score import judge

log = logging.getLogger("aligner.job")

#: Set per execution as an override. Both are `gs://` URIs.
MANIFEST_ENV = "ALIGNER_MANIFEST"
RESULT_ENV = "ALIGNER_RESULT"


@dataclass
class PartResult:
    """One part's outcome. `timed` is the field every caption consumer reads."""

    part_id: str
    timed: bool
    accepted: bool
    offset_seconds: float
    units: list[dict[str, Any]]
    why: str | None = None
    error: str | None = None
    #: **A figure, never folded into `timed`.** Two separate facts stay two fields: `timed` says
    #: the words given were really said at these times, `coverage` says whether that was all of
    #: what was said. A transcript missing 13% of its words is accurately timed and incomplete,
    #: and only this field can say so. `None` means the question had no answer -- no speech in
    #: the audio -- which is not the same as 0.0 and not the same as 1.0.
    coverage: float | None = None
    coverage_why: str | None = None
    decoded_words: int | None = None
    missing_words: int | None = None
    #: The decode's own error rate is coverage's noise floor, so this travels beside the figure:
    #: a reader can see how much of the difference is the model mishearing rather than the
    #: transcript omitting. The manager asked for it and the first version only put it in prose.
    substituted_words: int | None = None
    longest_missing_run: int | None = None
    #: Where that run starts, in seconds into the part. What a report quotes: "about N words of
    #: speech near 3:12 are not in the transcript".
    longest_missing_at: float | None = None


def align_part(part: dict[str, Any], engine: Any) -> PartResult:
    """One part, start to finish, never raising.

    **A failed part must not fail the execution.** A video's other parts are independent, and an
    exception here would lose their alignments too -- so every failure becomes an untimed result
    with a reason, which is the same contract as the aligner being down altogether.
    """
    part_id = str(part.get("id") or "")
    offset = float(part.get("offsetSeconds") or 0.0)
    try:
        aligned = engine.align(
            audio_uri=str(part["audioUri"]),
            text=str(part["text"]),
            language=str(part.get("language") or ""),
            offset_seconds=offset,
        )
    except Exception as error:  # noqa: BLE001 - one bad part must not lose the others
        log.warning("part %s could not be aligned: %s", part_id, error)
        return PartResult(
            part_id=part_id,
            timed=False,
            accepted=False,
            offset_seconds=offset,
            units=[],
            error=str(error)[:500],
        )

    verdict = judge([u.score for u in aligned.units], aligned.script)
    found = aligned.coverage
    return PartResult(
        part_id=part_id,
        #: Timed only when the alignment is ALSO accepted. A paraphrase aligns to something --
        #: it returns times -- and shipping those as captions is the exact failure the check
        #: exists to prevent. `timed` means "these times are trustworthy", not "times exist".
        timed=verdict.accepted,
        accepted=verdict.accepted,
        offset_seconds=offset,
        units=[asdict(u) for u in aligned.units],
        why=None if verdict.accepted else verdict.why,
        coverage=None if found is None else found.fraction,
        coverage_why=None if found is None else found.why,
        decoded_words=None if found is None else found.decoded_words,
        missing_words=None if found is None else found.missing_words,
        substituted_words=None if found is None else found.substituted_words,
        longest_missing_run=None if found is None else found.longest_missing_run,
        longest_missing_at=None if found is None else found.longest_missing_at,
    )


def log_peak_memory() -> float | None:
    """The kernel's high-water mark for this process, in GiB. Returns it as well as logging it.

    **Cloud Run's memory metric is sampled, and a sampled metric is not a peak.** It reported
    737 MiB (18% of 4 GiB) for a part that was in fact allocating 2.8 GiB -- read correctly from
    the Monitoring API and wrong by nearly 4x, because the allocation lived and died between two
    samples. `ru_maxrss` is maintained by the kernel across the whole life of the process, so it
    cannot miss a spike however short.

    Logged at exit rather than sampled during the run, since the high-water mark is only final
    once the work is done.
    """
    try:
        import resource
    except ImportError:  # pragma: no cover - every platform this runs on has it
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    #: Linux reports kibibytes, macOS bytes. The container is Linux; the division is written out
    #: so a figure read on a developer's Mac is not silently 1024x too small.
    gib = peak / (1024 * 1024) if sys.platform != "darwin" else peak / (1024**3)
    log.info("peak memory (ru_maxrss) %.2f GiB", gib)
    return gib


def run(manifest: dict[str, Any], engine: Any) -> dict[str, Any]:
    """Every part of one video."""
    parts = manifest.get("parts") or []
    results = [align_part(part, engine) for part in parts]
    return {
        "videoId": manifest.get("videoId"),
        "parts": [asdict(r) for r in results],
        "timedParts": sum(1 for r in results if r.timed),
        "totalParts": len(results),
        #: In the result, not only the log. The figure exists to answer "did this fit", and a
        #: question about capacity should be answerable from the artifact the run produced
        #: rather than by going to find the execution's logs.
        "peakMemoryGib": log_peak_memory(),
    }


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    #: The first line of the run, so the pull can be told from the imports. `_PROCESS_START` was
    #: taken before this module imported anything, and `time.time()` here is after.
    log.info(
        "process started; imports took %.1fs",
        _time.time() - _PROCESS_START,
    )
    manifest_uri = os.environ.get(MANIFEST_ENV)
    result_uri = os.environ.get(RESULT_ENV)
    if not manifest_uri or not result_uri:
        log.error("%s and %s must both be set", MANIFEST_ENV, RESULT_ENV)
        return 2

    from .engine import load_engine
    from .gcs import read_json, write_json

    manifest = read_json(manifest_uri)
    engine = load_engine()
    outcome = run(manifest, engine)
    write_json(result_uri, outcome)
    log.info(
        "aligned %s: %d/%d parts timed",
        outcome.get("videoId"),
        outcome["timedParts"],
        outcome["totalParts"],
    )
    log.info("peak memory (ru_maxrss) %.2f GiB", outcome["peakMemoryGib"] or 0.0)
    #: Exit 0 even when no part was timed. An untimed part is a recorded outcome, not a job
    #: failure, and a non-zero exit would make Cloud Run retry work that will fail again.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
