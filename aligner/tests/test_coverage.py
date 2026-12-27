"""Coverage: how much of what was said the transcript accounts for.

**These tests replace a suite that passed over a measure which did not work.** The first design
read the CTC blank posterior as voice activity; it reported 100% coverage for all four parts on
real audio, including one with its words shuffled. Its tests passed because they fed it
hand-built emissions with clean silence in them -- audio that peaky CTC never produces. So the
emissions here are built to be *peaky*, the way the real model's are, and the decisive tests work
on word sequences, which is what the measure now compares.
"""

from __future__ import annotations

import numpy as np

from aligner.coverage import MIN_DECODED_WORDS, DecodedWord, decode_greedy, measure

BLANK = 0
#: A small alphabet in the shape of the real one: blank first, then `|`, then letters.
TOKENS = ["<pad>", "|", "A", "B", "C", "D", "E"]


def _to_tokens(ids: list[int]) -> list[str]:
    return [TOKENS[i] for i in ids]


def _frames(token_ids: list[int]) -> np.ndarray:
    """Emissions whose argmax is exactly the given per-frame ids."""
    probs = np.full((len(token_ids), len(TOKENS)), 0.01)
    for frame, token_id in enumerate(token_ids):
        probs[frame, token_id] = 0.9
    return np.log(probs)


# === the decode ============================================================================


def test_blanks_are_dropped_and_repeats_collapsed() -> None:
    #: A B with each letter held for several frames, blanks between: one word, "AB".
    ids = [BLANK, 2, 2, 2, BLANK, 3, 3, BLANK]
    assert [w.text for w in decode_greedy(_frames(ids), BLANK, _to_tokens)] == ["AB"]


def test_a_doubled_letter_survives_the_collapse() -> None:
    """CTC separates a genuine repeat with a blank frame. Dropping blanks BEFORE collapsing

    repeats would turn AA into A -- which is why the order in `decode_greedy` matters.
    """
    ids = [2, 2, BLANK, 2, 2]
    assert [w.text for w in decode_greedy(_frames(ids), BLANK, _to_tokens)] == ["AA"]


def test_the_delimiter_splits_words_and_is_not_one() -> None:
    ids = [2, BLANK, 1, BLANK, 3]
    assert [w.text for w in decode_greedy(_frames(ids), BLANK, _to_tokens)] == ["A", "B"]


def test_an_all_blank_decode_is_empty_not_a_word() -> None:
    assert decode_greedy(_frames([BLANK] * 20), BLANK, _to_tokens) == []


def test_peaky_emissions_decode_correctly() -> None:
    """The shape the first design could not handle: blank dominating most frames *during*

    speech. The decode does not care -- it reads the peaks, which is all it needs.
    """
    ids = [BLANK] * 5 + [2] + [BLANK] * 5 + [3] + [BLANK] * 5 + [1] + [BLANK] * 3 + [4]
    assert [w.text for w in decode_greedy(_frames(ids), BLANK, _to_tokens)] == ["AB", "C"]


# === coverage, on word sequences ===========================================================

SPOKEN = [
    "THE", "QUICK", "BROWN", "FOX", "JUMPS", "OVER",
    "THE", "LAZY", "DOG", "AND", "RUNS", "AWAY",
]


def _heard(words: list[str], fps: float = 50.0) -> list[DecodedWord]:
    """Decoded words laid out one per second, so a frame index reads straight off as a time."""
    return [DecodedWord(word, int(i * fps), int(i * fps) + 10) for i, word in enumerate(words)]


HEARD = _heard(SPOKEN)


def test_a_complete_transcript_covers_everything() -> None:
    result = measure(HEARD, list(SPOKEN))
    assert result.fraction == 1.0
    assert result.missing_words == 0
    assert result.longest_missing_run == 0


def test_a_transcript_missing_words_is_short_by_exactly_those_words() -> None:
    """The live failure, as the thing this measure is for: `dropped` removed 9 of 69 words and

    the first design reported 100%.
    """
    transcript = [w for i, w in enumerate(SPOKEN) if i not in (2, 5, 9)]
    result = measure(HEARD, transcript)
    assert result.missing_words == 3
    assert abs(result.fraction - 1 + 3 / 12) < 1e-9
    assert set(result.examples) == {"BROWN", "OVER", "AND"}


def test_a_misheard_word_is_a_substitution_and_not_missing_speech() -> None:
    """The noise floor. The decode has its own error rate, and a word it got wrong says nothing

    about whether the transcript is complete. Counting those as missing would make every
    transcript look incomplete in proportion to the model's WER.
    """
    transcript = list(SPOKEN)
    transcript[3] = "FOXES"
    result = measure(HEARD, transcript)
    assert result.missing_words == 0, "a mishearing is not an omission"
    assert result.substituted_words == 1
    assert result.fraction == 1.0


def test_one_lost_clause_is_distinguished_from_scattered_losses() -> None:
    """Same number of words gone, very different for a viewer."""
    clause = measure(HEARD, SPOKEN[:4] + SPOKEN[8:])
    scattered = measure(HEARD, [w for i, w in enumerate(SPOKEN) if i not in (1, 5, 8, 10)])
    assert clause.missing_words == scattered.missing_words == 4
    assert clause.longest_missing_run == 4
    assert scattered.longest_missing_run == 1


def test_a_transcript_accounting_for_nothing_is_zero() -> None:
    result = measure(HEARD, [])
    assert result.fraction == 0.0
    assert result.missing_words == len(SPOKEN)


def test_extra_words_in_the_transcript_do_not_raise_coverage_above_complete() -> None:
    """A hallucinating seat adds words. That is a different fault and not this measure's, but it

    must not read as better-than-complete coverage.
    """
    result = measure(HEARD, SPOKEN + ["EXTRA", "WORDS", "HERE"])
    assert result.fraction == 1.0


def test_too_little_decoded_speech_has_no_coverage_rather_than_perfect_coverage() -> None:
    """**None is not 1.0.** A clip the model hears almost nothing in cannot say whether a

    transcript is complete, and reporting that as complete would let an empty transcript of an
    empty recording read exactly like a faithful transcript of a full one.
    """
    result = measure(_heard(["ONE", "TWO"]), [])
    assert result.fraction is None
    assert "too few to judge" in result.why
    assert MIN_DECODED_WORDS > 2


def test_case_is_folded_before_comparing() -> None:
    """The decode is uppercase, the model's alphabet being uppercase; a transcript need not be.

    Comparing them raw would report every single word as missing -- 0% coverage on a perfect
    transcript, which is the most alarming way this could fail.
    """
    result = measure(HEARD, [w.lower() for w in SPOKEN])
    assert result.fraction == 1.0
    assert result.missing_words == 0
    #: The assertion that actually catches it. Without folding, every word becomes a
    #: *substitution* rather than a deletion -- and substitutions do not count against coverage,
    #: so the fraction stays 1.0 and the first version of this test passed either way. The
    #: symptom of unfolded case is not low coverage; it is a transcript reported as entirely
    #: misheard.
    assert result.substituted_words == 0, "every word misheard means the case was not folded"


def test_a_replace_that_drops_words_counts_the_excess_as_missing() -> None:
    """Three decoded words replaced by one: two of them are unaccounted-for speech, not three

    mishearings and not one.
    """
    transcript = SPOKEN[:4] + ["SOMETHING"] + SPOKEN[7:]
    result = measure(HEARD, transcript)
    assert result.missing_words == 2
    assert result.substituted_words == 1


# === it stays a figure, never a verdict ====================================================


def test_coverage_carries_no_accept_or_reject() -> None:
    result = measure(HEARD, SPOKEN[:6])
    assert not hasattr(result, "accepted")
    assert not hasattr(result, "timed")


def test_examples_are_a_sample_and_not_the_whole_list() -> None:
    """This goes in a result object read by other code, not a log file."""
    result = measure(_heard(SPOKEN * 5), [], examples=5)
    assert len(result.examples) == 5
    assert result.missing_words == len(SPOKEN) * 5


# === reported per part, beside the verdict and not inside it ===============================


class _Engine:
    """An engine whose score and coverage are set independently, which is the whole point: on

    the live run they disagreed, and a design where they cannot is a design that loses one of
    them.
    """

    def __init__(self, scores: list[float], found: object | None) -> None:
        self.scores = scores
        self.found = found

    def align(self, **_kwargs: object) -> object:
        from aligner.engine import Alignment
        from aligner.words import Unit

        return Alignment(
            units=[
                Unit(text="W", start=float(i), end=i + 0.5, score=score)
                for i, score in enumerate(self.scores)
            ],
            script=None,
            coverage=self.found,
        )


def _part() -> dict[str, str]:
    return {"id": "p", "audioUri": "gs://b/a", "text": "w", "language": "en"}


def test_a_part_reports_coverage_beside_its_verdict() -> None:
    """Two separate facts stay two fields. A well-timed but incomplete

    transcript must come back `timed: true` AND with a figure saying it is incomplete.
    """
    from aligner.coverage import Coverage
    from aligner.job import align_part

    found = Coverage(fraction=0.62, decoded_words=100, missing_words=38,
                     substituted_words=4, longest_missing_run=11, longest_missing_at=192.0,
                     examples=["A", "B"])
    result = align_part(_part(), _Engine([-0.2] * 10, found))

    assert result.timed is True, "the words it was given really were said"
    assert result.coverage == 0.62
    assert result.decoded_words == 100
    assert result.missing_words == 38
    assert result.longest_missing_run == 11
    assert result.substituted_words == 4
    assert result.longest_missing_at == 192.0
    assert "62%" in (result.coverage_why or "")


def test_low_coverage_does_not_make_a_good_alignment_untimed() -> None:
    """The failure this guards: somebody reads "62% coverage" as a quality problem and gates

    `timed` on it. A seat that summarised would then yield NO captions rather than incomplete
    ones, and a viewer would get nothing where they could have had most of it.
    """
    from aligner.coverage import Coverage
    from aligner.job import align_part

    result = align_part(
        _part(),
        _Engine([-0.2] * 10, Coverage(0.1, 100, 90, 0, 40)),
    )
    assert result.timed is True
    assert result.accepted is True
    assert result.coverage == 0.1


def test_an_unmeasurable_coverage_stays_none_all_the_way_out() -> None:
    from aligner.job import align_part

    result = align_part(_part(), _Engine([-0.2] * 5, None))
    assert result.coverage is None
    assert result.decoded_words is None
    assert result.timed is True


# === where the missing speech is =============================================================


def test_the_longest_run_carries_the_time_it_starts_at() -> None:
    """What the surfacing needs: "about N words of speech near 3:12 are not in the transcript".

    A count alone cannot be written into a report a viewer reads.
    """
    #: Words 6, 7 and 8 gone -- the run starts at the 7th decoded word, laid out at 6 s.
    transcript = SPOKEN[:6] + SPOKEN[9:]
    result = measure(HEARD, transcript)
    assert result.longest_missing_run == 3
    assert result.longest_missing_at == 6.0


def test_the_time_is_the_longest_run_not_the_first_one() -> None:
    """A single word goes missing early and a clause later. The position must follow the run

    that is worth reporting, not whichever came first.
    """
    transcript = [SPOKEN[0]] + SPOKEN[2:7] + SPOKEN[10:]
    result = measure(HEARD, transcript)
    assert result.longest_missing_run == 3
    assert result.longest_missing_at == 7.0, "7s is the clause, 1s is the single word"


def test_a_later_shorter_run_does_not_steal_the_position() -> None:
    """The mirror of the test above, and the one that catches a measure which simply keeps the

    most recent run: here the clause comes FIRST and a single word goes missing afterwards. A
    position that tracked the last run would point at the stray word and send a reader to the
    wrong part of the video.
    """
    transcript = [SPOKEN[0]] + SPOKEN[4:9] + SPOKEN[10:]
    result = measure(HEARD, transcript)
    assert result.longest_missing_run == 3
    assert result.longest_missing_at == 1.0, "1s is the clause, 9s is the stray word"


def test_a_decode_of_no_frames_is_empty_rather_than_a_crash() -> None:
    """A part whose audio decoded to nothing at all. Without the length guard the first frame

    is indexed and the whole job dies on one bad part.
    """
    empty = np.zeros((0, len(TOKENS)))
    assert decode_greedy(empty, BLANK, _to_tokens) == []


def test_nothing_missing_has_no_position() -> None:
    assert measure(HEARD, list(SPOKEN)).longest_missing_at is None


def test_the_position_scales_with_the_frame_rate() -> None:
    """The model's frames are 20 ms, not 1 s. A position computed against the wrong rate would

    be off by a factor of 50 and point at the wrong part of the video.
    """
    result = measure(HEARD, SPOKEN[:6] + SPOKEN[9:], frames_per_second=25.0)
    assert result.longest_missing_at == 12.0, "half the rate, twice the time"


def test_the_decode_reports_the_frame_each_word_starts_at() -> None:
    """Without this the position cannot exist. Word two begins at frame 4, not frame 0."""
    ids = [2, 2, BLANK, 1, 3, 3, BLANK, 4]
    words = decode_greedy(_frames(ids), BLANK, _to_tokens)
    assert [(w.text, w.start_frame) for w in words] == [("A", 0), ("BC", 4)]
