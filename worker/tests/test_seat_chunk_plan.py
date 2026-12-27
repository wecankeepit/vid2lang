"""The seat chunk plan and the bitrate guard for videos too long for one ask.

Every figure checked here comes from the emitted pricing contract, not from a number typed
into a test: the point of reading `packages/shared/schema/pricing.json` is that the same video
costs the same on both sides of the language boundary.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

import pytest

from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import gemini_file as gf

THREE_HOURS = 10800.0


def sized(mbps: float, seconds: float = THREE_HOURS) -> int:
    """A file of this bitrate and length, in bytes."""
    return int(mbps * 1_000_000 / 8 * seconds)


class TestEgress:
    def test_it_is_priced_from_the_shared_contract(self) -> None:
        """A gigabyte costs what `packages/shared` says it costs, not what a test says."""
        import json

        rate = json.loads((gf.SCHEMA_DIR / "pricing.json").read_text())["gcs"][
            "usdPerGigabyteEgress"
        ]

        assert gf.egress_usd(1_000_000_000) == pytest.approx(rate)

    def test_it_scales_with_the_file(self) -> None:
        assert gf.egress_usd(2_000_000_000) == pytest.approx(2 * gf.egress_usd(1_000_000_000))

    def test_nothing_is_charged_for_nothing(self) -> None:
        assert gf.egress_usd(0) == 0.0


class TestPaidCost:
    def test_more_chunks_cost_more_for_the_same_seconds(self) -> None:
        """The whole reason a seat plan can cost more than today's paid plan."""
        assert gf.paid_cost_usd(3, THREE_HOURS) > gf.paid_cost_usd(2, THREE_HOURS)

    def test_the_difference_is_only_the_per_ask_overhead(self) -> None:
        """The video tokens do not depend on the split, because the chunks partition the same
        seconds. So one extra chunk costs exactly one prompt plus one assumed output."""
        p = gf._pricing()  # noqa: SLF001
        one_ask = (
            p["promptTokens"] * p["usdPerMillionInput"]
            + p["assumedOutputTokens"] * p["usdPerMillionOutput"]
        ) / 1_000_000

        delta = gf.paid_cost_usd(3, THREE_HOURS) - gf.paid_cost_usd(2, THREE_HOURS)

        assert delta == pytest.approx(one_ask)

    def test_a_zero_chunk_plan_is_priced_as_one_ask(self) -> None:
        assert gf.paid_cost_usd(0, THREE_HOURS) == gf.paid_cost_usd(1, THREE_HOURS)


class TestTheSpan:
    def test_the_clock_binds_at_a_low_bitrate(self) -> None:
        """Under about 0.93 Mbps an hour of video fits in the byte cap, so the hour decides."""
        assert gf.seat_span_seconds(sized(0.35), THREE_HOURS) == bv.WEB_MAX_SECONDS

    def test_the_bytes_bind_above_it(self) -> None:
        """A 400 MB cap on an hour-long window IS a bitrate cap, and 720p is usually over it.

        Planned at the duration cap alone, every one of these videos would fail its first ask
        on size and spend the plan's only retry.
        """
        span = gf.seat_span_seconds(sized(2.0), THREE_HOURS)

        assert span < bv.WEB_MAX_SECONDS
        assert span * (sized(2.0) / THREE_HOURS) <= bv.WEB_MAX_BYTES

    def test_the_planned_window_fits_the_byte_cap_with_room_to_spare(self) -> None:
        """**Under the cap, not at it**, whenever the bytes are what bind.

        A version without the headroom passed an at-or-under assertion, which is the thing the
        headroom exists to prevent: a stream copy starts at a keyframe and carries whatever
        bitrate that stretch happens to have, so a window planned to exactly 400 MB can come
        back over it. The cut is then refused ("ask for a shorter one") and the plan spends its
        only retry on arithmetic rather than on a real surprise.
        """
        for mbps in (0.93, 1.5, 2.0, 4.0, 8.0, 16.0):
            size = sized(mbps)
            span = gf.seat_span_seconds(size, THREE_HOURS)
            planned = span * (size / THREE_HOURS)
            if span == 60:
                continue  # the floor, where the guard refuses the route instead
            #: One second of slack for the integer floor in the span.
            allowed = bv.WEB_MAX_BYTES * gf.SEAT_WINDOW_HEADROOM + size / THREE_HOURS

            assert planned <= allowed, f"{mbps} Mbps planned {planned / 1024**2:.0f} MB"

    def test_a_window_the_clock_bound_may_use_the_whole_cap(self) -> None:
        """The control: the headroom is a byte-cap rule, not a blanket shrink. Below about
        0.93 Mbps the hour binds and the window is as long as the contract allows."""
        assert gf.seat_span_seconds(sized(0.35), THREE_HOURS) == bv.WEB_MAX_SECONDS

    def test_it_never_exceeds_what_the_contract_takes(self) -> None:
        assert gf.seat_span_seconds(1, THREE_HOURS) <= bv.WEB_MAX_SECONDS

    def test_an_absurd_bitrate_still_gives_a_usable_window(self) -> None:
        """A floor, so the plan degrades into the guard's refusal rather than into thousands
        of one-second asks."""
        assert gf.seat_span_seconds(sized(1000.0), THREE_HOURS) == 60


class TestThePlan:
    def test_it_covers_every_second_exactly_once(self) -> None:
        spans = gf.plan_seat_chunks(sized(2.0), THREE_HOURS)

        assert spans[0][0] == 0.0
        assert spans[-1][1] == THREE_HOURS
        for earlier, later in zip(spans, spans[1:], strict=False):
            assert later[0] == earlier[1], "contiguous: no gap and no overlap"

    def test_it_asks_for_no_overlap(self) -> None:
        """Deliberate, not an oversight. A stream copy already starts at the keyframe at or
        before the asked start, so every chunk after the first overlaps already; adding more
        would pay twice for those seconds."""
        spans = gf.plan_seat_chunks(sized(1.5), THREE_HOURS)

        assert all(later[0] >= earlier[1] for earlier, later in zip(spans, spans[1:], strict=False))

    def test_a_short_video_is_one_window(self) -> None:
        assert gf.plan_seat_chunks(sized(0.35, 600.0), 600.0) == [(0.0, 600.0)]

    def test_a_video_of_no_length_still_plans_something(self) -> None:
        assert gf.plan_seat_chunks(0, 0.0) == [(0.0, 0.0)]


class TestTheBitrateGuard:
    def test_an_ordinary_video_takes_the_seats(self) -> None:
        assert gf.seats_would_save(sized(1.5), THREE_HOURS)[0] is True

    def test_a_bitrate_whose_egress_eats_the_saving_does_not(self) -> None:
        taken, why = gf.seats_would_save(sized(8.0), THREE_HOURS)

        assert taken is False
        assert "8.00 Mbps" in why
        assert "would not save" in why

    def test_the_reason_names_the_margin_it_was_judged_against(self) -> None:
        """For `reportRouteWhy`: a run that skipped the seats should not read as a routing bug."""
        _taken, why = gf.seats_would_save(sized(8.0), THREE_HOURS)

        assert f"${gf.SEAT_MIN_SAVING_USD_PER_HOUR:.2f}" in why

    def test_the_threshold_is_per_hour_not_per_run(self) -> None:
        """So it means the same thing on a 70-minute video and a six-hour one.

        The same bitrate must give the same verdict at both lengths; a per-run threshold would
        pass long videos and fail short ones for no reason but their length.
        """
        for mbps in (1.5, 4.0, 8.0):
            short = gf.seats_would_save(sized(mbps, 4200.0), 4200.0)[0]
            long = gf.seats_would_save(sized(mbps, 21600.0), 21600.0)[0]

            assert short == long, f"{mbps} Mbps disagreed by length"

    def test_the_cut_off_is_computed_from_the_constants(self) -> None:
        """Not hard-coded. A change to the egress rate or the Gemini rates must move it.

        It lands near 5 Mbps on a three-hour video, which is higher than it first looks because
        the margin is per hour of video, not per run.
        """
        lo, hi = 0.1, 40.0
        for _ in range(60):
            mid = (lo + hi) / 2
            lo, hi = (
                (mid, hi) if gf.seats_would_save(sized(mid), THREE_HOURS)[0] else (lo, mid)
            )

        assert 4.0 < lo < 6.0, f"cut-off moved to {lo:.2f} Mbps"

    def test_a_video_of_no_length_is_not_refused_by_the_guard(self) -> None:
        """Nothing to divide by; the refusal would be arithmetic, not a judgement."""
        assert gf.seats_would_save(0, 0.0)[0] is True


class TestEgressIsNotVid2langSpend:
    """Egress decides a route; it must never reach the cap.

    bloomwinnow's Cloud Function reads our links and writes each cut to its own outbox, and the
    mini downloads from there -- so the ~$0.12/GB falls on bloomwinnow's project, not ours. It
    is still the owner's money, which is why `seats_would_save` weighs it. But it is not vid2lang
    spend, we cannot measure it, and the $25 cap bounds inference we are billed for. Charging
    it there would hold back reports to pay for a line we never see.
    """

    def test_it_is_used_for_the_routing_decision(self) -> None:
        """The control: if egress stopped mattering anywhere, the tests below would pass by
        being vacuous."""
        cheap = gf.seats_would_save(sized(1.5), THREE_HOURS)[0]
        dear = gf.seats_would_save(sized(8.0), THREE_HOURS)[0]

        assert cheap is True
        assert dear is False, "egress is what refuses this one"

    def test_only_one_place_in_the_worker_consults_it(self) -> None:
        """A source check, which proves only that nothing *else* calls it -- which is exactly
        the claim. `seats_would_save` is the single caller, and it returns a route, not a cost.
        """
        import re
        from pathlib import Path

        src = Path(gf.__file__).read_text(encoding="utf-8")
        #: Definition and call sites; the definition line is excluded by requiring a bare call.
        calls = re.findall(r"(?<!def )egress_usd\(", src)

        assert len(calls) == 1, f"egress_usd is called {len(calls)} times, not once"

    def test_the_usage_a_windowed_run_writes_never_includes_it(self) -> None:
        """The figure the cap reads is built from paid seconds alone. Asserted on the real
        helper rather than on a comment promising as much.
        """
        from vid2lang_worker import tasks

        records = [{"start": 0.0, "end": 3600.0}, {"start": 3600.0, "end": 7200.0}]
        outcomes = [
            {"answered_free": True, "input_tokens": 0, "output_tokens": 0},
            {"answered_free": True, "input_tokens": 0, "output_tokens": 0},
        ]

        usage = tasks._windows_usage(records, outcomes)  # noqa: SLF001

        assert usage["estimatedCostUsd"] == 0.0, "a wholly free run is charged nothing at all"
        #: And no field carries an egress figure under any name.
        for key, value in usage.items():
            assert "egress" not in key.lower(), f"{key} smuggles egress into usage"
            if isinstance(value, (int, float)):
                assert value != gf.egress_usd(sized(1.5)), f"{key} holds the egress figure"


class TestTheDownloadHeightIsByPurpose:
    """One height-by-purpose decision, and the two purposes are not the same.

    480p was approved for analysis on a matched-audio comparison; eyes stays at 720 because
    nothing has measured a lower resolution for the pictures route, and the comparison that
    approved 480p is the case most favourable to it (slide text is large and still). These
    tests pin which route gets which, that an unnamed purpose gets the cautious one, and that
    an unknown purpose is refused rather than guessed.
    """

    def test_analysis_asks_for_480(self) -> None:
        assert gf.MAX_HEIGHT_BY_PURPOSE["analysis"] == 480

    def test_eyes_stays_at_720(self) -> None:
        """**The one that would quietly lower the pictures route.**"""
        assert gf.MAX_HEIGHT_BY_PURPOSE["eyes"] == 720

    def test_they_are_not_the_same_height(self) -> None:
        """A control: if someone levels them, the two tests above could both still pass only
        because one was edited to match the other."""
        assert gf.MAX_HEIGHT_BY_PURPOSE["analysis"] < gf.MAX_HEIGHT_BY_PURPOSE["eyes"]

    def test_a_caller_must_name_its_purpose(self) -> None:
        """**There is no default, deliberately.**

        A default made dropping the argument silent, and dropping it is the edit that reverts
        analysis to 720 with the whole suite still green -- no test drives either call site.
        Required, the same edit is a `TypeError` on the first run instead of a resolution
        nobody chose.
        """
        with pytest.raises(TypeError):
            gf.download("vid", Path(tempfile.mkdtemp()), url="u")  # type: ignore[call-arg]

    def test_the_format_string_carries_the_purpose_height(self) -> None:
        """What yt-dlp is actually asked for -- the constants above prove nothing on their own
        if the format string ignores them."""
        seen: dict[str, Any] = {}

        class FakeYDL:
            def __init__(self, options: dict[str, Any]) -> None:
                seen.update(options)

            def __enter__(self) -> FakeYDL:
                return self

            def __exit__(self, *a: object) -> None:
                return None

            def download(self, targets: list[str]) -> None:
                #: Make the file the caller then looks for.
                (dest / "vid.mp4").write_bytes(b"x")

        import sys
        import types

        dest = Path(tempfile.mkdtemp())
        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL  # type: ignore[attr-defined]
        old = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = fake
        try:
            gf.download("vid", dest, url="https://example.test/v", purpose="analysis")
        finally:
            if old is not None:
                sys.modules["yt_dlp"] = old
            else:
                del sys.modules["yt_dlp"]

        fmt = seen["format"]
        rungs = fmt.split("/")

        #: The purpose's own height comes FIRST, so it is what yt-dlp takes when it exists.
        assert "height<=480" in rungs[0], fmt
        #: And nothing anywhere asks above the ceiling, nor leaves a rung unbounded -- the
        #: bug this replaced was a bare `best` at the end, which on a video with no stream at
        #: or below 480 would have taken 1080p or 4K.
        for rung in rungs:
            heights = [int(h) for h in re.findall(r"height<=(\d+)", rung)]
            assert heights, f"unbounded rung {rung!r} in {fmt}"
            assert max(heights) <= max(gf.MAX_HEIGHT_BY_PURPOSE.values()), fmt
        #: The fallback exists at all: a video with no 480p still gets the nearest below the
        #: ceiling rather than failing outright.
        assert any("height<=720" in rung for rung in rungs), fmt

    def test_an_unknown_purpose_is_refused_not_guessed(self) -> None:
        """A route added later must not get a resolution nobody measured for it."""
        with pytest.raises(ValueError, match="no measured height"):
            gf.download("vid", Path(tempfile.mkdtemp()), url="u", purpose="captions")
