"""Grouping token spans into the units a caller can use: words, or characters where there are none.

SentencePiece and most CTC vocabularies mark a word start with `▁`, which makes word boundaries a
property of the tokens rather than a guess. For **zh, ja and ko** there are no word boundaries in
the text at all, and this is the module where that has to be honest: the unit is the character,
and a two-character Chinese "word" is a segmentation decision no aligner makes.
"""

from __future__ import annotations

from dataclasses import dataclass

from .align import TokenSpan, frames_to_seconds

WORD_START = "▁"
#: The other convention, and the one that actually shipped. A wav2vec2 CTC character model has a
#: 32-symbol vocabulary -- letters, an apostrophe, and `|` -- where `|` SEPARATES words rather
#: than marking their start, and never belongs to a word itself.
#:
#: This module was written for the SentencePiece tokenizer of Meta's omniASR, and nothing updated
#: it when the model decision changed to per-language Apache wav2vec2. `startswith(WORD_START)`
#: was then never true, so the first token opened the only group and every later token joined it:
#: **one unit for a 69-word transcript**, which made the paraphrase check inert. The tests did
#: not catch it because their fixtures built pieces containing `▁` -- they asserted this
#: module's assumption rather than any real tokenizer's output.
WORD_DELIMITER = "|"
#: Scripts written without spaces between words. For these the unit is the character.
CHARACTER_SCRIPTS = frozenset({"Hans", "Hant", "Jpan", "Hang"})


@dataclass(frozen=True)
class Unit:
    """One word, or one character where the script has no words."""

    text: str
    start: float
    end: float
    score: float


def groups_spaced(pieces: list[str]) -> list[list[int]]:
    """Token indices grouped into words, by the word-start marker.

    A leading token with no marker still begins a word: a transcript that happens to start
    without one would otherwise drop its first word into no group at all.
    """
    groups: list[list[int]] = []
    for index, piece in enumerate(pieces):
        if piece.startswith(WORD_START) or not groups:
            groups.append([index])
        else:
            groups[-1].append(index)
    return groups


def _delimited_groups(pieces: list[str]) -> list[list[int]]:
    """Group a character tokenization on its word delimiter.

    The delimiter's own frames belong to no word -- it is the gap between them -- so its index is
    not added to either side.
    """
    groups: list[list[int]] = []
    current: list[int] = []
    for index, piece in enumerate(pieces):
        if piece == WORD_DELIMITER:
            if current:
                groups.append(current)
                current = []
            continue
        current.append(index)
    if current:
        groups.append(current)
    return groups


def groups_per_token(pieces: list[str]) -> list[list[int]]:
    """One group per token — the unit for scripts written without spaces."""
    return [[index] for index in range(len(pieces))]


def word_groups(pieces: list[str]) -> list[list[int]]:
    """Whichever convention this tokenization uses.

    Decided from the pieces rather than configured, because the one thing that must never happen
    is silently grouping everything into one unit. A character tokenization always contains the
    delimiter unless the utterance is a single word -- and for a single word both conventions
    give the same answer, so the ambiguous case is the harmless one.
    """
    if WORD_DELIMITER in pieces:
        return _delimited_groups(pieces)
    return groups_spaced(pieces)


def units(
    spans: list[TokenSpan],
    pieces: list[str],
    script: str | None,
    frames_per_second: float,
    offset_seconds: float = 0.0,
) -> list[Unit]:
    """Token spans as timed units, in **absolute** seconds.

    A unit's score is the mean of its tokens' scores, matching `score.py`'s per-word floors.
    """
    if len(spans) != len(pieces):
        raise ValueError(f"{len(spans)} spans for {len(pieces)} tokens")

    grouping = groups_per_token if script in CHARACTER_SCRIPTS else word_groups
    out: list[Unit] = []
    for group in grouping(pieces):
        text = "".join(pieces[i] for i in group).replace(WORD_START, "")
        if not text:
            continue
        out.append(
            Unit(
                text=text,
                start=frames_to_seconds(spans[group[0]].start_frame, frames_per_second, offset_seconds),
                end=frames_to_seconds(spans[group[-1]].end_frame, frames_per_second, offset_seconds),
                score=sum(spans[i].score for i in group) / len(group),
            )
        )
    return out
