"""The eyes_range task: every write fenced, every failure typed, every paid dollar written.

Fakes stand in for Firestore and the gateway; the media is real (ffmpeg cuts a 40 s test clip
with a keyframe every 2 s), because the claim that matters most -- where the clip really begins
-- is the one a fake would only agree with itself about.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.cloud import firestore

from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import budget, eyes_range
from vid2lang_worker.eyes import Usage
from vid2lang_worker.eyes_range import Deps

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

EYES_ID = "eyes_abc"
CAP = 25.0


# ----------------------------------------------------------------------------- the fakes


class Snapshot:
    def __init__(self, doc_id: str, data: dict[str, Any] | None) -> None:
        self.id = doc_id
        self._data = data

    def to_dict(self) -> dict[str, Any] | None:
        return None if self._data is None else dict(self._data)


class Ref:
    def __init__(self, db: FakeDb, name: str, doc_id: str) -> None:
        self.db, self.name, self.id = db, name, doc_id

    def get(self, transaction: Any = None) -> Snapshot:
        return Snapshot(self.id, self.db.docs[self.name].get(self.id))

    def set(self, fields: dict[str, Any]) -> None:
        self.db.docs[self.name][self.id] = dict(fields)
        self.db.sets.append((self.name, self.id, dict(fields)))


class Collection:
    def __init__(self, db: FakeDb, name: str) -> None:
        self.db, self.name = db, name
        self.month: str | None = None

    def document(self, doc_id: str) -> Ref:
        return Ref(self.db, self.name, doc_id)

    def where(self, **kw: Any) -> Collection:
        self.month = kw["filter"].value
        return self

    def stream(self) -> list[Snapshot]:
        return [
            Snapshot(i, d)
            for i, d in self.db.docs[self.name].items()
            if self.month is None or d.get("month") == self.month
        ]


class Tx:
    def __init__(self, db: FakeDb) -> None:
        self.db = db

    def update(self, ref: Ref, fields: dict[str, Any]) -> None:
        doc = self.db.docs[ref.name][ref.id]
        for key, value in fields.items():
            if isinstance(value, firestore.Increment):
                doc[key] = doc.get(key, 0) + value.value
            elif value is firestore.SERVER_TIMESTAMP:
                doc[key] = "SERVER_TIMESTAMP"
            else:
                doc[key] = value
        self.db.updates.append(dict(fields))


class FakeDb:
    def __init__(self, request: dict[str, Any], *, attempt: int = 1, runs: float = 0.0) -> None:
        self.docs: dict[str, dict[str, dict[str, Any]]] = {
            "eyesRequests": {
                EYES_ID: {
                    "eyesId": EYES_ID,
                    "ownerUid": "owner1",
                    "attempt": attempt,
                    "generation": 1,
                    "status": "queued",
                    "startedAt": None,
                    "request": request,
                }
            },
            "eyesSpend": {},
        }
        self.runs = runs
        self.updates: list[dict[str, Any]] = []
        self.sets: list[tuple[str, str, dict[str, Any]]] = []

    def collection(self, name: str) -> Collection:
        return Collection(self, name)

    def collection_group(self, _name: str) -> Any:
        runs = [
            {
                "runId": "r", "stage": "done", "engine": "gemini",
                "usage": {"estimatedCostUsd": self.runs},
            }
        ]

        class Query:
            def where(self, *_a: Any, **_k: Any) -> Query:
                return self

            def stream(self) -> list[Any]:
                return [SimpleNamespace(to_dict=lambda r=r: r) for r in runs]

        return Query()

    def transaction(self) -> Tx:
        return Tx(self)

    @property
    def doc(self) -> dict[str, Any]:
        return self.docs["eyesRequests"][EYES_ID]


class FakeGateway:
    """Answers each ask from a queue of jobs (or raises), remembering every ask."""

    def __init__(self, *jobs: Any) -> None:
        self.jobs = list(jobs)
        self.asks: list[dict[str, Any]] = []

    def ask(self, **kw: Any) -> Any:
        self.asks.append(kw)
        job = self.jobs.pop(0)
        if isinstance(job, BaseException):
            raise job
        return job

    def read(self, video_id: str, wait_seconds: int = 0) -> Any:
        raise AssertionError("every job here is finished on ask")


def range_answer(length: float, mover: str = "m1", *, new_mover: bool = True) -> str:
    half = round(length / 2, 1)
    judged = {"text": "x", "certainty": "clear"}
    shot_mover = {
        "id": mover,
        "doing": judged, "position": judged, "attention": judged,
        "manner": judged, "travel": judged, "speaking": judged,
    }
    camera = {"size": "wide", "angle": "eye_level", "movement": "static", "transition_in": "cut"}
    return json.dumps(
        {
            "shots": [
                {"start": 0, "end": half, "visible": "first", "camera": camera,
                 "movers": [shot_mover]},
                {"start": half, "end": length, "visible": "second", "camera": camera,
                 "movers": [shot_mover]},
            ],
            "movers": (
                [
                    {
                        "id": mover, "kind": "person", "group_size": None,
                        "label": "the skater", "look": "bowler hat", "first_seen": 0,
                        "manner": {k: judged for k in ("energy", "tempo", "weight", "hesitation",
                                                       "comic_timing")},
                        "facing": judged,
                    }
                ]
                if new_mover
                else []
            ),
            "events": [
                {"id": "e1", "shot": 1, "mover": mover, "what": "leans", "start": half + 1,
                 "end": None, "time_basis": "clock"}
            ],
            "on_screen_text": [],
        }
    )


SOUND_ANSWER = json.dumps(
    {
        "events": [{"start": 1, "end": 2, "kind": "effect", "words": "a tone",
                    "time_basis": "clock"}],
        "music": [],
    }
)


def job(answer: str, **kw: Any) -> Any:
    fields: dict[str, Any] = {
        "status": "done", "finished": True, "video_id": "j1", "answer": answer,
        "answered_by": "cli", "way": "file", "saw": "video", "cost_usd": 0.0, "fps": None,
        "seat": {"surface": "antigravity", "model": "gemini-4-neon-high"},
        "searched": False, "usage": {},
    }
    fields.update(kw)
    return bv.VideoJob(**fields)


def paid_job(answer: str, cost: float = 0.4, **kw: Any) -> Any:
    kw.setdefault("usage", {"inputTokens": 1000, "outputTokens": 2000})
    return job(answer, answered_by="api", way=None, seat={}, cost_usd=cost, **kw)


def declined() -> Any:
    return bv.VideoJob(status="refused", finished=True, video_id="j0", reason="no_seat")


# --------------------------------------------------------------------------- the harness


@pytest.fixture(autouse=True)
def plumbing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget, "cap_for", lambda _db, _engine: CAP)
    monkeypatch.setattr(eyes_range, "transactional", lambda fn: lambda tx: fn(tx))


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("src") / "src.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            "testsrc=duration=40:size=160x120:rate=10", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=40", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-g", "20", "-keyint_min", "20", "-sc_threshold", "0", "-c:a", "aac",
            "-shortest", str(path),
        ],
        check=True,
    )
    return path


def request(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "source": {"kind": "youtube", "videoId": "vid11111111"},
        "mode": "range", "start": 5.0, "end": 25.0, "grain": "shot",
        "allowPaid": False, "maxCostUsd": None, "durationSeconds": 40.0,
    }
    base.update(over)
    return base


class Harness:
    def __init__(self, db: FakeDb, gateway: FakeGateway, source: Path, **over: Any) -> None:
        self.db, self.gateway = db, gateway
        self.uploaded: list[str] = []
        self.deleted: list[str] = []
        self.seats_on = True
        self.deps = Deps(
            storage=None,
            gateway=gateway,
            prompts={
                "eyesV1System": "SYSTEM", "eyesV1User": "SPAN {start} to {end}.",
                "eyesV1NoTranscript": "NO TRANSCRIPT",
                "eyesV1KnownMovers": "KNOWN:\n{movers}\nnext m{next_id}",
                "eyesV1SoundUser": "SOUND {start} to {end}",
                "eyesV1OverviewUser": "OVERVIEW of {duration}",
                "eyesV1BeatGrain": "BEAT GRAIN",
            },
            range_schema={"type": "object"},
            sound_schema={"type": "object"},
            overview_schema={"type": "object"},
            fetch_source=lambda _p, _w: source,
            upload=self._upload,
            delete_object=self.deleted.append,
            transcript=lambda _v: over.get("transcript"),
            seats_enabled=lambda: self.seats_on,
        )

    def _upload(self, path: Path, key: str) -> tuple[str, str]:
        self.uploaded.append(key)
        return f"handoff/{key}.mp4", f"https://signed/{key}"

    def run(self, attempt: int = 1, overview: bool = False) -> None:
        eyes_range.run(
            self.db, {"eyesId": EYES_ID, "attempt": attempt}, self.deps, overview=overview
        )


def make(source: Path, *jobs: Any, db: FakeDb | None = None, **over: Any) -> Harness:
    return Harness(db or FakeDb(request()), FakeGateway(*jobs), source, **over)


# ------------------------------------------------------------------------------ the tests


class TestASeatAnswers:
    def test_the_request_is_done_with_one_window_and_absolute_times(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        doc = h.db.doc
        assert doc["status"] == "done" and doc["failure"] is None
        assert doc["finishedAt"] == "SERVER_TIMESTAMP" and doc["startedAt"] == "SERVER_TIMESTAMP"
        [window] = doc["windows"]
        assert window["route"] == "subscription" and window["costUsd"] == 0
        # asked 5-25, the keyframe at or before 5 is 4, so zero is 4 and the window clips to 5.
        assert window["madeFrom"]["clip"] == {"startSeconds": 4.0, "offsetExact": True}
        first = doc["result"]["shots"][0]
        assert first["start"] == 5.0, "4 + 0, held to the asked start"
        #: The boundary between the shots is at 10.5 s of a clip that began at 4, not at 5.
        assert doc["result"]["shots"][0]["end"] == 14.5
        assert doc["result"]["shots"][-1]["end"] == 25.0
        assert "eyesSpend" not in {name for name, _id, _f in h.db.sets}

    def test_generation_rises_on_every_write_and_never_retryable(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        assert h.db.doc["generation"] > 2
        assert all("generation" in fields for fields in h.db.updates)
        assert "retryable" not in json.dumps(h.db.updates, default=str)

    def test_the_handoff_object_is_deleted_and_the_prompt_describes_the_clip_from_zero(
        self, source: Path
    ) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        assert h.deleted and h.deleted[0].startswith("handoff/")
        prompt = h.gateway.asks[0]["prompt"]
        assert "SPAN 0 to 21" in prompt, "the clip began at 4, so it is 21 s long, from 0"
        assert h.gateway.asks[0]["video"]["start"] == 0.0

    def test_no_transcript_wording_only_when_there_are_no_lines(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        assert "NO TRANSCRIPT" in h.gateway.asks[0]["prompt"]
        assert h.db.doc["windows"][0]["madeFrom"]["transcriptLines"] == 0
        with_lines = {"segments": [{"start_seconds": 6, "end_seconds": 8, "text": "hello"}]}
        h2 = make(source, job(range_answer(21.0)), job(SOUND_ANSWER), transcript=with_lines)
        h2.run()
        assert "NO TRANSCRIPT" not in h2.gateway.asks[0]["prompt"]
        assert h2.db.doc["windows"][0]["madeFrom"]["transcriptLines"] == 1
        assert h2.gateway.asks[0]["transcript"] == [{"start": 2.0, "end": 4.0, "text": "hello"}]

    def test_a_seat_only_ask_has_no_paid_leg(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        assert h.gateway.asks[0]["channel"] == ["web", "cli"]
        assert "processing" not in h.gateway.asks[0]["video"]


class TestSound:
    def test_a_credited_seat_is_asked_a_second_time_and_its_entries_carry_the_window(
        self, source: Path
    ) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        assert len(h.gateway.asks) == 2
        assert "SOUND 0 to 21" in h.gateway.asks[1]["prompt"]
        [event] = h.db.doc["result"]["sound"]["events"]
        assert event["window"] == 0

    @pytest.mark.parametrize(
        "kw",
        [
            {"seat": {"surface": "chatgpt.com"}},
            {"way": "frames", "fps": 1.0},
            {"seat": {}},
        ],
    )
    def test_an_uncredited_route_is_not_asked_and_sound_is_not_called_missing(
        self, source: Path, kw: dict[str, Any]
    ) -> None:
        h = make(source, job(range_answer(21.0), **kw))
        h.run()
        assert len(h.gateway.asks) == 1
        assert "sound" not in h.db.doc["result"]
        assert not h.db.doc["partial"]

    def test_a_credited_route_whose_sound_ask_fails_names_sound_missing(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), declined())
        h.run()
        assert h.db.doc["status"] == "done"
        assert h.db.doc["partial"]["missing"] == ["sound"]
        assert "sound" not in h.db.doc["result"]


class TestFencing:
    def test_a_stale_attempt_claims_nothing_and_asks_nothing(self, source: Path) -> None:
        db = FakeDb(request(), attempt=2)
        h = make(source, db=db)
        h.run(attempt=1)
        assert db.doc["status"] == "queued" and db.updates == []
        assert h.gateway.asks == []

    def test_a_terminal_request_is_not_touched(self, source: Path) -> None:
        db = FakeDb(request())
        db.doc["status"] = "failed"
        h = make(source, db=db)
        h.run()
        assert db.updates == [] and h.gateway.asks == []

    def test_a_superseded_attempt_stops_writing_the_moment_the_document_moves_on(
        self, source: Path
    ) -> None:
        db = FakeDb(request())
        gateway = FakeGateway(job(range_answer(21.0)), job(SOUND_ANSWER))
        original = gateway.ask

        def ask_then_supersede(**kw: Any) -> Any:
            result = original(**kw)
            db.doc["attempt"] = 2  # Functions started attempt 2 while this ask was out
            return result

        gateway.ask = ask_then_supersede  # type: ignore[method-assign]
        h = Harness(db, gateway, source)
        h.run()
        assert db.doc["status"] == "running", "attempt 1 must not finish a request attempt 2 owns"
        assert "result" not in db.doc and "failure" not in db.doc

    def test_every_write_is_conditioned_on_the_attempt(self) -> None:
        text = Path(eyes_range.__file__).read_text()
        assert 'data.get("attempt") != store.attempt' in text
        assert "tx.update(store.ref, fields)" in text and "tx.set" not in text


class TestTypedFailures:
    def failure(self, h: Harness) -> dict[str, Any]:
        assert h.db.doc["status"] == "failed"
        fail = h.db.doc["failure"]
        assert "retryable" not in fail
        return fail

    def test_a_range_past_the_end_names_the_real_duration(self, source: Path) -> None:
        db = FakeDb(request(start=30.0, end=80.0))
        h = make(source, db=db)
        h.run()
        fail = self.failure(h)
        assert fail["reason"] == "range_beyond_video" and "40.0 s" in fail["message"]
        assert h.gateway.asks == []

    def test_seats_unavailable_carries_what_paid_would_cost(self, source: Path) -> None:
        h = make(source, declined())
        h.run()
        fail = self.failure(h)
        assert fail["reason"] == "seats_unavailable"
        option = fail["paidOption"]
        assert option["wouldPass"] is True and option["capUsd"] > 0
        assert option["month"]["limitUsd"] == CAP
        assert h.gateway.asks[0]["channel"] == ["web", "cli"], "never a paid ask by default"

    def test_a_seats_only_ask_that_ends_with_no_answer_is_no_seat_answered(
        self, source: Path
    ) -> None:
        """Seen live: 8 asks at once, a seat's 25-minute deadline passed and the job finished
        with an error and no answer. That is seats_unavailable (with its price), not bad output."""
        none = bv.VideoJob(status="failed", finished=True, video_id="j9", error="deadline spent")
        h = make(source, none)
        h.run()
        fail = self.failure(h)
        assert fail["reason"] == "seats_unavailable" and "deadline spent" in fail["message"]
        assert fail["paidOption"]["estimatedCostUsd"] > 0

    def test_a_paid_ask_that_ends_with_no_answer_stays_invalid_output(self, source: Path) -> None:
        none = bv.VideoJob(status="failed", finished=True, video_id="j9", error="engine error")
        h = make(source, none, db=FakeDb(request(allowPaid=True)))
        h.run()
        assert self.failure(h)["reason"] == "invalid_output"
        assert "engine error" in self.failure(h)["message"]

    def test_a_blocked_window_is_typed_and_not_merged(self, source: Path) -> None:
        h = make(source, bv.VideoJob(status="refused", finished=True, refusal_kind="recitation"))
        h.run()
        assert self.failure(h)["reason"] == "blocked_recitation"

    def test_an_answer_that_is_not_json_is_invalid_output(self, source: Path) -> None:
        h = make(source, job("this is prose"))
        h.run()
        assert self.failure(h)["reason"] == "invalid_output"

    def test_an_untyped_bug_fails_the_request_as_invalid_output_and_still_raises(
        self, source: Path
    ) -> None:
        h = make(source, RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            h.run()
        assert self.failure(h)["reason"] == "invalid_output"

    def test_an_unfinished_job_past_the_deadline_is_timed_out(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "UNIT_DEADLINE_SECONDS", -1)
        h = make(source, bv.VideoJob(status="running", finished=False, video_id="j"))
        h.run()
        assert self.failure(h)["reason"] == "timed_out"

    def test_a_download_is_video_unavailable_only_when_yt_dlp_called_it_expected(self) -> None:
        class Inner(Exception):
            expected = True

        class Download(Exception):
            exc_info = (Exception, Inner("private"), None)

        wrapped = RuntimeError("could not fetch")
        wrapped.__cause__ = Download("x")
        assert eyes_range.download_failure_reason(wrapped) == "video_unavailable"
        assert eyes_range.download_failure_reason(RuntimeError("HTTP 403")) == "fetch_failed"


class TestPaidMoney:
    def ask_paid(self, source: Path, *jobs: Any, db: FakeDb | None = None) -> Harness:
        db = db or FakeDb(request(allowPaid=True))
        return make(source, *jobs, db=db)

    def test_the_manager_case_a_closed_month_still_lets_a_seat_answer(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$20 of runs plus $4 of eyesSpend refuses a $2.85 window against $25, and a seat
        still answers it: the ask goes to the seats alone and nothing is billed."""
        monkeypatch.setattr(eyes_range, "v1_cap_usd", lambda *_a: 2.85)
        db = FakeDb(request(allowPaid=True, start=5.0, end=39.0), runs=20.0)
        db.docs["eyesSpend"]["other__1"] = {"month": budget.eyes_month(), "paidUsd": 4.0}
        h = make(source, job(range_answer(35.0)), job(SOUND_ANSWER), db=db)
        h.run()
        assert h.gateway.asks[0]["channel"] == ["web", "cli"]
        assert h.db.doc["status"] == "done" and h.db.doc["windows"][0]["route"] == "subscription"

    def test_the_same_month_with_room_offers_the_paid_leg(self, source: Path) -> None:
        db = FakeDb(request(allowPaid=True), runs=1.0)
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER), db=db)
        h.run()
        assert h.gateway.asks[0]["channel"] == ["web", "cli", "api"]

    def test_a_closed_month_and_no_seat_is_spend_held_with_nothing_sent_paid(
        self, source: Path
    ) -> None:
        db = FakeDb(request(allowPaid=True), runs=20.0)
        db.docs["eyesSpend"]["other__1"] = {"month": budget.eyes_month(), "paidUsd": 4.99}
        h = make(source, declined(), db=db)
        h.run()
        assert db.doc["failure"]["reason"] == "spend_held"
        assert all("api" not in a["channel"] for a in h.gateway.asks)

    def _two_paid_pieces(self, monkeypatch: pytest.MonkeyPatch) -> FakeDb:
        monkeypatch.setattr(eyes_range, "PAID_UNIT_SECONDS", 20.0)
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 20.0)
        monkeypatch.setattr(eyes_range, "v1_cap_usd", lambda *_a: 0.66)
        # $24 spent of $25: the first piece fits at 0.66, the second does not once 0.5 is billed.
        return FakeDb(request(allowPaid=True, start=5.0, end=39.0), runs=24.0)

    def test_a_month_stop_partway_keeps_what_was_answered_and_marks_the_rest_pending(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = self._two_paid_pieces(monkeypatch)
        h = make(
            source, paid_job(range_answer(21.0), cost=0.4), paid_job(SOUND_ANSWER, cost=0.1),
            declined(), db=db,
        )
        h.run()
        doc = h.db.doc
        assert doc["status"] == "done" and doc["failure"] is None
        answered, pending = doc["windows"]
        assert answered["status"] == "done" and answered["route"] == "paid"
        assert pending == {
            "start": 25.0, "end": 39.0, "status": "pending", "route": None,
            "costUsd": 0.0, "billUncertain": False, "madeFrom": {},
        }
        assert answered["end"] == pending["start"], "contiguous: indexes are the plan's"
        assert doc["coverage"]["complete"] is False
        assert doc["coverage"]["gaps"][-1] == {"start": 25.0, "end": 39.0}
        [warning] = [w for w in doc["warnings"] if w["code"] == "spend_held_partway"]
        assert warning["windows"] == [1] and "25.0" in warning["message"]
        assert doc["result"]["shots"], "the answered piece's content is delivered"
        assert max(s["end"] for s in doc["result"]["shots"]) <= 25.0 + 1e-6, "nothing invented"
        assert all("api" not in a["channel"] for a in h.gateway.asks[2:])

    def test_a_month_stop_with_nothing_answered_is_still_a_failure(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = self._two_paid_pieces(monkeypatch)
        db.docs["eyesSpend"]["other__1"] = {"month": budget.eyes_month(), "paidUsd": 4.99}
        h = make(source, declined(), db=db)
        h.run()
        assert db.doc["status"] == "failed" and db.doc["failure"]["reason"] == "spend_held"

    def test_the_stop_covers_every_piece_never_asked(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "PAID_UNIT_SECONDS", 10.0)
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 10.0)
        monkeypatch.setattr(eyes_range, "v1_cap_usd", lambda *_a: 0.66)
        db = FakeDb(request(allowPaid=True, start=5.0, end=35.0), runs=24.0)
        h = make(
            source, paid_job(range_answer(11.0), cost=0.4), paid_job(SOUND_ANSWER, cost=0.1),
            declined(), db=db,
        )
        h.run()
        windows = h.db.doc["windows"]
        assert [(w["start"], w["end"], w["status"]) for w in windows] == [
            (5.0, 15.0, "done"), (15.0, 25.0, "pending"), (25.0, 35.0, "pending"),
        ]
        [warning] = [w for w in h.db.doc["warnings"] if w["code"] == "spend_held_partway"]
        assert warning["windows"] == [1, 2]
        assert h.db.doc["coverage"]["gaps"][-1] == {"start": 15.0, "end": 35.0}

    def test_over_cap_stopped_after_an_answered_piece_is_still_a_failure(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "PAID_UNIT_SECONDS", 20.0)
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 20.0)
        db = FakeDb(request(allowPaid=True, start=5.0, end=39.0))
        stopped = paid_job("partial", cost=0.6, reason="over_cap_stopped")
        h = make(
            source, paid_job(range_answer(21.0), cost=0.2), paid_job(SOUND_ANSWER, cost=0.01),
            stopped, db=db,
        )
        h.run()
        assert db.doc["status"] == "failed" and db.doc["failure"]["reason"] == "over_cap_stopped"

    def test_every_seat_declining_partway_keeps_the_answered_pieces_too(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 20.0)
        db = FakeDb(request(allowPaid=False, start=5.0, end=39.0))
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER), declined(), db=db)
        h.run()
        doc = db.doc
        assert doc["status"] == "done" and doc["failure"] is None
        assert [w["status"] for w in doc["windows"]] == ["done", "pending"]
        assert doc["windows"][1] == {
            "start": 25.0, "end": 39.0, "status": "pending", "route": None,
            "costUsd": 0.0, "billUncertain": False, "madeFrom": {},
        }
        assert doc["coverage"]["complete"] is False
        assert doc["coverage"]["gaps"][-1] == {"start": 25.0, "end": 39.0}
        [warning] = [w for w in doc["warnings"] if w["code"].endswith("_partway")]
        assert warning["code"] == "seats_unavailable_partway" and warning["windows"] == [1]
        assert "paid route was not offered" in warning["message"]
        assert doc["result"]["shots"], "the answered stretch is delivered"

    def test_every_seat_declining_with_nothing_answered_is_still_a_failure(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 20.0)
        db = FakeDb(request(allowPaid=False, start=5.0, end=39.0))
        h = make(source, declined(), db=db)
        h.run()
        assert db.doc["status"] == "failed"
        assert db.doc["failure"]["reason"] == "seats_unavailable"
        assert db.doc["failure"]["paidOption"]["estimatedCostUsd"] > 0

    def test_a_block_partway_is_still_a_failure_whatever_was_answered(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the two stops that say "nothing more could be asked" keep the answered pieces."""
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 20.0)
        blocked = bv.VideoJob(status="refused", finished=True, refusal_kind="recitation")
        db = FakeDb(request(allowPaid=False, start=5.0, end=39.0))
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER), blocked, db=db)
        h.run()
        assert db.doc["status"] == "failed"
        assert db.doc["failure"]["reason"] == "blocked_recitation"

    def test_would_pass_binds_on_the_last_piece_not_the_sum_of_caps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 300 s is ten pieces: nine at their estimate ($0.354) and the last at its cap ($0.66).
        need = 9 * (0.03 + 0.0108 * 30) + 0.66

        class Db: ...

        for limit, expected in ((need + 0.01, True), (need - 0.01, False)):
            monkeypatch.setattr(budget, "spent_this_month_usd", lambda *_a, **_k: 0.0)
            monkeypatch.setattr(budget, "cap_for", lambda *_a, _l=limit, **_k: _l)
            assert eyes_range.paid_option(Db(), 0.0, 300.0)["wouldPass"] is expected

    def test_a_paid_window_writes_its_bill_to_eyes_spend_as_it_lands(self, source: Path) -> None:
        h = self.ask_paid(
            source, paid_job(range_answer(21.0), cost=0.4), paid_job(SOUND_ANSWER, cost=0.1)
        )
        h.run()
        spend = h.db.docs["eyesSpend"][f"{EYES_ID}__1"]
        assert spend["paidUsd"] == pytest.approx(0.5) and spend["billUncertain"] is False
        assert spend["month"] == budget.eyes_month() and spend["ownerUid"] == "owner1"
        [window] = h.db.doc["windows"]
        assert window["route"] == "paid" and window["costUsd"] == pytest.approx(0.5)
        paid_writes = [f for n, _i, f in h.db.sets if n == "eyesSpend"]
        assert [round(f["paidUsd"], 2) for f in paid_writes] == [0.4, 0.5], "rewritten, not summed"

    def test_over_cap_stopped_is_billed_uncertain_and_failed(self, source: Path) -> None:
        stopped = paid_job(
            "partial", cost=0.9, reason="over_cap_stopped", status="done",
            usage={"inputTokens": 1000, "outputTokens": 10000},
        )
        h = self.ask_paid(source, stopped)
        h.run()
        fail = h.db.doc["failure"]
        assert fail["reason"] == "over_cap_stopped" and "retryable" not in fail
        spend = h.db.docs["eyesSpend"][f"{EYES_ID}__1"]
        assert spend["billUncertain"] is True and spend["paidUsd"] >= 0.9
        assert "result" not in h.db.doc or h.db.doc["result"] is None
        [window] = h.db.doc["windows"]
        assert window["status"] == "failed" and window["billUncertain"] is True
        assert fail["windows"] == [0]

    def test_an_over_cap_stop_with_no_figure_still_writes_that_something_was_billed(
        self, source: Path
    ) -> None:
        stopped = paid_job("partial", cost=None, reason="over_cap_stopped", usage={})
        h = self.ask_paid(source, stopped)
        h.run()
        spend = h.db.docs["eyesSpend"][f"{EYES_ID}__1"]
        assert spend["billUncertain"] is True, "a floor of zero is still an uncertain bill"

    def test_a_seat_answer_that_does_not_say_it_cost_nothing_is_counted_as_paid(
        self, source: Path
    ) -> None:
        h = make(
            source,
            job(range_answer(21.0), cost_usd=None,
                usage={"inputTokens": 1_000_000, "outputTokens": 0}),
            job(SOUND_ANSWER, cost_usd=None, usage={}),
        )
        h.run()
        assert h.db.docs["eyesSpend"][f"{EYES_ID}__1"]["paidUsd"] == pytest.approx(3.0)

    def test_max_cost_usd_lowers_the_cap_the_ask_is_sent_with(self, source: Path) -> None:
        db = FakeDb(request(allowPaid=True, maxCostUsd=0.55))
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER), db=db)
        h.run()
        assert h.gateway.asks[0]["cap_usd"] == pytest.approx(0.55)

    def test_the_ceiling_is_the_requests_own_not_each_asks(self, source: Path) -> None:
        """maxCostUsd 0.9 with $0.4 already billed leaves 0.5 for the next paid ask."""
        progress = eyes_range.Progress(paid_usd=0.4)
        params = eyes_range.Params.from_doc(request(allowPaid=True, maxCostUsd=0.9))
        assert eyes_range.request_ceiling(0.6, params, progress) == pytest.approx(0.5)
        progress.paid_usd = 1.0
        assert eyes_range.request_ceiling(0.6, params, progress) == 0.0

    def test_the_paid_leg_is_static_ten_fps_with_room_to_finish(self, source: Path) -> None:
        h = self.ask_paid(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        ask = h.gateway.asks[0]
        assert ask["channel"] == ["web", "cli", "api"]
        assert ask["video"]["fps"] == 10.0 and ask["video"]["resolution"] == "low"
        assert "processing" not in ask["video"], "agentic is unbounded and unmeasured on v1"
        assert ask["max_output_tokens"] == 32768 and ask["cap_usd"] == pytest.approx(0.66)

    def test_a_paid_sound_ask_is_small(self, source: Path) -> None:
        h = self.ask_paid(
            source, paid_job(range_answer(21.0)), paid_job(SOUND_ANSWER, 0.05)
        )
        h.run()
        sound = h.gateway.asks[1]
        assert sound["channel"] == ["api"] and sound["max_output_tokens"] == 8192
        assert sound["cap_usd"] == pytest.approx(0.3)
        assert sound["video"]["fps"] == 1.0, "sound reads no frames: 10 fps would only cost"

    def test_the_price_comes_from_the_shared_constants(self) -> None:
        assert eyes_range.paid_pieces(75) == [30, 30, 15]
        assert eyes_range.estimate_v1_usd(30) == pytest.approx(0.03 + 0.0108 * 30)
        assert eyes_range.estimate_v1_usd(300) == pytest.approx(3.54)
        assert eyes_range.v1_cap_usd(300) == pytest.approx(6.6)
        assert eyes_range.estimate_v1_usd(60) >= 0.6435, "the measured busy minute, as two pieces"
        assert eyes_range.PAID_UNIT_SECONDS == 30


class TestUnitsAndIdentity:
    def test_a_range_over_the_paid_size_is_only_ever_offered_to_seats(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "PAID_UNIT_SECONDS", 20.0)
        db = FakeDb(request(allowPaid=True, start=0.0, end=40.0))
        h = make(source, job(range_answer(40.0)), job(SOUND_ANSWER), db=db)
        h.run()
        assert h.gateway.asks[0]["channel"] == ["web", "cli"]

    def test_when_no_seat_answers_it_is_split_into_paid_sized_pieces(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "PAID_UNIT_SECONDS", 20.0)
        db = FakeDb(request(allowPaid=True, start=0.0, end=40.0))
        h = make(
            source,
            declined(),
            paid_job(range_answer(21.0)), paid_job(SOUND_ANSWER, 0.05),
            paid_job(range_answer(21.0, "m2"), 0.4), paid_job(SOUND_ANSWER, 0.05),
            db=db,
        )
        h.run()
        assert db.doc["status"] == "done"
        assert [(w["start"], w["end"]) for w in db.doc["windows"]] == [(0.0, 20.0), (20.0, 40.0)]
        assert "api" in h.gateway.asks[1]["channel"]

    def test_the_second_unit_is_told_the_movers_the_first_found(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 20.0)
        db = FakeDb(request(start=0.0, end=40.0))
        gray = {"seat": {"surface": "chatgpt.com"}}
        h = make(
            source,
            job(range_answer(21.0), **gray),
            job(range_answer(21.0, new_mover=False), **gray),
            db=db,
        )
        h.run()
        second = h.gateway.asks[1]["prompt"]
        assert "- m1: the skater (bowler hat)" in second and "next m2" in second
        assert "KNOWN" not in h.gateway.asks[0]["prompt"]
        result = db.doc["result"]
        assert [m["id"] for m in result["movers"]] == ["m1"], "one identity for the request"
        second_unit_shots = result["shots"][2:]
        assert all(s["movers"] and s["movers"][0]["id"] == "m1" for s in second_unit_shots)
        assert {e["shot"] for e in result["events"]} == {1, 3}, "shot indexes follow the join"

    def test_plan_units_folds_a_tiny_tail_into_the_last_unit(self) -> None:
        units = eyes_range.plan_units(0.0, 61.0, 30.0)
        assert [(u.start, u.end) for u in units] == [(0.0, 30.0), (30.0, 61.0)]


class TestTheCut:
    def test_the_clip_begins_at_the_keyframe_at_or_before_the_asked_start(
        self, source: Path, tmp_path: Path
    ) -> None:
        clip = eyes_range.cut_clip(source, 7.0, 15.0, tmp_path / "c.mp4")
        assert clip.start == 6.0 and clip.exact is True
        assert clip.length == pytest.approx(9.0, abs=0.5)

    def test_a_cut_is_a_stream_copy_never_a_re_encode(self) -> None:
        text = Path(eyes_range.__file__).read_text()
        assert '"-c", "copy"' in text and "force_keyframes_at_cuts" not in text.replace(
            "never `force_keyframes_at_cuts`", ""
        ).replace("`force_keyframes_at_cuts` is never used", "")

    def test_an_upload_is_fetched_not_downloaded_and_its_object_is_left_to_the_sweep(self) -> None:
        text = Path(eyes_range.__file__).read_text()
        assert "delete_object(upload" not in text


def test_usage_import_is_used() -> None:
    assert Usage().input_tokens == 0


def test_the_task_type_is_claimable_and_has_a_handler() -> None:
    """`queue.TASK_TYPES` is kept by hand: a type missing from it is queued and never claimed."""
    from vid2lang_worker.queue import TASK_TYPES
    from vid2lang_worker.tasks import HANDLERS

    assert "eyes_range" in TASK_TYPES and "eyes_range" in HANDLERS


class TestTheDocumentSizeGuard:
    def test_an_oversized_answer_fails_invalid_output_with_its_size_and_writes_no_result(
        self, source: Path
    ) -> None:
        raw = json.loads(range_answer(21.0))
        raw["on_screen_text"] = [
            {"text": "x" * 400, "start": 1, "end": 2, "time_basis": "clock"} for _ in range(2500)
        ]
        h = make(source, job(json.dumps(raw)), job(SOUND_ANSWER))
        h.run()
        doc = h.db.doc
        assert doc["status"] == "failed" and doc["failure"]["reason"] == "invalid_output"
        assert "bytes" in doc["failure"]["message"] and "900,000" in doc["failure"]["message"]
        assert "result" not in doc, "never a partial write"

    def test_a_normal_answer_is_far_under_it(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        assert h.db.doc["status"] == "done"

    def test_the_size_follows_firestores_rules_not_the_json_length(self) -> None:
        # 1000 numbers are 4 characters each as text and 8 bytes each in Firestore.
        assert eyes_range.firestore_size_bytes([1.5] * 1000) == 8000
        assert eyes_range.firestore_size_bytes({"ab": "é"}) == 3 + 3
        assert eyes_range.firestore_size_bytes({"k": None}) == 3


# ----------------------------------------------------------------------------- overview


def overview_answer(duration: float = 40.0) -> str:
    half = round(duration / 2, 1)
    return json.dumps(
        {
            "arc": "A man skates and nearly falls.",
            "parts": [
                {"start": 0, "end": half, "title": "Skating", "summary": "He skates."},
                {"start": half + 1, "end": duration - 2, "title": "The edge",
                 "summary": "He nears it."},
            ],
            "turns": [{"at": half, "what": "danger appears"}, {"at": 999, "what": "outside"}],
            "ending": "He leaves.",
            "cast": [
                {"label": "the skater", "look": "bowler hat", "kind": "person",
                 "role": "Skates blindfolded.", "first_seen": 2},
            ],
        }
    )


MUSIC = json.dumps(
    {
        "events": [{"start": 3, "end": None, "kind": "effect", "words": "a bell",
                    "time_basis": "clock"}],
        "music": [{"start": 0, "end": 40, "playing": True, "words": "an orchestral waltz"}],
    }
)


def overview_db(**over: Any) -> FakeDb:
    return FakeDb(request(mode="overview", start=None, end=None, durationSeconds=40.0, **over))


class TestOverview:
    def test_one_whole_file_ask_makes_one_window_and_an_overview_result(
        self, source: Path
    ) -> None:
        h = make(source, job(overview_answer()), job(MUSIC), db=overview_db())
        h.run(overview=True)
        doc = h.db.doc
        assert doc["status"] == "done"
        [window] = doc["windows"]
        assert (window["start"], window["end"]) == (0.0, 40.0)
        assert window["madeFrom"]["clip"] == {"startSeconds": 0.0, "offsetExact": True}
        assert set(doc["result"]) == {"overview"}, "an overview mode writes nothing else"
        overview = doc["result"]["overview"]
        assert overview["time"]["precisionSeconds"] is None
        assert [p["start"] for p in overview["parts"]] == [0.0, 20.0]
        assert overview["parts"][-1]["end"] == 40.0, "contiguous to the end of the video"
        assert overview["cast"][0]["firstSeen"] == 2.0
        assert [t["at"] for t in overview["turns"]] == [20.0], "a turn outside the video is out"
        assert h.gateway.asks[0]["video"]["end"] == pytest.approx(40.0, abs=0.1)
        assert "OVERVIEW of 40" in h.gateway.asks[0]["prompt"]
        ids = [a["request_id"] for a in h.gateway.asks]
        assert ids[0].split(":")[1:4] == ["overview", "a1", "0-40"], ids[0]
        assert ids[1].split(":")[1] == "sound" and len(set(ids)) == 2

    def test_a_credited_route_adds_heard_music_and_sounds_as_text(self, source: Path) -> None:
        h = make(source, job(overview_answer()), job(MUSIC), db=overview_db())
        h.run(overview=True)
        heard = h.db.doc["result"]["overview"]["heard"]
        assert heard["music"]["text"] == "0:00-0:40 an orchestral waltz"
        assert heard["sounds"]["text"] == "0:03 a bell"

    def test_an_uncredited_route_writes_no_heard_and_asks_no_sound(self, source: Path) -> None:
        h = make(
            source,
            job(overview_answer(), seat={"surface": "chatgpt.com"}),
            db=overview_db(),
        )
        h.run(overview=True)
        assert len(h.gateway.asks) == 1
        assert "heard" not in h.db.doc["result"]["overview"]

    def test_longer_than_an_hour_is_too_long_before_anything_is_fetched(
        self, source: Path
    ) -> None:
        db = FakeDb(request(mode="overview", start=None, end=None, durationSeconds=4000.0))
        h = make(source, db=db)
        h.run(overview=True)
        assert db.doc["failure"]["reason"] == "too_long_for_overview"
        assert h.uploaded == [] and h.gateway.asks == []

    def test_a_file_over_the_limit_found_by_reading_it_is_too_long_too(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "OVERVIEW_MAX_SECONDS", 10)
        db = FakeDb(request(mode="overview", start=None, end=None, durationSeconds=None))
        h = make(source, db=db)
        h.run(overview=True)
        assert db.doc["failure"]["reason"] == "too_long_for_overview"
        assert "40 s" in db.doc["failure"]["message"]

    def test_the_size_limit_is_checked_as_well_as_the_length(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(eyes_range, "OVERVIEW_MAX_BYTES", 1000)
        h = make(source, db=overview_db())
        h.run(overview=True)
        assert h.db.doc["failure"]["reason"] == "too_long_for_overview"

    def test_no_seat_and_no_paid_is_seats_unavailable_with_an_overview_price(
        self, source: Path
    ) -> None:
        h = make(source, declined(), db=overview_db())
        h.run(overview=True)
        fail = h.db.doc["failure"]
        assert fail["reason"] == "seats_unavailable"
        assert fail["paidOption"]["estimatedCostUsd"] == pytest.approx(0.03 + 0.25 + 0.0003 * 40)
        assert h.gateway.asks[0]["channel"] == ["web", "cli"]

    def test_paid_overview_is_one_static_ask_and_is_written_to_eyes_spend(
        self, source: Path
    ) -> None:
        db = overview_db(allowPaid=True)
        h = make(source, paid_job(overview_answer(), cost=0.3), paid_job(MUSIC, cost=0.05), db=db)
        h.run(overview=True)
        ask = h.gateway.asks[0]
        assert ask["channel"] == ["web", "cli", "api"] and ask["max_output_tokens"] == 16384
        assert "processing" not in ask["video"]
        assert db.docs["eyesSpend"][f"{EYES_ID}__1"]["paidUsd"] == pytest.approx(0.35)

    def test_a_non_answer_is_invalid_output(self, source: Path) -> None:
        h = make(source, job(json.dumps({"arc": "x"})), db=overview_db())
        h.run(overview=True)
        assert h.db.doc["failure"]["reason"] == "invalid_output"

    def test_it_is_claimable_with_a_handler(self) -> None:
        from vid2lang_worker.queue import TASK_TYPES
        from vid2lang_worker.tasks import HANDLERS

        assert "eyes_overview" in TASK_TYPES and "eyes_overview" in HANDLERS


class TestBeatGrainRequest:
    def test_the_beat_prompt_is_added_only_for_the_beat_grain(self, source: Path) -> None:
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER),
                 db=FakeDb(request(grain="beat")))
        h.run()
        assert "BEAT GRAIN" in h.gateway.asks[0]["prompt"]
        assert {w["code"] for w in h.db.doc["warnings"]} >= {"grain_order_only"}
        plain = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        plain.run()
        assert "BEAT GRAIN" not in plain.gateway.asks[0]["prompt"]


class TestAskIdentity:
    """A repeat gateway id rejoins its first job and silently returns its answer, so every ask
    of a request needs its own id, and a re-run of the same request must reproduce each."""

    def paid_run(self, source: Path, monkeypatch: pytest.MonkeyPatch, eyes_id: str = EYES_ID):
        monkeypatch.setattr(eyes_range, "PAID_UNIT_SECONDS", 3.0)
        monkeypatch.setattr(eyes_range, "SEAT_UNIT_SECONDS", 3.0)
        monkeypatch.setattr(eyes_range, "v1_cap_usd", lambda *_a: 0.66)
        jobs: list[Any] = []
        for _ in range(10):
            jobs += [paid_job(range_answer(6.0), cost=0.01), paid_job(SOUND_ANSWER, cost=0.01)]
        h = make(source, *jobs, db=FakeDb(request(allowPaid=True, start=5.0, end=35.0)))
        h.run()
        assert h.db.doc["status"] == "done", h.db.doc.get("failure")
        assert len(h.db.doc["windows"]) == 10
        return [a["request_id"] for a in h.gateway.asks]

    def test_ten_pieces_make_twenty_distinct_ids_and_a_repeat_reproduces_them(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = self.paid_run(source, monkeypatch)
        again = self.paid_run(source, monkeypatch)
        assert len(first) == 20 and len(set(first)) == 20
        assert first == again

    def test_every_id_names_its_kind_attempt_and_span_where_truncation_cannot_reach(
        self, source: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = self.paid_run(source, monkeypatch)
        assert [i.split(":")[1] for i in ids] == ["picture", "sound"] * 10
        assert all(len(i) <= 128 for i in ids)
        assert all(":a1:" in i for i in ids)
        spans = [i.split(":")[3] for i in ids]
        assert spans[0::2] == spans[1::2], "a piece's sound id carries the piece's own span"
        assert len(set(spans[0::2])) == 10, "and each piece's span differs from every other's"

    def test_two_long_eyes_ids_sharing_a_prefix_still_differ(self) -> None:
        long = "x" * 200
        a = eyes_range.ask_request_id("sound", long + "A", 1, 0, 5.0, 8.0, ["api"])
        b = eyes_range.ask_request_id("sound", long + "B", 1, 0, 5.0, 8.0, ["api"])
        assert a != b and len(a) <= 128

    def test_kind_attempt_span_and_channel_each_change_the_id(self) -> None:
        base = ("picture", "e", 1, 0, 5.0, 8.0, ["web", "cli"])
        seen = {eyes_range.ask_request_id(*base)}
        for change in (
            ("sound", "e", 1, 0, 5.0, 8.0, ["web", "cli"]),
            ("picture", "e", 2, 0, 5.0, 8.0, ["web", "cli"]),
            ("picture", "e", 1, 0, 5.0, 8.1, ["web", "cli"]),
            ("picture", "e", 1, 0, 5.1, 8.0, ["web", "cli"]),
            ("picture", "e", 1, 1, 5.0, 8.0, ["web", "cli"]),
            ("picture", "e", 1, 0, 5.0, 8.0, ["web", "cli", "api"]),
        ):
            seen.add(eyes_range.ask_request_id(*change))
        assert len(seen) == 7


class TestLogging:
    """The handler says what it did in worker.log: the seat chosen, the sound ask, the writes."""

    def lines(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name.endswith("eyes_range")]

    def test_a_seat_answer_logs_claim_unit_sound_and_done(
        self, source: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO")
        h = make(source, job(range_answer(21.0)), job(SOUND_ANSWER))
        h.run()
        text = "\n".join(self.lines(caplog))
        assert f"claimed {EYES_ID} attempt 1" in text
        assert f"{EYES_ID} unit 0 [5.0-25.0] asked web+cli, answered by cli (antigravity)" in text
        assert "way=file" in text and "route=subscription" in text
        assert "unit 0: sound asked web+cli" in text
        assert f"done {EYES_ID}: 1 windows (0 pending), $0.0000" in text

    def test_an_uncredited_route_says_why_there_was_no_sound_ask(
        self, source: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO")
        h = make(source, job(range_answer(21.0), seat={"surface": "chatgpt.com"}))
        h.run()
        text = "\n".join(self.lines(caplog))
        assert "no sound ask (route chatgpt.com/file is not credited" in text

    def test_a_failure_logs_its_reason(
        self, source: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO")
        make(source, declined()).run()
        assert f"failed {EYES_ID}: seats_unavailable" in "\n".join(self.lines(caplog))
