"""The worker's half of the aligner seam: manifest out, execution started, result read.

**The job has no HTTP surface**, by design (see `aligner/src/aligner/job.py`). It is started
through the Cloud Run Admin API by an identity holding `run.jobs.runWithOverrides`, and its
per-execution inputs are environment overrides naming two GCS objects. So this module does four
things and nothing else: write the manifest, start an execution, wait for it, read the result.

**What counts as the aligner being unavailable.** Anything that leaves us without a trustworthy
result: the API refusing the execution, the execution failing, the wait running out, a missing
result object, or a result that does not cover the parts we asked about. Every one of those is
`AlignerUnavailable`, because the caller's response to all of them is the same -- record the parts
as untimed and try again later. The distinction that matters to a caller is not *why* it failed
but *whether there is an alignment*, and collapsing them here keeps that decision in one place.

**What does NOT count.** A part the job aligned and judged unacceptable is a result, not a
failure. `timed: false` with a reason is the job working correctly -- it looked, and the times are
not trustworthy. Re-running would produce the same answer, so a paraphrase must never be retried
as though the aligner had been down.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

log = logging.getLogger("vid2lang.aligner_client")

#: Mirrors `aligner.job`. Duplicated deliberately rather than imported: the worker does not
#: depend on the aligner package, and a test asserts the two agree.
MANIFEST_ENV = "ALIGNER_MANIFEST"
RESULT_ENV = "ALIGNER_RESULT"

JOB_ID = "vid2lang-aligner"
DEFAULT_REGION = "us-central1"

#: Under `gateway-media/` at the manager's instruction. The bucket's lifecycle rule deletes that
#: prefix at a day old, which suits a manifest and a result -- both are read within one execution
#: and what matters from them is copied into Firestore. A re-alignment writes a fresh manifest
#: rather than reusing an old one, so nothing here needs to outlive the day.
PREFIX = "gateway-media/aligner"

#: The job's own `timeoutSeconds` is 1800. Waiting longer than the job can run is waiting for
#: something that cannot arrive.
MAX_WAIT_SECONDS = 1800.0
POLL_SECONDS = 5.0


class AlignerUnavailable(Exception):
    """No trustworthy alignment, for a reason that may not be true later."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _as_float(value: Any) -> float | None:
    """A number, or None when there isn't one. **Never a default.**

    `float(value or 0.0)` is the shape to avoid here: coverage of 0.0 is a real measurement
    meaning the transcript accounts for none of the speech, while None means nobody looked.
    Collapsing them would report an unmeasured part as the worst possible one, or -- worse, in
    the other direction -- let a missing field read as a figure.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class PartOutcome:
    part_id: str
    timed: bool
    accepted: bool
    offset_seconds: float
    units: list[dict[str, Any]] = field(default_factory=list)
    why: str | None = None
    error: str | None = None
    #: Completeness, which is a *separate* fact from `timed` and must never be folded into it:
    #: a transcript missing 13% of its words is still correctly timed on the words it kept.
    #: `None` means not measured -- never 0.0, and never "complete".
    coverage: float | None = None
    coverage_why: str | None = None
    missing_words: int | None = None
    substituted_words: int | None = None
    longest_missing_run: int | None = None
    #: Seconds into the part, not into the video. The offset is added downstream.
    longest_missing_at: float | None = None

    @classmethod
    def from_result(cls, raw: dict[str, Any]) -> PartOutcome:
        #: `timed` is read, never defaulted to True. A result that omits it is a result we do
        #: not understand, and the safe reading of "we do not understand this" is untimed.
        return cls(
            part_id=str(raw.get("part_id") or raw.get("partId") or ""),
            timed=raw.get("timed") is True,
            accepted=raw.get("accepted") is True,
            offset_seconds=float(raw.get("offset_seconds") or raw.get("offsetSeconds") or 0.0),
            units=list(raw.get("units") or []),
            why=raw.get("why") or None,
            error=raw.get("error") or None,
            #: `or None` would turn a real 0.0 coverage into "not measured", which are
            #: different claims -- so these go through an explicit None check.
            coverage=_as_float(raw.get("coverage")),
            coverage_why=raw.get("coverage_why") or raw.get("coverageWhy") or None,
            missing_words=_as_int(raw.get("missing_words") or raw.get("missingWords")),
            substituted_words=_as_int(
                raw.get("substituted_words") or raw.get("substitutedWords")
            ),
            longest_missing_run=_as_int(
                raw.get("longest_missing_run") or raw.get("longestMissingRun")
            ),
            longest_missing_at=_as_float(
                raw.get("longest_missing_at")
                if raw.get("longest_missing_at") is not None
                else raw.get("longestMissingAt")
            ),
        )


@dataclass(frozen=True)
class Alignment:
    video_id: str
    parts: list[PartOutcome]

    @property
    def timed_parts(self) -> int:
        return sum(1 for part in self.parts if part.timed)

    @property
    def any_timed(self) -> bool:
        return self.timed_parts > 0


class RunApi(Protocol):
    """The HTTP seam, and the only one a test cannot cross."""

    def start_execution(self, job: str, env: dict[str, str]) -> str: ...

    def execution_status(self, execution: str) -> dict[str, Any]: ...


def manifest_path(video_id: str, run_id: str) -> str:
    return f"{PREFIX}/{video_id}/{run_id}/manifest.json"


def result_path(video_id: str, run_id: str) -> str:
    return f"{PREFIX}/{video_id}/{run_id}/result.json"


class AlignerClient:
    def __init__(
        self,
        api: RunApi,
        storage: Any,
        bucket: str,
        *,
        project: str = "your-project-id",
        region: str = DEFAULT_REGION,
        sleep: Any = time.sleep,
        now: Any = time.monotonic,
    ) -> None:
        self.api = api
        self.storage = storage
        self.bucket = bucket
        self.job = f"projects/{project}/locations/{region}/jobs/{JOB_ID}"
        self._sleep = sleep
        self._now = now

    def _uri(self, path: str) -> str:
        return f"gs://{self.bucket}/{path}"

    def align(
        self,
        video_id: str,
        run_id: str,
        parts: list[dict[str, Any]],
        *,
        max_wait_seconds: float = MAX_WAIT_SECONDS,
    ) -> Alignment:
        """One execution for every part of one video. Raises `AlignerUnavailable`, never else."""
        if not parts:
            raise AlignerUnavailable("no parts to align")

        manifest = {"videoId": video_id, "runId": run_id, "parts": parts}
        manifest_at = manifest_path(video_id, run_id)
        result_at = result_path(video_id, run_id)
        try:
            self.storage.write_json(manifest_at, manifest)
        except Exception as error:  # noqa: BLE001 - the caller defers on any of these
            raise AlignerUnavailable(f"could not write the manifest: {error}") from error

        try:
            execution = self.api.start_execution(
                self.job,
                {MANIFEST_ENV: self._uri(manifest_at), RESULT_ENV: self._uri(result_at)},
            )
        except Exception as error:  # noqa: BLE001
            raise AlignerUnavailable(f"could not start an execution: {error}") from error

        log.info("aligner execution %s started for %s/%s", execution, video_id, run_id)
        self._wait(execution, max_wait_seconds)
        return self._read(video_id, result_at, parts)

    def _wait(self, execution: str, max_wait_seconds: float) -> None:
        deadline = self._now() + max_wait_seconds
        while True:
            try:
                status = self.api.execution_status(execution)
            except Exception as error:  # noqa: BLE001
                raise AlignerUnavailable(f"could not read the execution: {error}") from error

            #: Finished is `completionTime`, not a count. An execution that failed to start a
            #: task has neither a success nor a failure, and waiting on counts alone would wait
            #: for the full timeout on a job that was never going to run.
            if status.get("completionTime"):
                if int(status.get("failedCount") or 0) > 0:
                    raise AlignerUnavailable(f"the execution failed: {execution}")
                if int(status.get("succeededCount") or 0) < 1:
                    raise AlignerUnavailable(f"the execution ran no task: {execution}")
                return

            if self._now() >= deadline:
                raise AlignerUnavailable(
                    f"the execution did not finish within {int(max_wait_seconds)}s: {execution}"
                )
            self._sleep(POLL_SECONDS)

    def _read(self, video_id: str, result_at: str, asked: list[dict[str, Any]]) -> Alignment:
        #: **Exit 0 is not a result.** The job returns 0 even when no part was timed, which is
        #: correct -- an untimed part is an outcome, not a crash -- so a zero exit says nothing
        #: about whether an alignment exists. The result object is the only evidence.
        try:
            raw = self.storage.read_json(result_at)
        except Exception as error:  # noqa: BLE001
            raise AlignerUnavailable(f"could not read the result: {error}") from error
        if not isinstance(raw, dict):
            raise AlignerUnavailable("the execution wrote no result")

        outcomes = [
            PartOutcome.from_result(part)
            for part in (raw.get("parts") or [])
            if isinstance(part, dict)
        ]

        #: Every part asked about must come back. A result covering three of four parts would
        #: otherwise leave the fourth with no record at all -- and a caption consumer reading
        #: "no entry" as "not timed" is the same absent-is-not-false trap this project keeps
        #: finding. Defer instead: a short result is a result we cannot act on.
        returned = {outcome.part_id for outcome in outcomes}
        missing = [str(part.get("id") or "") for part in asked if str(part.get("id") or "")]
        absent = sorted(part for part in missing if part not in returned)
        if absent:
            raise AlignerUnavailable(f"the result left out {len(absent)} part(s): {absent[:5]}")

        return Alignment(video_id=str(raw.get("videoId") or video_id), parts=outcomes)


class CloudRunApi:
    """The real Cloud Run Admin API, over REST.

    `google-cloud-run` is not a worker dependency and this needs two calls, so REST with the
    ambient credentials is fewer moving parts than another package.
    """

    BASE = "https://run.googleapis.com/v2"

    def __init__(self, session: Any) -> None:
        self.session = session

    def start_execution(self, job: str, env: dict[str, str]) -> str:
        body = {
            "overrides": {
                "containerOverrides": [
                    {"env": [{"name": name, "value": value} for name, value in sorted(env.items())]}
                ]
            }
        }
        response = self.session.post(f"{self.BASE}/{job}:run", json=body, timeout=60)
        if response.status_code >= 400:
            raise RuntimeError(f"{response.status_code}: {response.text[:400]}")
        #: `:run` returns a long-running Operation whose metadata names the execution.
        operation = response.json()
        name = (operation.get("metadata") or {}).get("name")
        if not name:
            raise RuntimeError(f"no execution name in {json.dumps(operation)[:300]}")
        return str(name)

    def execution_status(self, execution: str) -> dict[str, Any]:
        response = self.session.get(f"{self.BASE}/{execution}", timeout=60)
        if response.status_code >= 400:
            raise RuntimeError(f"{response.status_code}: {response.text[:400]}")
        return dict(response.json())


def client_for(config: Any, storage: Any) -> AlignerClient | None:
    """None when the worker has no credentials to start an execution with."""
    bucket = getattr(config, "storage_bucket", None)
    if not bucket:
        return None
    try:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession

        credentials, _project = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        return AlignerClient(CloudRunApi(AuthorizedSession(credentials)), storage, bucket)
    except Exception as error:  # noqa: BLE001 - no credentials is a deferral, not a crash
        log.warning("no aligner client: %s", error)
        return None
