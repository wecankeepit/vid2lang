"""CTC forced alignment: the most likely frame path for a transcript we already have.

Separated from any acoustic model on purpose. Everything here takes an emission matrix (frames by
vocabulary, log-probabilities) and a token sequence, so **it is provable against synthetic
emissions where the right answer is known** — which leaves the acoustic model as the only part of
the service that a test cannot settle.

This is a forced alignment, not a decode: the tokens are given and the only question is when each
one was said. The lattice is the usual CTC one — blanks interleaved with the tokens, and a
transition may stay, advance one, or skip a blank, that last only between two *different* tokens
(a repeated token needs the blank between them, or "aa" and "a" are the same path).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from itertools import pairwise

import numpy as np

#: Standing in for -inf. Real -inf makes `argmax` ambiguous and poisons sums with nan.
NEG = -1.0e30


@dataclass(frozen=True)
class TokenSpan:
    """One token's frames, and how well it fits them."""

    token_index: int
    token_id: int
    start_frame: int
    end_frame: int
    score: float


#: The most the backtracking table may take. `back` is one byte per frame per state, and both
#: grow with the length of the part, so its size goes with the **square** of duration: a
#: 7.9-minute part needs 0.35 GiB and a 20-minute part 2.1 GiB. 2.5 GiB leaves room for torch
#: and the model inside a 4 GiB container while allowing a little over 20 minutes.
MAX_BACKTRACK_BYTES = int(os.environ.get("ALIGNER_MAX_BACKTRACK_BYTES") or 2_500_000_000)


def refuse_if_too_large(frames: int, states: int) -> None:
    """Refuse a part too big to align, saying so, before allocating anything.

    **The reason this is a check and not a try/except.** A part that cannot fit used to be
    discovered by NumPy failing to allocate, which surfaced as
    `Unable to allocate 17.0 GiB for an array with shape (59891, 38025)` on the part's `error`
    field -- true, but it names an array nobody outside this file has heard of, and it says
    nothing about what to do. Worse, an allocation that *nearly* fits gets the container
    OOM-killed instead, and an OOM-killed execution is an `AlignerUnavailable` that the queue
    retries three times, each one failing the same way at the same cost.

    So the size is computed first and the part is refused with its own numbers.
    """
    needed = frames * states
    if needed > MAX_BACKTRACK_BYTES:
        minutes = frames / 50.0 / 60.0
        raise ValueError(
            f"part is too long to align in one piece: {frames} frames x {states} states "
            f"needs {needed / 2**30:.1f} GiB for backtracking, over the "
            f"{MAX_BACKTRACK_BYTES / 2**30:.1f} GiB budget. This part is about "
            f"{minutes:.0f} minutes; the cost grows with the square of its length, so split it "
            f"into shorter parts or raise ALIGNER_MAX_BACKTRACK_BYTES with the container memory"
        )


def forced_align(
    log_probs: np.ndarray,
    tokens: list[int],
    blank_id: int = 0,
) -> list[TokenSpan]:
    """The best path through the CTC lattice, as one span per token.

    `log_probs` is `(frames, vocabulary)`. Raises when the transcript cannot fit the audio, which
    is a real and common case — a seat that returned far more words than the part can hold is
    itself evidence, and silently truncating would turn that evidence into plausible times.
    """
    if log_probs.ndim != 2:
        raise ValueError("log_probs must be (frames, vocabulary)")
    frames = log_probs.shape[0]
    if not tokens:
        raise ValueError("no tokens to align")

    extended = [blank_id]
    for token in tokens:
        extended.extend((token, blank_id))
    states = len(extended)
    ext = np.asarray(extended)

    #: The minimum frames this transcript can occupy: one per token, plus a blank between any
    #: two identical neighbours. Fewer frames than that and no path exists at all.
    repeats = sum(1 for a, b in pairwise(tokens) if a == b)
    if frames < len(tokens) + repeats:
        raise ValueError(
            f"{len(tokens)} tokens cannot fit in {frames} frames "
            f"(needs at least {len(tokens) + repeats})"
        )

    #: A skip from s-2 to s is allowed only onto a real token whose predecessor differs.
    skip_allowed = np.zeros(states, dtype=bool)
    for s in range(2, states):
        skip_allowed[s] = ext[s] != blank_id and ext[s] != ext[s - 2]

    refuse_if_too_large(frames, states)

    #: **One row, not the whole matrix.** The scores are only ever read as `dp[t - 1]` inside
    #: the loop and as the final row at the end, so holding every row cost
    #: `frames x states x 8` bytes for nothing. On a 20-minute part that was **17 GiB** and the
    #: part was refused; the same part needs 2.1 GiB once only `back` is kept. The 7.9-minute
    #: part that appeared to succeed comfortably was in fact allocating 2.8 GiB.
    scores = np.full(states, NEG, dtype=np.float64)
    back = np.zeros((frames, states), dtype=np.int8)
    scores[0] = log_probs[0, ext[0]]
    if states > 1:
        scores[1] = log_probs[0, ext[1]]

    for t in range(1, frames):
        stay = scores
        advance = np.concatenate(([NEG], scores[:-1]))
        skip = np.concatenate(([NEG, NEG], scores[:-2]))
        skip = np.where(skip_allowed, skip, NEG)
        candidates = np.stack((stay, advance, skip))
        back[t] = candidates.argmax(axis=0)
        #: Rebound rather than written in place. Writing in place would in fact be safe --
        #: `np.stack` has already copied `stay` by this point, which a mutation to `scores[:]`
        #: demonstrated by surviving -- but rebinding keeps that safety from depending on
        #: `stack` copying, which is an implementation detail of NumPy rather than a promise.
        scores = candidates.max(axis=0) + log_probs[t, ext]

    #: End on the last token or on the blank after it, whichever path scored better.
    last = states - 1
    state = last if scores[last] >= scores[last - 1] else last - 1
    if scores[state] <= NEG / 2:
        raise ValueError("no alignment path exists for this transcript and audio")

    path = np.empty(frames, dtype=np.int32)
    for t in range(frames - 1, -1, -1):
        path[t] = state
        if t > 0:
            state -= int(back[t, state])

    return _spans_from_path(path, ext, log_probs, blank_id)


def _spans_from_path(
    path: np.ndarray,
    ext: np.ndarray,
    log_probs: np.ndarray,
    blank_id: int,
) -> list[TokenSpan]:
    """Per-token frame spans, skipping the blanks the path passed through.

    A token's score is the **mean** log-probability over its own frames, not the sum: a long
    token would otherwise score worse than a short one for being long, and the floors in
    `score.py` are per word, not per frame.
    """
    spans: list[TokenSpan] = []
    for state in range(1, len(ext), 2):
        frames_here = np.nonzero(path == state)[0]
        token_index = (state - 1) // 2
        if frames_here.size == 0:
            #: Unreachable by construction, and raising rather than papering over it.
            #:
            #: Every token state is visited: transitions advance by at most two, a skip jumps a
            #: *blank* and never a token, and `forced_align` has already refused a transcript
            #: too long for the audio. So an unoccupied token means the lattice or the
            #: backtrace is wrong, not that the input was awkward.
            #:
            #: It was tempting to return a zero-width span with the worst score here. That
            #: would keep one span per token and keep the caller's indexing intact -- and would
            #: turn a bug in this file into plausible-looking times for one word.
            raise AssertionError(
                f"token {token_index} occupies no frames; the alignment path is wrong"
            )
        start, end = int(frames_here[0]), int(frames_here[-1]) + 1
        score = float(np.mean(log_probs[frames_here, ext[state]]))
        spans.append(TokenSpan(token_index, int(ext[state]), start, end, score))
    return spans


def frames_to_seconds(frame: int, frames_per_second: float, offset_seconds: float = 0.0) -> float:
    """A frame index as an absolute time in the video.

    `offset_seconds` is the part's own start. **Absolute, not part-relative** -- the same rule
    `transcript_lines` follows, and for the same reason: a clip-relative time looks entirely
    plausible and is wrong by exactly the offset.
    """
    return offset_seconds + frame / frames_per_second
