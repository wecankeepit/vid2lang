"""The audio route: parts, the ask, the seams, the money, the switch.

Every gateway call here is a stand-in. What is proven is this module's own logic -- which
channel it names, what it does with an answer -- and the contract's rules as §15.21 states
them. That the real gateway answers as the stand-in does is proven only by the first real ask.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vid2lang_worker import audio_transcript as at
from vid2lang_worker import bloomwinnow_audio as ba
from vid2lang_worker import media
from vid2lang_worker import transcript as transcript_module
from vid2lang_worker.transcript import Segment, TranscriptUnavailable

# ----------------------------------------------------------------------------- helpers


def job(**kw: Any) -> ba.AudioJob:
    base: dict[str, Any] = {
        "status": "done",
        "finished": True,
        "audio_id": "aud_1",
        "timed": True,
        "schema_ok": True,
        "answered_by": "cli",
        "seat": {"surface": "Antigravity", "site": "antigravity", "model": "gemini"},
        "cost_usd": 0.0,
    }
    base.update(kw)
    return ba.AudioJob(**base)


def seg(start: float, end: float, text: str) -> dict[str, Any]:
    return {"start": start, "end": end, "text": text}


class FakeGateway:
    """Scripted answers, in the order asked; records every call it was given."""

    def __init__(self, answers: list[ba.AudioJob | Exception], measure: Any = None) -> None:
        self.answers = list(answers)
        self.asks: list[dict[str, Any]] = []
        self.measures: list[dict[str, Any]] = []
        self._measure = measure

    def measure_audio(self, url: str, start: float = 0.0, mime: str | None = None, **kw: Any):
        self.measures.append({"url": url, "start": start, "mime": mime})
        if isinstance(self._measure, Exception):
            raise self._measure
        return self._measure or ba.AudioMeasure(
            model="gemini-3.5-flash-lite", duration_sec=100.0, tokens=3200,
            estimated_cost_usd=0.0431, budget_usd=0.0431,
        )

    def ask_audio(self, url: str, request_id: str, channel: list[str], **kw: Any) -> ba.AudioJob:
        self.asks.append({"url": url, "request_id": request_id, "channel": channel, **kw})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def read_audio(self, audio_id: str, wait: int = 0) -> ba.AudioJob:  # pragma: no cover
        raise AssertionError("every scripted job here is already finished")


class Rig:
    def __init__(self, tmp_path: Path, answers: list, *, allow_paid: bool = False,
                 month: tuple[bool, str] = (True, ""), measure: Any = None) -> None:
        self.gateway = FakeGateway(answers, measure)
        self.uploaded: list[str] = []
        self.deleted: list[str] = []
        self.spend: list[tuple[float, str | None, int]] = []
        self.month_asked: list[float] = []
        self.cuts: list[tuple[float, float]] = []
        self.tmp = tmp_path

        def upload(path: Path, key: str) -> tuple[str, str]:
            self.uploaded.append(key)
            return f"obj/{key}", f"https://storage.example/{key}"

        def month_allows(cap: float) -> tuple[bool, str]:
            self.month_asked.append(cap)
            return month

        def cut(source: Path, start: float, end: float, dest: Path) -> None:
            self.cuts.append((start, end))
            dest.write_bytes(f"audio {start} {end}".encode())

        self.deps = at.Deps(
            gateway=self.gateway,  # type: ignore[arg-type]
            upload=upload,
            delete=self.deleted.append,
            allow_paid=allow_paid,
            month_allows=month_allows,
            record_spend=lambda cost, model, index: self.spend.append((cost, model, index)),
            cut=cut,
            sleep=lambda s: None,
        )

    def piece(self) -> Path:
        path = self.tmp / "p.mp3"
        path.write_bytes(b"x")
        return path


def speech(words: list[str], t0: float, per_word: float, per_segment: int) -> list[Segment]:
    """`words` spoken from `t0` at `per_word` seconds each, cut into segments of `per_segment`."""
    out: list[Segment] = []
    for i in range(0, len(words), per_segment):
        chunk = words[i : i + per_segment]
        out.append(
            Segment(
                start_seconds=round(t0 + i * per_word, 3),
                end_seconds=round(t0 + (i + len(chunk)) * per_word, 3),
                text=" ".join(chunk),
            )
        )
    return out


def text_of(segments: list[Segment]) -> list[str]:
    return [w for s in segments for w in s.text.split()]


TRUTH = [f"w{i}x" for i in range(240)]  # distinct, so a doubled word is visible


# ------------------------------------------------------------------------------- parts


class TestPlanParts:
    def test_a_short_file_is_one_part(self) -> None:
        assert at.plan_parts(125.0) == [(0.0, 125.0)]

    def test_nothing_is_no_parts(self) -> None:
        assert at.plan_parts(0) == []

    def test_a_31_minute_file_is_three_parts_overlapping_by_ten_seconds(self) -> None:
        spans = at.plan_parts(1872.7)
        assert len(spans) == 3
        assert spans[0][0] == 0.0 and spans[-1][1] == 1872.7
        for (_, end), (start, _) in zip(spans, spans[1:], strict=False):
            assert end - start == pytest.approx(at.OVERLAP_SECONDS)

    def test_no_part_is_over_the_gateway_ceiling_whatever_the_length(self) -> None:
        for total in [839.9, 840.0, 841.0, 869.9, 870.0, 871.0, 1700.0, 3 * 3600.0, 7312.4]:
            spans = at.plan_parts(total)
            assert all(end - start <= ba.MAX_PART_SECONDS for start, end in spans), total
            assert spans[-1][1] == pytest.approx(total)

    def test_a_tiny_tail_is_folded_into_the_part_before_it(self) -> None:
        spans = at.plan_parts(840.0 + 12.0)
        assert spans == [(0.0, 852.0)]

    def test_every_second_is_inside_some_part(self) -> None:
        total = 2500.0
        spans = at.plan_parts(total)
        covered = 0.0
        for start, end in spans:
            covered = max(covered, end) if start <= covered else covered
        assert covered == total


class TestRequestId:
    def args(self, **over: Any) -> dict[str, Any]:
        base = {"video_id": "vid", "attempt": 1, "start": 0.0, "end": 840.0, "digest": "ab",
                "channel": ["cli", "web"]}
        base.update(over)
        return base

    def test_the_same_part_asked_again_has_the_same_id(self) -> None:
        assert at.part_request_id(**self.args()) == at.part_request_id(**self.args())

    @pytest.mark.parametrize(
        "over",
        [{"start": 830.0, "end": 1670.0}, {"attempt": 2}, {"digest": "cd"},
         {"channel": ["cli", "web", "api"]}, {"video_id": "other"}],
    )
    def test_anything_that_makes_it_a_different_ask_makes_a_different_id(self, over: dict) -> None:
        assert at.part_request_id(**self.args(**over)) != at.part_request_id(**self.args())

    def test_two_long_video_ids_that_share_a_prefix_still_differ(self) -> None:
        a = at.part_request_id(**self.args(video_id="u" * 40 + "a"))
        b = at.part_request_id(**self.args(video_id="u" * 40 + "b"))
        assert a != b

    def test_it_fits_the_gateways_128_and_keeps_its_digest(self) -> None:
        rid = at.part_request_id(**self.args(video_id="x" * 200))
        assert len(rid) <= 128
        assert rid.startswith("audio:a1:0-840:")


# --------------------------------------------------------------------------- the client


class TestClientBody:
    client = ba.BloomwinnowAudio("key")

    def body(self, channel: list[str], **kw: Any) -> dict[str, Any]:
        return self.client._audio_body(ba.audio_object("https://s/x.mp3", 840.0), channel, **kw)

    def test_a_seat_ask_has_no_spend_and_names_the_start(self) -> None:
        body = self.body(["cli", "web"], request_id="r")
        assert body["kind"] == "audio" and body["channel"] == ["cli", "web"]
        assert body["audio"]["start"] == 840.0 and "spend" not in body and "measure" not in body

    def test_wait_is_never_sent_on_the_create(self) -> None:
        assert "wait" not in self.body(["cli", "web", "api"], request_id="r", cap_usd=0.1)

    def test_api_must_be_last(self) -> None:
        with pytest.raises(ba.BloomwinnowAudioError, match="only last"):
            self.body(["api", "cli"], request_id="r", cap_usd=0.1)

    def test_paid_needs_a_cap_and_a_seat_ask_refuses_one(self) -> None:
        with pytest.raises(ba.BloomwinnowAudioError, match="cap above 0"):
            self.body(["cli", "web", "api"], request_id="r")
        with pytest.raises(ba.BloomwinnowAudioError, match="only with api"):
            self.body(["cli", "web"], request_id="r", cap_usd=0.1)
        with pytest.raises(ba.BloomwinnowAudioError, match="only with api"):
            self.body(["cli"], request_id="r", measure=True)

    def test_a_cap_over_the_per_ask_ceiling_is_refused_locally(self) -> None:
        with pytest.raises(ba.BloomwinnowAudioError, match="ceiling"):
            self.body(["api"], request_id="r", cap_usd=15.01)

    def test_measure_asks_api_alone_with_no_spend(self) -> None:
        body = self.body(["api"], measure=True)
        assert body["measure"] is True and "spend" not in body

    def test_unknown_and_repeated_channels_are_refused(self) -> None:
        with pytest.raises(ba.BloomwinnowAudioError):
            self.body(["cli", "cli"], request_id="r")
        with pytest.raises(ba.BloomwinnowAudioError):
            self.body(["email"], request_id="r")


class TestJobParsing:
    def test_a_seat_answer(self) -> None:
        parsed = ba.audio_job({
            "status": "done", "audio_id": "aud_9", "timed": True, "schemaOk": True,
            "answeredBy": "cli", "channel": "cli", "costUsd": 0,
            "seat": {"surface": "Antigravity", "site": "antigravity"},
            "segments": [{"start": 840.5, "end": 842.0, "text": "hello"}, {"text": "  "}],
        })
        assert parsed.finished and parsed.answered_by == "cli" and parsed.audio_id == "aud_9"
        assert parsed.segments == [{"start": 840.5, "end": 842.0, "text": "hello"}]

    def test_the_paid_answer_reads_its_model_from_answered_by(self) -> None:
        parsed = ba.audio_job({"status": "done", "answeredBy": {"channel": "api",
                               "model": "gemini-3.5-flash-lite"}, "costUsd": 0.0123})
        assert parsed.answered_by == "api" and parsed.model == "gemini-3.5-flash-lite"
        assert parsed.cost_usd == 0.0123

    def test_a_running_job_is_not_finished_and_a_failed_one_is(self) -> None:
        assert not ba.audio_job({"status": "running"}).finished
        assert ba.audio_job({"status": "failed", "reason": "order_exhausted"}).finished

    def test_a_refusal_is_kept(self) -> None:
        parsed = ba.audio_job({"status": "failed", "reason": "refused",
                               "refusal": {"kind": "prohibited", "detail": "no"}})
        assert (parsed.refusal_kind, parsed.refusal_detail) == ("prohibited", "no")


class TestPaidSwitch:
    def db(self, data: dict | None, raises: bool = False) -> Any:
        doc = SimpleNamespace(exists=data is not None, to_dict=lambda: data)

        def get() -> Any:
            if raises:
                raise RuntimeError("blip")
            return doc

        return SimpleNamespace(document=lambda path: SimpleNamespace(get=get))

    def test_paid_is_on_unless_exactly_false_and_closed_on_a_read_error(self) -> None:
        assert ba.transcript_paid_allowed(self.db({})) is True
        assert ba.transcript_paid_allowed(self.db({"transcriptPaid": False})) is False
        assert ba.transcript_paid_allowed(self.db({"transcriptPaid": "no"})) is True
        assert ba.transcript_paid_allowed(self.db({}, raises=True)) is False


# ------------------------------------------------------------------------------ one part


class TestAskPart:
    def run(self, rig: Rig, start: float = 840.0, end: float = 1670.0) -> at.PartTranscript:
        return at.ask_part(rig.deps, rig.piece(), 1, start, end, video_id="vid", attempt=1)

    def test_a_seat_answers_free_and_the_gateways_times_are_kept_as_they_came(
        self, tmp_path: Path
    ) -> None:
        rig = Rig(tmp_path, [job(segments=[seg(840.5, 845.0, "hello there"),
                                           seg(845.0, 850.0, "second line")])])
        part = self.run(rig)
        # The gateway added the part's start; it must not be added again.
        assert [s.start_seconds for s in part.segments] == [840.5, 845.0]
        assert rig.gateway.asks[0]["start"] == 840.0
        assert rig.gateway.asks[0]["channel"] == ["cli", "web"]
        assert part.record["answeredBy"] == "cli" and part.record["seat"] == "antigravity"
        assert part.record["costUsd"] == 0.0 and part.timed
        assert rig.gateway.measures == []  # seats only: nothing to measure
        assert rig.deleted == [rig.uploaded and f"obj/{rig.uploaded[0]}"]

    def test_an_answer_with_times_outside_its_part_is_a_wrong_offset_and_fails(
        self, tmp_path: Path
    ) -> None:
        # What a second addition of the part's start (840) would look like.
        rig = Rig(tmp_path, [job(segments=[seg(1680.5, 1685.0, "doubled offset")])])
        with pytest.raises(at.PartFailed, match="outside the part"):
            self.run(rig)
        assert len(rig.deleted) == 1

    def test_an_untimed_answer_is_one_segment_over_the_part(self, tmp_path: Path) -> None:
        # The contract's untimed shape: ONE segment, spanning the part, with numbers on it.
        rig = Rig(tmp_path, [job(timed=False, segments=[seg(840.0, 1670.0, "all the words")])])
        part = self.run(rig)
        assert not part.timed and len(part.segments) == 1
        assert (part.segments[0].start_seconds, part.segments[0].end_seconds) == (840.0, 1670.0)

    def test_an_untimed_answer_whose_items_carry_no_times_is_also_one_segment(
        self, tmp_path: Path
    ) -> None:
        rig = Rig(tmp_path, [job(timed=False, segments=[])])
        rig.gateway.answers[0].segments = [{"start": None, "end": None, "text": "all the words"}]
        part = self.run(rig)
        assert not part.timed
        assert (part.segments[0].start_seconds, part.segments[0].end_seconds) == (840.0, 1670.0)

    def test_a_part_with_no_speech_is_empty_and_not_an_untimed_part(self, tmp_path: Path) -> None:
        # The gateway says "no speech" as `segments: []` with `timed: false`.
        rig = Rig(tmp_path, [job(timed=False, segments=[])])
        part = self.run(rig)
        assert part.segments == [] and part.timed and part.record["timed"]

    def test_a_missing_timed_flag_with_numbers_is_read_as_timed(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [job(timed=None, segments=[seg(841.0, 843.0, "x y z")])])
        assert self.run(rig).timed

    def test_paid_is_named_last_with_a_cap_of_the_measure_plus_15_percent(
        self, tmp_path: Path
    ) -> None:
        rig = Rig(tmp_path, [job(answered_by="api", model="gemini-3.5-flash-lite",
                                 seat={}, cost_usd=0.0205, segments=[seg(841, 842, "w")])],
                  allow_paid=True)
        part = self.run(rig)
        ask = rig.gateway.asks[0]
        assert ask["channel"] == ["cli", "web", "api"]
        assert ask["cap_usd"] == 0.05  # 0.0431 * 1.15 = 0.0496, up to the cent
        assert rig.month_asked == [0.05]
        assert rig.spend == [(0.0205, "gemini-3.5-flash-lite", 1)]
        assert part.record["costUsd"] == 0.0205 and part.record["answeredBy"] == "api"

    def test_the_month_having_no_room_means_seats_only(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [job(segments=[seg(841, 842, "w")])], allow_paid=True,
                  month=(False, "$24.99 spent of a $25.00 monthly cap"))
        part = self.run(rig)
        assert rig.gateway.asks[0]["channel"] == ["cli", "web"]
        assert rig.gateway.asks[0].get("cap_usd") is None
        assert "monthly cap" in part.record["paidLeg"]

    def test_a_measure_that_fails_means_seats_only_not_a_failed_part(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [job(segments=[seg(841, 842, "w")])], allow_paid=True,
                  measure=ba.BloomwinnowAudioError("no key"))
        self.run(rig)
        assert rig.gateway.asks[0]["channel"] == ["cli", "web"]

    def test_a_cap_over_the_ceiling_means_seats_only(self, tmp_path: Path) -> None:
        big = ba.AudioMeasure("m", 100.0, 1, 14.0, 14.0)
        rig = Rig(tmp_path, [job(segments=[seg(841, 842, "w")])], allow_paid=True, measure=big)
        self.run(rig)
        assert rig.gateway.asks[0]["channel"] == ["cli", "web"] and rig.month_asked == []

    def test_paid_not_allowed_never_measures_or_names_api(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [job(segments=[seg(841, 842, "w")])], allow_paid=False)
        self.run(rig)
        assert rig.gateway.measures == [] and "api" not in rig.gateway.asks[0]["channel"]

    def test_a_content_refusal_fails_typed_with_the_refusal_kept_and_no_paid_option(
        self, tmp_path: Path
    ) -> None:
        refused = job(status="failed", reason="refused", segments=[], refusal_kind="prohibited",
                      refusal_detail="Google refused", retryable=False)
        rig = Rig(tmp_path, [refused], allow_paid=True)
        with pytest.raises(at.PartFailed) as caught:
            self.run(rig)
        assert caught.value.reason == "transcription_refused"
        assert caught.value.refusal == {"kind": "prohibited", "detail": "Google refused"}
        assert caught.value.paid_option is None
        assert len(rig.gateway.asks) == 1  # nothing was re-asked on another channel

    def test_every_seat_failing_is_retryable_and_carries_the_paid_option(
        self, tmp_path: Path
    ) -> None:
        option = {"estimatedCostUsd": 0.04, "wouldPass": True}
        failed = job(status="failed", reason="order_exhausted", segments=[], paid_option=option,
                     passed_over=[{"site": "antigravity", "channel": "cli", "why": "deadline"}])
        rig = Rig(tmp_path, [failed])
        with pytest.raises(at.PartFailed) as caught:
            self.run(rig)
        assert caught.value.reason == "transcription_failed"
        assert caught.value.paid_option == option
        assert "antigravity" in str(caught.value) and "order_exhausted" in str(caught.value)

    def test_a_paid_part_that_then_fails_still_records_what_it_billed(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [job(answered_by="api", model="m", seat={}, cost_usd=0.03,
                                 segments=[seg(5000, 5001, "way outside")])], allow_paid=True)
        with pytest.raises(at.PartFailed):
            self.run(rig)
        assert rig.spend == [(0.03, "m", 1)]

    def test_the_upload_is_deleted_when_the_ask_raises(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [ba.BloomwinnowAudioError("expired_link")])
        with pytest.raises(ba.BloomwinnowAudioError):
            self.run(rig)
        assert len(rig.deleted) == 1


# --------------------------------------------------------------------------------- seams


def two_parts(
    a_per: int = 8, b_per: int = 7, b_words: list[str] | None = None
) -> list[at.PartTranscript]:
    """Part 0 = 0..60 s, part 1 = 50..110 s of a speaker saying TRUTH at 0.5 s a word."""
    a_words = TRUTH[:120]  # 0..60 s
    b = b_words if b_words is not None else TRUTH[100:220]  # 50..110 s
    return [
        at.PartTranscript(0, 0.0, 60.0, speech(a_words, 0.0, 0.5, a_per), True),
        at.PartTranscript(1, 50.0, 110.0, speech(b, 50.0, 0.5, b_per), True),
    ]


class TestSeams:
    def test_the_overlap_is_heard_once_with_no_word_doubled_or_lost(self) -> None:
        merged, seams = at.merge_parts(two_parts())
        assert text_of(merged) == TRUTH[:220]
        assert seams[0]["method"] == "text" and seams[0]["matchedWords"] >= at.MIN_MATCH_WORDS

    @pytest.mark.parametrize("a_per,b_per", [(3, 11), (12, 2), (20, 20), (1, 1)])
    def test_whatever_the_two_seats_segmentation(self, a_per: int, b_per: int) -> None:
        merged, _ = at.merge_parts(two_parts(a_per, b_per))
        assert text_of(merged) == TRUTH[:220]

    def test_the_merged_times_stay_in_order(self) -> None:
        merged, _ = at.merge_parts(two_parts())
        starts = [s.start_seconds for s in merged]
        assert starts == sorted(starts)

    def test_a_word_one_seat_heard_differently_costs_at_most_that_word(self) -> None:
        b = list(TRUTH[100:220])
        b[8] = "different"  # at 54 s, inside the overlap
        merged, seams = at.merge_parts(two_parts(b_words=b))
        words = text_of(merged)
        assert len(words) in (219, 220, 221)
        # nothing is doubled: every truth word appears at most once
        assert all(words.count(w) <= 1 for w in TRUTH[:220])
        assert seams[0]["method"] == "text"

    def test_with_no_run_of_words_in_common_the_join_is_the_middle_of_the_overlap(self) -> None:
        b = [f"other{i}" for i in range(120)]  # heard entirely differently
        merged, seams = at.merge_parts(two_parts(b_words=b))
        assert seams[0]["method"] == "time"
        # a segment starting before 55 s belongs to the left, after it to the right
        left = [s for s in merged if s.text.startswith("w")]
        right = [s for s in merged if s.text.startswith("other")]
        # a segment starting before the middle belongs to the left, one after it to the right
        assert max(s.start_seconds for s in left) < 55.0
        assert min(s.start_seconds for s in right) >= 55.0 - 3.5

    def test_a_match_at_the_wrong_time_is_not_trusted(self) -> None:
        # B opens with ten words identical to A's words at 56-61 s, but B puts them at 50-55 s:
        # the same words six seconds apart in absolute time are not the same speech heard twice.
        a = at.PartTranscript(0, 0.0, 60.0, speech(TRUTH[:120], 0.0, 0.5, 8), True)
        b_words = TRUTH[112:122] + [f"novel{i}" for i in range(110)]
        b = at.PartTranscript(1, 50.0, 110.0, speech(b_words, 50.0, 0.5, 7), True)
        _, seams = at.merge_parts([a, b])
        assert seams[0]["method"] == "time"

    def test_a_short_run_in_common_is_not_enough_to_cut_by(self) -> None:
        # Three words alike at the right time, the rest heard differently: that is a coincidence
        # of common words as often as it is the same speech, so the join falls to time.
        a_words = TRUTH[:120]
        b_words = [f"novel{i}" for i in range(120)]
        b_words[12:15] = a_words[112:115]  # b's word 12 is at 56 s, as a's word 112 is
        a = at.PartTranscript(0, 0.0, 60.0, speech(a_words, 0.0, 0.5, 8), True)
        b = at.PartTranscript(1, 50.0, 110.0, speech(b_words, 50.0, 0.5, 7), True)
        _, seams = at.merge_parts([a, b])
        assert seams[0]["method"] == "time"

    def test_an_untimed_part_is_joined_by_its_words(self) -> None:
        a = at.PartTranscript(0, 0.0, 60.0,
                              [Segment(0.0, " ".join(TRUTH[:120]), 60.0)], False)
        b = at.PartTranscript(1, 50.0, 110.0, speech(TRUTH[100:220], 50.0, 0.5, 7), True)
        merged, seams = at.merge_parts([a, b])
        assert seams[0]["method"] == "text"
        assert text_of(merged) == TRUTH[:220]

    def test_untimed_with_nothing_in_common_joins_whole_and_says_none(self) -> None:
        a = at.PartTranscript(0, 0.0, 60.0, [Segment(0.0, "alpha beta gamma delta", 60.0)], False)
        b = at.PartTranscript(1, 50.0, 110.0, [Segment(50.0, "one two three four", 110.0)], False)
        merged, seams = at.merge_parts([a, b])
        assert seams[0]["method"] == "none" and len(merged) == 2

    def test_three_parts_join_to_one_run(self) -> None:
        words = [f"t{i}q" for i in range(300)]  # 0..150 s
        parts = [
            at.PartTranscript(0, 0.0, 60.0, speech(words[:120], 0.0, 0.5, 8), True),
            at.PartTranscript(1, 50.0, 110.0, speech(words[100:220], 50.0, 0.5, 6), True),
            at.PartTranscript(2, 100.0, 150.0, speech(words[200:300], 100.0, 0.5, 9), True),
        ]
        merged, seams = at.merge_parts(parts)
        assert text_of(merged) == words
        assert [s["method"] for s in seams] == ["text", "text"]

    def test_a_single_part_has_no_seam(self) -> None:
        only = at.PartTranscript(0, 0.0, 60.0, speech(TRUTH[:120], 0.0, 0.5, 8), True)
        merged, seams = at.merge_parts([only])
        assert text_of(merged) == TRUTH[:120] and seams == []

    def test_split_at_cuts_a_segment_and_interpolates_the_edge(self) -> None:
        left, right = at.split_at([Segment(10.0, "a b c d", 14.0)], 1)
        assert (left[0].text, left[0].end_seconds) == ("a", 11.0)
        assert (right[0].text, right[0].start_seconds) == ("b c d", 11.0)


# ------------------------------------------------------------------- the whole transcript


class TestTranscribe:
    def run(self, rig: Rig, duration: float, **kw: Any):
        return at.transcribe(
            Path("whole.mp3"), rig.deps, video_id="vid", duration=duration,
            workdir=rig.tmp, **kw,
        )

    def three_part_answers(self) -> list[ba.AudioJob]:
        spans = at.plan_parts(1872.7)
        words = [f"u{i}z" for i in range(4000)]
        out = []
        seats = ["antigravity", "hermes", "antigravity"]
        for i, (start, end) in enumerate(spans):
            first = int(start * 2)
            last = int(end * 2)
            part = words[first:last]
            segs = [seg(start + j * 4.0, min(start + j * 4.0 + 4.0, end),
                       " ".join(part[j * 8 : j * 8 + 8]))
                    for j in range((len(part) + 7) // 8)]
            out.append(job(audio_id=f"aud_{i}", segments=segs,
                           seat={"site": seats[i], "surface": seats[i].title()}))
        self.words = words
        return out

    def test_a_long_file_is_asked_in_parts_and_comes_back_whole(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, self.three_part_answers())
        result = self.run(rig, 1872.7, language="en")
        assert len(rig.gateway.asks) == 3
        assert [a["start"] for a in rig.gateway.asks] == [s for s, _ in at.plan_parts(1872.7)]
        assert text_of(result.segments) == self.words[: int(1872.7 * 2)]
        assert result.source == "bloomwinnow_audio" and result.language == "en"
        assert "whisper" not in result.source and "whisper" not in (result.detail or "").lower()
        assert "antigravity x2" in result.detail and "hermes" in result.detail

    def test_each_part_records_who_answered_and_what_it_cost(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, self.three_part_answers())
        result = self.run(rig, 1872.7)
        parts = result.transcription["parts"]
        assert [p["seat"] for p in parts] == ["antigravity", "hermes", "antigravity"]
        assert [p["costUsd"] for p in parts] == [0.0, 0.0, 0.0]
        assert result.transcription["paid"] is False and result.transcription["costUsd"] == 0.0
        assert [s["method"] for s in result.transcription["seams"]] == ["text", "text"]
        assert result.as_dict()["transcription"]["parts"][1]["jobId"] == "aud_1"

    def test_a_paid_part_is_in_the_label_and_the_total(self, tmp_path: Path) -> None:
        answers = [job(segments=[seg(1, 5, "one two three four five six")]),]
        rig = Rig(tmp_path, [job(answered_by="api", model="gemini-3.5-flash-lite", seat={},
                                 cost_usd=0.0123, segments=[seg(1, 5, "one two three")])],
                  allow_paid=True)
        del answers
        result = self.run(rig, 100.0)
        assert result.transcription["paid"] and result.transcription["costUsd"] == 0.0123
        assert "paid gemini-3.5-flash-lite" in result.detail

    def test_the_hallucination_filter_runs_on_the_result(self, tmp_path: Path) -> None:
        loop = " ".join(["thank you so much"] * 8)
        rig = Rig(tmp_path, [job(segments=[
            seg(1, 5, "a real sentence about the budget"),
            seg(5, 9, loop),
            seg(9, 13, "another real sentence that follows on"),
        ])])
        result = self.run(rig, 100.0)
        assert [s.text for s in result.segments] == [
            "a real sentence about the budget", "another real sentence that follows on"]
        assert result.transcription["droppedByFilter"] == 1
        assert result.validation.dropped_total == 1

    def test_no_speech_is_the_no_speech_source_and_says_whose_reading_it_is(
        self, tmp_path: Path
    ) -> None:
        rig = Rig(tmp_path, [job(segments=[], timed=False)])
        result = self.run(rig, 100.0)
        assert result.source == "none_no_speech" and result.segments == []
        assert "seat's reading" in result.validation.checks[0].detail
        assert result.transcription["parts"][0]["seat"] == "antigravity"
        assert result.transcription["untimedParts"] == []

    def test_a_failing_part_fails_the_transcript_and_keeps_the_ones_already_billed(
        self, tmp_path: Path
    ) -> None:
        answers = [
            job(answered_by="api", model="m", seat={}, cost_usd=0.02,
                segments=[seg(1, 5, "words here")]),
            job(status="failed", reason="order_exhausted", segments=[]),
        ]
        rig = Rig(tmp_path, answers, allow_paid=True)
        with pytest.raises(at.PartFailed) as caught:
            self.run(rig, 1872.7)
        assert caught.value.part == 1
        assert rig.spend == [(0.02, "m", 0)]
        assert len(rig.deleted) == 2  # both uploads cleaned up

    def test_every_part_is_cut_from_the_one_file_and_not_left_behind(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, self.three_part_answers())
        self.run(rig, 1872.7)
        assert rig.cuts == at.plan_parts(1872.7)
        assert list(tmp_path.glob("part-*.mp3")) == []


# ---------------------------------------------------------- the seam into the transcript path


class TestTranscriberHook:
    def tracks(self) -> Any:
        return SimpleNamespace(manual=None, auto=None, duration_seconds=100,
                               detected_language="en", declared_language=None, heatmap=None)

    def test_for_video_uses_the_transcriber(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(transcript_module, "fetch_tracks", lambda *a, **k: self.tracks())
        monkeypatch.setattr(
            transcript_module, "download_audio", lambda *a, **k: tmp_path / "a.mp3"
        )

        seen: list[tuple] = []

        def transcriber(audio: Path, auto: Any, language: str | None):
            seen.append((audio.name, auto, language))
            return transcript_module.Transcript(
                source="bloomwinnow_audio",
                segments=[Segment(0.0, "hello there everyone", 2.0)],
            )

        result = transcript_module.for_video("vid", transcriber=transcriber)
        assert result.source == "bloomwinnow_audio"
        assert seen == [("a.mp3", None, "en")]  # the language is the video's own, as metadata

    def test_without_a_transcriber_it_fails_typed_and_nothing_else_runs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No fallback: a missing transcriber is a typed failure, not another route."""
        monkeypatch.setattr(transcript_module, "fetch_tracks", lambda *a, **k: self.tracks())
        monkeypatch.setattr(
            transcript_module, "download_audio", lambda *a, **k: tmp_path / "a.mp3"
        )
        monkeypatch.setattr(transcript_module, "_unreadable", lambda *a, **k: False)
        with pytest.raises(TranscriptUnavailable) as caught:
            transcript_module.for_video("vid")
        assert caught.value.reason == "transcription_failed"
        assert "no transcriber" in str(caught.value)

    def test_a_whisper_transcript_has_no_transcription_key(self) -> None:
        plain = transcript_module.Transcript(source="whisper_large_v3", segments=[])
        assert "transcription" not in plain.as_dict()

    def test_a_refusal_is_a_typed_reason_the_task_can_record(self) -> None:
        assert "transcription_refused" in transcript_module.TRANSCRIPT_FAILURE_REASONS
        err = TranscriptUnavailable("transcription_refused", "refused")
        assert err.reason == "transcription_refused"


class TestTranscriberLogging:
    def test_the_audio_line_is_logged_when_the_transcriber_runs_not_when_it_is_built(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from vid2lang_worker import media

        built: list[int] = []
        monkeypatch.setattr(at, "build_deps", lambda *a, **k: built.append(1) or object())
        monkeypatch.setattr(media, "probe", lambda path: {"durationSeconds": 321.0})
        monkeypatch.setattr(at, "transcribe", lambda *a, **k: "SENTINEL")
        with caplog.at_level(logging.INFO, logger="vid2lang.audio_transcript"):
            run = at.transcriber_for(object(), object(), object(), "vid", 1)
            assert "transcribing" not in caplog.text  # built, not yet used
            # A worker with no bloomwinnow key must still serve captions-only jobs, so the
            # collaborators (and their key check) are built when the audio is transcribed.
            assert built == []
            assert run(tmp_path / "a.mp3", None, None) == "SENTINEL"
        assert built == [1]
        assert "vid: transcribing 321 s of audio through bloomwinnow" in caplog.text


# --------------------------------------------------- repeats: a line said twice is kept


APOLLO = "We choose to go to the moon."


def spoken_lines(texts: list[str], gap: float = 0.7) -> list[SimpleNamespace]:
    out, t = [], 10.3
    for text in texts:
        out.append(SimpleNamespace(start=round(t, 2), end=round(t + 2.0, 2), text=text))
        t += 2.0 + gap
    return out


class TestRepeats:
    """Kennedy says it twice. People do; a loop is three or more in a row (
    2026-12-18). Whisper keeps the rule it was written with."""

    def kept(self, texts: list[str]) -> list[str]:
        kept, _, _ = transcript_module.filter_hallucinations(spoken_lines(texts))
        return [s.text for s in kept]

    def test_the_apollo_shape_two_copies_are_both_kept(self) -> None:
        assert self.kept([APOLLO, APOLLO, "in this decade and do the other things"]) == [
            APOLLO, APOLLO, "in this decade and do the other things"]

    def test_a_three_fold_run_keeps_the_first_only(self) -> None:
        assert self.kept(["before it began here", APOLLO, APOLLO, APOLLO, "after it ended"]) == [
            "before it began here", APOLLO, "after it ended"]

    def test_a_fifteen_fold_run_keeps_the_first_only(self) -> None:
        assert self.kept([APOLLO] * 15) == [APOLLO]

    def test_two_identical_lines_far_apart_are_both_kept(self) -> None:
        texts = [APOLLO, "something else entirely", "and another line", "and one more here", APOLLO]
        assert self.kept(texts) == texts

    def test_two_runs_of_two_separated_by_a_line_are_all_kept(self) -> None:
        texts = [APOLLO, APOLLO, "in between these two", APOLLO, APOLLO]
        assert self.kept(texts) == texts

    def test_a_loop_is_found_wherever_it_sits(self) -> None:
        texts = ["start of it", APOLLO, APOLLO, APOLLO, APOLLO, "middle", "x y z", "again", "x y z"]
        assert self.kept(texts) == ["start of it", APOLLO, "middle", "x y z", "again", "x y z"]

    def test_the_copies_dropped_from_a_loop_are_recorded(self) -> None:
        _, dropped, recorded = transcript_module.filter_hallucinations(
            spoken_lines([APOLLO] * 4))
        assert len(dropped) == 3 and len(recorded) == 3
        assert {r.reason for r in recorded} == {"duplicate"}
        assert [round(r.start_seconds, 1) for r in recorded] == [13.0, 15.7, 18.4]

    def test_the_other_tests_still_run_on_this_route(self) -> None:
        looping = " ".join(["thank you so much"] * 8)
        assert self.kept(["a real line of speech here", looping]) == ["a real line of speech here"]

    def test_the_audio_route_keeps_a_line_said_twice(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, [job(segments=[seg(10.3, 12.3, APOLLO), seg(13.0, 14.8, APOLLO),
                                           seg(21.3, 25.0, "in this decade and do the others")])])
        result = at.transcribe(
            Path("w.mp3"), rig.deps, video_id="v", duration=40.0, workdir=tmp_path
        )
        assert [s.text for s in result.segments].count(APOLLO) == 2
        assert result.transcription["droppedByFilter"] == 0


class TestAgreementCheckName:
    def test_the_audio_route_names_its_agreement_check_for_what_it_compares(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        words = "the quick brown fox jumps over the lazy dog today"
        auto = transcript_module.Transcript(
            source="youtube_auto", segments=[Segment(0.0, words, 6.0)])
        tracks = SimpleNamespace(manual=None, auto=auto, duration_seconds=100,
                                 detected_language="en", declared_language=None, heatmap=None)
        monkeypatch.setattr(transcript_module, "fetch_tracks", lambda *a, **k: tracks)
        monkeypatch.setattr(transcript_module, "download_audio", lambda *a, **k: tmp_path / "a.mp3")
        heard = transcript_module.Transcript(
            source="bloomwinnow_audio", segments=[Segment(0.0, words, 6.0)])
        result = transcript_module.for_video("vid", transcriber=lambda a, auto, lang: heard)
        names = [c.name for c in result.validation.checks]
        assert "audio_agreement" in names and "whisper_agreement" not in names


class TestRepeatFloor:
    """A short line said three times is a person, not a loop."""

    def kept(self, texts: list[str]) -> list[str]:
        kept, _, _ = transcript_module.filter_hallucinations(spoken_lines(texts))
        return [s.text for s in kept]

    def test_yes_said_three_times_survives(self) -> None:
        assert self.kept(["Yes.", "Yes.", "Yes."]) == ["Yes.", "Yes.", "Yes."]

    def test_three_words_repeated_fifteen_times_survives(self) -> None:
        assert self.kept(["Thank you all."] * 15) == ["Thank you all."] * 15

    def test_four_words_is_the_floor_and_a_loop_of_them_collapses(self) -> None:
        assert self.kept(["Thank you all. Bye."] * 4) == ["Thank you all. Bye."]

    def test_a_short_run_does_not_hide_a_real_loop_beside_it(self) -> None:
        loop = "we choose to go to the moon"
        short = ["Yes."] * 3
        assert self.kept([*short, loop, loop, loop]) == [*short, loop]


class TestAttemptToken:
    def task(self, task_id: str, attempts: int) -> Any:
        from vid2lang_worker.queue import Task

        return Task(task_id=task_id, type="transcript", video_id="v", job_id=None, run_id=None,
                    attempts=attempts)

    def test_a_retry_through_a_new_task_is_a_new_job_at_the_gateway(self) -> None:
        from vid2lang_worker import tasks

        first = tasks.audio_attempt_token(self.task("taskAAAA", 1))
        retry = tasks.audio_attempt_token(self.task("taskBBBB", 1))
        again = tasks.audio_attempt_token(self.task("taskAAAA", 2))
        ids = {
            at.part_request_id("vid", token, 0.0, 300.0, "dg", ["cli", "web"])
            for token in (first, retry, again)
        }
        assert len(ids) == 3

    def test_the_same_task_and_attempt_is_stable_and_never_below_one(self) -> None:
        from vid2lang_worker import tasks

        assert tasks.audio_attempt_token(self.task("t", 0)) == tasks.audio_attempt_token(
            self.task("t", 1))
        assert len(at.part_request_id("v" * 40, tasks.audio_attempt_token(
            self.task("x" * 20, 3)), 0.0, 870.0, "d", ["cli", "web", "api"])) <= 128

    def test_the_transcript_task_hands_the_audio_route_that_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from vid2lang_worker import media, tasks

        seen: dict[str, Any] = {}
        monkeypatch.setattr(
            at, "transcriber_for", lambda *a, **k: seen.setdefault("args", a) or None
        )
        monkeypatch.setattr(tasks, "storage_for", lambda cfg: object())
        monkeypatch.setattr(media, "source_for", lambda *a: SimpleNamespace(is_upload=False))

        def stop(*a: Any, **k: Any) -> Any:
            raise RuntimeError("stop here")

        monkeypatch.setattr(transcript_module, "for_video", stop)
        task = self.task("taskCCCC", 2)
        with pytest.raises(RuntimeError, match="stop here"):
            tasks.run_transcript_task(task, MagicMock(), MagicMock())
        assert seen["args"][3:] == ("v", "taskCCCC-2")


class TestRetryDoesNotDemote:
    """A retry publishes the captions first. It must not do that over a transcript that cost
    real work, because the audio step can then fail and leave only the captions."""

    def run_retry(
        self, stored: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[list[str], Any]:
        from unittest.mock import MagicMock

        from vid2lang_worker import tasks

        written: list[str] = []

        class Store:
            def write_transcript(self, video_id: str, payload: dict[str, Any]) -> str:
                written.append(payload["source"])
                return "p"

        db = MagicMock()
        doc = db.collection.return_value.document.return_value
        doc.get.return_value.to_dict.return_value = {"transcriptSource": stored, "url": None}
        monkeypatch.setattr(tasks, "storage_for", lambda cfg: Store())
        monkeypatch.setattr(tasks, "_user_settings", lambda d: {
            "whisperModelSize": "m", "whisperMaxMinutes": 1, "reportLanguage": "en"})
        monkeypatch.setattr(media, "source_for", lambda *a: SimpleNamespace(is_upload=False))

        def fake(video_id: str, **kw: Any) -> Any:
            kw["on_interim"](transcript_module.Transcript(
                source="youtube_auto", segments=[Segment(0.0, "a b c d", 2.0)]))
            raise RuntimeError("download 403")

        monkeypatch.setattr(transcript_module, "for_video", fake)
        with pytest.raises(RuntimeError, match="403"):
            tasks.run_transcript_task(TestAttemptToken().task("t", 1), MagicMock(), db)
        return written, doc

    @pytest.mark.parametrize(
        "stored", ["bloomwinnow_audio", "whisper_large_v3", "youtube_manual", "none_no_speech"]
    )
    def test_a_costly_stored_transcript_is_not_overwritten(
        self, stored: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written, doc = self.run_retry(stored, monkeypatch)
        assert written == []
        assert any(c.args and c.args[0] == {"transcriptStatus": "ready"}
                   for c in doc.set.call_args_list)

    @pytest.mark.parametrize("stored", [None, "youtube_auto", "gemini_nonverbatim"])
    def test_anything_cheaper_is_still_replaced_by_the_interim(
        self, stored: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written, _ = self.run_retry(stored, monkeypatch)
        assert written == ["youtube_auto"]


class TestForUpload:
    """An uploaded file goes straight to the transcriber; with none there is no other route."""

    def rig(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, minutes: float) -> None:
        from vid2lang_worker import media

        monkeypatch.setattr(media, "extract_audio", lambda path, tmp: tmp_path / "a.mp3")
        monkeypatch.setattr(media, "probe", lambda path: {"durationSeconds": minutes * 60})

    def test_the_transcriber_gets_the_audio_and_no_hint(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self.rig(monkeypatch, tmp_path, minutes=5)
        seen: list[tuple] = []

        def transcriber(audio: Path, auto: Any, language: str | None):
            seen.append((audio.name, auto, language))
            return transcript_module.Transcript(source="bloomwinnow_audio", segments=[])

        result = transcript_module.for_upload("up", tmp_path / "f.mp4", transcriber=transcriber)
        assert result.source == "bloomwinnow_audio"
        assert seen == [("a.mp3", None, None)]

    def test_without_a_transcriber_it_fails_typed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self.rig(monkeypatch, tmp_path, minutes=5)
        with pytest.raises(TranscriptUnavailable) as caught:
            transcript_module.for_upload("up", tmp_path / "f.mp4")
        assert caught.value.reason == "transcription_failed"
        assert "no transcriber" in str(caught.value)

    def test_past_the_ceiling_nothing_is_asked_of_any_transcriber(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self.rig(monkeypatch, tmp_path, minutes=200)

        def transcriber(*a: Any) -> Any:
            raise AssertionError("the ceiling must stop it before any ask")

        result = transcript_module.for_upload(
            "up", tmp_path / "f.mp4", max_whisper_minutes=120, transcriber=transcriber
        )
        assert result.source == "none_no_speech"
        assert "transcription ceiling" in result.detail
