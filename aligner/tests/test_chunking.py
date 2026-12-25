"""The chunking must hide the model's 40 s ceiling without changing the answer."""

from __future__ import annotations

import pytest

from aligner.chunking import CHUNK_SECONDS, OVERLAP_SECONDS, Chunk, chunk_spans, covers_exactly


def test_a_short_part_is_one_window_with_no_trimming() -> None:
    """The control, and the basis of every claim that chunking is invisible.

    If a part under the chunk length were split or trimmed, "chunked and unchunked agree" would
    be a hope. One untrimmed window makes the concatenation a literal no-op.
    """
    for duration in (0.5, 5.0, 29.9, CHUNK_SECONDS):
        chunks = chunk_spans(duration)
        assert chunks == [Chunk(0.0, duration, 0.0, duration)], f"at {duration}s"
        assert chunks[0].keep_offset == 0.0
        assert chunks[0].keep_seconds == duration


def test_every_window_is_under_the_model_ceiling() -> None:
    """40 s is Meta's documented limit. A window at or over it is refused by the model, so this

    is the one bound that is not ours to trade against anything.
    """
    for duration in (31.0, 60.0, 300.0, 3600.0):
        for c in chunk_spans(duration):
            assert c.end - c.start <= CHUNK_SECONDS, f"{duration}s produced a {c.end - c.start}s window"
            assert c.end - c.start < 40.0


def test_the_kept_spans_tile_the_part_exactly() -> None:
    """No gap and no double coverage, at every length.

    A gap does not raise -- it silently drops the words that fell in it, which is the failure
    this whole module exists to avoid.
    """
    for duration in (31.0, 45.0, 56.0, 60.0, 112.0, 300.0, 299.5, 1800.0):
        chunks = chunk_spans(duration)
        assert covers_exactly(chunks, duration), f"at {duration}s: {chunks}"
        assert sum(c.keep_seconds for c in chunks) == pytest.approx(duration)


def test_inner_edges_are_trimmed_and_outer_edges_are_not() -> None:
    """The overlap only exists to give edge frames some acoustic context. Trimming the outer

    edges too would discard the start and end of the part, which no overlap can give back.
    """
    chunks = chunk_spans(120.0)
    assert len(chunks) > 2
    assert chunks[0].keep_start == 0.0, "the part's first frame must survive"
    assert chunks[-1].keep_end == 120.0, "the part's last frame must survive"
    half = OVERLAP_SECONDS / 2.0
    for c in chunks[1:]:
        assert c.keep_start == pytest.approx(c.start + half)
    for c in chunks[:-1]:
        assert c.keep_end == pytest.approx(c.end - half)


def test_every_kept_frame_had_context_on_at_least_one_side() -> None:
    """The reason for the overlap, stated as a check rather than a comment.

    A kept frame must sit at least half the overlap inside its window, except at the two ends of
    the part where there is no context to be had.
    """
    chunks = chunk_spans(300.0)
    half = OVERLAP_SECONDS / 2.0
    for index, c in enumerate(chunks):
        if index > 0:
            assert c.keep_start - c.start >= half
        if index < len(chunks) - 1:
            assert c.end - c.keep_end >= half


def test_an_overlap_as_large_as_the_chunk_is_refused() -> None:
    """It would make the step zero and loop for ever. Better a raise than a hang in a job."""
    with pytest.raises(ValueError, match="overlap"):
        chunk_spans(100.0, chunk_seconds=10.0, overlap_seconds=10.0)


def test_a_part_with_no_duration_produces_no_windows() -> None:
    assert chunk_spans(0.0) == []
    assert chunk_spans(-1.0) == []


def test_covers_exactly_can_fail() -> None:
    """A check that cannot fail proves nothing, so: a hand-made gap and a hand-made lap."""
    gapped = [Chunk(0, 30, 0, 29), Chunk(31, 60, 31, 60)]
    assert not covers_exactly(gapped, 60.0)
    lapped = [Chunk(0, 30, 0, 29), Chunk(28, 60, 28, 60)]
    assert not covers_exactly(lapped, 60.0)
    short = [Chunk(0, 30, 0, 29)]
    assert not covers_exactly(short, 60.0), "ending early is also not covering"
    late = [Chunk(0, 30, 1, 30)]
    assert not covers_exactly(late, 30.0), "starting late is also not covering"
