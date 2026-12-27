"""The paraphrase check: does a low alignment score catch an invented transcript?"""

from __future__ import annotations

from aligner.score import (
    MAX_BELOW_FLOOR,
    SCRIPT_FLOORS,
    UNKNOWN_SCRIPT_FLOOR,
    floor_for,
    judge,
)


def test_a_clean_transcript_is_accepted() -> None:
    assert judge([-0.3] * 50, "Latn").accepted


def test_a_few_bad_words_are_tolerated() -> None:
    """A true transcript still has the odd badly-aligned word. Refusing on one would send a

    `retryOf` for every part and walk the whole seat order on noise.
    """
    scores = [-0.3] * 95 + [-5.0] * 5
    assert judge(scores, "Latn").accepted


def test_a_paraphrase_is_refused_even_when_its_mean_looks_fine() -> None:
    """The failure the mean hides, and the reason the fraction is the statistic that matters.

    Eighty per cent of the words are well aligned, so the mean stays respectable; a fifth of
    them are invented and sit at the floor.
    """
    scores = [-0.2] * 80 + [-6.0] * 20
    verdict = judge(scores, "Latn")
    assert not verdict.accepted
    assert verdict.below_floor == 20
    assert verdict.mean_score > -2.0, "the mean alone would have passed this"


def test_an_empty_part_is_refused_rather_than_passing_vacuously() -> None:
    """Zero of zero words are below the floor. Read loosely that is a pass, and it would mean

    an alignment that produced nothing counts as an alignment that produced good times.
    """
    verdict = judge([], "Latn")
    assert not verdict.accepted
    assert verdict.words == 0
    assert verdict.fraction_below == 1.0


def test_arabic_and_chinese_are_not_refused_for_being_arabic_and_chinese() -> None:
    """Romanization drops Arabic short vowels and turns Chinese into syllables, so both score

    lower on a TRUE transcript. Under the Latin floor this exact input is a paraphrase; under
    their own floors it is what it is -- a correct transcript in a harder script.
    """
    honest_but_lower = [-2.5] * 100
    assert not judge(honest_but_lower, "Latn").accepted, "the premise: Latin would refuse this"
    assert judge(honest_but_lower, "Arab").accepted
    assert judge(honest_but_lower, "Hans").accepted
    assert judge(honest_but_lower, "Jpan").accepted


def test_an_unknown_script_gets_the_most_forgiving_floor_not_the_strictest() -> None:
    """A wrong refusal burns a seat turn and a retry; a wrong acceptance ships a caption nobody

    checked. Between those, the cheap mistake is the refusal -- so an unknown script must not
    inherit the strictest floor by accident.
    """
    assert floor_for("Mystery") == UNKNOWN_SCRIPT_FLOOR
    assert floor_for(None) == UNKNOWN_SCRIPT_FLOOR
    assert UNKNOWN_SCRIPT_FLOOR == min(SCRIPT_FLOORS.values()), (
        "the fallback must be the most forgiving floor in the table, not a stricter value"
    )


def test_the_why_carries_the_figures_not_just_the_verdict() -> None:
    """A rejection sends `retryOf` with a `why`, and the next seat's operator reads it.

    "the alignment score was low" is not something anyone can act on.
    """
    why = judge([-0.2] * 80 + [-6.0] * 20, "Latn").why
    assert "20/100" in why
    assert "-2.0" in why
    assert "20%" in why


def test_the_threshold_is_a_boundary_not_a_cliff() -> None:
    """Exactly at the limit is accepted; one word past it is not. Written because an off-by-one

    here silently moves the threshold by a word on every part.
    """
    at_limit = [-6.0] * int(MAX_BELOW_FLOOR * 100) + [-0.2] * (100 - int(MAX_BELOW_FLOOR * 100))
    assert judge(at_limit, "Latn").accepted
    over = [-6.0] * (int(MAX_BELOW_FLOOR * 100) + 1) + [-0.2] * (99 - int(MAX_BELOW_FLOOR * 100))
    assert not judge(over, "Latn").accepted
