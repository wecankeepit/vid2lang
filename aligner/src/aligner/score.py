"""Turning an alignment score into the acceptance test §6 of the transcription proposal lacks.

The question is not "are these times right" but **"did the seat transcribe this audio, or write
something plausible about it"**. A paraphrase aligns badly, because the words are not the words
that were said, and that is a measurement rather than a judgement.

Two statistics, and the second is the one that matters. A mean hides the failure mode: a
paraphrase is usually mostly right with a few invented clauses, so its mean stays respectable
while a handful of words sit at the floor. The fraction below a floor is what catches it.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Fraction of a part's words allowed below the floor before the part is refused.
#:
#: A first threshold, to be moved once from calibration and then left alone. Deliberately blunt:
#: tuning it against a held-out set is the benchmark project the owner ruled out.
MAX_BELOW_FLOOR = 0.15

#: Per-script floors, because romanization costs some scripts accuracy for reasons that have
#: nothing to do with whether the seat was honest.
#:
#: Arabic romanization drops short vowels and Chinese aligns romanized syllables rather than
#: characters, so both score lower than Latin on a true transcript. **One global floor would
#: refuse Arabic and Chinese for being Arabic and Chinese** — the check would look strict and
#: would in fact be measuring script. Unknown scripts fall back to the most forgiving floor
#: rather than the strictest: a wrong refusal costs a seat turn and a retry, a wrong acceptance
#: costs a caption nobody checked.
SCRIPT_FLOORS: dict[str, float] = {
    "Latn": -2.0,
    "Cyrl": -2.0,
    "Arab": -3.0,
    "Hans": -3.0,
    "Hant": -3.0,
    "Jpan": -3.0,
    "Hang": -3.0,
    "Deva": -2.5,
}
#: The floor for a script not in the table. The most forgiving value there, not a stricter one.
UNKNOWN_SCRIPT_FLOOR = -3.0


def floor_for(script: str | None) -> float:
    """The per-word floor for a script tag such as `Latn` or `Hans`."""
    if not script:
        return UNKNOWN_SCRIPT_FLOOR
    return SCRIPT_FLOORS.get(script, UNKNOWN_SCRIPT_FLOOR)


@dataclass(frozen=True)
class Verdict:
    """Whether a part is accepted, and the figures behind it.

    The figures travel with the verdict because a rejection sends `retryOf` with a `why`, and
    "the alignment score was low" is not a `why` anyone can act on. The numbers are.
    """

    accepted: bool
    words: int
    below_floor: int
    fraction_below: float
    mean_score: float
    floor: float

    @property
    def why(self) -> str:
        return (
            f"alignment: {self.below_floor}/{self.words} words below {self.floor:.1f} "
            f"({self.fraction_below:.0%} > {MAX_BELOW_FLOOR:.0%}), mean {self.mean_score:.2f}"
        )


def judge(
    word_scores: list[float],
    script: str | None,
    max_below_floor: float = MAX_BELOW_FLOOR,
) -> Verdict:
    """Accept or refuse a part from its per-word alignment scores.

    **An empty part is refused.** No words means nothing was aligned, and an empty list would
    otherwise sail through every check below by vacuous truth — zero of zero words are below the
    floor, which is the kind of pass that proves nothing.
    """
    floor = floor_for(script)
    if not word_scores:
        return Verdict(
            accepted=False,
            words=0,
            below_floor=0,
            fraction_below=1.0,
            mean_score=0.0,
            floor=floor,
        )

    below = sum(1 for s in word_scores if s < floor)
    fraction = below / len(word_scores)
    return Verdict(
        accepted=fraction <= max_below_floor,
        words=len(word_scores),
        below_floor=below,
        fraction_below=fraction,
        mean_score=sum(word_scores) / len(word_scores),
        floor=floor,
    )
