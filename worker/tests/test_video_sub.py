"""Step C: a report's file offered to a subscription seat before the paid call.

Every test here is written to fail if the thing it guards is removed. The ones that matter
most are the controls: `videoSub` off must change nothing, and a reply that does not fit the
schema must not buy a paid call.
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import eyes as eyes_module
from vid2lang_worker import gemini_file as gf

REPO = Path(__file__).resolve().parents[2]


class _Snapshot:
    def __init__(self, data: dict[str, Any] | None) -> None:
        self.exists = data is not None
        self._data = data

    def to_dict(self) -> dict[str, Any] | None:
        return self._data


class _Db:
    def __init__(self, data: dict[str, Any] | None) -> None:
        self._data = data
        self.reads = 0

    def document(self, _path: str) -> Any:
        db = self

        class _Ref:
            def get(self) -> _Snapshot:
                db.reads += 1
                return _Snapshot(db._data)

        return _Ref()


class _Angry(_Db):
    def document(self, _path: str) -> Any:
        raise RuntimeError("firestore is unreachable")


# --- 1. the switch -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"video": True},
        {"videoSub": True},
        {"video": False, "videoSub": True},
        {"video": True, "videoSub": False},
    ],
)
def test_video_sub_needs_both_switches(data: dict[str, Any] | None) -> None:
    """`videoSub` alone means nothing: it chooses between channels for asks `video` gates."""
    assert bv.video_sub_enabled(_Db(data)) is False


def test_video_sub_on_with_both() -> None:
    assert bv.video_sub_enabled(_Db({"video": True, "videoSub": True})) is True


def test_video_sub_is_false_when_firestore_cannot_be_read() -> None:
    """The failure direction is the point: a blip must not move traffic onto an unchecked seat."""
    assert bv.video_sub_enabled(_Angry(None)) is False


def test_switch_off_sends_no_channel_and_no_urgency() -> None:
    """The control. With no channel decided, the body must be exactly what it was before.

    `urgency` is never sent from this client at all — left out, a web-first ask is `batch`,
    which is what a report chunk wants.
    """
    client = bv.BloomwinnowVideo("k")
    body = client._body("p", bv.video_object("https://x/v.mp4"), "rq", cap_usd=1.0, channel=None)
    assert "channel" not in body
    assert "urgency" not in body


def test_a_decided_channel_is_sent_in_order() -> None:
    client = bv.BloomwinnowVideo("k")
    body = client._body(
        "p",
        bv.video_object("https://x/v.mp4"),
        "rq",
        cap_usd=1.0,
        channel=[bv.CHANNEL_WEB, bv.CHANNEL_API],
    )
    assert body["channel"] == ["web", "api"]
    assert "urgency" not in body
    #: §15.20: `api` may appear in a list only with a cap. Every ask this client makes
    #: carries one, so the list form can never be sent without it.
    assert body["spend"]["capUsd"] > 0


# --- 3. the pre-flight gate ------------------------------------------------------------------


def test_an_oversize_file_is_caught_before_the_ask() -> None:
    """A `file_refused` of kind size falls over to the PAID channel, so this gate is spend.

    Checked here rather than left to bloomwinnow: their refusal is free, but the fallover it
    triggers is not.
    """
    fits, why = bv.web_route_reason(bv.WEB_MAX_BYTES + 1, 600)
    assert fits is False
    assert "over the 400 MB" in why


def test_a_long_video_is_caught_before_the_ask() -> None:
    fits, why = bv.web_route_reason(1024, bv.WEB_MAX_SECONDS + 1)
    assert fits is False
    assert "60" in why


def test_a_file_at_the_caps_still_fits() -> None:
    assert bv.web_route_reason(bv.WEB_MAX_BYTES, bv.WEB_MAX_SECONDS) == (True, "")


def test_an_unknown_duration_does_not_disable_the_route() -> None:
    """A failed probe must not quietly turn the whole route off; bytes are the real cap."""
    assert bv.web_route_reason(1024, None)[0] is True


# --- 7. the route comes from answeredBy, never from the request -------------------------------


def test_route_follows_answered_by_not_the_request() -> None:
    assert bv.route_of(bv.VideoJob(answered_by="web")) == bv.ROUTE_SUBSCRIPTION
    assert bv.route_of(bv.VideoJob(answered_by="api", channel="api")) == bv.ROUTE_API
    #: Asked for web, answered by api: the disagreement is the whole reason this reads
    #: `answeredBy`. Booking this as a saving would hide a paid call.
    assert bv.route_of(bv.VideoJob(answered_by="api", fell_over=True)) == bv.ROUTE_API


def test_a_job_with_no_channel_at_all_is_the_paid_route() -> None:
    """Every job before `VIDEO_SUB` is one of these. Absent must not read as subscription."""
    assert bv.route_of(bv.VideoJob()) == bv.ROUTE_API


def test_passed_over_is_parsed_with_its_reasons() -> None:
    job = bv._job(
        {
            "status": "done",
            "finished": True,
            "answeredBy": "api",
            "fellOver": True,
            "passedOver": [{"channel": "web", "why": "no bridge is paired"}, "junk"],
        }
    )
    assert job.fell_over is True
    assert job.passed_over == [{"channel": "web", "why": "no bridge is paired"}]


def test_the_web_fields_are_parsed() -> None:
    job = bv._job(
        {
            "status": "done",
            "finished": True,
            "channel": "web",
            "answeredBy": "web",
            "costUsd": 0,
            "saw": "file",
            "seat": {"surface": "gemini.google.com", "model": "Gemini 4 Neon"},
            "ignored": ["fps", "resolution", 7],
            "offsetSeconds": 122.04,
            "cut": [{"n": 1, "parts": 2, "seconds": 600}],
            "repaired": True,
        }
    )
    assert job.saw == "file"
    assert job.seat["surface"] == "gemini.google.com"
    assert job.ignored == ["fps", "resolution"]
    assert job.offset_seconds == pytest.approx(122.04)
    assert job.cut == [{"n": 1, "parts": 2, "seconds": 600}]
    assert job.repaired is True


# --- 8. a web job's zeros are not measurements ------------------------------------------------


def _done_web_job(**over: Any) -> bv.VideoJob:
    payload: dict[str, Any] = {
        "status": "done",
        "finished": True,
        "channel": "web",
        "answeredBy": "web",
        "costUsd": 0,
        "saw": "file",
        "answer": json.dumps({"summary": "s"}),
        "schemaOk": True,
    }
    payload.update(over)
    return bv._job(payload)


def test_a_web_job_reports_no_ratio_rather_than_a_ratio_of_zero(monkeypatch: Any) -> None:
    """`0 / estimate` is a ratio of zero, which reads as a spectacular saving.

    The same trap as `ratio` being absent: a missing or inapplicable number must not arrive
    downstream as a very good one.
    """
    monkeypatch.setattr(gf, "validate_analysis", lambda _a: None, raising=False)
    out = gf.finish_gateway_job(_FakeGateway(_done_web_job()), _done_web_job(), 0.35)
    assert out["cost_usd"] == 0
    assert out["ratio"] is None
    assert out["route"] == bv.ROUTE_SUBSCRIPTION


def test_absent_usage_on_a_web_job_is_not_zero_tokens() -> None:
    """A chat site reports no usage at all. Our own ratio must decline to answer, not say 0."""
    assert bv.input_token_ratio(_done_web_job()) is None


# --- 9. a schema failure never buys a paid call ------------------------------------------------


class _FakeGateway:
    def __init__(self, job: bv.VideoJob) -> None:
        self._job = job
        self.reads = 0
        self.asks = 0

    def read(self, _video_id: str, wait: int = 0) -> bv.VideoJob:
        self.reads += 1
        return self._job

    def ask(self, **_kw: Any) -> bv.VideoJob:
        self.asks += 1
        return self._job


@pytest.mark.parametrize("shape", ["prose", "json-invalid"])
def test_a_schema_failure_stops_and_does_not_ask_again(shape: str) -> None:
    """Neither shape is retried on `api`. The assertion that matters is `asks == 0`.

    A prose reply is usually a model's refusal arriving as an ordinary answer, and a content
    refusal would refuse on the paid channel too — after charging for it.
    """
    job = _done_web_job(
        schemaOk=False,
        replyShape=shape,
        rawReply="I can't help with that video.",
        answer="I can't help with that video.",
    )
    gateway = _FakeGateway(job)
    with pytest.raises(gf.GeminiFileError) as caught:
        gf.finish_gateway_job(gateway, job, 0.35)
    assert gateway.asks == 0
    assert shape in str(caught.value)
    assert "not retried on the paid channel" in str(caught.value)


def test_a_prose_reply_is_not_reported_as_invalid_json() -> None:
    """Before the parse on purpose: prose is not malformed JSON, and "invalid JSON" would

    throw away `replyShape`, the one field saying what actually happened.
    """
    job = _done_web_job(schemaOk=False, replyShape="prose", answer="Sorry, no.", rawReply="Sorry")
    with pytest.raises(gf.GeminiFileError) as caught:
        gf.finish_gateway_job(_FakeGateway(job), job, 0.35)
    assert "invalid JSON" not in str(caught.value)


def test_schema_ok_true_is_never_final() -> None:
    assert bv.schema_failure_is_final(_done_web_job()) is False
    #: Absent, not false: a job that reports nothing about its schema has not failed one.
    assert bv.schema_failure_is_final(bv.VideoJob(status="done", finished=True)) is False


# --- 10. our deadline sits above bloomwinnow's own stop -----------------------------------------


def test_our_deadlines_outlast_bloomwinnows_job_stop() -> None:
    """They stop a job at 45 minutes and say why. Giving up first discards the reason.

    This was 2700 s — the same instant as their stop — so the two raced, and a run that lost
    the race recorded our uninformative timeout instead of their typed answer.
    """
    assert gf.GATEWAY_TOTAL_SECONDS > gf.BLOOMWINNOW_JOB_STOP_SECONDS
    assert bv.POLL_DEADLINE_SECONDS > gf.BLOOMWINNOW_JOB_STOP_SECONDS


# --- 11. the signed URL is never written down ----------------------------------------------------


def test_the_signed_url_is_never_logged(caplog: Any, tmp_path: Path) -> None:
    """Asserted on the log records, not by reading the code for a `log.info` that omits it."""
    media = tmp_path / "v.mp4"
    media.write_bytes(b"\x00" * 2048)
    secret = "https://storage.googleapis.com/b/o/v.mp4?X-Goog-Signature=deadbeefcafe"

    class _Storage:
        def upload_file(self, *_a: Any, **_k: Any) -> None:
            return None

        def signed_url(self, _path: str, hours: int = 6) -> str:
            assert hours >= 6, "six hours, against the contract's one-hour minimum"
            return secret

    with caplog.at_level("DEBUG"):
        _path, url, _ct = gf.upload_for_gateway(media, _Storage(), "vid", "run")

    assert url == secret
    written = " ".join(record.getMessage() for record in caplog.records)
    assert "X-Goog-Signature" not in written
    assert secret not in written
    #: The host is what bloomwinnow logs and what we log: enough to debug, useless as a token.
    assert "gateway-media/vid/run.mp4" in written


# --- 5. the backstop exists and cannot cause the spend it prevents --------------------------------


def test_the_lifecycle_rule_matches_only_the_handoff_prefix() -> None:
    config = json.loads((REPO / "storage.lifecycle.json").read_text())
    rules = config["lifecycle"]["rule"]
    assert len(rules) == 1
    condition = rules[0]["condition"]
    assert rules[0]["action"] == {"type": "Delete"}
    assert condition["matchesPrefix"] == [f"{gf.GATEWAY_PREFIX}/"]
    #: Must outlive the signed URL. A backstop that deleted the object while a live link
    #: still pointed at it would cause a `bad_file` refusal, which falls over to the paid
    #: channel — the backstop would be buying the call it exists to avoid.
    assert condition["age"] * 24 > 6


def test_the_handoff_prefix_is_denied_in_the_storage_rules() -> None:
    """Explicit, though the catch-all already denies it: this prefix's URL is a bearer token."""
    rules = (REPO / "storage.rules").read_text()
    assert f"match /{gf.GATEWAY_PREFIX}/{{videoId}}/{{file}}" in rules


# === Step C additions: contact sheets, `cli`, and the transcript ==============================


def test_a_program_seat_is_the_subscription_route_not_a_paid_call() -> None:
    """`answeredBy` gained a third value. Mapping only `web` books a free answer as paid.

    That is the expensive direction of this mistake: it makes the route look like it is not
    working and invites turning it off.
    """
    assert bv.route_of(bv.VideoJob(answered_by=bv.ANSWERED_BY_CLI)) == bv.ROUTE_SUBSCRIPTION
    assert bv.route_of(bv.VideoJob(answered_by="cli", way="frames")) == bv.ROUTE_SUBSCRIPTION


def test_the_way_is_not_a_route_change() -> None:
    """Moving from the file way to frames is not a fallover, and bloomwinnow says so in our

    own terms: `fellOver` is true "only when the paid `api` answered ... since vid2lang's
    route field is subscription vs api".
    """
    for way in (bv.WAY_FILE, bv.WAY_FRAMES):
        assert bv.route_of(bv.VideoJob(answered_by="web", way=way)) == bv.ROUTE_SUBSCRIPTION


def test_the_contact_sheet_fields_are_parsed() -> None:
    job = bv._job(
        {
            "status": "done",
            "finished": True,
            "answeredBy": "cli",
            "way": "frames",
            "saw": "frames",
            "fps": 0.5,
            "frames": 300,
            "sheets": 6,
            "heard": False,
            "placedPassedOver": [{"seat": "chatgpt.com", "why": "no images"}, 3],
        }
    )
    assert (job.way, job.saw, job.fps, job.frames, job.sheets) == ("frames", "frames", 0.5, 300, 6)
    assert job.heard is False
    assert job.placed_passed_over == [{"seat": "chatgpt.com", "why": "no images"}]


def test_heard_false_is_kept_apart_from_heard_absent() -> None:
    """False is the normal state for a frames seat; absent means the job never said.

    Collapsing them would make "the seat had no idea what was said" indistinguishable from
    "we did not ask", which is the difference between a caveat and a gap.
    """
    assert bv._job({"heard": False}).heard is False
    assert bv._job({}).heard is None


# --- the transcript -----------------------------------------------------------------------

_SEGMENTS = {
    "segments": [
        {"start_seconds": 10.0, "end_seconds": 12.5, "text": "before the window"},
        {"start_seconds": 68.0, "end_seconds": 71.0, "text": "straddling the start"},
        {"start_seconds": 80.0, "end_seconds": 82.0, "text": "inside"},
        {"start_seconds": 99.0, "end_seconds": 104.0, "text": "straddling the end"},
        {"start_seconds": 200.0, "end_seconds": 202.0, "text": "after the window"},
        {"start_seconds": 85.0, "end_seconds": 86.0, "text": "   "},
        {"start_seconds": None, "end_seconds": 90.0, "text": "no start"},
    ]
}


def test_the_windows_lines_include_the_ones_that_straddle_its_edges() -> None:
    """Overlap, not containment: a line that straddles an edge was partly spoken inside.

    Dropping it would lose the sentence the window opens on, which is usually the one that
    says what is happening.
    """
    lines = bv.transcript_lines(_SEGMENTS, start=70, end=100)
    assert [line["text"] for line in lines] == [
        "straddling the start",
        "inside",
        "straddling the end",
    ]


def test_times_are_the_originals_not_the_clips() -> None:
    """Every consumer is told the answer's times are the original video's, so these must be.

    Clip-relative times would be wrong in a way no schema would catch.
    """
    lines = bv.transcript_lines(_SEGMENTS, start=70, end=100)
    assert lines[0]["start"] == 68.0
    assert lines[-1]["end"] == 104.0


def test_an_empty_or_missing_transcript_is_a_legitimate_answer() -> None:
    assert bv.transcript_lines(None) == []
    assert bv.transcript_lines({}) == []
    assert bv.transcript_lines({"segments": []}) == []


def test_the_transcript_is_trimmed_to_the_contract_limit_in_whole_lines() -> None:
    """Our transcripts pass 200 KB on a long video, so this is a normal path.

    Whole lines, from the end: a truncated line would hand the seat a sentence stopping
    mid-word, which reads as speech that trailed off rather than as a trim.
    """
    big = {
        "segments": [
            {"start_seconds": float(i), "end_seconds": float(i) + 1, "text": "x" * 500}
            for i in range(2000)
        ]
    }
    lines = bv.transcript_lines(big)
    assert 0 < len(lines) < 2000
    assert len(json.dumps(lines, separators=(",", ":")).encode()) <= bv.TRANSCRIPT_MAX_BYTES
    assert all(line["text"] == "x" * 500 for line in lines), "a line was cut, not dropped"


def test_the_transcript_is_sent_only_with_a_web_channel() -> None:
    """§15.20 REFUSES a transcript on an ask with no web channel: the paid call hears for

    itself. Sending it anyway would turn every paid-only ask into a 400.
    """
    client = bv.BloomwinnowVideo("k")
    lines = [{"start": 1.0, "end": 2.0, "text": "hello"}]

    paid = client._body(
        "p", bv.video_object("https://x/v.mp4"), "rq", cap_usd=1.0, transcript=lines
    )
    assert "transcript" not in paid["video"]

    both = client._body(
        "p",
        bv.video_object("https://x/v.mp4"),
        "rq",
        cap_usd=1.0,
        channel=[bv.CHANNEL_WEB, bv.CHANNEL_API],
        transcript=lines,
    )
    assert both["video"]["transcript"] == lines


def test_accept_is_never_sent() -> None:
    """Left out means both ways, which is what the owner chose; and §15.20 refuses `accept` on

    an ask whose channel has no `web`, so there is no shape in which sending it helps.
    """
    client = bv.BloomwinnowVideo("k")
    body = client._body(
        "p",
        bv.video_object("https://x/v.mp4"),
        "rq",
        cap_usd=1.0,
        channel=[bv.CHANNEL_WEB, bv.CHANNEL_API],
        transcript=[{"start": 1.0, "end": 2.0, "text": "hi"}],
    )
    assert "accept" not in body


def test_an_empty_line_list_is_not_sent_as_an_empty_transcript() -> None:
    client = bv.BloomwinnowVideo("k")
    body = client._body(
        "p",
        bv.video_object("https://x/v.mp4"),
        "rq",
        cap_usd=1.0,
        channel=[bv.CHANNEL_WEB],
        transcript=[],
    )
    assert "transcript" not in body["video"]


def test_the_eyes_result_can_say_what_it_was_made_from() -> None:
    """Two readings of a window are not interchangeable: agentic video and ten tiled JPEGs."""
    from vid2lang_worker.eyes import WindowResult

    blank = WindowResult(shots=[], usage=None, started_at=0.0, ended_at=1.0)  # type: ignore[arg-type]
    assert (blank.saw, blank.way, blank.fps, blank.heard) == (None, None, None, None)
    made = WindowResult(
        shots=[],
        usage=None,
        started_at=0.0,
        ended_at=1.0,  # type: ignore[arg-type]
        saw="frames",
        way="frames",
        fps=0.5,
        heard=False,
    )
    assert (made.saw, made.way, made.fps, made.heard) == ("frames", "frames", 0.5, False)


# === eyes on-sub: the plumbing and the provenance ============================================


class _EyesGateway:
    """A gateway that answers one window, recording what it was asked."""

    def __init__(self, answer: str | None = None, **job_fields: Any) -> None:
        payload: dict[str, Any] = {
            "status": "done",
            "finished": True,
            "answer": answer
            or json.dumps({"shots": [{"start": 0, "end": 5, "visible": "a chair"}]}),
            "schemaOk": True,
        }
        payload.update(job_fields)
        self.job = bv._job(payload)
        self.asked: list[dict[str, Any]] = []

    def ask(self, **kw: Any) -> bv.VideoJob:
        self.asked.append(kw)
        return self.job

    def read(self, _video_id: str, wait: int = 0) -> bv.VideoJob:
        return self.job


def _window(gateway: Any, channel: list[str] | None) -> Any:
    from vid2lang_worker import eyes as eyes_module

    return eyes_module.analyze_window(
        "key",
        "https://storage.googleapis.com/b/o/v.mp4",
        70.0,
        100.0,
        "system",
        "window {start}-{end}",
        {"type": "object"},
        gateway=gateway,
        channel=channel,
    )


def test_eyes_sends_no_channel_when_the_switch_is_off() -> None:
    """The control. Off, an eyes ask must be byte-for-byte the paid ask it was."""
    gateway = _EyesGateway()
    _window(gateway, None)
    assert gateway.asked[0]["channel"] is None


def test_eyes_sends_the_channel_list_never_web_alone() -> None:
    """A `web`-only eyes ask would be REFUSED: §15.20 refuses `resolution` and

    `processing: agentic` on one, and an eyes window sends both. Only the list form makes
    them `ignored` instead.
    """
    gateway = _EyesGateway()
    _window(gateway, [bv.CHANNEL_WEB, bv.CHANNEL_API])
    sent = gateway.asked[0]
    assert sent["channel"] == ["web", "api"]
    assert sent["video"]["processing"] == "agentic"
    assert sent["video"]["resolution"] == "low"
    assert bv.CHANNEL_API in sent["channel"], "agentic+resolution need the api leg to be legal"


def test_a_window_records_what_it_was_made_from() -> None:
    gateway = _EyesGateway(answeredBy="web", saw="frames", way="frames", fps=0.5, heard=False)
    result = _window(gateway, [bv.CHANNEL_WEB, bv.CHANNEL_API])
    assert (result.saw, result.way, result.fps, result.heard) == ("frames", "frames", 0.5, False)


def test_a_paid_window_says_nothing_rather_than_claiming_video() -> None:
    """Absent is not "video". A reader must not take silence for a watched video."""
    result = _window(_EyesGateway(), None)
    assert (result.saw, result.way, result.fps, result.heard) == (None, None, None, None)


def test_the_provenance_is_attached_to_the_gateway_result_only() -> None:
    """`_shots_from` is shared with the direct Gemini path, so giving it these fields would

    make the direct path look as though it had reported them. This caught the same mistake
    once already, with `gateway_fallback`.
    """
    from vid2lang_worker import eyes as eyes_module

    source = Path(eyes_module.__file__).read_text()
    helper = source[source.index("def _shots_from(") :]
    helper = helper[: helper.index("\ndef ", 1)]
    for field_name in ("saw=", "way=", "heard="):
        assert field_name not in helper, f"_shots_from must not set {field_name}"


def test_run_hands_back_one_entry_per_window_with_absences_kept(monkeypatch: Any) -> None:
    """One per window, not one per run: a seat can answer the first windows and fall over to

    the paid call for the rest, and a single label would then be wrong for part of the run.
    And an absent `saw` must stay absent — reported as "video" it would claim a watched
    video for a window that said nothing.
    """
    from vid2lang_worker import eyes as eyes_module

    calls = iter(
        [
            eyes_module.WindowResult(
                shots=[{"start": 0.0, "end": 1.0, "visible": "a"}],
                usage=eyes_module.Usage(),
                started_at=0.0,
                ended_at=1.0,
                saw="frames",
                way="frames",
                fps=0.5,
                heard=False,
            ),
            eyes_module.WindowResult(
                shots=[{"start": 0.0, "end": 1.0, "visible": "b"}],
                usage=eyes_module.Usage(),
                started_at=0.0,
                ended_at=1.0,
            ),
        ]
    )
    monkeypatch.setattr(eyes_module, "analyze_window", lambda *a, **k: next(calls))
    monkeypatch.setattr(eyes_module, "windows", lambda _d: [(0.0, 300.0), (300.0, 600.0)])

    seen: list[list[dict[str, Any]]] = []
    eyes_module.run("key", "https://x/v.mp4", 600.0, None, on_made_from=seen.append)

    assert len(seen) == 1, "called once, at the end, not once per window"
    entries = seen[0]
    assert len(entries) == 2
    assert entries[0]["saw"] == "frames" and entries[0]["heard"] is False
    assert entries[1]["saw"] is None, 'a window that said nothing must not read as "video"'
    assert [e["start"] for e in entries] == [0.0, 300.0]


def test_the_eyes_task_writes_the_provenance_to_firestore() -> None:
    """In Firestore, not only in the log — the same reason `gatewayFallback` is written there.

    A report or an API answer that assert motion need to be able to say what the
    assertion rests on, and a figure that exists only in Cloud Logging cannot be cited.
    """
    source = (REPO / "worker" / "src" / "vid2lang_worker" / "tasks.py").read_text()
    call = source[source.index("eyes_module.run(") :]
    call = call[: call.index("\n        )") + 10]
    assert "on_made_from=" in call, "the eyes task must collect the provenance"
    assert "eyesMadeFrom" in call, "and write it under the name the shared type declares"

    shared = (REPO / "packages" / "shared" / "src" / "types" / "firestore.ts").read_text()
    assert "eyesMadeFrom?:" in shared


# === `searched`: three states, and none of them collapse ====================================


def test_searched_keeps_null_apart_from_false() -> None:
    """The whole point of the field. `null` means the seat said nothing about its tools;

    `false` means it listed tools and none was a search. Folding one into the other asserts
    "this seat did not search" about every seat that never says what it did -- the same
    mistake as reading an absent `saw` as "video".
    """
    said_yes = bv._job({"status": "done", "searched": True})
    said_no = bv._job({"status": "done", "searched": False})
    said_nothing = bv._job({"status": "done"})

    assert said_yes.searched is True
    assert said_no.searched is False
    assert said_nothing.searched is None
    assert said_no.searched is not None, "false must not read as silence"
    assert said_nothing.searched is not False, "silence must not read as a denial"


def test_a_non_boolean_searched_is_silence_not_truth() -> None:
    """A string "false" is truthy in Python. Read loosely it would report a seat that denied

    searching as one that searched.
    """
    assert bv._job({"status": "done", "searched": "false"}).searched is None
    assert bv._job({"status": "done", "searched": 1}).searched is None


def test_seat_tools_are_kept_verbatim_and_an_empty_list_stays_empty() -> None:
    """`searched` is our reading of `seat.tools`; the raw list is what a wrong reading is

    checked against. An empty list is not None -- it is the evidence that distinguishes
    `searched: false` from `searched: null`.
    """
    assert bv._job({"status": "done", "seat": {"tools": ["web_search"]}}).tools == ["web_search"]
    assert bv._job({"status": "done", "seat": {"tools": []}}).tools == []
    assert bv._job({"status": "done", "seat": {}}).tools is None
    assert bv._job({"status": "done"}).tools is None


def test_a_window_records_whether_the_seat_searched() -> None:
    gateway = _EyesGateway(answeredBy="web", saw="frames", searched=True)
    assert _window(gateway, [bv.CHANNEL_WEB, bv.CHANNEL_API]).searched is True


def test_a_paid_window_reports_silence_about_searching() -> None:
    """The paid call has no tools to report, and must not read as "did not search"."""
    assert _window(_EyesGateway(), None).searched is None


def test_the_provenance_carries_searched() -> None:
    shared = (REPO / "packages" / "shared" / "src" / "types" / "firestore.ts").read_text()
    assert "searched?: boolean | null;" in shared

    source = (REPO / "worker" / "src" / "vid2lang_worker" / "eyes.py").read_text()
    entry = source[source.index('"saw": result.saw,') :]
    entry = entry[: entry.index("}")]
    assert '"searched": result.searched,' in entry


def test_offset_exact_is_read_and_keeps_null_apart_from_false() -> None:
    """Missing from the client entirely until the first answered turn, when it could not be

    reported -- and an absence in our read would have looked like an absence in bloomwinnow's
    answer. A consumer adding `offsetSeconds` to a seat's times needs to know whether that
    offset is the real cut point.
    """
    assert bv._job({"status": "done", "offsetExact": True}).offset_exact is True
    assert bv._job({"status": "done", "offsetExact": False}).offset_exact is False
    assert bv._job({"status": "done"}).offset_exact is None, "told nothing is not told false"
    assert bv._job({"status": "done", "offsetExact": "true"}).offset_exact is None


# === (b): eyes routed onto a subscription seat ==============================================


def _eyes_task_source() -> str:
    """The body of `run_agentic_eyes_task`.

    Sliced to the end of the file when nothing follows it -- it is currently the last function
    in `tasks.py`, and `index("\ndef ", 1)` raised on every one of these tests until this
    helper existed.
    """
    source = (REPO / "worker" / "src" / "vid2lang_worker" / "tasks.py").read_text()
    body = source[source.index("def run_agentic_eyes_task") :]
    following = body.find("\ndef ", 1)
    return body if following == -1 else body[:following]


def test_the_eyes_task_asks_for_a_file_only_when_the_switch_is_on() -> None:
    """Both gates, as on Arm A-prime: the switch is the owner's decision, the size gate is

    arithmetic about this file. Without the switch check eyes would download and upload a video
    on every run, for a channel nobody turned on.
    """
    task = _eyes_task_source()

    assert "video_sub_enabled(db)" in task, "the switch must gate the download"
    assert "upload_for_gateway(" in task
    assert "eyes_channel_for_window(" in task, "and the channel must reach eyes.run"
    #: **`web_route_reason` is NOT asserted here any more, and that is the point.** This file
    #: used to check `"web_route_reason(" in task`, which passed for months while both call
    #: sites named the wrong module -- `gemini_file_module.web_route_reason` does not exist,
    #: the function lives in `bloomwinnow_video`. A substring of the source says the text is
    #: there, never that the name resolves. The real check is
    #: `test_the_size_gate_resolves_on_the_module_that_defines_it` below.
    assert "bloomwinnow_video.web_route_reason(" in task, "named on the module that has it"


def test_the_eyes_task_never_reads_the_owners_cookie_jar() -> None:
    """Arm A-prime passes `cookies_from_browser` because an age-gated video is unreachable

    without it and that run arrived by being refused. For eyes a download failure costs only
    the paid path we already have, so cookies would buy a SAVING rather than a capability --
    not a good enough reason to read the owner's browser.
    """
    task = _eyes_task_source()
    download = task[task.index("gemini_file_module.download(") :]
    download = download[: download.index(")") + 1]
    assert "cookies_from_browser" not in download


def test_a_failed_download_falls_back_to_the_url_ask_rather_than_failing_the_run() -> None:
    """yt-dlp 403s on this project intermittently -- twice today. The URL ask is what eyes did

    before (b) existed, so a download failure must cost the saving and nothing else.
    """
    task = _eyes_task_source()
    handler = task[task.index("except Exception as error:") :]
    handler = handler[: handler.index("\n    try:\n")]
    assert "eyes_uri = str(url)" in handler, "it must go back to the URL"
    assert "eyes_channel = None" in handler, "and stop claiming a seat may answer"
    assert "raise" not in handler, "a download failure must not fail the run"


class _FakeStorage:
    def __init__(self, fails: bool = False) -> None:
        self.deleted: list[str] = []
        self.fails = fails

    def delete(self, path: str) -> None:
        if self.fails:
            raise RuntimeError("permission denied")
        self.deleted.append(path)


def test_the_handoff_cleanup_actually_deletes() -> None:
    """Behavioural, not structural, and that distinction is the point.

    The structural version asserted `"delete(eyes_object)" in cleanup`, which a mutation
    turning `if eyes_object is not None:` into `if False:` left green -- the delete was
    unreachable and the text was still in the file. Calling the function is the only way to
    tell reachable from present.
    """
    from vid2lang_worker.tasks import delete_handoff_object

    storage = _FakeStorage()
    assert delete_handoff_object(storage, "gateway-media/v/r.mp4") is True
    assert storage.deleted == ["gateway-media/v/r.mp4"]


def test_the_cleanup_tolerates_nothing_to_delete() -> None:
    """The upload may never have happened -- a failed download leaves `eyes_object` None."""
    from vid2lang_worker.tasks import delete_handoff_object

    storage = _FakeStorage()
    assert delete_handoff_object(storage, None) is False
    assert storage.deleted == []


def test_a_failed_delete_is_reported_and_does_not_raise(caplog: Any) -> None:
    """A leaked object is a working signed link to private media until the signature lapses,

    so it must be visible. But the run's answer is already in hand, and failing the run over
    cleanup would throw away work that succeeded.
    """
    from vid2lang_worker.tasks import delete_handoff_object

    with caplog.at_level(logging.ERROR):
        assert delete_handoff_object(_FakeStorage(fails=True), "gateway-media/v/r.mp4") is False
    assert any("could not delete" in r.message for r in caplog.records)


def test_the_cleanup_runs_after_every_window_and_not_inside_the_callback() -> None:
    """`eyes_module.run` returns only when every window is terminal, so the delete belongs

    after it; deleting between windows would break the later ones. Still structural, because
    placement is what is being checked -- but the delete ITSELF is now covered behaviourally
    above, so this only has to hold where it sits.
    """
    task = _eyes_task_source()
    assert "finally:" in task
    cleanup = task[task.index("    finally:") :]
    assert "delete_handoff_object(storage_for(config), eyes_object)" in cleanup
    made_from = task[task.index("on_made_from=") : task.index("    except eyes_module.EyesHeld")]
    assert "delete" not in made_from, "the delete must not sit in the per-window callback"


def test_both_arms_share_one_cleanup() -> None:
    """Arm A-prime had the same block inline. Two copies of "delete the handoff object, log the

    failure, never raise" is two places for it to drift.
    """
    source = (REPO / "worker" / "src" / "vid2lang_worker" / "tasks.py").read_text()
    assert source.count("def delete_handoff_object(") == 1
    assert source.count("delete_handoff_object(storage_for(config)") == 2


def test_a_run_records_whether_the_seats_were_offered_the_windows() -> None:
    """ "every `saw` is null" means two different things -- a seat declined, or the seats were

    never asked -- and they want different responses.
    """
    source = (REPO / "worker" / "src" / "vid2lang_worker" / "tasks.py").read_text()
    assert '"eyesChannelOffered": eyes_channel is not None,' in source
    shared = (REPO / "packages" / "shared" / "src" / "types" / "firestore.ts").read_text()
    assert "eyesChannelOffered?: boolean;" in shared


# === a keyframe-early clip: entries must stay inside the window somebody asked about ========


def _shots(payload: dict[str, Any], start: float, end: float, **job_fields: Any) -> Any:
    """One window through the gateway, with the job fields that describe the clip."""
    gateway = _EyesGateway(answer=json.dumps(payload), **job_fields)
    return _window(gateway, [bv.CHANNEL_WEB, bv.CHANNEL_API]), gateway


def test_a_keyframe_early_clip_does_not_move_the_base_zero_is_the_asked_start() -> None:
    """Three antigravity answers (2026-12-18) timed everything from the ASKED start.

    We ask for "seconds 70 to 100" and say times are "measured from the start of that span".
    §15.20 cuts on a keyframe, so the seat may be handed a clip beginning at 68 s. This test
    used to say a relative 0 is then 68 s. Measured, it is 70: a green bar on a clip that shows
    it from 8 s to 14 s, asked as 4-22, was timed 4 and 10; and on Chaplin the model's last
    shot ends at 30, which only lands on the window's end (100.0) from 70, not from 68.68.
    The clip's real start is still recorded, as provenance.
    """
    payload = {"shots": [{"start": 2.0, "end": 12.0, "visible": "a hand moves"}]}
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)

    assert result.shots[0]["start"] == 72.0, "relative 2 s is 2 s after the asked start"
    assert result.shots[0]["end"] == 82.0
    assert result.clip_offset == 68.0, "recorded, not used"


def test_an_inexact_offset_is_not_trusted_as_a_base() -> None:
    """A rounded offset would move every timestamp in the window by an unknown amount. The

    requested start is at least wrong by a bounded, knowable keyframe interval.
    """
    payload = {"shots": [{"start": 2.0, "end": 12.0, "visible": "a hand moves"}]}
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=False)
    assert result.clip_offset is None
    assert result.shots[0]["start"] == 72.0, "based on the requested start, not a rounded offset"


def test_an_entry_wholly_before_the_window_is_dropped() -> None:
    """An answer can still put entries before the window (negative times). Those must never

    reach a report or an API answer as a motion claim about the window.
    """
    payload = {
        "shots": [
            {"start": -3.0, "end": -1.0, "visible": "before the window"},
            {"start": 2.0, "end": 12.0, "visible": "inside the window"},
        ]
    }
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert [s["visible"] for s in result.shots] == ["inside the window"]
    assert result.dropped_outside == 1


def test_an_entry_straddling_the_start_is_clipped_and_says_so() -> None:
    payload = {"shots": [{"start": -2.0, "end": 12.0, "visible": "straddles the start"}]}
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert result.shots[0]["start"] == 70.0, "clipped to the window"
    assert result.shots[0]["end"] == 82.0
    assert result.clipped == 1
    assert result.dropped_outside == 0


def test_clipping_that_leaves_nothing_counts_as_a_drop_not_a_clip() -> None:
    """An entry overlapping the window by a tenth of a second is not a motion claim about the

    window. Counting it as "clipped" would say we kept something we did not.
    """
    #: Long enough to pass the pre-existing "an entry under 0.2 s is not an entry" filter --
    #: 1.05 s relative -- so that what drops it is the CLIPPING and not the length rule. The
    #: first version of this test used a 0.15 s entry and was really testing the old filter.
    payload = {
        "shots": [
            {"start": -1.0, "end": 0.05, "visible": "barely overlaps"},
            {"start": 3.0, "end": 13.0, "visible": "real"},
        ]
    }
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert [s["visible"] for s in result.shots] == ["real"]
    assert result.dropped_outside == 1
    assert result.clipped == 0, "nothing survived clipping, so nothing was clipped"


def test_the_direct_path_is_unchanged_by_any_of_this() -> None:
    """The control. With no clip offset the behaviour is exactly what it was: relative times

    measured from the requested start.
    """
    payload = {"shots": [{"start": 2.0, "end": 12.0, "visible": "a hand moves"}]}
    result, _ = _shots(payload, 70.0, 100.0)
    assert result.clip_offset is None
    assert result.clipped == 0 and result.dropped_outside == 0
    assert result.shots[0]["start"] == 72.0 and result.shots[0]["end"] == 82.0


def test_the_provenance_records_what_had_to_be_corrected() -> None:
    source = (REPO / "worker" / "src" / "vid2lang_worker" / "eyes.py").read_text()
    entry = source[source.index('"saw": result.saw,') :]
    entry = entry[: entry.index("}")]
    for field_name in ('"clipOffset"', '"clipped"', '"droppedOutside"'):
        assert field_name in entry, f"{field_name} must reach eyesMadeFrom"


def test_an_offset_after_the_requested_start_changes_nothing() -> None:
    """The clip's start is not the base at all, so one on either side of the asked start moves
    nothing: 68 and 75 give the same times as no offset."""
    payload = {"shots": [{"start": 2.0, "end": 12.0, "visible": "a hand moves"}]}
    for offset in (68.0, 75.0):
        result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=offset, offsetExact=True)
        assert result.shots[0]["start"] == 72.0, offset
        assert result.shots[0]["end"] == 82.0


def test_an_entry_past_the_asked_span_is_dropped_not_kept_for_the_clips_extra_seconds() -> None:
    """A keyframe-early clip is LONGER than the window, but the answer's seconds are counted from
    the asked start, so an entry 31 s in is at 101 s -- outside the window asked about. It was
    once kept, on the reading that zero was the clip's first frame (a clip that began at 68
    ran to 100, so 31 s in was 99 s). Under the measured reading it is outside, and counted.
    """
    payload = {
        "shots": [
            {"start": 3.0, "end": 13.0, "visible": "early"},
            {"start": 31.0, "end": 31.6, "visible": "near the end"},
        ]
    }
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert [s["visible"] for s in result.shots] == ["early"]
    assert result.dropped_outside == 1


def test_an_entry_after_the_window_end_is_dropped_and_counted() -> None:
    """The third case, and it found a real gap.

    A clamp to the clip's span used to pull BOTH figures of a 40-50 s answer about a 32 s clip
    down to 32, after which the length rule dropped it with nothing recorded. The entry was
    excluded -- which was right -- but it vanished with no trace, and the whole point of the
    counts is that an entry outside the window never disappears silently.
    """
    payload = {
        "shots": [
            {"start": 3.0, "end": 13.0, "visible": "inside"},
            {"start": 40.0, "end": 50.0, "visible": "past the clip's end"},
        ]
    }
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert [s["visible"] for s in result.shots] == ["inside"]
    assert result.dropped_outside == 1, "excluded AND counted, not silently clamped away"


def test_an_entry_straddling_the_end_is_clipped_and_counted() -> None:
    """The other edge. Clipped to the window's end, and recorded as clipped -- under the old

    span clamp its end was pulled to exactly `end`, so `absolute_end > end` was false and the
    clip went uncounted.
    """
    payload = {"shots": [{"start": 25.0, "end": 40.0, "visible": "straddles the end"}]}
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert result.shots[0]["start"] == 95.0
    assert result.shots[0]["end"] == 100.0, "held to the window"
    assert result.clipped == 1
    assert result.dropped_outside == 0


def test_a_short_entry_is_not_counted_as_outside_the_window() -> None:
    """Two different rules, and conflating them would make `droppedOutside` unreadable: a

    sub-0.2 s entry is too short to be an entry, which says nothing about where it sits.
    """
    payload = {
        "shots": [
            {"start": 3.0, "end": 3.1, "visible": "too short"},
            {"start": 5.0, "end": 15.0, "visible": "real"},
        ]
    }
    result, _ = _shots(payload, 70.0, 100.0, offsetSeconds=68.0, offsetExact=True)
    assert [s["visible"] for s in result.shots] == ["real"]
    assert result.dropped_outside == 0, "short is not outside"
    assert result.clipped == 0


# === the switch, re-read per window ========================================================
#
# A switch that cannot stop a job already running is not a kill switch. Eyes read `videoSub`
# once, before the first window, so a job past that read kept offering windows to seats for its
# whole life -- and a 1800 s video is six windows.


class _Switch:
    """A `config/bloomwinnow` whose answer can change between reads, or fail."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.reads = 0

    def document(self, _path: str) -> Any:
        return self

    def get(self) -> Any:
        answer = self.answers[min(self.reads, len(self.answers) - 1)]
        self.reads += 1
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(exists=True, to_dict=lambda: answer)


ON = {"video": True, "videoSub": True}
OFF = {"video": True, "videoSub": False}


def test_a_job_with_no_file_is_never_offered_a_channel() -> None:
    """Turning the switch on mid-job cannot help a job that never uploaded anything: it is

    asking Gemini about a YouTube URL directly, and returning a channel would offer a seat a
    file that does not exist.
    """
    from vid2lang_worker.tasks import eyes_channel_for_window

    switch = _Switch(ON)
    assert eyes_channel_for_window(switch, has_file=False) is None
    assert switch.reads == 0, "it must not even read the switch"


def test_the_switch_going_off_moves_the_remaining_windows_to_api() -> None:
    """The first condition. Window one is offered the seats; the switch goes off;

    every window after it takes the paid leg -- with the file we already uploaded, which is
    cheaper than re-downloading and the only route left.
    """
    from vid2lang_worker.tasks import eyes_channel_for_window

    switch = _Switch(ON, OFF)
    first = eyes_channel_for_window(switch, has_file=True)
    second = eyes_channel_for_window(switch, has_file=True)

    assert first == [bv.CHANNEL_WEB, bv.CHANNEL_API]
    assert second == [bv.CHANNEL_API], "the seats are no longer on offer"


def test_a_failed_read_falls_to_api_and_never_keeps_web() -> None:
    """The second condition, and the direction is the whole point: not reaching

    Firestore must leave paid traffic where it is, never move it onto -- or keep it on -- a seat
    whose state we could not check.
    """
    from vid2lang_worker.tasks import eyes_channel_for_window

    switch = _Switch(ON, RuntimeError("deadline exceeded"))
    assert eyes_channel_for_window(switch, has_file=True) == [bv.CHANNEL_WEB, bv.CHANNEL_API]
    assert eyes_channel_for_window(switch, has_file=True) == [bv.CHANNEL_API]


def test_a_failed_read_does_not_end_a_part_done_run() -> None:
    """Four windows of work may already be in hand. Raising here would throw them away over a

    blip in a switch read.
    """
    from vid2lang_worker.tasks import eyes_channel_for_window

    eyes_channel_for_window(_Switch(RuntimeError("boom")), has_file=True)  # must not raise


def test_eyes_calls_the_provider_once_per_window_not_once_per_run() -> None:
    """Behavioural, because a provider that is correct and called once is no kill switch at all.

    Three windows, and the switch goes off after the first.
    """
    calls: list[int] = []

    def channel() -> list[str] | None:
        calls.append(1)
        return [bv.CHANNEL_WEB, bv.CHANNEL_API] if len(calls) == 1 else [bv.CHANNEL_API]

    gateway = _EyesGateway()
    shots, _usage, _paid = eyes_module.run(
        "key", "https://example.test/v.mp4", 900.0, None, gateway=gateway, channel=channel
    )
    assert len(calls) == len(eyes_module.windows(900.0)) >= 3, calls


def test_each_window_records_the_channel_it_was_offered() -> None:
    """This has to be visible per window, and it was not: the only

    record was a job-level `eyesChannelOffered` boolean, which cannot express "the first windows
    went to seats and the rest to the paid leg". A run really can be half and half now.
    """
    calls: list[int] = []

    def channel() -> list[str] | None:
        calls.append(1)
        return [bv.CHANNEL_WEB, bv.CHANNEL_API] if len(calls) == 1 else [bv.CHANNEL_API]

    recorded: list[list[dict[str, Any]]] = []
    eyes_module.run(
        "key",
        "https://example.test/v.mp4",
        900.0,
        None,
        gateway=_EyesGateway(),
        channel=channel,
        on_made_from=recorded.append,
    )
    windows = recorded[-1]
    assert windows[0]["channel"] == [bv.CHANNEL_WEB, bv.CHANNEL_API]
    assert all(w["channel"] == [bv.CHANNEL_API] for w in windows[1:])


def test_a_direct_run_records_no_channel_rather_than_an_empty_list() -> None:
    """`None` means "never offered". An empty list would read as "offered nothing", which is a

    different claim and not one we can make.
    """
    recorded: list[list[dict[str, Any]]] = []
    eyes_module.run(
        "key",
        "https://example.test/v.mp4",
        900.0,
        None,
        gateway=_EyesGateway(),
        channel=None,
        on_made_from=recorded.append,
    )
    assert all(w["channel"] is None for w in recorded[-1])


def test_the_size_gate_resolves_on_the_module_that_defines_it() -> None:
    """**The bug a substring test cannot see.** Both `tasks.py` call sites read

    `gemini_file_module.web_route_reason(...)`, and that attribute does not exist -- the
    function is defined in `bloomwinnow_video`. Every call raised `AttributeError`.

    The consequences differed by arm, and neither was a visible failure of the thing that broke:

    * **Eyes** catches `Exception` around the download-and-upload block, so the error was
      swallowed, logged as "could not make a file", and the window fell to the **paid** channel.
      Step C (b) could never have taken the web route; `videoSub` being on changed nothing
      except the log line.
    * **Arm A-prime** has no such handler -- its `try` catches only `GeminiFileHeld` -- so the
      error propagated and **failed the whole task**.

    Both only fire when `videoSub` is on, which is why months of green tests and live runs never
    showed it. This test calls the attribute the way the task does.
    """
    from vid2lang_worker import bloomwinnow_video as bv
    from vid2lang_worker import gemini_file as gf

    assert hasattr(bv, "web_route_reason"), "the gate lives here"
    assert not hasattr(gf, "web_route_reason"), (
        "if this ever becomes true, the old call sites would start working by accident and "
        "this test would stop meaning anything -- re-point it rather than deleting it"
    )
    assert bv.web_route_reason(1024, 30.0) == (True, "")


def test_both_arms_take_the_web_route_when_the_file_fits() -> None:
    """End of the seam: with the switch on and a file inside the limits, both arms must offer

    `["web", "api"]`. Under the broken attribute, eyes offered `["api"]` and A-prime raised.
    """
    from vid2lang_worker import bloomwinnow_video as bv

    fits, why = bv.web_route_reason(10 * 1024 * 1024, 100.0)
    assert fits and why == ""
    offered = [bv.CHANNEL_WEB, bv.CHANNEL_API] if fits else [bv.CHANNEL_API]
    assert offered == ["web", "api"]


# === a transient download failure must not quietly buy a paid window ========================


def test_a_transient_403_is_retried() -> None:
    """**Measured, not supposed.** Three runs of the production `download` against one YouTube

    URL minutes apart gave two successes and one `HTTP Error 403: Forbidden` on the data fetch.
    On the eyes path a failed download is caught, logged, and the window asked of the paid
    channel instead -- so roughly one on-sub window in three was paying about $0.21 and saying
    so only in a log line. The first real on-sub run hit exactly this.
    """
    import vid2lang_worker.gemini_file as gf

    calls = {"n": 0}

    class _Ydl:
        def __init__(self, options: dict) -> None:
            self.dest = Path(options["outtmpl"]).parent

        def __enter__(self) -> _Ydl:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def download(self, _targets: list[str]) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("unable to download video data: HTTP Error 403: Forbidden")
            (self.dest / "v.mp4").write_bytes(b"x" * 1024)

    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gf, "time") as clock:
        sys.modules["yt_dlp"] = SimpleNamespace(YoutubeDL=_Ydl)  # type: ignore[assignment]
        try:
            media = gf.download(
                "v", Path(tmp), url="https://example.test/v", attempts=3, purpose="eyes"
            )
        finally:
            sys.modules.pop("yt_dlp", None)

    assert calls["n"] == 2, "the second attempt should have succeeded"
    assert media.name == "v.mp4"
    assert clock.sleep.called, "a retry that does not wait is a retry into the same throttle"


def test_a_settled_refusal_is_not_retried() -> None:
    """ "Sign in to confirm your age" is an answer, not a wobble. Retrying it spends the caller's

    time to arrive in the same place -- and on the eyes path the caller is waiting before paying
    for the window anyway.
    """
    import vid2lang_worker.gemini_file as gf

    calls = {"n": 0}

    class _Ydl:
        def __init__(self, options: dict) -> None:
            self.dest = Path(options["outtmpl"]).parent

        def __enter__(self) -> _Ydl:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def download(self, _targets: list[str]) -> None:
            calls["n"] += 1
            raise RuntimeError("Sign in to confirm your age")

    with tempfile.TemporaryDirectory() as tmp:
        sys.modules["yt_dlp"] = SimpleNamespace(YoutubeDL=_Ydl)  # type: ignore[assignment]
        try:
            with pytest.raises(gf.GeminiFileError, match="could not fetch"):
                gf.download(
                    "v", Path(tmp), url="https://example.test/v", attempts=3, purpose="eyes"
                )
        finally:
            sys.modules.pop("yt_dlp", None)

    assert calls["n"] == 1, "a settled refusal must be asked once"


def test_the_default_is_a_single_attempt() -> None:
    """The *default* stays 1, so a caller retries only by saying so.

    **Both arms now pass 3 explicitly** (A-prime from 2026-12-16: a
    visible task error is still a failed report, and the measured one-in-three transient 403
    would cost the owner a report a third of the time). The default is left at 1 regardless,
    because this function is also called from paths where a retry is not wanted, and a
    retrying default would give them one without anybody choosing it.
    """
    import inspect

    import vid2lang_worker.gemini_file as gf

    assert inspect.signature(gf.download).parameters["attempts"].default == 1


def test_arm_a_prime_asks_for_retries_too() -> None:
    """A-prime's download is the one that fails the whole report, so it retries as well."""
    import inspect

    from vid2lang_worker import tasks

    source = inspect.getsource(tasks.run_gemini_file_task)
    assert "attempts=3" in source, "a transient 403 must not cost the owner a report"


def test_the_backoff_rises() -> None:
    """A retry that does not wait, or waits the same each time, retries into the same throttle.

    The 403s are YouTube throttling this IP; hammering it makes the next attempt worse.
    """
    import vid2lang_worker.gemini_file as gf

    waits: list[float] = []

    class _Ydl:
        def __init__(self, options: dict) -> None:
            self.dest = Path(options["outtmpl"]).parent

        def __enter__(self) -> _Ydl:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def download(self, _targets: list[str]) -> None:
            if len(waits) < 2:
                raise RuntimeError("HTTP Error 403: Forbidden")
            (self.dest / "v.mp4").write_bytes(b"x")

    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gf.time, "sleep", waits.append):
        sys.modules["yt_dlp"] = SimpleNamespace(YoutubeDL=_Ydl)  # type: ignore[assignment]
        try:
            gf.download("v", Path(tmp), url="https://example.test/v", attempts=3, purpose="eyes")
        finally:
            sys.modules.pop("yt_dlp", None)

    assert len(waits) == 2, f"expected two waits, got {waits}"
    assert waits[1] > waits[0], f"the wait must rise, got {waits}"
    assert waits[0] >= 2.0, f"a token pause is not a back-off, got {waits}"


def test_the_eyes_path_asks_for_retries() -> None:
    """And the eyes path overrides it, where the cost of not retrying is money."""
    task = _eyes_task_source()
    assert "attempts=3" in task, "a transient 403 must not buy a paid window"


def test_a_window_that_could_not_be_offered_records_why() -> None:
    """`eyesChannelOffered: false` says "never offered" and stops there.

    A window that went to paid because a download 403'd would then be indistinguishable in the
    record from one that went to paid because the owner's switch is off — an accident and a
    decision, which want different responses. The log line is not enough: it is not in the
    record a report or a cost review reads.
    """
    task = _eyes_task_source()
    assert "eyesNotOfferedWhy" in task, "the record must say why, not only that"
    assert 'not_offered_why = f"no file: {str(error)[:180]}"' in task, (
        "a failed download must name itself as the reason"
    )
    assert "not_offered_why = why_not_web" in task, (
        "a file too big for a seat is also a reason worth recording"
    )


# === which model answered, and never the one the ask named =================================


def test_the_paid_route_records_the_model_we_asked_for() -> None:
    """On the paid call we name the model and Google runs it, so the ask is the answer."""
    claim = bv.model_claim(bv.ROUTE_API, None, "gemini-4-neon")
    assert claim["model"] == "gemini-4-neon"
    assert claim["modelSurface"] is None
    assert claim["modelIsDefault"] is None


def test_a_seat_records_what_the_seat_reports() -> None:
    claim = bv.model_claim(
        bv.ROUTE_SUBSCRIPTION,
        {"surface": "antigravity", "model": "gemini-4-neon-high", "default": True},
        "gemini-4-neon",
    )
    assert claim["model"] == "gemini-4-neon-high"
    assert claim["modelSurface"] == "antigravity"
    assert claim["modelIsDefault"] is True


def test_a_seat_that_names_no_model_records_none_not_the_asked_model() -> None:
    """**The whole point.** vid2lang wrote `gemini_file.MODEL` on every run until 2026-12-16,

    including the on-sub ones, which asserted a model nobody had measured. antigravity's
    catalog holds Claude models as well as Gemini ones, so the assertion was not even safe in
    principle. A plausible wrong answer is worse than a missing one.
    """
    claim = bv.model_claim(bv.ROUTE_SUBSCRIPTION, {"surface": "antigravity"}, "gemini-4-neon")
    assert claim["model"] is None, "the asked model must never be claimed for a seat"
    assert claim["modelSurface"] == "antigravity", "the surface IS known and must be kept"


def test_a_seat_with_no_seat_block_at_all_still_records_nothing_false() -> None:
    for seat in (None, {}, "antigravity", 7):
        claim = bv.model_claim(bv.ROUTE_SUBSCRIPTION, seat, "gemini-4-neon")  # type: ignore[arg-type]
        assert claim["model"] is None, f"{seat!r} produced a model claim"
        assert claim["modelSurface"] is None
        assert claim["modelIsDefault"] is None


def test_a_non_string_model_is_absent_rather_than_stringified() -> None:
    """`str(None)` is `"None"`, and a report saying the model was "None" is a claim."""
    for bad in (None, 7, {"name": "x"}, ""):
        claim = bv.model_claim(bv.ROUTE_SUBSCRIPTION, {"model": bad}, "gemini-4-neon")
        assert claim["model"] is None, f"{bad!r} became {claim['model']!r}"


def test_default_distinguishes_absent_from_false() -> None:
    """`null` is not `false`: "the seat did not say" and "it said not the default" differ."""
    assert bv.model_claim(bv.ROUTE_SUBSCRIPTION, {"default": False}, "m")["modelIsDefault"] is False
    assert bv.model_claim(bv.ROUTE_SUBSCRIPTION, {}, "m")["modelIsDefault"] is None
    assert bv.model_claim(bv.ROUTE_SUBSCRIPTION, {"default": "yes"}, "m")["modelIsDefault"] is None


def test_arm_a_prime_records_the_claim_rather_than_the_constant() -> None:
    import inspect

    from vid2lang_worker import tasks

    source = inspect.getsource(tasks.run_gemini_file_task)
    assert "model_claim(" in source, "A-prime must use the rule, not the constant"
    assert '"model": gemini_file_module.MODEL' not in source, (
        "the asked model is still being written unconditionally"
    )


def test_an_eyes_window_records_which_model_answered_it() -> None:
    """Per window, because the switch is re-read per window and a default can change."""
    import inspect

    source = inspect.getsource(eyes_module)
    assert '"model": result.model' in source
    assert '"modelSurface": result.model_surface' in source
    assert '"modelIsDefault": result.model_is_default' in source
    #: Behaviour, not a typed string: a subscription seat's own model is what is recorded, and
    #: only a paid answer is credited with the model we named.
    def window(job: bv.VideoJob) -> Any:
        class Gateway:
            def ask(self, **kw: Any) -> bv.VideoJob:
                return job

            def read(self, video_id: str, wait_seconds: int = 0) -> bv.VideoJob:
                raise AssertionError("already finished")

        return eyes_module.analyze_window(
            "", "https://youtu.be/x", 0.0, 60.0, "S", "w {start} {end}", {},
            gateway=Gateway(), channel=[bv.CHANNEL_WEB, bv.CHANNEL_API],
        )

    shots = json.dumps(
        {"shots": [{"start": 1.0, "end": 4.0, "visible": "a desk", "on_screen_text": []}]}
    )
    seat = window(
        bv.VideoJob(
            status="done", finished=True, answer=shots, answered_by="cli", cost_usd=0.0,
            seat={"surface": "antigravity", "model": "gemini-4-neon-high", "default": True},
        )
    )
    assert seat.model == "gemini-4-neon-high", "the seat's model, not the module constant"
    assert seat.model_surface == "antigravity" and seat.model_is_default is True
    silent = window(
        bv.VideoJob(
            status="done", finished=True, answer=shots, answered_by="web", cost_usd=0.0,
            seat={"surface": "a chat site"},
        )
    )
    assert silent.model is None, "a seat that names no model is not credited with ours"
    paid = window(
        bv.VideoJob(
            status="done", finished=True, answer=shots, answered_by="api", cost_usd=0.4,
            usage={"inputTokens": 10, "outputTokens": 5},
        )
    )
    assert paid.model == eyes_module.MODEL, "on the paid call we named the model"


# === the seat gets the words, so it is not told the video is silent =======================


def test_an_eyes_window_sends_only_its_own_lines() -> None:
    """A window is 30-300 s of a video that can be half an hour.

    Sending the whole transcript would spend the budget on speech from elsewhere and then trim
    away the part that matters, because `transcript_lines` trims from the end.
    """
    import inspect

    source = inspect.getsource(eyes_module)
    assert "transcript_lines(transcript, start, end) if channel else None" in source, (
        "the window must send its own span's lines"
    )


def test_the_eyes_task_reads_the_transcript_from_storage_not_the_video_doc() -> None:
    """**`videos/{id}.transcript` does not exist.** The words live behind `transcriptPath` in

    the bucket. Reaching for the field returns `None`, `transcript_lines` returns `[]`, and the
    seat is told there is no sound -- the deaf-answer failure reached from a different
    direction, with nothing raising. Verified against production: both content-blocked videos
    have `transcript: None` on the document and a real transcript in Storage.
    """
    task = _eyes_task_source()
    assert "transcript=storage_for(config).read_transcript(task.video_id)" in task
    assert 'video.get("transcript")' not in task, "the video document has no transcript field"


def test_a_window_with_no_channel_sends_no_transcript() -> None:
    """15.20 refuses a transcript on a paid-only ask -- the paid call hears the sound itself.

    So a window with no seat on offer must send nothing, or every paid window becomes a 400.
    """
    import inspect

    source = inspect.getsource(eyes_module._analyze_window_via_gateway)
    assert "if channel else None" in source, (
        "a transcript on a paid-only ask is refused by the gateway"
    )


def test_a_missing_transcript_is_not_an_error() -> None:
    """A video whose transcript has not been made yet, or that has no speech, gives `[]`."""
    assert bv.transcript_lines(None) == []
    assert bv.transcript_lines({}) == []
    assert bv.transcript_lines({"segments": []}) == []


def test_window_lines_are_the_windows_own() -> None:
    transcript = {
        "segments": [
            {"start_seconds": 10.0, "end_seconds": 12.0, "text": "before the window"},
            {"start_seconds": 75.0, "end_seconds": 77.0, "text": "inside it"},
            {"start_seconds": 200.0, "end_seconds": 202.0, "text": "after it"},
        ]
    }
    lines = bv.transcript_lines(transcript, 70.0, 100.0)
    assert [line["text"] for line in lines] == ["inside it"]
    #: Seconds of the ORIGINAL video, never of the clip: every consumer is told that times are
    #: in the video's timeline, and clip-relative times would be silently wrong.
    assert lines[0]["start"] == 75.0


def test_the_window_ask_really_carries_the_words_from_a_production_shaped_document() -> None:
    """**Drives the chain, instead of grepping for it.**

    A fixture with `transcript` on the video document would pass over the
    bug entirely, because the bug IS that the field does not exist. So the document here is
    production-shaped — `transcriptPath` and no `transcript` — and the words come back only
    through the storage read, exactly as `videos/F-tcJSYr2FA` and `videos/J3ljHm57yU0` are
    shaped in production today.

    What this covers: `run` → `analyze_window` → `_analyze_window_via_gateway` → `gateway.ask`,
    and that `video.transcript` arrives non-empty with the window's own lines.
    """
    asks: list[dict[str, Any]] = []

    #: Shaped like the real documents: no `transcript` key at all.
    video_doc = {
        "videoId": "vid",
        "durationSeconds": 700.0,
        "transcriptPath": "transcripts/vid.json",
        "transcriptSource": "youtube_auto",
    }
    #: 700 s is three windows at `WINDOW_SECONDS = 300`: 0-300, 300-600, 600-700. One line in
    #: each, so "only its own lines" is a claim the data can actually test. An earlier version
    #: of this used a 120 s video -- a single window -- where both lines belonged to it and the
    #: assertion failed on my premise rather than on the code.
    stored = {
        "segments": [
            {"start_seconds": 50.0, "end_seconds": 53.0, "text": "spoken in the first window"},
            {"start_seconds": 400.0, "end_seconds": 403.0, "text": "spoken in the second"},
            {"start_seconds": 650.0, "end_seconds": 652.0, "text": "spoken in the third"},
        ]
    }

    class _Storage:
        def read_transcript(self, video_id: str) -> dict[str, Any] | None:
            assert video_id == "vid"
            return stored

    # The precondition the whole defect rests on. Asserted rather than assumed: if a future
    # schema puts the transcript back on the document, this test would otherwise keep passing
    # while no longer testing anything.
    assert video_doc.get("transcript") is None, "the production document has no transcript field"
    assert _Storage().read_transcript("vid") is not None, "but Storage has the words"

    class _Gateway:
        def ask(self, **kw: Any) -> Any:
            asks.append(kw)
            return SimpleNamespace(
                status="done",
                finished=True,
                video_id="job-1",
                answer=json.dumps({"shots": [{"start": 0.0, "end": 5.0, "visible": "a thing"}]}),
                usage={"inputTokens": 10, "outputTokens": 2, "totalTokens": 12},
                cost_usd=0,
                over_cap=None,
                refusal_kind=None,
                refusal_detail=None,
                reason=None,
                error=None,
                channel="web",
                answered_by="cli",
                fell_over=False,
                passed_over=[],
                seat={"surface": "antigravity", "model": "gemini-4-neon-high", "default": True},
                saw="file",
                way="file",
                fps=None,
                heard=True,
                searched=False,
                ignored=[],
                offset_seconds=None,
                offset_exact=None,
                measured=None,
                ratio=None,
                payment={},
                schema_ok=True,
                reply_shape=None,
                raw_reply=None,
                frames=None,
                retryable=None,
            )

        def read(self, video_id: str, wait: int = 0) -> Any:
            raise AssertionError("the job was finished on the create; no read is needed")

    eyes_module.run(
        "unused-key",
        "https://example.test/v.mp4",
        700.0,
        None,
        gateway=_Gateway(),
        channel=["web", "api"],
        #: Read the way the task reads it. Passing `video_doc.get("transcript")` here is the
        #: bug, and it would make the assertions below fail — which is the point.
        transcript=_Storage().read_transcript("vid"),
    )

    assert len(asks) == 3, f"expected three windows, got {len(asks)}"
    for index, expected in enumerate(
        ["spoken in the first window", "spoken in the second", "spoken in the third"]
    ):
        sent = asks[index]["transcript"]
        assert sent, f"window {index} told the seat there was no sound"
        texts = [line["text"] for line in sent]
        assert texts == [expected], f"window {index} sent {texts}, not just its own line"


def test_the_task_chooses_storage_as_its_source() -> None:
    """The one line the test above cannot reach: which source `run_agentic_eyes_task` reads.

    Driving the whole task would need a fake Firestore, Storage, config and gateway, and this
    is a single expression. **Stated as a source check on purpose, with its limit named** — it
    proves the call is written, not that it resolves, which is precisely how
    `gemini_file_module.web_route_reason` passed a test while raising `AttributeError` on
    every run. The behaviour it guards is covered above; this only pins the source choice.
    """
    task = _eyes_task_source()
    assert "transcript=storage_for(config).read_transcript(task.video_id)" in task


# === the content-block web re-ask =========================================================


def _reask_source() -> str:
    """The body of `run_gemini_web_reask_task` plus the file task it delegates to."""
    source = (REPO / "worker" / "src" / "vid2lang_worker" / "tasks.py").read_text()
    body = source[source.index("def run_gemini_file_task") :]
    return body[: body.index("\ndef delete_handoff_object")]


def test_the_web_reask_never_offers_the_paid_channel() -> None:
    """**The whole point of the re-ask.** The paid route has already refused this video's

    content twice; offering it `api` as a fallover buys the same refusal a third time, and
    §15.20's rule that `api` may appear only last and only with a cap is exactly the shape
    that makes it an easy mistake. The `web_only` list has one entry.
    """
    source = _reask_source()
    web_only = source[source.index("channel = (") : source.index("elif web_only:")]
    assert "if web_only" in web_only, "the list is chosen on the flag"
    assert "CHANNEL_WEB]" in web_only, "web-only gets a one-entry list"
    #: The paid constant must appear only in the *other* branch.
    before_else = web_only[: web_only.index("else")]
    assert "CHANNEL_API" not in before_else, "a web-only re-ask must never list the paid channel"


def test_the_web_reask_has_no_paid_fallback_to_fall_into() -> None:
    """A caught exception on a path with a paid fallback is a silent invoice.

    `run_gemini_file_task` ends with `if outcome is None:` falling through to `arm.analyze`,
    which is the direct paid call on our own Google key. For a re-ask that is the exact spend
    being avoided, on a video the paid filter has already refused -- so it raises.
    """
    source = _reask_source()
    guard = source[source.index("if outcome is None:") :]
    guard = guard[: guard.index("result = outcome")]
    assert "if web_only:" in guard, "the fall-through is gated on the flag"
    raise_at = guard.index("raise gemini_file_module.GeminiFileError")
    upload_at = guard.index("arm.upload(media)")
    assert raise_at < upload_at, "the raise must come before the paid upload, not after it"


def test_the_switch_being_off_ends_a_reask_rather_than_paying() -> None:
    """With `videoSub` off there is no seat to ask and no paid alternative on this path.

    The failure mode guarded against is the one the gate exists for everywhere else here: an
    unavailable free route quietly becoming a paid call.
    """
    source = _reask_source()

    #: **`elif web_only:` appears TWICE** -- once for the size gate and once for the switch --
    #: and the first version of this test sliced from `index("elif web_only:")`, which found
    #: the size-gate branch. A mutation blanking the *switch* branch survived, because the
    #: assertions below were being made about the other one. Anchored on each branch's own
    #: wording instead, and the count is asserted so a third branch cannot hide here either.
    assert source.count("elif web_only:") == 2, "the two not-offered branches, and only those"

    switch_off = source[source.index('log.info("web re-ask skipped') :]
    switch_off = switch_off[: switch_off.index("outcome: dict")]
    assert "videoSub is off" in switch_off, "the switch-off branch says which switch"
    assert "return" in switch_off, "and ends the task rather than carrying on to pay"

    size_gate = source[source.index('log.info(\n                    "web re-ask not offered') :]
    size_gate = size_gate[: size_gate.index("elif web_only:")]
    assert "return" in size_gate, "the size gate ends the task too"

    not_offered = source[source.index("if fits:") : source.index("outcome: dict")]
    assert "CHANNEL_API" in not_offered, (
        "the paid channel still belongs to the non-web_only branch -- asserted so this test "
        "cannot pass by the constant having been deleted everywhere"
    )


def test_the_reask_handler_is_registered_and_delegates_web_only() -> None:
    """A handler absent from `HANDLERS` is a task type nothing claims: the task would sit

    `pending` forever and the video would keep its free report with no sign of why.
    """
    from vid2lang_worker import tasks as tasks_module
    from vid2lang_worker.queue import TASK_TYPES

    assert "gemini_web_reask" in tasks_module.HANDLERS
    handler = tasks_module.HANDLERS["gemini_web_reask"]
    body = inspect.getsource(handler)
    assert "web_only=True" in body, "the handler must ask for the web-only mode"

    #: **A handler is not enough.** `claim` only looks at types in `TASK_TYPES`, so a handler
    #: missing from there is a task that sits `pending` for ever with no symptom at all. My
    #: first version of this test asserted only the `HANDLERS` entry and passed while the
    #: daemon would never have claimed the task -- `test_the_default_claim_set_covers_every_handler`
    #: caught it, which is the whole reason that fence exists.
    assert "gemini_web_reask" in TASK_TYPES, "the daemon must actually claim this type"


# === the signed link: one id per window, and a signature that outlives the wait ===========


def test_the_request_id_does_not_come_from_the_signed_url() -> None:
    """**The bug this argument exists for, reproduced as arithmetic.**

    `request_id` joins its parts and truncates at 128 characters. A real V4 signed link is
    about 850, so the window bounds and the model fell off the end and every window of a run
    produced the *same* id -- which by contract rejoins the first job, handing windows 2..N
    window 1's answer with nothing raised.

    Asserted on `request_id` itself rather than on the source, so it fails if the truncation
    limit or the URL shape ever makes it true again.
    """
    from vid2lang_worker.bloomwinnow import request_id

    signed = (
        "https://storage.googleapis.com/your-project-id.firebasestorage.app/gateway/vid/run/media.mp4"
        "?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Credential=svc%40p.iam.gserviceaccount.com"
        "%2F20261216%2Fauto%2Fstorage%2Fgoog4_request&X-Goog-Date=20261216T220000Z"
        "&X-Goog-Expires=21600&X-Goog-SignedHeaders=host&X-Goog-Signature=" + "a" * 512
    )
    assert len(signed) > 700, "a realistic signed link, not a short stand-in"

    #: The precondition. Without this the test could pass because the URL got short.
    from_url = {request_id("eyes", signed, s, s + 300, "m") for s in (0, 300, 600, 900)}
    assert len(from_url) == 1, "the signed URL really does collapse four windows into one id"

    #: And the fix: a stable short key keeps them distinct.
    from_key = {request_id("eyes", "eyes:vid:run", s, s + 300, "m") for s in (0, 300, 600, 900)}
    assert len(from_key) == 4, "each window must get its own id"


def test_the_eyes_task_mints_a_signature_per_window_not_per_run() -> None:
    """One signature cannot cover a long run, and a lapsed one **pays** rather than failing.

    6 h of link against a 3000 s per-window deadline is 7 windows; 56 of the 240 videos in
    production are longer than that, the longest being 30 windows (25 h at the deadline). A
    dead link reads as `refused`/`bad_file`, and a refusal goes on to the next channel --
    which on `["web","api"]` is the paid call the route exists to avoid.
    """
    task = _eyes_task_source()
    assert "def _mint()" in task, "the signature is minted by a callable"
    mint = task[
        task.index("def _mint()") : task.index("shots, usage, paid_usage = eyes_module.run(")
    ]
    assert "signed_url(eyes_object" in mint, "it re-signs the object we uploaded"
    assert "_mint if eyes_object is not None else eyes_uri" in task, (
        "the callable is only used when a file exists; the paid URL path passes a plain string"
    )
    assert 'uri_key=f"eyes:{task.video_id}:{task.run_id}"' in task, "with a stable id key"


def test_run_takes_a_callable_uri_and_resolves_it_once_per_window() -> None:
    """Driven, not grepped: three windows must produce three different signed URLs and three

    different request ids. A mint called once for the run would show as one URL repeated.
    """
    minted: list[str] = []

    def mint() -> str:
        minted.append(f"https://signed.test/object?sig={len(minted)}")
        return minted[-1]

    asks: list[dict[str, Any]] = []

    class _Gateway:
        def ask(self, **kw: Any) -> Any:
            asks.append(kw)
            return SimpleNamespace(
                status="done",
                finished=True,
                video_id=f"j{len(asks)}",
                answer=json.dumps({"shots": [{"start": 0.0, "end": 1.0, "visible": "x"}]}),
                usage={"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                cost_usd=0,
                over_cap=None,
                refusal_kind=None,
                refusal_detail=None,
                reason=None,
                error=None,
                channel="web",
                answered_by="cli",
                fell_over=False,
                passed_over=[],
                seat={"surface": "antigravity"},
                saw="file",
                way="file",
                fps=None,
                heard=True,
                searched=False,
                ignored=[],
                offset_seconds=None,
                offset_exact=None,
                measured=None,
                ratio=None,
                payment={},
                schema_ok=True,
                reply_shape=None,
                raw_reply=None,
                frames=None,
                retryable=None,
            )

        def read(self, video_id: str, wait: int = 0) -> Any:
            raise AssertionError("finished on create")

    eyes_module.run(
        "k", mint, 700.0, None, gateway=_Gateway(), channel=["web"], uri_key="eyes:vid:run"
    )

    assert len(asks) == 3, f"three windows, got {len(asks)}"
    uris = [a["video"]["url"] for a in asks]
    assert len(set(uris)) == 3, f"a fresh signature per window; got {uris}"
    ids = [a["request_id"] for a in asks]
    assert len(set(ids)) == 3, f"and an id per window regardless of the URL; got {ids}"
    for one in ids:
        assert "signed.test" not in one, "no signature may leak into a request id"


# === `accept`: which ways a seat may answer by ============================================


def _body_for(**kw: Any) -> dict[str, Any]:
    """The request body this client would send, without sending it."""
    client = bv.BloomwinnowVideo.__new__(bv.BloomwinnowVideo)
    return client._body(  # noqa: SLF001 - the builder is what is under test
        "p", {"url": "https://example.test/v.mp4"}, "rid", cap_usd=1.0, **kw
    )


def test_accept_is_left_out_by_default_so_both_ways_stay_open() -> None:
    """Every existing caller must be unchanged by this field existing. Left out means both

    ways, which is what the owner chose for reports.
    """
    body = _body_for(channel=["web", "api"])
    assert "accept" not in body, "no caller gets an accept it did not ask for"


def test_accept_frames_is_sent_with_web_in_the_channel() -> None:
    body = _body_for(channel=["web"], accept=["frames"])
    assert body["accept"] == ["frames"]


def test_accept_without_a_subscription_channel_is_refused_here_rather_than_as_a_400() -> None:
    """`accept` needs `web` **or `cli`**, and this test used to say `web` alone.

    That was the contract when written and stopped being true on 2026-12-16 (9a9f29f: "accept
    without `web` or `cli` in `channel` is refused"). Left alone, our own invariant would have
    refused the codex proof -- `accept: ["frames"]` on `channel: ["cli"]` -- for a rule the
    gateway no longer has. A stale invariant refuses more quietly than a missing one.
    """
    with pytest.raises(bv.BloomwinnowVideoError) as caught:
        _body_for(channel=[bv.CHANNEL_API], accept=[bv.WAY_FRAMES])

    assert "web or cli" in str(caught.value)


def test_accept_on_the_cli_channel_alone_is_allowed() -> None:
    """The case the old invariant would have blocked, and the codex proof depends on."""
    body = _body_for(channel=[bv.CHANNEL_CLI], accept=[bv.WAY_FRAMES])

    assert body["accept"] == [bv.WAY_FRAMES]


def test_accept_takes_only_the_two_ways() -> None:
    """A typo must not reach the gateway as an unknown way."""
    with pytest.raises(bv.BloomwinnowVideoError) as caught:
        _body_for(channel=["web"], accept=["frame"])
    assert "frame" in str(caught.value)
    assert _body_for(channel=["web"], accept=["file", "frames"])["accept"] == ["file", "frames"]


#: --- Absolute-vs-relative window times (the 2026-12-16 Chaplin probe) -------------------
#:
#: `RELATIVE_SHOTS` is a real raw answer: `kPcEFHA3X0c` 70-100 s, frames way, Antigravity.
#:
#: **`ABSOLUTE_SHOTS` is NOT a seat's answer, and an earlier version of this comment said it
#: was.** It is the stored POST-parse result of the file-way ask on the same window -- our own
#: output, with `base` 68.68 already added. The file way's raw reply was span-relative too
#: (0-7.48 ... 29.52-30), so no seat has been seen using video times.
#:
#: Kept as the fixture anyway, relabelled: it is the exact shape a parsed result takes when it
#: is fed back through the parser, which is a real bug and the one I committed today. What it
#: must not be read as is evidence that a seat ever answered this way.

RELATIVE_SHOTS = [
    (0, 7, "Black-and-white wide high-angle shot of an open "),
    (7, 11, "Cut to a medium shot of a woman with dark should"),
    (11, 15, "Cut back to the wide shot of the mezzanine. The "),
    (15, 18, "Cut back to the medium shot of the woman. Lookin"),
    (18, 23, "Cut back to the wide shot of the mezzanine. The "),
    (23, 25, "Cut back to the medium shot of the woman. Lookin"),
    (25, 30, "Cut back to the wide shot of the mezzanine. The "),
]

ABSOLUTE_SHOTS = [
    (70.0, 76.16, "Black-and-white pillarboxed film footage with a "),
    (76.16, 79.88, "Cut to a static medium shot on the store floor o"),
    (79.88, 84.0, "Cut back to the wide panning shot of the mezzani"),
    (84.0, 86.52, "Cut back to the static medium shot of the woman "),
    (86.52, 91.88, "Cut back to the wide panning shot of the mezzani"),
    (91.88, 93.68, "Cut back to the static medium shot of the woman "),
    (93.68, 98.2, "Cut back to the wide panning shot of the mezzani"),
    (98.2, 98.68, "Cut to a closer medium shot from a new angle sho"),
]


def _answer(shots: list[tuple[float, float, str]]) -> str:
    return json.dumps(
        {"shots": [{"start": s, "end": e, "visible": v, "on_screen_text": []} for s, e, v in shots]}
    )


def test_an_answer_that_obeyed_the_prompt_lands_on_the_window() -> None:
    """The frames answer: times from the start of the span, as the prompt asks."""
    result = eyes_module._shots_from(_answer(RELATIVE_SHOTS), 70.0, 100.0, eyes_module.Usage())

    assert len(result.shots) == 7
    assert result.clipped == 0
    assert result.dropped_outside == 0
    #: Lands exactly on the window that was asked for.
    assert result.shots[0]["start"] == 70.0
    assert result.shots[-1]["end"] == 100.0


def test_an_answer_in_absolute_video_times_is_refused_by_name() -> None:
    """An answer already in video times, which `base` then doubles.

    Before this guard it raised "produced no usable shots" -- true, but it sends the reader
    looking for an empty answer rather than a well-formed one that was thrown away.

    See the note on `ABSOLUTE_SHOTS`: this shape is our own post-parse output, not a seat's
    reply. No seat has been observed using video times.
    """
    with pytest.raises(eyes_module.EyesError) as caught:
        eyes_module._shots_from(_answer(ABSOLUTE_SHOTS), 70.0, 100.0, eyes_module.Usage())

    assert "absolute video times" in str(caught.value)
    assert str(len(ABSOLUTE_SHOTS)) in str(caught.value)
    assert caught.value.kind == "invalid_output"


def test_the_times_are_refused_rather_than_shifted() -> None:
    """The guard must never repair the answer.

    A blanket subtraction of the window start would make this answer usable -- and would
    equally 'correct' an answer that was simply wrong about when things happened, which is a
    false motion claim reaching a report or an API answer with nothing recorded.
    """
    with pytest.raises(eyes_module.EyesError):
        eyes_module._shots_from(_answer(ABSOLUTE_SHOTS), 70.0, 100.0, eyes_module.Usage())


def test_a_window_starting_at_zero_is_not_judged_either_way() -> None:
    """At `base` 0 the two readings are the same answer, so there is nothing to tell apart.

    The control for the guard: it must not claim to have detected a convention it cannot see.
    """
    result = eyes_module._shots_from(
        _answer([(0.0, 7.0, "a shot"), (7.0, 11.0, "another")]), 0.0, 30.0, eyes_module.Usage()
    )

    assert len(result.shots) == 2


def test_an_answer_partly_outside_is_still_clipped_not_refused() -> None:
    """The control that keeps the guard narrow.

    Only an answer where EVERY entry fits the window read as absolute is the convention
    error. One entry running past the end is the ordinary clipping case and must stay that
    way, or a single long shot would start failing whole windows.
    """
    result = eyes_module._shots_from(
        _answer([(0.0, 7.0, "inside"), (25.0, 45.0, "runs past the end")]),
        70.0,
        100.0,
        eyes_module.Usage(),
    )

    assert len(result.shots) == 2
    assert result.clipped == 1
    assert result.shots[-1]["end"] == 100.0


def test_a_window_losing_everything_for_another_reason_is_not_blamed_on_the_convention() -> None:
    """The control that keeps the guard from becoming a catch-all.

    Mutating the test to `if raw_spans:` -- fire whenever a window loses every entry -- SURVIVED
    until this existed. An answer can lose all its entries for reasons that have nothing to do
    with absolute times, and calling those a convention error sends the next reader to the wrong
    place entirely.
    """
    far_outside = [(500.0, 510.0, "nowhere near the window"), (520.0, 530.0, "nor this")]

    with pytest.raises(eyes_module.EyesError) as caught:
        eyes_module._shots_from(_answer(far_outside), 70.0, 100.0, eyes_module.Usage())

    assert "produced no usable shots" in str(caught.value)
    assert "absolute video times" not in str(caught.value)


def test_an_answer_that_fits_only_below_the_window_is_not_the_convention_error() -> None:
    """The other half of the fit test, and the second survivor it took to find.

    Read as relative these land at 110-120 and 125-135, past the window, so every entry is
    dropped and the guard is reached. Read as absolute they end before 100 -- but they also
    begin before 70, so they are not this window's seconds under either reading. That is a
    seat answering about the wrong part of the film, which the plain message describes and the
    convention message would misname.

    Dropping `start <= s` from the fit test SURVIVED the whole suite until this existed.
    """
    below = [(40.0, 50.0, "before the window"), (55.0, 65.0, "also before it")]

    with pytest.raises(eyes_module.EyesError) as caught:
        eyes_module._shots_from(_answer(below), 70.0, 100.0, eyes_module.Usage())

    assert "produced no usable shots" in str(caught.value)
    assert "absolute video times" not in str(caught.value)


def test_every_gateway_call_in_the_worker_binds_to_the_real_signature() -> None:
    """The test that would have caught `wait=` against `wait_seconds`.

    A real default report failed in production with "BloomwinnowVideo.read() got an unexpected
    keyword argument 'wait'" -- on A-prime's gateway path, written 2026-12-15 and never once
    executed end to end until the seat route sent work down it. Every test of that path mocks
    the gateway, and **a mock accepts any keyword at all**, so the mismatch was invisible to
    all of them.

    So this checks the call sites against the real signatures rather than against a stand-in:
    it reads the source, finds each `gateway.<method>(...)` call, and asks Python whether those
    arguments would bind. It needs no mock and cannot be satisfied by one.
    """
    import ast

    from vid2lang_worker import gemini_file as gemini_file_module

    #: A staticmethod has no `self` to stand in for, and prepending one made this test
    #: report `_error()` as taking "too many positional arguments" -- a fault in the test, not
    #: in the call. Tracked per method rather than assumed.
    methods: dict[str, tuple[Any, bool]] = {}
    for name, member in vars(bv.BloomwinnowVideo).items():
        if name.startswith("__"):
            continue
        is_static = isinstance(member, staticmethod)
        if callable(member) or is_static:
            methods[name] = (inspect.signature(getattr(bv.BloomwinnowVideo, name)), is_static)
    checked = 0
    for module in (gemini_file_module, eyes_module, bv):
        tree = ast.parse(Path(inspect.getfile(module)).read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            name = node.func.attr
            target = getattr(node.func.value, "id", "")
            if name not in methods or target not in {"gateway", "self", "client"}:
                continue
            #: `self` stands in for the bound instance; every positional arg after it is one
            #: this call really passes, and every keyword is checked by name.
            signature, is_static = methods[name]
            args = ([] if is_static else [None]) + [
                None for a in node.args if not isinstance(a, ast.Starred)
            ]
            kwargs = {kw.arg: None for kw in node.keywords if kw.arg}
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                kw.arg is None for kw in node.keywords
            ):
                continue
            try:
                signature.bind(*args, **kwargs)
            except TypeError as error:
                raise AssertionError(
                    f"{Path(inspect.getfile(module)).name}:{node.lineno} calls "
                    f"{name}() in a way the real signature refuses: {error}"
                ) from error
            checked += 1

    #: The guard on the guard: if the walk stops finding calls, this test must fail rather
    #: than pass by checking nothing.
    assert checked >= 3, f"only {checked} gateway calls found; the walk has stopped working"


#: --- A worker failure must still produce a report -------------------------------------


class _FakeRunRef:
    """A run document that records what was written to it."""

    def __init__(self, existing: dict[str, Any]) -> None:
        self.existing = existing
        self.written: dict[str, Any] = {}

    def get(self) -> Any:
        return SimpleNamespace(to_dict=lambda: dict(self.existing))

    def set(self, data: dict[str, Any], merge: bool = False) -> None:
        self.written.update(data)


class _FakeDb:
    """Just enough Firestore for `mark_run_failed`, and no more.

    Explicit rather than a `MagicMock`, because a MagicMock answers any chain at all: if the
    code stopped calling `collection("videos").document(id).collection("runs").document(id)`
    the mock would hand back a new mock and the test would still pass. That is the same shape
    of hole as the stub whose `read(wait=...)` matched the caller instead of the class.
    """

    def __init__(self, ref: _FakeRunRef) -> None:
        self._ref = ref
        self._documents = 0

    def collection(self, _name: str) -> Any:
        return self

    def document(self, _name: str) -> Any:
        self._documents += 1
        if self._documents == 2:
            return self._ref
        if self._documents > 2:
            raise AssertionError("mark_run_failed walked deeper than videos/<id>/runs/<id>")
        return self


def _fail_run(
    route: str | None,
    task_type: str = "gemini_file_analyze",
    reason: str | None = None,
    error: str = "BloomwinnowVideo.read() got an unexpected keyword",
) -> dict[str, Any]:
    from vid2lang_worker import tasks as tasks_module

    ref = _FakeRunRef({"reportRoute": route} if route else {})
    task = SimpleNamespace(video_id="v1", run_id="r1", type=task_type)
    tasks_module.mark_run_failed(task, _FakeDb(ref), error, "internal", reason=reason)
    return ref.written


def test_a_worker_failure_on_the_seat_route_hands_the_report_to_the_paid_path() -> None:
    """The gap the proof job found: a failed run is never swept, so no report was made.

    the owner's condition was that a report which would have been made today is still made.
    """
    written = _fail_run("worker-file")

    assert written["stage"] == "deferred", "it must be swept again, not left failed"
    assert written["reportRoute"] == "functions-url"
    assert written["reportRouteWhy"].startswith("worker failed: ")
    assert "unexpected keyword" in written["reportRouteWhy"]
    #: Eligible at once -- nothing is being waited for.
    assert written["retryAfter"] is not None
    #: Not a failure any more, so the job monitor does not show it as one.
    assert written["failureKind"] is None
    assert "finishedAt" not in written


def test_the_fallback_is_spent_once() -> None:
    """A run already on the paid path fails as it would have today.

    `runGeminiFor` skips the routing decision when the route is `functions-url`, so writing
    that is what spends the one fallback. Without this the pair could hand work back and
    forth and a video would never be reported as failed.
    """
    written = _fail_run("functions-url")

    assert written["stage"] == "failed"
    assert "reportRouteWhy" not in written


def test_an_unrouted_run_still_simply_fails() -> None:
    """The control: runs from before this route, and every non-default run, are untouched."""
    written = _fail_run(None)

    assert written["stage"] == "failed"
    assert written["failureKind"] == "internal"


def test_another_task_type_failing_does_not_reroute_the_report() -> None:
    """An eyes failure must not re-run an analysis that already succeeded.

    `mark_run_failed` is the single point every handler's failure arrives at, eyes and
    transcripts included, so the task type is what keeps this to the report's own task.
    """
    written = _fail_run("worker-file", task_type="agentic_eyes")

    assert written["stage"] == "failed"
    assert "reportRoute" not in written


def test_a_dead_signed_link_is_recorded_as_itself_not_as_a_generic_failure() -> None:
    """`link_unreadable` is ours, and the route must say so.

    §15.20 (5e31189) added it for "vid2lang's links that expired mid-batch" -- our own signed
    link dying while the gateway worked. Filing it under "worker failed" would bury the one
    failure whose cause is entirely on our side, and this is the field someone reads first.
    """
    written = _fail_run(
        "worker-file",
        reason="link_unreadable",
        error="the link answered 403: it may have expired; sign a fresh one",
    )

    assert written["reportRouteWhy"].startswith("link_unreadable: ")
    assert "403" in written["reportRouteWhy"]
    #: The report is still made -- the paid path takes it from here.
    assert written["stage"] == "deferred"
    assert written["reportRoute"] == "functions-url"


def test_another_gateway_reason_is_still_a_plain_worker_failure() -> None:
    """The control that keeps the naming specific.

    `bad_file` is a problem with the video, not with our link, and calling it
    `link_unreadable` would point the next reader at the wrong half of the system.
    """
    written = _fail_run("worker-file", reason="bad_file")

    assert written["reportRouteWhy"].startswith("worker failed: ")
    assert "link_unreadable" not in written["reportRouteWhy"]


#: --- What the cap is charged for a seat answer ----------------------------------------


class _SpendQuery:
    """Enough of a Firestore query for `spent_this_month_usd`: filters are ignored.

    Ignoring them is deliberate and safe here: the function's own filters (engine, month) are
    exercised against production elsewhere, and what these tests are about is the **sum** --
    which field it reads and what each run contributes. A fake that also re-implemented the
    filtering would be testing the fake.
    """

    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def where(self, *_a: Any, **_k: Any) -> _SpendQuery:
        return self

    def stream(self) -> Any:
        return iter(
            SimpleNamespace(to_dict=lambda d=doc: dict(d), id="r") for doc in self._docs
        )


class _SpendDb:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def collection_group(self, _name: str) -> _SpendQuery:
        return _SpendQuery(self._docs)

    def collection(self, _name: str) -> _SpendQuery:
        """`eyesSpend`: none of these tests write any, so it is empty."""
        return _SpendQuery([])


def _spend(usage: dict[str, Any]) -> float:
    from vid2lang_worker import budget

    db = _SpendDb([{"runId": "r", "engine": "gemini", "stage": "done", "usage": usage}])
    return budget.spent_this_month_usd(db, "gemini")


def test_a_run_a_seat_answered_for_nothing_charges_the_cap_nothing() -> None:
    """The defect proof job 2 exposed.

    That run cost $0 on an antigravity seat and still charged `estimatedCostUsd` $0.0166 to a
    $25 ceiling. Moving reports to subscriptions to spend less, while the cap fills at the
    paid rate, ends with the cap refusing work that costs nothing.
    """
    assert _spend({"estimatedCostUsd": 0.0, "paidEquivalentUsd": 0.0166}) == pytest.approx(0.0)


def test_a_run_that_fell_over_to_the_paid_call_charges_its_real_cost() -> None:
    """The control in the direction that matters: real money must still be counted."""
    assert _spend({"estimatedCostUsd": 0.0166}) == pytest.approx(0.0166)


def test_a_run_with_no_cost_field_at_all_is_unchanged() -> None:
    """Runs from before this change, and free runs, which never wrote the field."""
    assert _spend({}) == pytest.approx(0.0)


def test_the_equivalent_is_never_what_the_cap_reads() -> None:
    """`paidEquivalentUsd` is for reporting the saving, not for charging.

    If the cap ever read this field, every seat answer would charge the paid rate again and
    the defect would be back with a new name.
    """
    assert _spend({"paidEquivalentUsd": 99.0}) == pytest.approx(0.0)


class TestTheFreeTest:
    """`answered_free`: all three, and a missing field is not one of them."""

    def _job(self, **kw: Any) -> Any:
        return bv.VideoJob(status="done", finished=True, **kw)

    def test_a_seat_answer_with_no_cost_and_no_payment_is_free(self) -> None:
        assert bv.answered_free(self._job(answered_by="web", cost_usd=0.0)) is True

    def test_a_program_seat_counts_too(self) -> None:
        """`cli` is a subscription seat: proof job 2 was answered by one."""
        assert bv.answered_free(self._job(answered_by="cli", cost_usd=0.0)) is True

    def test_the_paid_channel_is_not_free_however_cheap(self) -> None:
        assert bv.answered_free(self._job(answered_by="api", cost_usd=0.0)) is False

    def test_a_job_that_names_no_channel_is_not_free(self) -> None:
        """Every job before the subscription route reported none; silence is not a seat."""
        assert bv.answered_free(self._job(cost_usd=0.0)) is False

    def test_a_seat_that_reported_a_cost_is_not_free(self) -> None:
        assert bv.answered_free(self._job(answered_by="web", cost_usd=0.01)) is False

    def test_a_cost_the_job_never_stated_is_not_free(self) -> None:
        """`None` is "did not say". Reading it as zero would credit a saving on silence."""
        assert bv.answered_free(self._job(answered_by="web", cost_usd=None)) is False

    def test_a_payment_row_beats_a_zero_cost(self) -> None:
        """Something was billed, whatever `costUsd` says."""
        job = self._job(answered_by="web", cost_usd=0.0, payment={"from": "sealed"})

        assert bv.answered_free(job) is False


class TestWhatTheAnalysisWrites:
    """`_analysis_usage`, and that the task actually calls it.

    Both halves on purpose: a mutation that made the usage dict always charge the cap, and one
    that made it never charge, BOTH survived a suite that tested only `answered_free` and the
    spend sum. The rule was right and nothing checked what was written with it.
    """

    def _usage(self, free: bool) -> dict[str, Any]:
        from vid2lang_worker import tasks as tasks_module

        outcome = {
            "input_tokens": 100,
            "output_tokens": 10,
            "cost_usd": 0.0 if free else 0.02,
            "ratio": None,
            "answered_free": free,
        }
        return tasks_module._analysis_usage(outcome, 100, 600.0)

    def test_a_free_answer_charges_the_cap_nothing(self) -> None:
        assert self._usage(free=True)["estimatedCostUsd"] == 0.0

    def test_a_paid_answer_charges_the_estimate(self) -> None:
        usage = self._usage(free=False)

        assert usage["estimatedCostUsd"] > 0.0

    def test_the_equivalent_is_the_same_number_either_way(self) -> None:
        """The saving is only reportable if the estimate survives being zeroed.

        Equal on both sides, because it answers "what would this have cost" -- a question whose
        answer does not depend on who ended up paying.
        """
        free = self._usage(free=True)
        paid = self._usage(free=False)

        assert free["paidEquivalentUsd"] == paid["paidEquivalentUsd"] > 0.0
        assert free["paidEquivalentUsd"] == paid["estimatedCostUsd"]

    def test_an_outcome_that_says_nothing_about_being_free_is_charged(self) -> None:
        """A missing field is not a free answer -- ambiguity counts as paid."""
        from vid2lang_worker import tasks as tasks_module

        usage = tasks_module._analysis_usage({"input_tokens": 1, "output_tokens": 1}, 1, 600.0)

        assert usage["estimatedCostUsd"] > 0.0

    def test_the_task_writes_both_the_usage_and_who_answered(self) -> None:
        """The call sites, which a test of the helpers cannot see.

        Weaker than driving the task -- it proves the calls are written, not that they run --
        and it is here because this project has twice shipped a well-tested helper that
        nothing called. Deleting either call makes this fail.
        """
        from vid2lang_worker import tasks as tasks_module

        source = inspect.getsource(tasks_module.run_gemini_file_task)

        assert '"usage": _analysis_usage(outcome, measured, duration)' in source
        assert "**_seat_identity(outcome, channel)" in source


class TestTheEyesHalfOfTheCap:
    """Driven through `eyes.run`, not through the accumulator."""

    def _run(self, job: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any]:
        from gateway_fixtures import FakeGateway

        return eyes_module.run(
            "key",
            "https://x/v.mp4",
            310.0,
            None,
            gateway=FakeGateway(job=job),
            channel=[bv.CHANNEL_WEB, bv.CHANNEL_API],
        )

    def test_a_window_a_seat_answered_is_not_charged_to_the_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A program seat reports real tokens, so the measured figure is not zero.

        That is the whole defect: eyes prices a window from its tokens rather than from the
        job's `costUsd`, so a free window still produced a figure the cap charged.
        """
        from gateway_fixtures import SHOTS

        _shots, total, paid = self._run(
            bv.VideoJob(
                status="done",
                finished=True,
                answer=SHOTS,
                answered_by="cli",
                cost_usd=0.0,
                usage={"inputTokens": 27164, "outputTokens": 4850},
            ),
            monkeypatch,
        )

        assert total.cost_usd > 0.0, "the control: the seat reported real tokens"
        assert paid.cost_usd == 0.0, "and none of it is charged to the cap"

    def test_a_window_the_paid_call_answered_is_charged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gateway_fixtures import SHOTS

        _shots, total, paid = self._run(
            bv.VideoJob(
                status="done",
                finished=True,
                answer=SHOTS,
                answered_by="api",
                cost_usd=0.02,
                usage={"inputTokens": 27164, "outputTokens": 4850},
            ),
            monkeypatch,
        )

        assert paid.cost_usd == total.cost_usd > 0.0


class TestAvoid:
    """`avoid`: the plans whose seats neither way may use (§15.20, 9a9f29f).

    Every invariant is the gateway's, checked here so a bad ask costs nothing — and, more to
    the point, so it cannot quietly become a *different* ask. A plan name dropped on our side
    would run the Google seat whose avoidance is the entire proof.
    """

    def test_a_plan_list_reaches_the_body(self) -> None:
        body = _body_for(channel=[bv.CHANNEL_CLI], avoid=["google"])

        assert body["avoid"] == ["google"]

    def test_several_plans_are_kept_in_order(self) -> None:
        body = _body_for(channel=[bv.CHANNEL_CLI], avoid=["google", "openai", "claude"])

        assert body["avoid"] == ["google", "openai", "claude"]

    def test_avoiding_google_while_naming_api_is_refused(self) -> None:
        """The one that protects the proof AND the money.

        The paid call is Google's, so this ask would avoid every Google seat and then pay
        Google — a bill, and a "non-Google" result that came from Google.
        """
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            _body_for(channel=[bv.CHANNEL_WEB, bv.CHANNEL_API], avoid=["google"])

        assert "the paid call is" in str(caught.value)

    def test_avoiding_another_plan_with_api_is_allowed(self) -> None:
        """The control: only `google` collides with the paid call."""
        body = _body_for(channel=[bv.CHANNEL_WEB, bv.CHANNEL_API], avoid=["openai"])

        assert body["avoid"] == ["openai"]

    def test_a_paid_only_ask_has_no_seats_to_avoid(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            _body_for(channel=[bv.CHANNEL_API], avoid=["openai"])

        assert "web or cli" in str(caught.value)

    def test_an_unknown_plan_is_refused(self) -> None:
        """A typo must not pass: silently dropped, it runs the seat we meant to avoid."""
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            _body_for(channel=[bv.CHANNEL_CLI], avoid=["gogle"])

        assert "gogle" in str(caught.value)

    def test_the_two_ids_the_contract_also_reads_are_accepted(self) -> None:
        body = _body_for(channel=[bv.CHANNEL_CLI], avoid=["anthropic", "nous"])

        assert body["avoid"] == ["anthropic", "nous"]

    def test_a_repeated_plan_is_refused(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            _body_for(channel=[bv.CHANNEL_CLI], avoid=["google", "google"])

        assert "repeats" in str(caught.value)

    def test_an_empty_list_is_refused_rather_than_sent(self) -> None:
        """Refused, not dropped: an empty list is a caller who meant something."""
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            _body_for(channel=[bv.CHANNEL_CLI], avoid=[])

        assert "empty" in str(caught.value)

    def test_leaving_it_out_sends_nothing(self) -> None:
        """The default must stay "avoid nothing", so no existing caller changes."""
        assert "avoid" not in _body_for(channel=[bv.CHANNEL_CLI])


class TestTheGatewayJobIdIsRecorded:
    """The link between our record of a run and bloomwinnow's.

    Added after the first time it was wanted and missing: confirming proof job 2's free answer
    had no payment row behind it needed bloomwinnow's job, and we had written it nowhere — not
    on the run, not in the daemon log — although `gemini_file` held it in `job.video_id` the
    whole time. It was recoverable only because `request_id` is deterministic. That is luck,
    not design, and the next question of this kind may not have a deterministic handle.
    """

    def test_the_seat_identity_carries_it(self) -> None:
        from vid2lang_worker import tasks as tasks_module

        identity = tasks_module._seat_identity(
            {"answered_by": "cli", "gateway_job_id": "6dad5d6f0082ae81-abc123"}, ["cli"]
        )

        assert identity["gatewayJobId"] == "6dad5d6f0082ae81-abc123"

    def test_a_job_that_never_got_an_id_records_nothing_rather_than_inventing_one(self) -> None:
        from vid2lang_worker import tasks as tasks_module

        assert tasks_module._seat_identity({"answered_by": "cli"}, ["cli"])["gatewayJobId"] is None

    def test_the_analysis_outcome_carries_the_id_from_the_job(self) -> None:
        """Driven through `finish_gateway_job`, which is where the outcome is built."""
        from vid2lang_worker import gemini_file as gf

        outcome = gf.finish_gateway_job(
            _DoneGateway(),
            bv.VideoJob(
                status="done",
                finished=True,
                video_id="6dad5d6f0082ae81-fromthejob",
                answer='{"summary": "x", "chapters": []}',
                answered_by="cli",
                cost_usd=0.0,
            ),
            0.0,
        )

        assert outcome["gateway_job_id"] == "6dad5d6f0082ae81-fromthejob"


class _DoneGateway:
    """A gateway whose job is already finished, so `finish_gateway_job` never polls."""

    def read(self, video_id: str, wait_seconds: int = 0) -> None:  # pragma: no cover
        raise AssertionError("a finished job must not be read again")


class TestWhatWeSentIsRecorded:
    """`made_from.transcriptLines`: how many transcript lines a window was given.

    The surfacing rule is "say what we sent (transcript or not)", and until this field existed
    it could not be rendered from stored data — `made_from` knew the way, the rate, the seat
    and the model, but not whether the window had the words. Rendering it anyway would have
    made every window claim "no transcript", false for the ones that had one.

    Deliberately NOT derived from `heard`: that is bloomwinnow's published capability, not
    what we sent, and the two have been confused before.
    """

    def _made_from(self, duration: float, transcript: Any, job: Any) -> list[dict[str, Any]]:
        from gateway_fixtures import FakeGateway

        seen: list[list[dict[str, Any]]] = []
        eyes_module.run(
            "key",
            "https://x/v.mp4",
            duration,
            None,
            gateway=FakeGateway(job=job),
            channel=[bv.CHANNEL_WEB],
            transcript=transcript,
            on_made_from=seen.append,
        )
        return seen[-1] if seen else []

    def _done(self) -> Any:
        from gateway_fixtures import SHOTS

        return bv.VideoJob(status="done", finished=True, answer=SHOTS, answered_by="cli")

    def test_the_lines_a_window_was_given_are_counted(self) -> None:
        #: **`start_seconds`, not `start`.** A segment keyed `start` yields no lines at all,
        #: so a fixture in the output shape makes a count test pass by counting nothing. Two
        #: of the tests below assert 0 and would have passed either way; this one is what
        #: caught the fixture.
        transcript = {
            "segments": [
                {"start_seconds": 1.0, "end_seconds": 2.0, "text": "one"},
                {"start_seconds": 3.0, "end_seconds": 4.0, "text": "two"},
            ]
        }

        entries = self._made_from(310.0, transcript, self._done())

        assert entries[0]["transcriptLines"] == 2

    def test_a_video_with_no_speech_records_zero_not_nothing(self) -> None:
        """`0` and `None` are different answers: no words, versus no transcript sent at all."""
        entries = self._made_from(310.0, {"segments": []}, self._done())

        assert entries[0]["transcriptLines"] == 0

    def test_a_window_with_no_lines_of_its_own_records_zero(self) -> None:
        """The transcript exists but says nothing inside this window."""
        transcript = {
            "segments": [
                {"start_seconds": 9000.0, "end_seconds": 9001.0, "text": "far away"},
                #: The control, inside the first window: without it this test would pass on a
                #: transcript that produced no lines for any reason at all, the wrong fixture
                #: shape included.
                {"start_seconds": 5.0, "end_seconds": 6.0, "text": "near"},
            ]
        }

        entries = self._made_from(310.0, transcript, self._done())

        assert entries[0]["transcriptLines"] == 1, "the near line only"
        assert entries[-1]["transcriptLines"] == 0, "the 300-310 s window has none"

    def test_it_is_not_taken_from_heard(self) -> None:
        """A seat that reports `heard: true` was still given whatever we sent, and no more."""
        from gateway_fixtures import SHOTS

        job = bv.VideoJob(
            status="done", finished=True, answer=SHOTS, answered_by="cli", heard=True
        )

        entries = self._made_from(310.0, {"segments": []}, job)

        assert entries[0]["heard"] is True, "the control: the seat claims it heard the video"
        assert entries[0]["transcriptLines"] == 0, "and we still sent it no words"

    def test_the_paid_route_records_none_because_it_was_sent_no_transcript(self) -> None:
        """`None` is "none sent at all"; `0` is "an empty one sent". Three answers, not two.

        I collapsed these into `0` for one commit, claiming the difference could not survive
        storage. **It can**: Firestore keeps an explicitly stored null as a present key with a
        null value, and only `.get()` flattens it against a missing key — checked against a
        real run document. The renderer never needs to tell them apart anyway, since `None`
        and absent both render no clause and only `0` says "no words for this stretch".
        """
        from gateway_fixtures import SHOTS, FakeGateway

        seen: list[list[dict[str, Any]]] = []
        eyes_module.run(
            "key",
            "https://x/v.mp4",
            310.0,
            None,
            gateway=FakeGateway(
                job=bv.VideoJob(status="done", finished=True, answer=SHOTS, answered_by="api")
            ),
            channel=None,  # the paid route: no seat, and so no transcript
            transcript={"segments": [{"start_seconds": 1.0, "end_seconds": 2.0, "text": "a"}]},
            on_made_from=seen.append,
        )

        assert seen, "the control: the run produced provenance"
        assert seen[-1][0]["transcriptLines"] is None


def _download_call(source: str) -> str:
    """The `gemini_file_module.download(...)` call in a task body, argument list included."""
    start = source.index("gemini_file_module.download(")
    depth = 0
    for i in range(start, len(source)):
        if source[i] == "(":
            depth += 1
        elif source[i] == ")":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
    raise AssertionError("unbalanced call")


class TestEachTaskNamesWhatItsDownloadIsFor:
    """Which resolution each route actually asks for, checked at the call site.

    **These are source checks, and what they prove is narrow: that the literal argument is
    written at the call site.** That is unusually well matched here, because the literal
    argument *is* the claim -- `purpose` selects the height and nothing downstream can correct
    a wrong one. It is also the only check available: no test drives either task body, so
    mutation showed all three call-site edits (dropping the argument, and swapping the two
    purposes) surviving the entire suite. Making `purpose` required turns a dropped argument
    into a loud `TypeError` instead of a silent 720, but a `TypeError` nothing executes is not
    caught either. Same pattern as the `cookies_from_browser` check above, for the same reason.

    If either task body ever gets a real driver, replace these with it.
    """

    @staticmethod
    def _analysis_call() -> str:
        from vid2lang_worker import tasks

        return _download_call(inspect.getsource(tasks.run_gemini_file_task))

    def test_the_analysis_task_asks_for_the_analysis_height(self) -> None:
        """480p, approved after the matched-audio comparison on c_-LyaCkuw0."""
        call = self._analysis_call()

        assert 'purpose="analysis"' in call, call

    def test_the_eyes_task_asks_for_the_eyes_height(self) -> None:
        """**720p, and this is the one that matters.** Nothing has measured a lower resolution
        for the pictures route; the comparison that approved 480p was slide text, which is the
        case most favourable to it."""
        call = _download_call(_eyes_task_source())

        assert 'purpose="eyes"' in call, call

    def test_the_two_tasks_do_not_ask_for_the_same_thing(self) -> None:
        """A control. Both tests above would still pass if someone levelled the two purposes
        and edited one of them to match."""
        analysis = self._analysis_call()
        eyes = _download_call(_eyes_task_source())

        assert 'purpose="analysis"' not in eyes
        assert 'purpose="eyes"' not in analysis
