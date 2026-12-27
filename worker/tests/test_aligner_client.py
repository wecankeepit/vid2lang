"""The worker's half of the aligner seam.

Every test here turns on one question: **is there a trustworthy alignment?** The seam's whole
job is to answer that honestly, including when the answer is "no, and it may be yes later".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from vid2lang_worker import aligner_client as ac

REPO = Path(__file__).resolve().parents[2]

PARTS = [
    {"id": "p0", "audioUri": "gs://b/a0.wav", "text": "hello", "language": "en"},
    {"id": "p1", "audioUri": "gs://b/a1.wav", "text": "world", "language": "en"},
]


class _Storage:
    def __init__(self, result: Any = None, read_raises: bool = False) -> None:
        self.written: dict[str, Any] = {}
        self.result = result
        self.read_raises = read_raises

    def write_json(self, path: str, payload: Any) -> str:
        self.written[path] = payload
        return path

    def read_json(self, path: str) -> Any:
        if self.read_raises:
            raise RuntimeError("storage is down")
        return self.result


class _Api:
    def __init__(
        self,
        statuses: list[dict[str, Any]] | None = None,
        start_raises: bool = False,
        status_raises: bool = False,
    ) -> None:
        self.started: list[tuple[str, dict[str, str]]] = []
        self.statuses = statuses or [{"completionTime": "t", "succeededCount": 1}]
        self.start_raises = start_raises
        self.status_raises = status_raises
        self.polls = 0

    def start_execution(self, job: str, env: dict[str, str]) -> str:
        if self.start_raises:
            raise RuntimeError("403 permission denied")
        self.started.append((job, env))
        return f"{job}/executions/exec-1"

    def execution_status(self, execution: str) -> dict[str, Any]:
        if self.status_raises:
            raise RuntimeError("the API is unreachable")
        self.polls += 1
        #: A bound, so that a `_wait` which never gives up FAILS here instead of hanging. The
        #: fake clock only moves when `_wait` sleeps, so without this a missing deadline check
        #: spins for ever -- and a hanging test proves nothing and takes the suite with it. That
        #: is not hypothetical: it killed a mutation run and left the mutation in the tree.
        if self.polls > 200:
            raise AssertionError("polled far past any sane bound")
        return self.statuses[min(self.polls - 1, len(self.statuses) - 1)]


def _client(api: _Api, storage: _Storage, clock: list[float] | None = None) -> ac.AlignerClient:
    ticks = clock if clock is not None else [0.0]

    def now() -> float:
        return ticks[0]

    def sleep(seconds: float) -> None:
        ticks[0] += seconds

    return ac.AlignerClient(api, storage, "your-project-id.firebasestorage.app", sleep=sleep, now=now)


def _result(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {"videoId": "vid", "parts": parts, "timedParts": 0, "totalParts": len(parts)}


# === the happy path, and what it must carry ================================================


def test_a_successful_alignment_reports_every_part() -> None:
    storage = _Storage(
        _result(
            [
                {"part_id": "p0", "timed": True, "accepted": True, "offset_seconds": 0.0,
                 "units": [{"text": "hello", "start": 0.1, "end": 0.5, "score": -0.2}]},
                {"part_id": "p1", "timed": False, "accepted": False, "offset_seconds": 30.0,
                 "units": [], "why": "15% of units below the floor"},
            ]
        )
    )
    api = _Api()
    alignment = _client(api, storage).align("vid", "run-1", PARTS)

    assert [p.part_id for p in alignment.parts] == ["p0", "p1"]
    assert alignment.timed_parts == 1
    assert alignment.any_timed is True
    assert alignment.parts[1].why == "15% of units below the floor"


def test_the_manifest_names_every_part_and_the_overrides_name_both_objects() -> None:
    storage = _Storage(
        _result([{"part_id": "p0", "timed": True}, {"part_id": "p1", "timed": True}])
    )
    api = _Api()
    _client(api, storage).align("vid", "run-1", PARTS)

    manifest = storage.written["gateway-media/aligner/vid/run-1/manifest.json"]
    assert [part["id"] for part in manifest["parts"]] == ["p0", "p1"]

    _job, env = api.started[0]
    assert env[ac.MANIFEST_ENV].endswith("/vid/run-1/manifest.json")
    assert env[ac.RESULT_ENV].endswith("/vid/run-1/result.json")
    assert env[ac.MANIFEST_ENV].startswith("gs://your-project-id.firebasestorage.app/")


def test_the_env_names_match_the_job_that_reads_them() -> None:
    """The worker does not import the aligner package, so the two copies can drift. A rename on

    one side would leave the job reading an unset variable and exiting 2 -- which reads as a
    broken job, not as a mismatch.
    """
    job = (REPO / "aligner" / "src" / "aligner" / "job.py").read_text()
    assert f'MANIFEST_ENV = "{ac.MANIFEST_ENV}"' in job
    assert f'RESULT_ENV = "{ac.RESULT_ENV}"' in job


# === every way there is no trustworthy alignment ===========================================


def test_a_refused_execution_is_unavailable_not_a_crash() -> None:
    with pytest.raises(ac.AlignerUnavailable, match="could not start"):
        _client(_Api(start_raises=True), _Storage()).align("vid", "run-1", PARTS)


def test_a_failed_execution_is_unavailable() -> None:
    api = _Api([{"completionTime": "t", "failedCount": 1, "succeededCount": 0}])
    with pytest.raises(ac.AlignerUnavailable, match="failed"):
        _client(api, _Storage()).align("vid", "run-1", PARTS)


def test_an_execution_that_ran_no_task_is_unavailable() -> None:
    """Finished with neither a success nor a failure. Waiting on counts alone would wait the

    full 1800 s for a job that was never going to run.
    """
    api = _Api([{"completionTime": "t", "succeededCount": 0, "failedCount": 0}])
    with pytest.raises(ac.AlignerUnavailable, match="ran no task"):
        _client(api, _Storage()).align("vid", "run-1", PARTS)


def test_the_wait_gives_up_rather_than_polling_forever() -> None:
    api = _Api([{}])  # never completes
    with pytest.raises(ac.AlignerUnavailable, match="did not finish"):
        _client(api, _Storage()).align("vid", "run-1", PARTS, max_wait_seconds=30.0)
    assert api.polls <= 8, "it must stop, not poll on"


def test_a_missing_result_object_is_unavailable_even_though_the_job_exited_zero() -> None:
    """The job returns 0 even when no part was timed, which is correct. So a zero exit says

    nothing about whether an alignment exists -- the result object is the only evidence.
    """
    api = _Api()
    with pytest.raises(ac.AlignerUnavailable, match="wrote no result"):
        _client(api, _Storage(result=None)).align("vid", "run-1", PARTS)


def test_a_result_that_leaves_a_part_out_is_unavailable() -> None:
    """A result covering one of two parts would leave the other with no record at all, and a

    caption consumer reading "no entry" as "not timed" is the absent-is-not-false trap again.
    """
    storage = _Storage(_result([{"part_id": "p0", "timed": True}]))
    with pytest.raises(ac.AlignerUnavailable, match="left out 1"):
        _client(_Api(), storage).align("vid", "run-1", PARTS)


def test_an_unreadable_manifest_write_never_starts_an_execution() -> None:
    class _Broken(_Storage):
        def write_json(self, path: str, payload: Any) -> str:
            raise RuntimeError("no such bucket")

    api = _Api()
    with pytest.raises(ac.AlignerUnavailable, match="could not write the manifest"):
        _client(api, _Broken()).align("vid", "run-1", PARTS)
    assert api.started == [], "an execution with no manifest would fail reading it"


def test_no_parts_is_unavailable_rather_than_an_empty_success() -> None:
    """An empty alignment would report `any_timed is False` and look exactly like a paraphrase."""
    api = _Api()
    with pytest.raises(ac.AlignerUnavailable, match="no parts"):
        _client(api, _Storage()).align("vid", "run-1", [])
    assert api.started == []


# === what is NOT unavailable ===============================================================


def test_a_paraphrase_is_a_result_not_a_failure() -> None:
    """The job looked and the times are not trustworthy. Re-running produces the same answer,

    so this must never be retried as though the aligner had been down.
    """
    storage = _Storage(
        _result([{"part_id": "p0", "timed": False, "accepted": False, "why": "paraphrase"},
                 {"part_id": "p1", "timed": False, "accepted": False, "why": "paraphrase"}])
    )
    alignment = _client(_Api(), storage).align("vid", "run-1", PARTS)
    assert alignment.any_timed is False
    assert all(part.why == "paraphrase" for part in alignment.parts)


def test_a_part_with_no_timed_field_is_untimed_not_timed() -> None:
    """A result we do not understand is not a trustworthy alignment. `timed` is read, never

    defaulted to True, and `null` is not `false` only in the direction that is safe.
    """
    storage = _Storage(_result([{"part_id": "p0"}, {"part_id": "p1", "timed": "yes"}]))
    alignment = _client(_Api(), storage).align("vid", "run-1", PARTS)
    assert [part.timed for part in alignment.parts] == [False, False]


def test_it_waits_through_an_execution_that_is_still_running() -> None:
    api = _Api([{}, {}, {"completionTime": "t", "succeededCount": 1}])
    storage = _Storage(
        _result([{"part_id": "p0", "timed": True}, {"part_id": "p1", "timed": True}])
    )
    alignment = _client(api, storage).align("vid", "run-1", PARTS)
    assert api.polls == 3
    assert alignment.timed_parts == 2


# === the real API's two calls ==============================================================


class _Response:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.payload = payload
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self) -> Any:
        return self.payload


class _Session:
    def __init__(self, post: Any = None, get: Any = None) -> None:
        self.post_response = post
        self.get_response = get
        self.posted: list[tuple[str, Any]] = []

    def post(self, url: str, json: Any = None, timeout: int = 0) -> Any:  # noqa: A002
        self.posted.append((url, json))
        return self.post_response

    def get(self, url: str, timeout: int = 0) -> Any:
        return self.get_response


def test_the_run_call_sends_the_overrides_the_role_exists_for() -> None:
    """`run.jobsExecutorWithOverrides` is held for exactly this body. If the env ever stopped

    going through `overrides`, the wider role would be carrying `run.executions.cancel` for
    nothing -- and the job would read unset variables and exit 2.
    """
    session = _Session(post=_Response({"metadata": {"name": "projects/p/.../exec-1"}}))
    api = ac.CloudRunApi(session)
    assert api.start_execution("projects/p/locations/r/jobs/j", {"A": "1", "B": "2"}) == (
        "projects/p/.../exec-1"
    )

    url, body = session.posted[0]
    assert url.endswith("/projects/p/locations/r/jobs/j:run")
    env = body["overrides"]["containerOverrides"][0]["env"]
    assert env == [{"name": "A", "value": "1"}, {"name": "B", "value": "2"}]


def test_a_run_call_with_no_execution_name_is_an_error_not_a_silent_none() -> None:
    session = _Session(post=_Response({"done": True}))
    with pytest.raises(RuntimeError, match="no execution name"):
        ac.CloudRunApi(session).start_execution("projects/p/locations/r/jobs/j", {})


def test_an_http_error_carries_its_body() -> None:
    """The 300-character truncation on the gateway client cut a diagnostic mid-word and nearly

    had me blaming bloomwinnow for it. Enough of the body to read the reason.
    """
    session = _Session(post=_Response({"error": {"message": "permission denied on j"}}, status=403))
    with pytest.raises(RuntimeError, match="permission denied on j"):
        ac.CloudRunApi(session).start_execution("projects/p/locations/r/jobs/j", {})
