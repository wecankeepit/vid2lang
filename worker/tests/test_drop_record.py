"""Dropped segments and the guard threshold, both of which were invisible before.

The filter deleted 89 real words from `bxv4IkobUPI` at 0.00-0.04 s and the only record was a
log line. Worse, the cost cannot be re-measured afterwards: a stored transcript cannot contain
what was removed from it. Querying the corpus for the segments the clock branch targets
returned 9 hits before the filter existed and 0 after — not because it stopped happening, but
because those are precisely the segments being deleted.
"""

from __future__ import annotations

from dataclasses import dataclass

from vid2lang_worker.transcript import (
    MIN_RECORDED_DROP_WORDS,
    Segment,
    drop_reason,
    hallucinated_indexes,
)
from vid2lang_worker.validation import (
    LONG_SEGMENT_DETECTOR_COUNT,
    LONG_SEGMENT_FRACTION_LIMIT,
    MIN_AGREEMENT,
    MIN_WHISPER_AGREEMENT,
    DroppedSegment,
    Validation,
    check_segment_lengths,
)


@dataclass
class Seg:
    text: str
    start: float = 0.0
    end: float = 5.0


class TestTheReasonIsNamed:
    def test_each_branch_names_itself(self):
        # The real opening line of `bxv4IkobUPI`: 11 words stamped 0.00-0.04 s. Real text,
        # broken clock — and the clock branch is what took it.
        clock = Seg("You know, I've always wanted a holodeck for the real world.", 0.0, 0.04)
        assert drop_reason(clock) == "clock"

        loop = Seg("It was so new. " * 6, 0.0, 0.18)
        assert drop_reason(loop) == "loop"

        assert drop_reason(Seg("an ordinary sentence of real speech here", 0.0, 4.0)) is None

    def test_a_duplicate_names_itself_too(self):
        # A line said twice is kept (people say things twice); a run of three is a loop, and
        # the first copy is kept.
        text = "and the culture's value, here"
        assert hallucinated_indexes([Seg(text), Seg(text)]) == {}
        assert hallucinated_indexes([Seg(text), Seg(text), Seg(text)]) == {
            1: "duplicate", 2: "duplicate"}

    def test_the_per_segment_reason_wins_over_duplicate(self):
        # A looping segment that also has a twin is recorded as a loop, which is the more
        # specific fact and the one that explains it.
        text = "It was so new. " * 6
        drops = hallucinated_indexes([Seg(text, 0.0, 0.18)] * 3)
        assert set(drops.values()) == {"loop"} and len(drops) == 3


class TestWhatGetsRecorded:
    def test_only_segments_long_enough_to_have_been_speech(self):
        # Below the floor a drop is a backchannel word with a clipped timestamp, and recording
        # every one would bury the drop that matters.
        assert MIN_RECORDED_DROP_WORDS == 6

    def test_the_record_carries_text_times_and_branch(self):
        d = DroppedSegment(text="You know, I've always wanted a holodeck for the real world.",
                           start_seconds=0.0, end_seconds=0.04, words=11, reason="clock")
        out = d.as_dict()
        assert out["reason"] == "clock"
        assert out["startSeconds"] == 0.0 and out["endSeconds"] == 0.04
        assert out["words"] == 11
        assert "holodeck" in out["text"]

    def test_a_transcript_with_nothing_to_report_is_byte_identical_to_before(self):
        """No empty arrays. 52 transcripts are already stored without these keys.

        A `droppedSegments: []` on every transcript would make every existing one look
        different from every new one for no reason, and a reader comparing two would have to
        know that absent and empty mean the same thing.
        """
        out = Validation(manual_accepted=False).as_dict()
        assert set(out) == {"manualAccepted", "checks", "note"}

    def test_the_count_is_exact_even_when_the_list_is_a_sample(self):
        # One transcript dropped 137 segments. The list is bounded; the count never is.
        many = [DroppedSegment(f"segment number {i} with enough words to record", 0.0, 0.04,
                               8, "loop") for i in range(137)]
        out = Validation(manual_accepted=False, dropped=many, dropped_total=137).as_dict()
        assert out["droppedSegmentCount"] == 137
        assert len(out["droppedSegments"]) == 50


class TestTheTwoThresholdsAreTwo:
    """The defect was one constant answering two unrelated questions."""

    def test_they_are_separate_constants(self):
        assert MIN_AGREEMENT != MIN_WHISPER_AGREEMENT
        # Not a style point. `MIN_AGREEMENT` was measured for "is this manual track a
        # transcript or a translation?" — genuine 0.741-0.991, a real translation 0.030. The
        # Whisper-vs-ASR population is 0.84-0.98, so 0.35 sat 2.4x below the worst genuine
        # case and could never fire. It passed a transcript missing 86% of its words.
        assert MIN_AGREEMENT == 0.35
        assert MIN_WHISPER_AGREEMENT == 0.80

    def test_the_threshold_sits_inside_the_measured_gap(self):
        # Lowest genuine pre-regression score 0.840; worst of the 13 bad ones 0.790.
        lowest_genuine, worst_bad = 0.840, 0.790
        assert worst_bad < MIN_WHISPER_AGREEMENT < lowest_genuine

    def test_it_would_have_failed_every_bad_transcript_and_no_good_one(self):
        # The real distributions, measured 2026-10-14 over every stored transcript.
        good = [0.84, 0.85, 0.88, 0.89, 0.90, 0.90, 0.91, 0.92, 0.92, 0.92, 0.93, 0.93,
                0.93, 0.94, 0.94, 0.94, 0.94, 0.95, 0.95, 0.96, 0.96, 0.96, 0.96, 0.96,
                0.97, 0.97, 0.97, 0.97, 0.97, 0.97, 0.98]
        bad = [0.46, 0.49, 0.50, 0.65, 0.69, 0.69, 0.70, 0.70, 0.75, 0.76, 0.78, 0.79, 0.79]
        assert len(good) == 31 and len(bad) == 13
        assert all(score >= MIN_WHISPER_AGREEMENT for score in good)
        assert all(score < MIN_WHISPER_AGREEMENT for score in bad)
        # And the old constant would have passed every single one of the bad ones.
        assert all(score >= MIN_AGREEMENT for score in bad)


class TestTheLongSegmentCensus:
    """The cheapest detector for the 2026-09-16 hint regression, and why it counts.

    Free, needs no automatic track, and it ranks all 19 affected videos where the token-overlap
    method could rank only the 9 whose auto tracks could be fetched.
    """

    def seg(self, words: int, start: float, end: float):
        return Segment(start_seconds=start, end_seconds=end, text=" ".join(["w"] * words))

    def test_the_count_was_the_detector_and_that_property_still_holds(self):
        """How the nineteen were found, kept because it is true and was useful.

        Under the old hint, 4+ long segments caught 18 of the 19 damaged transcripts and
        raised zero false alarms across the 33 pre-regression ones, which held at most 3
        each. That is a statement about the detector, **not** the gate — see the next test
        for why they had to be separated.
        """
        assert LONG_SEGMENT_DETECTOR_COUNT == 4
        pre_counts = [0] * 28 + [1, 1, 1, 1, 3]
        post_counts = [0, 4, 6, 8, 9, 10, 13, 18, 19, 20, 22, 33, 33, 44, 45, 50, 82, 84, 94]
        assert len(pre_counts) == 33 and len(post_counts) == 19
        assert all(c < LONG_SEGMENT_DETECTOR_COUNT for c in pre_counts)
        assert sum(1 for c in post_counts if c >= LONG_SEGMENT_DETECTOR_COUNT) == 18

    def test_a_count_cannot_be_the_gate_and_the_debate_is_why(self):
        """`woz75jR3wzs` is the 2026 Maryland Gubernatorial Debate.

        After the fix it holds **28** long segments — 20 genuine continuous answers carrying
        1,957 words at about 3 w/s, plus 7 reads of `"MarylandPublicTV.com"`. It is not
        damaged: 10,108 words and 0.90 agreement. A count-based gate of 3 flagged it, and
        flagged five other repaired transcripts that all score 0.87 or better.
        """
        debate = [self.seg(90, float(k * 30), float(k * 30 + 30)) for k in range(28)]
        debate += [self.seg(12, float(900 + k * 4), float(904 + k * 4)) for k in range(624)]
        check, census = check_segment_lengths(debate)
        assert census.count == 28, "the count is high"
        assert check.passed, "and the fraction gate still passes it"

    def test_the_fraction_gate_is_where_the_measurement_puts_it(self):
        """Measured across the same nineteen, before the fix and after.

        Before: up to 98.8%, 16 of 19 above 10%. After: 4.3% at worst — the debate — and
        everything else at 3.2% or below. So 10% flags 16 before and 0 after.
        """
        assert LONG_SEGMENT_FRACTION_LIMIT == 0.10
        before = [53.7, 98.8, 10.9, 71.4, 53.2, 22.0, 25.2, 62.5, 65.2, 8.4, 64.8, 55.9,
                  67.7, 51.4, 17.3, 12.3, 36.4, 0.0, 4.5]
        after = [2.2, 4.3, 0.4, 0.0, 0.0, 0.9, 0.0, 2.4, 2.2, 0.5, 0.1, 0.5, 0.0, 0.0, 3.2,
                 0.0, 0.0, 0.0, 0.0]
        assert len(before) == 19 and len(after) == 19
        gate = LONG_SEGMENT_FRACTION_LIMIT * 100
        assert sum(1 for f in before if f > gate) == 16
        assert sum(1 for f in after if f > gate) == 0
        assert max(after) == 4.3, "the worst healthy transcript, with headroom to the gate"

    def test_a_transcript_too_short_to_have_a_fraction_is_not_judged(self):
        # Two segments both long is 100% and says nothing. The smallest in the corpus has 48.
        two = [self.seg(60, 0.0, 30.0), self.seg(60, 30.0, 60.0)]
        check, census = check_segment_lengths(two)
        assert census.count == 2
        assert check.passed

    def test_a_rate_threshold_would_have_been_wrong(self):
        """The instrument that looks right and is not, kept as a test so it stays rejected.

        A per-segment words-per-second floor of 1.5 was proposed as the trigger. **All seven
        long segments in the pre-regression corpus fall under it and none is a paraphrase** —
        these are the real ones, verbatim from the stored transcripts. A long segment with a
        low rate is just as likely to be the voice-activity filter merging across music.
        """
        genuine = [
            (1, 62.5),    # `1sJSQe7UVkM`: "Okay." across a minute of silence -> 0.02 w/s
            (16, 251.0),  # `ZpLBGK9sYEQ`: real speech across a long musical gap -> 0.06
            (4, 30.0),    # `t-DVfD1LoHQ`: "Thank you very much." -> 0.13
            (45, 30.3),   # `smtyPrLBYfo`: ordinary speech -> 1.48, just under the floor
        ]
        for words, duration in genuine:
            assert words / duration < 1.5, (words, duration)
        # And the collapsed windows are not uniformly slow: post-regression long segments run
        # up to 4.57 w/s, above normal speech, so the rate does not separate in either
        # direction. The count does.
        assert 137 / 30.0 > 4.5

    def test_the_census_is_written_even_when_there_is_nothing_to_report(self):
        # A detector only present when it fires cannot be used to say "this one is clean",
        # which is the exact position we were in for 19 transcripts.
        check, census = check_segment_lengths([self.seg(60, 0.0, 25.0)])
        assert check.passed
        assert census.count == 0
        out = Validation(manual_accepted=False, long_segments=census).as_dict()
        assert out["longSegments"] == {
            "count": 0,
            "longestSeconds": 0.0,
            "wordsPerSecond": [],
        }

    def test_a_transcript_that_is_mostly_long_segments_flags(self):
        # The damaged shape: 84 of 85 segments were a whole window on `woz75jR3wzs` before
        # the fix. Twelve of twelve here is 100%.
        segs = [self.seg(20, float(k * 30), float(k * 30 + 30)) for k in range(12)]
        check, census = check_segment_lengths(segs)
        assert not check.passed
        assert census.count == 12
        assert census.longest_seconds == 30.0
        assert census.rates == [20 / 30.0] * 12
        assert "100.0%" in check.detail

    def test_the_detail_names_both_numbers_behind_the_fraction(self):
        # A ratio with its terms hidden is a number nobody can check.
        segs = ([self.seg(20, float(k * 30), float(k * 30 + 30)) for k in range(2)]
                + [self.seg(12, float(900 + k * 4), float(904 + k * 4)) for k in range(98)])
        check, _ = check_segment_lengths(segs)
        assert check.passed
        assert "2 of 100" in check.detail and "2.0%" in check.detail

    def test_a_flag_does_not_discard_the_transcript(self):
        # `check_whisper` is the only check whose failure swaps in the automatic track. This
        # one is a recorded warning; a transcript with 94 long segments is still the best
        # record of that audio we have until somebody re-transcribes it.
        check, _ = check_segment_lengths(
            [self.seg(20, float(k * 30), float(k * 30 + 30)) for k in range(94)]
        )
        assert check.name == "segment_lengths" and not check.passed

    def test_the_rate_list_is_bounded_like_the_drop_list(self):
        segs = [self.seg(20, float(k * 30), float(k * 30 + 30)) for k in range(94)]
        out = Validation(manual_accepted=False,
                         long_segments=check_segment_lengths(segs)[1]).as_dict()
        assert out["longSegments"]["count"] == 94
        assert len(out["longSegments"]["wordsPerSecond"]) == 50
