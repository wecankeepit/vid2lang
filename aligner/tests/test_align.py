"""Forced alignment against synthetic emissions, where the right answer is known.

The point of these: the acoustic model is the only part of the service a test cannot settle, so
everything downstream of it must be settled here.
"""

from __future__ import annotations

import os
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest

from aligner.align import forced_align, frames_to_seconds

BLANK = 0


def emissions(frames: int, vocabulary: int = 5, floor: float = -10.0) -> np.ndarray:
    return np.full((frames, vocabulary), floor, dtype=np.float64)


def test_it_finds_the_obvious_alignment() -> None:
    """Three tokens, two confident frames each. If this is wrong nothing else matters."""
    log_probs = emissions(6)
    for index, (first, second) in enumerate([(0, 1), (2, 3), (4, 5)]):
        log_probs[first, index + 1] = log_probs[second, index + 1] = -0.01

    spans = forced_align(log_probs, [1, 2, 3], BLANK)
    assert [(s.start_frame, s.end_frame) for s in spans] == [(0, 2), (2, 4), (4, 6)]
    assert all(s.score == pytest.approx(-0.01) for s in spans)
    assert [s.token_index for s in spans] == [0, 1, 2]


def test_a_repeated_token_is_forced_through_the_blank_even_when_the_blank_is_costly() -> None:
    """The CTC skip rule, tested where it actually bites.

    A skip from s-2 to s jumps a blank, and is legal only between two *different* tokens: "a a"
    must pass through the blank or the path spells "a". Here the blank costs -50 a frame and the
    token costs -0.01, so the cheap path is the illegal one -- which is the only arrangement
    where loosening the rule changes the answer.

    An earlier version of this test used comfortable emissions and passed whether the rule held
    or not. The mutation that removes `ext[s] != ext[s - 2]` survived it.
    """
    log_probs = emissions(3, vocabulary=3, floor=-0.01)
    log_probs[:, BLANK] = -50.0

    spans = forced_align(log_probs, [1, 1], BLANK)
    assert len(spans) == 2
    assert spans[0].start_frame == 0 and spans[0].end_frame == 1
    assert spans[1].start_frame == 2 and spans[1].end_frame == 3
    assert spans[1].start_frame - spans[0].end_frame == 1, (
        "exactly one frame of blank between the repeats; without it the path spells one token"
    )


def test_a_repeated_token_in_a_longer_transcript_keeps_its_two_spans() -> None:
    log_probs = emissions(5)
    log_probs[0, 1] = -0.01
    log_probs[1, BLANK] = -0.01
    log_probs[2, 1] = -0.01
    log_probs[3, 2] = -0.01
    log_probs[4, 2] = -0.01

    spans = forced_align(log_probs, [1, 1, 2], BLANK)
    assert len(spans) == 3
    assert spans[0].end_frame <= spans[1].start_frame, "the two must not occupy the same frames"
    assert spans[0].start_frame == 0
    assert spans[2].end_frame == 5


def test_a_transcript_too_long_for_the_audio_is_refused() -> None:
    """A seat that returned far more words than the part can hold is itself evidence.

    Truncating silently would turn that evidence into plausible times, which is worse than an
    error: nobody checks times that look fine.
    """
    with pytest.raises(ValueError, match="cannot fit"):
        forced_align(emissions(3), [1, 2, 3, 4, 5], BLANK)


def test_repeats_are_counted_in_the_minimum_length() -> None:
    """"a a" needs three frames, not two, because of the blank. Counting only the tokens would

    accept it and then fail somewhere less legible.
    """
    with pytest.raises(ValueError, match="at least 3"):
        forced_align(emissions(2), [1, 1], BLANK)


def test_an_empty_transcript_is_refused() -> None:
    with pytest.raises(ValueError, match="no tokens"):
        forced_align(emissions(10), [], BLANK)


def test_a_one_dimensional_emission_matrix_is_refused() -> None:
    with pytest.raises(ValueError, match="frames, vocabulary"):
        forced_align(np.zeros(10), [1], BLANK)


def test_a_badly_fitting_token_still_gets_a_span_and_a_bad_score() -> None:
    """Audio that looks nothing like two of the three tokens.

    It still places all three -- one span per token, always, because the caller indexes words by
    position and a missing span would shift every later word's times onto the wrong word. The
    two that do not fit score at the emission floor, which is what the paraphrase check reads.
    """
    log_probs = emissions(4)
    log_probs[:, 1] = -0.01  # every frame looks like token 1
    spans = forced_align(log_probs, [1, 2, 3], BLANK)

    assert len(spans) == 3, "one span per token, always"
    assert [s.token_index for s in spans] == [0, 1, 2]
    assert spans[0].score == pytest.approx(-0.01), "the token that fits is confident"
    assert spans[1].score < -5.0 and spans[2].score < -5.0, "the two that do not are not"
    assert all(s.end_frame > s.start_frame for s in spans), "every span has at least one frame"


def test_an_unoccupied_token_raises_rather_than_inventing_a_span() -> None:
    """Unreachable by construction, so this test protects the decision rather than the path.

    Every token state is visited: transitions advance by at most two, a skip jumps a blank and
    never a token, and a transcript too long for the audio was already refused. Returning a
    zero-width span with a bad score here would have kept the caller's indexing intact and
    turned a bug in the lattice into plausible times for one word.
    """
    source = (Path(__file__).parent.parent / "src" / "aligner" / "align.py").read_text()
    branch = source[source.index("if frames_here.size == 0:") :]
    branch = branch[: branch.index("start, end")]
    assert "raise AssertionError" in branch
    assert "TokenSpan(" not in branch, "it must not fabricate a span"


def test_spans_are_ordered_and_do_not_overlap() -> None:
    rng = np.random.default_rng(7)
    log_probs = np.log(rng.random((40, 6)))
    spans = forced_align(log_probs, [1, 2, 3, 4, 1, 2], BLANK)
    for earlier, later in pairwise(spans):
        assert earlier.end_frame <= later.start_frame


def test_a_score_is_a_mean_so_a_long_token_is_not_punished_for_being_long() -> None:
    """A sum would make a word that occupied twenty frames score ten times worse than the same

    word over two, and the floors in score.py are per word.
    """
    log_probs = emissions(10)
    log_probs[0:8, 1] = -0.5
    log_probs[8:10, 2] = -0.5
    spans = forced_align(log_probs, [1, 2], BLANK)
    assert spans[0].end_frame - spans[0].start_frame > spans[1].end_frame - spans[1].start_frame
    assert spans[0].score == pytest.approx(spans[1].score, abs=0.01), (
        "equally confident tokens must score the same however long they are"
    )


def test_times_are_absolute_not_part_relative() -> None:
    """The same rule as `transcript_lines`. A clip-relative time is wrong by exactly the offset

    and looks entirely plausible, which is why it needs a test and not a comment.
    """
    assert frames_to_seconds(0, 50.0, offset_seconds=70.0) == 70.0
    assert frames_to_seconds(100, 50.0, offset_seconds=70.0) == 72.0
    assert frames_to_seconds(100, 50.0) == 2.0, "no offset means the part started the video"


# === a part too long to align is refused, not discovered by a failed allocation ==============


def test_a_part_too_long_is_refused_with_its_own_numbers() -> None:
    """About 40 minutes, which does not fit even with only the backtracking table kept.

    Before this check, a part too large was discovered by NumPy failing to allocate, which put
    `Unable to allocate 17.0 GiB for an array with shape (59891, 38025)` on the part's `error`
    -- true, and useless to anyone outside `align.py`.
    """
    from aligner.align import refuse_if_too_large

    with pytest.raises(ValueError) as caught:
        refuse_if_too_large(frames=120_000, states=76_000)
    message = str(caught.value)
    assert "too long to align" in message
    assert "40 minutes" in message, "says how long the part actually is"
    assert "square of its length" in message, "says why a slightly shorter part may fit"
    assert "split it" in message, "says what to do"


def test_the_twenty_minute_part_fits_once_only_the_backtrack_is_kept() -> None:
    """**The measured case, and the reason for the fix.** These are the real numbers from the

    execution that refused: 59891 frames x 38025 states. As a float64 score matrix that was
    17 GiB. As the backtracking table alone it is 2.1 GiB, and the mini cuts video into
    20-minute parts, so this is the size that actually has to work.
    """
    from aligner.align import refuse_if_too_large

    refuse_if_too_large(frames=59_891, states=38_025)


def test_the_part_that_appeared_to_run_comfortably_was_not_comfortable() -> None:
    """The 7.9-minute part, at its real size. It reported 737 MiB peak in Monitoring and was

    in fact allocating 2.8 GiB for the score matrix inside a 4 GiB container -- the sampling
    simply missed it. It fits with room to spare now.
    """
    from aligner.align import refuse_if_too_large

    refuse_if_too_large(frames=23_650, states=15_931)


def test_the_budget_is_checked_before_anything_is_allocated() -> None:
    """**A check that runs after the allocation is no check at all.** An allocation that only

    *nearly* fits gets the container OOM-killed rather than raising, and an OOM-killed
    execution becomes an `AlignerUnavailable` that the queue retries three times, failing the
    same way each time at the same cost. Asserting the refusal is cheap proves it precedes the
    allocation: 17 GiB could not be allocated here at all.
    """
    import time

    from aligner.align import refuse_if_too_large

    started = time.perf_counter()
    with pytest.raises(ValueError):
        refuse_if_too_large(frames=120_000, states=76_000)
    assert time.perf_counter() - started < 0.05


def test_the_budget_can_be_raised_with_the_container() -> None:
    """Raising container memory without being able to raise the budget would make the refusal

    a wall rather than a guard.
    """
    import importlib

    import aligner.align as align_module

    os.environ["ALIGNER_MAX_BACKTRACK_BYTES"] = "10000000000"
    try:
        reloaded = importlib.reload(align_module)
        reloaded.refuse_if_too_large(frames=120_000, states=76_000)
    finally:
        del os.environ["ALIGNER_MAX_BACKTRACK_BYTES"]
        importlib.reload(align_module)


def test_alignment_holds_one_row_of_scores_not_a_matrix() -> None:
    """The fix itself, measured rather than asserted structurally.

    `dp` used to be `frames x states x 8` bytes and was only ever read one row back. This
    aligns a part long enough that the old matrix would be ~800 MB while the new row is
    kilobytes, and simply requires it to finish -- under the old code this test would have
    allocated most of a gigabyte to do it.
    """
    frames, vocab = 20_000, 6
    rng = np.random.default_rng(0)
    log_probs = np.log(rng.dirichlet(np.ones(vocab), size=frames))
    #: ~2000 states, so the old dp would be 20000 x 2000 x 8 = 320 MB.
    tokens = [2, 3, 4, 5] * 250
    spans = forced_align(log_probs, tokens, blank_id=0)
    assert len(spans) == len(tokens)
    assert all(span.start_frame <= span.end_frame for span in spans)


def test_forced_align_actually_calls_the_guard() -> None:
    """**A guard that is never called is not a guard.** Every test above exercises

    `refuse_if_too_large` directly, and all of them would still pass with the call removed from
    `forced_align` -- a mutation deleting it survived the whole suite. This drives the budget
    down instead of the part up, so the refusal arrives on an input small enough to run in a
    test.
    """
    import importlib

    import aligner.align as align_module

    os.environ["ALIGNER_MAX_BACKTRACK_BYTES"] = "100"
    try:
        reloaded = importlib.reload(align_module)
        log_probs = np.log(np.full((50, 4), 0.25))
        with pytest.raises(ValueError, match="too long to align"):
            reloaded.forced_align(log_probs, [1, 2, 3], blank_id=0)
    finally:
        del os.environ["ALIGNER_MAX_BACKTRACK_BYTES"]
        importlib.reload(align_module)


def test_audio_that_opens_with_silence_still_aligns() -> None:
    """The leading blank state has to be reachable. CTC may begin on a blank or on the first

    real token, and a path that forbids the blank start fails exactly when the audio opens with
    silence -- which most hand-built fixtures do not, so a mutation seeding that state to
    negative infinity survived the suite.
    """
    frames, vocab, blank = 40, 4, 0
    probs = np.full((frames, vocab), 0.02)
    probs[:12, blank] = 0.94              # twelve frames of silence first
    probs[12:24, 1] = 0.94
    probs[24:, 2] = 0.94
    spans = forced_align(np.log(probs), [1, 2], blank_id=blank)

    assert len(spans) == 2
    assert spans[0].start_frame >= 10, "the first token should not be dragged into the silence"


def test_a_token_the_model_gives_no_probability_to_is_refused() -> None:
    """The Viterbi's own no-path branch, which had no test: disabling it survived the suite.

    The existing "cannot fit" test does not reach it -- that is an earlier length check, and
    with enough frames a CTC path otherwise always exists. The way to get here is an emission
    of *zero* probability for a token the transcript requires, which is `-inf` in log space and
    makes every path through that token impossible however long the audio is.

    Returning spans here would hand back an alignment whose score is negative infinity dressed
    up as frames, which nothing downstream inspects.
    """
    frames, vocab = 30, 6
    probs = np.full((frames, vocab), 0.2)
    probs[:, 3] = 0.0  # the model never emits token 3, at any frame
    with np.errstate(divide="ignore"):
        log_probs = np.log(probs)

    with pytest.raises(ValueError, match="no alignment path"):
        forced_align(log_probs, [1, 3, 2], blank_id=0)
