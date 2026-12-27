"""Asking a subscription seat about a long video, one window at a time.

The money question this file guards: **a window the seat will not take must cost a free "no",
not a paid "yes".** §15.20 says a `file_refused` of kind `size` "goes on to the next channel if
the list has one", so on `["web", "api"]` an over-size cut does not come back refused -- it
comes back answered, by the paid API, and a plan that budgeted one free run has quietly bought
several paid ones. Every ask on this path is `web` alone for that reason, and the first test
here asserts it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from vid2lang_worker import gemini_file as gf
from vid2lang_worker.bloomwinnow_video import BloomwinnowVideoError

ANALYSIS = {
    "summary": "a summary",
    "topics": [],
    "visual_description": {
        "setting": "",
        "depicted": "",
        "people_objects": [],
        "on_screen_text": [],
    },
    "style_production": {
        "format": "",
        "shot_types": [],
        "pacing": "",
        "editing": "",
        "tone": "",
        "music_sound": "",
    },
    "chapters": [],
    "language_spoken": None,
    "engine_transcript": None,
}


@dataclass
class DoneJob:
    """A finished subscription job, with every field `finish_gateway_job` reads.

    Built from the reader rather than from guesswork: a stub missing a field fails as an
    `AttributeError` deep inside the finisher, which reads as a bug in the code under test.
    """

    video_id: str = "job1"
    finished: bool = True
    status: str = "done"
    answer: str = field(default_factory=lambda: json.dumps(ANALYSIS))
    raw_reply: str | None = None
    reply_shape: str | None = "json"
    schema_ok: bool | None = True
    reason: str | None = None
    refusal_kind: str | None = None
    refusal_detail: str | None = None
    retryable: bool | None = None
    error: str | None = None
    route: str | None = "web"
    way: str | None = "file"
    seat: dict[str, Any] | None = field(default_factory=lambda: {"sub": "anthropic"})
    answered_by: str | None = "cli"
    channel: str | None = "web"
    payment: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = 0.0
    over_cap: bool | None = False
    measured: Any = None
    ratio: float | None = None
    usage: dict[str, Any] = field(
        default_factory=lambda: {"inputTokens": 1000, "outputTokens": 500}
    )
    heard: bool | None = None
    saw: str | None = None
    fps: float | None = None
    frames: int | None = None
    sheets: int | None = None
    ignored: Any = None
    fell_over: Any = None
    passed_over: Any = None


class WalkGateway:
    """A gateway that answers each window from a script."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.asks: list[dict[str, Any]] = []

    def ask(self, **kw: Any) -> Any:
        self.asks.append(kw)
        step = self.script.pop(0) if self.script else DoneJob()
        if isinstance(step, BaseException):
            raise step
        return step

    def read(self, video_id: str, wait_seconds: int = 0) -> Any:
        return DoneJob(video_id=video_id)


class FakeArm:
    prompt = {"user": "describe it"}

    def system_instruction(self) -> str:
        return "you are a describer"


def walk(gateway: Any, windows: list[tuple[float, float]], **kw: Any) -> list[dict[str, Any]]:
    defaults: dict[str, Any] = {
        "size_bytes": 1_000_000_000,
        "duration_seconds": 10800.0,
        "transcript": None,
    }
    defaults.update(kw)
    return gf.analyze_windows_via_gateway(
        gateway,
        FakeArm(),  # type: ignore[arg-type]
        "https://signed.example/v.mp4",
        "video/mp4",
        windows,
        "vid",
        "run",
        **defaults,
    )


def refused(kind: str | None = None, reason: str = "file_refused") -> BloomwinnowVideoError:
    return BloomwinnowVideoError(
        f"bloomwinnow refused the ask: {reason}", reason=reason, refusal_kind=kind
    )


class TestEveryAskIsOnTheSubscriptionChannels:
    def test_no_window_ever_offers_the_paid_channel(self) -> None:
        """**The one that keeps a free refusal from becoming a paid answer.**

        With `api` in the list a size refusal never reaches the shrink below -- bloomwinnow
        goes on to the next channel and bills it.
        """
        gateway = WalkGateway([DoneJob(), DoneJob(), DoneJob()])

        walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        assert len(gateway.asks) == 3
        for ask in gateway.asks:
            assert "api" not in ask["channel"], ask["channel"]

    def test_cli_is_offered_as_well_as_web(self) -> None:
        """**Leaving `cli` out broke a standing rule, so it is pinned here.**

        When Google refuses a window on content grounds the ask is meant to reach the
        non-Google contact-sheet seats -- codex, opencode, then claude-code -- and those are
        `cli` seats. On `web` alone a content-blocked window skips all of them and we pay for
        a window that a free frames answer would have covered.
        """
        gateway = WalkGateway([DoneJob(), DoneJob()])

        walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0)])

        for ask in gateway.asks:
            assert "cli" in ask["channel"], ask["channel"]
            assert "web" in ask["channel"], ask["channel"]

    def test_the_window_is_sent_on_the_video_object(self) -> None:
        gateway = WalkGateway([DoneJob()])

        walk(gateway, [(3600.0, 7200.0)])

        assert gateway.asks[0]["video"]["start"] == 3600.0
        assert gateway.asks[0]["video"]["end"] == 7200.0

    def test_each_window_gets_its_own_request_id(self) -> None:
        """Otherwise a repeat of the third window rejoins the first window's job, which is
        exactly how one id collapsed a whole run before."""
        gateway = WalkGateway([DoneJob(), DoneJob(), DoneJob()])

        walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        ids = [ask["request_id"] for ask in gateway.asks]

        assert len(set(ids)) == 3, ids
        assert all(i.startswith("file:vid:run") for i in ids), ids

    def test_the_link_is_re_minted_for_every_window(self) -> None:
        """A signed link lasts 6 hours and cannot be extended, while windows run one after
        another and each may poll for 50 minutes. A lapsed signature does not fail, it reads
        as `bad_file` -- and that is a refusal that goes on to the next channel."""
        gateway = WalkGateway([DoneJob(), DoneJob(), DoneJob()])
        minted: list[int] = []

        def uri() -> str:
            minted.append(1)
            return f"https://signed.example/v.mp4?sig={len(minted)}"

        gf.analyze_windows_via_gateway(
            gateway,
            FakeArm(),  # type: ignore[arg-type]
            uri,
            "video/mp4",
            [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)],
            "vid",
            "run",
            size_bytes=1_000_000_000,
            duration_seconds=10800.0,
        )

        assert len(minted) == 3, "one mint per window, not one for the run"
        assert len({ask["video"]["url"] for ask in gateway.asks}) == 3


class TestTheTranscriptSentWithEachWindow:
    """Each window gets the words spoken in **its** stretch, and no others.

    Sending the whole transcript to every window survived the first mutation round: nothing
    checked what the lines were, only that some were sent. A seat handed three hours of words
    for a one-hour clip describes speech from outside the clip it can see -- and because the
    prompt says every time is in the original's timeline, the result is plausible, in the right
    timeline, and wrong.
    """

    TRANSCRIPT = {
        "segments": [
            {"start_seconds": 10.0, "end_seconds": 12.0, "text": "spoken in the first hour"},
            {"start_seconds": 4000.0, "end_seconds": 4002.0, "text": "spoken in the second"},
            {"start_seconds": 8000.0, "end_seconds": 8002.0, "text": "spoken in the third"},
        ]
    }

    def test_each_window_is_sent_only_its_own_words(self) -> None:
        gateway = WalkGateway([DoneJob(), DoneJob(), DoneJob()])

        walk(
            gateway,
            [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)],
            transcript=self.TRANSCRIPT,
        )

        sent = [[line["text"] for line in ask["transcript"]] for ask in gateway.asks]

        assert sent == [
            ["spoken in the first hour"],
            ["spoken in the second"],
            ["spoken in the third"],
        ], sent

    def test_the_times_stay_the_original_video_s(self) -> None:
        """Not the clip's. Every consumer is told the answer's times are the original's, so
        clip-relative input would be wrong in a way no schema would catch."""
        gateway = WalkGateway([DoneJob(), DoneJob(), DoneJob()])

        walk(
            gateway,
            [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)],
            transcript=self.TRANSCRIPT,
        )

        assert gateway.asks[1]["transcript"][0]["start"] == 4000.0, "not 400.0"

    def test_a_window_with_no_speech_is_sent_an_empty_list(self) -> None:
        """A legitimate answer -- a silent stretch -- and what makes `heard` false downstream
        rather than a failure. Not the same as sending nothing at all."""
        gateway = WalkGateway([DoneJob()])

        walk(gateway, [(5000.0, 5100.0)], transcript=self.TRANSCRIPT)

        assert gateway.asks[0]["transcript"] == []


class TestWhenAWindowIsNotTaken:
    def test_it_is_marked_for_the_caller_to_pay_and_the_walk_goes_on(self) -> None:
        """One window's bad luck is not the run's. The next window may well be taken, and a
        walk that stopped would turn one unavailable seat into a wholly paid report."""
        gateway = WalkGateway([refused("site"), DoneJob(), DoneJob()])

        out = walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        assert len(out) == 3
        assert out[0]["outcome"] is None
        assert out[0]["why_paid"]
        assert out[1]["outcome"] is not None
        assert out[2]["outcome"] is not None

    def test_this_function_never_makes_a_paid_call_itself(self) -> None:
        """It reports what needs paying for; the decision and the counting stay with the
        caller, where the cap can see them."""
        gateway = WalkGateway([refused("site")])

        out = walk(gateway, [(0.0, 3600.0)])

        assert out[0]["outcome"] is None
        assert all("api" not in ask["channel"] for ask in gateway.asks)


class TestTheSizeShrink:
    def test_a_size_refusal_shrinks_the_span_and_asks_again(self) -> None:
        gateway = WalkGateway([refused("size"), DoneJob(), DoneJob(), DoneJob(), DoneJob()])

        out = walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        first = gateway.asks[0]["video"]
        second = gateway.asks[1]["video"]

        assert second["end"] - second["start"] < first["end"] - first["start"]
        assert all(r["outcome"] is not None for r in out), "the shrunk windows were answered"

    def test_it_re_plans_only_what_is_left(self) -> None:
        """The windows already answered stand. Re-planning from zero would ask for them a
        second time -- free on a seat, but duplicated in the report and another turn of the
        owner's seat each."""
        gateway = WalkGateway([DoneJob(), refused("size")] + [DoneJob()] * 10)

        walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        after_shrink = [a["video"]["start"] for a in gateway.asks[2:]]

        assert min(after_shrink) >= 3600.0, f"it went back over answered ground: {after_shrink}"

    def test_a_second_size_refusal_abandons_the_plan(self) -> None:
        """Once is bad luck in the stream copy; twice means the arithmetic is wrong, and a
        loop of shrinks would walk down to the 60-second floor one staging cycle at a time."""
        gateway = WalkGateway([refused("size"), refused("size")])

        with pytest.raises(gf.SeatPlanAbandoned) as caught:
            walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0)])

        assert caught.value.reason == "size_twice"

    def test_the_kind_is_read_from_the_job_not_from_the_message(self) -> None:
        """A substring search on the message is how this project keeps finding its own bugs.
        A refusal that says `size` only in `refusal_kind` must still shrink."""
        gateway = WalkGateway(
            [
                BloomwinnowVideoError(
                    "bloomwinnow refused the ask", reason="file_refused", refusal_kind="size"
                ),
                DoneJob(),
                DoneJob(),
                DoneJob(),
                DoneJob(),
            ]
        )

        walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0)])

        first = gateway.asks[0]["video"]
        second = gateway.asks[1]["video"]

        assert second["end"] - second["start"] < first["end"] - first["start"]

    def test_a_kind_in_the_json_detail_is_read_too(self) -> None:
        """§15.20 states it two ways: `refusal.kind` on the job, and `detail.kind` inside the
        mini's own object, which the parser keeps as JSON."""
        error = BloomwinnowVideoError(
            "bloomwinnow refused the ask",
            reason="file_refused",
            refusal_detail=json.dumps({"kind": "size", "n": 1}),
        )

        assert gf._window_refusal_kind(error) == "size"  # noqa: SLF001

    def test_a_refusal_that_is_not_about_the_file_is_not_a_size_refusal(self) -> None:
        assert gf._window_refusal_kind(refused("size", reason="no_key")) is None  # noqa: SLF001


class TestRunWideFailures:
    def test_plumbing_abandons_the_whole_plan(self) -> None:
        """The gateway cannot pay Google at all, so the next window would fail the same way."""
        gateway = WalkGateway([refused(reason="no_key")])

        with pytest.raises(gf.SeatPlanAbandoned) as caught:
            walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0)])

        assert caught.value.reason == "no_key"
        assert caught.value.planned == 2

    def test_it_says_how_far_it_got(self) -> None:
        """So the caller can say "1 of 3 parts" rather than guess."""
        gateway = WalkGateway([DoneJob(), refused(reason="key_unusable")])

        with pytest.raises(gf.SeatPlanAbandoned) as caught:
            walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        assert caught.value.done == 1
        assert caught.value.planned == 3

    def test_a_ceiling_is_raised_through_not_absorbed(self) -> None:
        """Held work, not a verdict: nothing was spent, and pressing on would ask into the
        same ceiling window after window."""
        gateway = WalkGateway([gf.GeminiFileHeld("capacity is out", "month_cap")])

        with pytest.raises(gf.GeminiFileHeld):
            walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0)])

        assert len(gateway.asks) == 1, "it kept asking into the ceiling"


class TestAContentBlockedWindowReachesTheCliSeats:
    """**The case the rule turns on, end to end.**

    When Google refuses a window on content grounds the ask must reach the non-Google
    contact-sheet seats -- codex, opencode, then claude-code. Those are `cli` seats, and the
    first version of this walk asked `web` alone, which skipped all of them: a content-blocked
    window would have come back with nothing and we would have paid for it.

    What a blocked-then-answered window has to end up with: a free answer, `way: frames` on
    that window, and the frames caution on that window and no other.
    """

    @staticmethod
    def frames_job() -> DoneJob:
        """What a contact-sheet seat returns: no file, stills at 1 fps, free."""
        return DoneJob(
            video_id="job-frames",
            way="frames",
            fps=1.0,
            frames=30,
            route="web",
            answered_by="cli",
            channel="cli",
            seat={"sub": "openai", "surface": "codex", "model": None},
            cost_usd=0.0,
            payment={},
        )

    def test_the_blocked_window_is_answered_free_by_a_cli_seat(self) -> None:
        """Google declines, the gateway places it on a cli seat, and the window comes back
        from frames rather than from our wallet."""
        gateway = WalkGateway([self.frames_job(), DoneJob(), DoneJob()])

        out = walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        assert out[0]["outcome"] is not None, "it was answered, not left to be paid for"
        assert out[0]["why_paid"] is None
        assert out[0]["outcome"]["way"] == "frames"
        assert out[0]["outcome"]["answered_free"] is True

    def test_the_cli_seats_were_reachable_at_all(self) -> None:
        """The precondition. Without `cli` in the list the gateway never places a blocked
        window on codex or opencode, and this whole case cannot happen."""
        gateway = WalkGateway([self.frames_job()])

        walk(gateway, [(0.0, 3600.0)])

        assert "cli" in gateway.asks[0]["channel"]

    def test_a_frames_window_sits_beside_file_windows_in_one_run(self) -> None:
        """Which is why the way is recorded per window and not per run: a long video
        routinely gets both, and the report has to say which was which."""
        gateway = WalkGateway([self.frames_job(), DoneJob(), DoneJob()])

        out = walk(gateway, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])
        ways = [r["outcome"]["way"] for r in out]

        assert ways == ["frames", "file", "file"], ways


class TestThePaidWindowIsShapedAsThePaidLegMustBe:
    """`analyze_window_paid`, which is the only place this code spends money.

    Three things §15.20 requires of a paid leg, each of which fails a whole run's worth of paid
    windows if it is wrong, and none of which was covered before: the channel is `api` alone,
    the ask carries **no transcript** (a paid-only ask refuses one -- "the paid call hears the
    sound itself" -- so sending one is a 400 on every paid window), and the request id is its
    own so a later free retry of the same window cannot rejoin the paid job.
    """

    @staticmethod
    def pay(gateway: Any, *, transcript: Any = None, index: int = 0) -> dict[str, Any]:
        return gf.analyze_window_paid(
            gateway,
            FakeArm(),
            "https://example.test/clip.mp4",
            "video/mp4",
            0.0,
            3600.0,
            "vid",
            "run",
            index,
            transcript=transcript,
        )

    def test_the_transcript_is_dropped_even_when_one_is_handed_in(self) -> None:
        """**The one that would 400 every paid window.** The caller passes a transcript for
        symmetry with the seat path; it must not reach the ask."""
        gateway = WalkGateway([DoneJob()])

        self.pay(
            gateway,
            transcript={"segments": [{"start_seconds": 0, "end_seconds": 5, "text": "hello"}]},
        )

        assert "transcript" not in gateway.asks[0] or not gateway.asks[0]["transcript"]

    def test_the_channel_is_the_paid_one_alone(self) -> None:
        gateway = WalkGateway([DoneJob()])

        self.pay(gateway)

        assert gateway.asks[0]["channel"] == ["api"], gateway.asks[0]["channel"]

    def test_the_paid_job_has_its_own_request_id(self) -> None:
        """So a free retry of the same window cannot rejoin the paid job -- the repeat-id
        rejoin is real, and a run that hit it would read one window's answer for another's."""
        paid = WalkGateway([DoneJob()])
        free = WalkGateway([DoneJob()])

        self.pay(paid, index=2)
        walk(free, [(0.0, 3600.0), (3600.0, 7200.0), (7200.0, 10800.0)])

        assert paid.asks[0]["request_id"] not in [a["request_id"] for a in free.asks]

    def test_it_asks_with_a_cap(self) -> None:
        """Never an uncapped paid ask."""
        gateway = WalkGateway([DoneJob()])

        self.pay(gateway)

        cap = gateway.asks[0]["cap_usd"]
        assert cap and 0 < cap <= gf.MAX_CAP_USD, cap
