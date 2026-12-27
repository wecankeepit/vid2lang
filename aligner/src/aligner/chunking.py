"""Windowing long audio past the model's 40-second ceiling, without changing the answer.

Meta's omnilingual README says only audio under 40 seconds is accepted by the CTC suite, and
wav2vec2-family encoders have the same practical limit for the same likely reason (attention over
the frame sequence). The caller must not have to care: it sends a part of whatever length the
seat order chose.

**The chunking is of the emissions, not of the alignment.** A CTC emission matrix is frames by
vocabulary, so emissions computed for consecutive windows can be concatenated along the time axis
and aligned **once**, against the whole token sequence, as if the model had seen the part whole.

That choice is the whole design. Stitching per-window *alignments* would mean deciding what to do
about a word the boundary fell inside, and every answer to that question is a guess. Concatenating
*emissions* means no boundary ever falls inside a word, because Viterbi sees one continuous
sequence and the windows have already stopped existing by then.

The overlap exists for a different reason: a frame at the very edge of a window was computed with
no acoustic context on one side, so its emission is worse. Windows overlap, and each contributes
only its middle to the concatenation, so every frame comes from a window that had context.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise

#: Comfortably under Meta's documented 40 s, with room for the overlap on both sides.
CHUNK_SECONDS = 30.0
#: Total overlap between neighbours; each gives up half of it at an inner edge.
OVERLAP_SECONDS = 2.0


@dataclass(frozen=True)
class Chunk:
    """One window of audio, and the part of its emissions that is used.

    `start`/`end` is what the model is given. `keep_start`/`keep_end` is the sub-span whose
    emission frames survive into the concatenation. They differ by half the overlap at every
    inner edge and not at all at the two outer ones.
    """

    start: float
    end: float
    keep_start: float
    keep_end: float

    @property
    def keep_offset(self) -> float:
        """Seconds to skip from the front of this window's emissions."""
        return self.keep_start - self.start

    @property
    def keep_seconds(self) -> float:
        return self.keep_end - self.keep_start


def chunk_spans(
    duration_seconds: float,
    chunk_seconds: float = CHUNK_SECONDS,
    overlap_seconds: float = OVERLAP_SECONDS,
) -> list[Chunk]:
    """Windows covering the part exactly once, with no gap and no double coverage.

    A part at or under the chunk length is **one window with no trimming at all** — the
    concatenation is then a no-op, which is what makes "chunked and unchunked agree" a statement
    about this function rather than a hope.
    """
    if duration_seconds <= 0:
        return []
    if duration_seconds <= chunk_seconds:
        #: Kept for legibility, NOT for behaviour. The loop below returns exactly this for any
        #: part at or under the chunk length -- `first` and `last` are both true, so neither
        #: edge is trimmed. Removing this line is an equivalent mutation and no test catches it,
        #: which was checked rather than assumed. It stays because "a short part is one
        #: untrimmed window" is the premise every other claim here rests on, and a reader should
        #: not have to derive it from the loop.
        return [Chunk(0.0, duration_seconds, 0.0, duration_seconds)]

    half = overlap_seconds / 2.0
    step = chunk_seconds - overlap_seconds
    if step <= 0:
        raise ValueError("the overlap cannot be as large as the chunk")

    chunks: list[Chunk] = []
    start = 0.0
    while start < duration_seconds:
        end = min(start + chunk_seconds, duration_seconds)
        first = not chunks
        last = end >= duration_seconds
        chunks.append(
            Chunk(
                start=start,
                end=end,
                keep_start=start if first else start + half,
                keep_end=end if last else end - half,
            )
        )
        if last:
            break
        start += step
    return chunks


def covers_exactly(chunks: list[Chunk], duration_seconds: float, tolerance: float = 1e-6) -> bool:
    """Whether the kept spans tile the part: start at 0, end at the duration, no gaps, no laps.

    Written as a function rather than left to the tests because it is also worth asserting at
    runtime: a gap here does not raise, it silently drops the words that fell in it.
    """
    if not chunks:
        return duration_seconds <= 0
    if abs(chunks[0].keep_start) > tolerance:
        return False
    if abs(chunks[-1].keep_end - duration_seconds) > tolerance:
        return False
    # `pairwise`, not `zip(chunks, chunks[1:])`: a list and its own tail always differ by one,
    # so `strict=True` against `chunks` raises on every input. It did, before this was fixed.
    for earlier, later in pairwise(chunks):
        if abs(later.keep_start - earlier.keep_end) > tolerance:
            return False
    return True
