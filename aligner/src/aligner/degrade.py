"""Producing the paraphrase population for calibration, mechanically and reproducibly.

§3 of the plan sets the floors by looking at where two populations separate: genuine transcripts,
and paraphrases. We hold the first already -- Whisper transcripts for audio we still have.

**We do not hold the second, and it must not be hand-written.** The project's rule is that a
control population has to be produced by the code under test, because a human writing "a
plausible paraphrase" writes one that fails the way they expect the check to catch. These
degradations are blunt, labelled, and seeded, so a floor chosen against them can be re-derived
rather than remembered.

Each degradation is a separate failure mode and is calibrated separately: a floor that catches
dropped words need not catch substituted ones, and a single "bad transcript" population would
hide that.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Degradation:
    """A degraded transcript and the label that says how it was made."""

    kind: str
    words: list[str]
    changed: int


def drop_words(words: list[str], fraction: float = 0.10, seed: int = 0) -> Degradation:
    """Delete a fraction of the words. The commonest real failure: a seat that summarised."""
    rng = random.Random(seed)
    keep = [w for w in words if rng.random() >= fraction]
    #: Never return an empty transcript: `judge` refuses those on their own account, so an
    #: empty one would be "caught" for a reason unrelated to the degradation under test.
    if not keep:
        keep = words[:1]
    return Degradation("dropped", keep, len(words) - len(keep))


def substitute_words(
    words: list[str],
    vocabulary: list[str],
    fraction: float = 0.10,
    seed: int = 0,
) -> Degradation:
    """Replace a fraction with other words **from the same corpus**.

    From the corpus, not from a fixed list: a substitution drawn from elsewhere in the same
    language and register is the hard case. Nonsense words would align badly for being nonsense
    and would flatter the check.
    """
    if not vocabulary:
        raise ValueError("substitution needs a vocabulary drawn from the same corpus")
    rng = random.Random(seed)
    out: list[str] = []
    changed = 0
    for word in words:
        if rng.random() < fraction:
            out.append(rng.choice(vocabulary))
            changed += 1
        else:
            out.append(word)
    return Degradation("substituted", out, changed)


def reorder_clauses(words: list[str], clause: int = 6, seed: int = 0) -> Degradation:
    """Shuffle fixed-length runs. Every word is still said, in the wrong place.

    The subtlest of the three, and the one a per-word mean would miss entirely: each word still
    exists somewhere in the audio, so a check that only asks "was this word said" passes it.
    """
    rng = random.Random(seed)
    blocks = [words[i : i + clause] for i in range(0, len(words), clause)]
    if len(blocks) < 2:
        return Degradation("reordered", list(words), 0)
    order = list(range(len(blocks)))
    while True:
        rng.shuffle(order)
        if order != sorted(order):
            break
    out = [w for index in order for w in blocks[index]]
    return Degradation("reordered", out, len(words))


def populations(words: list[str], vocabulary: list[str], seed: int = 0) -> list[Degradation]:
    """One degradation of each kind, for calibrating a floor against each separately."""
    return [
        drop_words(words, seed=seed),
        substitute_words(words, vocabulary, seed=seed),
        reorder_clauses(words, seed=seed),
    ]
