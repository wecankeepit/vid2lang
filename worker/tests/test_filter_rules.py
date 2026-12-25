"""The defects the owner found in transcriber output, and the rules that catch them.

Every fixture is a real segment from a stored transcript, with its real word count and
duration. That matters more than usual here, because the first version of this filter was a
words-per-second rule that passed a suite built from invented examples and then deleted
ordinary speech in production. The segments that killed it are in `TestWhatMustSurvive`.
"""

from __future__ import annotations

from dataclasses import dataclass

from vid2lang_worker.transcript import (
    DUPLICATE_MIN_WORDS,
    LOOP_STAMMER_REPEATS,
    MIN_MEASURABLE_SECONDS,
    _comparable_words,
    _is_loop,
    _longest_repeat,
    drop_reason,
    hallucinated_indexes,
)


@dataclass
class Seg:
    """A transcriber's segment, as much of it as the filter reads."""

    text: str
    start: float = 0.0
    end: float = 5.0


def _is_hallucination(segment: Seg) -> bool:
    return drop_reason(segment) is not None


def dropped(segments: list[Seg]) -> list[str]:
    drop = hallucinated_indexes(segments)
    return [s.text for i, s in enumerate(segments) if i in drop]


class TestTheLoopsThatPromptedThis:
    def test_a_sentence_repeated_inside_one_segment(self):
        # `-E8BXSvYwC4` seg 78: "It was so new." six times in 0.18s.
        seg = Seg("year. It was so new. It was so new. It was so new. It was so new. "
                  "It was so new. It was so new.", start=444.04, end=444.22)
        assert _is_loop(seg.text)
        assert _is_hallucination(seg)

    def test_the_loop_does_not_start_at_the_segment_boundary(self):
        """The reason the search scans every offset instead of anchoring at word zero.

        Anchored matching finds 9 of the corpus's 16 loops. All seven it misses look like
        this one: a fragment of the previous real sentence, then the loop.
        """
        seg = Seg("it's a very, very, very, very, very, very, very, very, very, very, "
                  "very, very, very", start=0.0, end=0.08)
        assert _longest_repeat(_comparable_words(seg.text))[0] >= 13
        assert _is_loop(seg.text)

    def test_a_repeat_that_starts_at_an_unaligned_offset(self):
        """`d-uGjQHs8aU` seg 150. The repeating unit begins at word 1, not word 0.

        Scanning only offsets that are multiples of the phrase length finds two repeats here
        instead of three and lets the segment through. This is the corpus case that separates
        the two implementations.
        """
        text = ("or a probability density of a probability density of a probability "
                "density of a probability")
        assert _longest_repeat(_comparable_words(text))[0] >= 3
        assert _is_loop(text)

    def test_a_multi_word_phrase_repeated(self):
        # `9DrHEIRJITo` seg 1087. The repeating unit is eight words long, so a five-word
        # search window missed it entirely — at 450 words a second.
        seg = Seg("do a lot of math and you can do a lot of math and you can do a lot of "
                  "math and you can do a lot", start=0.0, end=0.06)
        assert _is_loop(seg.text)

    def test_the_i_i_i_loop(self):
        # segs 577-578, 51:48-51:52.
        assert _is_loop("it couldn't be easier. Q with a Q Q for cure. And " + "I, " * 14)

    def test_punctuation_does_not_hide_a_loop(self):
        """Whisper punctuates each repeat differently, so the comparison ignores punctuation.

        `-E8BXSvYwC4` seg 93 opens "And I don't know, I don't know. I don't know." — a
        comparison that respects punctuation sees three distinct sentences.
        """
        assert _is_loop("Act. And I don't know, I don't know. I don't know. I don't know. "
                        "I don't know. I don't know. I don't")

    def test_a_sentence_repeated_across_segments(self):
        # `ZpLBGK9sYEQ` segs 819-833: the same 14-word question, fifteen segments running.
        text = "Can, can do these plants and animals have enough to share with each other?"
        segs = [Seg(text, start=float(i), end=float(i) + 1.0) for i in range(5)]
        # A run of identical segments is a loop: the first copy is kept, the rest dropped.
        assert dropped(segs) == [text] * 4

    def test_the_intro_boilerplate_with_a_broken_clock(self):
        # `-E8BXSvYwC4` seg 9: 17 words in 0.02s.
        seg = Seg("you can watch the entire episode as you choose my channel on youtube.com "
                  "so to summarize our", start=61.62, end=61.64)
        assert _is_hallucination(seg)


class TestWhatMustSurvive:
    """Every segment here was deleted by the words-per-second rule that shipped first."""

    def test_a_real_sentence_whose_duration_snapped_to_one_second(self):
        """The single most important test in this file.

        59% of stored Whisper segments have a whole-second duration and 38.2% of everything
        the rate rule dropped sat at exactly 1.00 s. This is one of them, and it is somebody
        talking.
        """
        seg = Seg("I think this is a really, really interesting research question.",
                  start=100.0, end=101.0)  # 9 words in "1.00s" = 9 wps
        assert not _is_hallucination(seg)
        assert dropped([seg]) == []

    def test_real_speech_with_a_clipped_timestamp(self):
        # `-E8BXSvYwC4` seg 44: 7 words in 0.52 s, 13.5 wps, entirely real.
        seg = Seg("Went to the other side of town.", start=239.60, end=240.12)
        assert not _is_hallucination(seg)

    def test_real_speech_a_hair_over_the_old_limit(self):
        # `-E8BXSvYwC4` seg 101: 8.1 wps. The old rule deleted it by a tenth of a word.
        seg = Seg("just built imaging centers across the street. And I think for them, "
                  "they were maybe a great", start=561.62, end=563.72)
        assert not _is_hallucination(seg)

    def test_a_stammer_keeps_the_sentence_attached_to_it(self):
        """Disfluency is not invention, and the whole segment goes if this is wrong.

        `d-uGjQHs8aU` seg 652 and seg 1143. A four-repeat rule on one-word phrases deletes
        both of these, and with them the only statement of the requirement.
        """
        for text in ("As as as as higher noise in our noise estimates.",
                     "Yeah, yeah, yeah. Yeah, you can use any kind of it. But these are "
                     "the requirements.",
                     "You know, Viz, they may not see it in the radiology reading room. "
                     "You know, the, the, the, the",
                     "all we could do is just append append append append to the context"):
            assert not _is_loop(text), text
            assert not _is_hallucination(Seg(text)), text

    def test_backchannel_repeated_by_two_people(self):
        """Without a word floor the duplicate rule flags 89 single-word segments.

        "Yeah." twice is two people agreeing. "Bye." five times is the end of a call.
        """
        for word in ("Yeah.", "Bye.", "Okay.", "Right.", "\u55ef"):
            segs = [Seg(word, start=float(i), end=float(i) + 1.0) for i in range(5)]
            assert dropped(segs) == [], word

    def test_a_short_utterance_with_a_clipped_timestamp(self):
        for text, dur in [("Yeah.", 0.06), ("Sure.", 0.02), ("All right.", 0.22),
                          ("Thank you for having me.", 0.46)]:
            assert not _is_hallucination(Seg(text, start=0.0, end=dur)), text

    def test_a_repeated_phrase_that_is_a_person_being_emphatic(self):
        # Three words twice is inside what a speaker does; the rule needs three repeats of
        # four-plus words, or six of one or two.
        assert not _is_loop("I mean it, I mean it")


class TestTheBoundaries:
    def test_the_stammer_split_is_where_it_says_it_is(self):
        one_word = "so " * LOOP_STAMMER_REPEATS
        assert _is_loop(one_word)
        assert not _is_loop("so " * (LOOP_STAMMER_REPEATS - 1))

    def test_a_four_word_phrase_needs_only_three_repeats(self):
        assert _is_loop("and the culture's value, " * 3)
        assert not _is_loop("and the culture's value, " * 2)

    def test_the_duplicate_floor_is_where_it_says_it_is(self):
        under = " ".join(["word"] * (DUPLICATE_MIN_WORDS - 1))
        at = " ".join(["word"] * DUPLICATE_MIN_WORDS)
        assert dropped([Seg(under)] * 3) == []
        assert dropped([Seg(at)] * 3) == [at, at]

    def test_a_duplicate_beyond_the_window_is_left_alone(self):
        # The same sentence twice in a paragraph is a person making a point again.
        text = "this is the point I want to make"
        segs = [Seg(text)] + [Seg(f"filler number {i} here") for i in range(3)] + [Seg(text)]
        assert dropped(segs) == []

    def test_the_broken_clock_needs_enough_words_to_be_impossible(self):
        assert _is_hallucination(Seg("one two three four five six", start=1.0, end=1.02))
        assert not _is_hallucination(Seg("one two three four five", start=1.0, end=1.02))

    def test_a_duration_just_past_the_clock_limit_is_kept(self):
        just_under = Seg("one two three four five six", start=0.0, end=MIN_MEASURABLE_SECONDS / 2)
        just_over = Seg("one two three four five six", start=0.0, end=MIN_MEASURABLE_SECONDS * 2)
        assert _is_hallucination(just_under)
        assert not _is_hallucination(just_over)

    def test_the_clock_limit_sits_at_five_hundredths_of_a_second(self):
        """Pinned to an absolute duration, because the test above scales with the constant.

        `ZpLBGK9sYEQ`: 10 real words inside a 0.16 s span. Raising the limit to catch more
        junk deletes this, and it is the measured reason the limit is 0.05 s and not 0.20 s --
        of the 33 segments below 0.20 s, the ones between 0.05 and 0.20 include four sentences
        that are plainly somebody talking.
        """
        seg = Seg("there are a lot of different types of moving objects.", start=0.0, end=0.16)
        assert not _is_hallucination(seg)

    def test_an_empty_segment_is_not_a_loop(self):
        assert not _is_loop("")
        assert not _is_loop("   ")
        assert dropped([Seg(""), Seg("")]) == []
