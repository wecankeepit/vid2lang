"""Word grouping, and the calibration populations."""

from __future__ import annotations

import pytest

from aligner.align import TokenSpan
from aligner.degrade import drop_words, populations, reorder_clauses, substitute_words
from aligner.words import WORD_START, units

FPS = 50.0


def spans_for(count: int, score: float = -0.5) -> list[TokenSpan]:
    return [TokenSpan(i, i + 1, i * 10, (i + 1) * 10, score) for i in range(count)]


def test_spaced_tokens_group_into_words_by_the_marker() -> None:
    pieces = [f"{WORD_START}the", f"{WORD_START}quick", "est", f"{WORD_START}fox"]
    out = units(spans_for(4), pieces, "Latn", FPS)
    assert [u.text for u in out] == ["the", "quickest", "fox"]
    assert out[1].start == pytest.approx(0.2) and out[1].end == pytest.approx(0.6)


def test_a_first_token_without_a_marker_still_starts_a_word() -> None:
    """Otherwise it falls into no group and the transcript silently loses its first word."""
    out = units(spans_for(2), ["the", f"{WORD_START}fox"], "Latn", FPS)
    assert [u.text for u in out] == ["the", "fox"]


def test_a_character_script_gets_one_unit_per_character_not_invented_words() -> None:
    """Chinese has no word boundaries in the text. Grouping by a marker that is not there would

    return one unit for the whole part and call it a word.
    """
    pieces = ["你", "好", "吗"]
    out = units(spans_for(3), pieces, "Hans", FPS)
    assert [u.text for u in out] == ["你", "好", "吗"]
    assert len(out) == 3, "three characters, three units"

    spaced = units(spans_for(3), pieces, "Latn", FPS)
    assert len(spaced) == 1, "the premise: read as Latin these three collapse into one 'word'"


def test_units_are_absolute() -> None:
    out = units(spans_for(1), [f"{WORD_START}word"], "Latn", FPS, offset_seconds=70.0)
    assert out[0].start == pytest.approx(70.0)
    assert out[0].end == pytest.approx(70.2)


def test_a_span_count_mismatch_is_refused() -> None:
    """Indexing words by position against the wrong number of spans puts every later word's

    times on the wrong word, and nothing downstream would notice.
    """
    with pytest.raises(ValueError, match="spans for"):
        units(spans_for(3), [f"{WORD_START}a"], "Latn", FPS)


def test_a_unit_score_is_the_mean_of_its_tokens() -> None:
    mixed = [TokenSpan(0, 1, 0, 10, -1.0), TokenSpan(1, 2, 10, 20, -3.0)]
    out = units(mixed, [f"{WORD_START}a", "b"], "Latn", FPS)
    assert out[0].score == pytest.approx(-2.0)


# --- the calibration populations ------------------------------------------------------------

WORDS = [f"w{i}" for i in range(40)]


def test_each_degradation_actually_changes_something() -> None:
    """A degradation that returns the input would calibrate the floor against the honest

    population twice and separate nothing.
    """
    for degraded in populations(WORDS, vocabulary=WORDS, seed=1):
        assert degraded.changed > 0, f"{degraded.kind} changed nothing"
        assert degraded.words != WORDS, f"{degraded.kind} returned the input"


def test_the_degradations_are_seeded_and_reproducible() -> None:
    """A floor chosen against an unseeded population cannot be re-derived, only remembered."""
    first = [d.words for d in populations(WORDS, vocabulary=WORDS, seed=5)]
    second = [d.words for d in populations(WORDS, vocabulary=WORDS, seed=5)]
    assert first == second
    other = [d.words for d in populations(WORDS, vocabulary=WORDS, seed=6)]
    assert first != other, "a different seed must give a different population"


def test_dropping_never_returns_an_empty_transcript() -> None:
    """`judge` refuses an empty part on its own account, so an empty degradation would be

    "caught" for a reason that has nothing to do with the degradation.
    """
    assert drop_words(["only"], fraction=1.0, seed=0).words == ["only"]


def test_reordering_keeps_every_word_and_only_moves_it() -> None:
    """The subtlest failure mode, and the reason a per-word mean is not enough: every word was

    said, just not there.
    """
    out = reorder_clauses(WORDS, seed=3)
    assert sorted(out.words) == sorted(WORDS)
    assert out.words != WORDS


def test_reordering_rejects_a_shuffle_that_returned_the_original_order() -> None:
    """With two blocks a shuffle has an even chance of being the identity, and seed 0 is such a

    case. Accepting it would put an UNCHANGED transcript into the paraphrase population, so the
    floor would be calibrated against the honest population twice and separate nothing.

    This is the test the "reordering may return the input" mutation survived before it existed.
    """
    twelve = [f"w{i}" for i in range(12)]  # exactly two blocks of six
    out = reorder_clauses(twelve, clause=6, seed=0)
    assert out.words != twelve, "seed 0's first shuffle is the identity; it must be rejected"
    assert sorted(out.words) == sorted(twelve)
    assert out.changed > 0


def test_reordering_a_single_clause_is_honest_about_changing_nothing() -> None:
    """Fewer than two blocks cannot be reordered. Returning a shuffled-looking result would be

    a lie; `changed == 0` tells the calibration to skip it.
    """
    short = reorder_clauses(["a", "b"], clause=6, seed=0)
    assert short.changed == 0
    assert short.words == ["a", "b"]


def test_substitution_needs_a_corpus_vocabulary() -> None:
    """Nonsense substitutes align badly for being nonsense and would flatter the check."""
    with pytest.raises(ValueError, match="vocabulary"):
        substitute_words(WORDS, vocabulary=[], seed=0)


def test_substitution_keeps_the_length_and_changes_the_words() -> None:
    out = substitute_words(WORDS, vocabulary=[f"x{i}" for i in range(40)], fraction=0.5, seed=2)
    assert len(out.words) == len(WORDS)
    assert out.changed > 0
