"""How much of what was said the transcript actually accounts for.

**Coverage is not the alignment score, and the two must never be folded together.** The score
answers "were the words I was given really said, at these times?". Coverage answers "was that all
of what was said?". Measured on execution `wgnj9`: a transcript missing 13% of its words scored
-0.48 against the true transcript's -0.45 and was accepted. Every word it kept really was spoken.

**This is the second design. The first one failed, and the way it failed is the reason for this
one.** It took the CTC blank posterior as a voice-activity signal: a frame where blank dominates
has nothing being said, so speech frames not covered by any aligned span are missing speech. On
real audio (`knh7r`) it reported **100% coverage for all four parts**, including a transcript with
its words shuffled. Two independent faults, each sufficient:

1. **CTC is peaky.** Blank dominates most frames *during* speech -- a symbol is emitted on a few
   frames per phoneme and blank on the rest. The mask called 10.3 s of a 24.8 s clip of
   continuous interview speech "speech", 41.5%. It was not detecting voice activity; it was
   detecting symbol-emission peaks.
2. **Those peaks are where the aligner put the tokens**, so the spans cover them by construction.
   The measure was circular: it asked whether the model's emission peaks were covered by the
   spans the model assigned those symbols to. The answer is always yes.

And a third fact that kills the whole gap-based family, not just the blank posterior:
**a missing word leaves no gap.** Forced alignment places the tokens it is given as best it can;
remove nine words and the remaining ones absorb the time. Measured on the same run, `dropped`'s
largest inter-unit gap was 0.84 s against the true transcript's 2.06 s -- *smaller*. No VAD,
however good, would have found a hole there, because there is no hole.

**So coverage compares word sequences, not time.** The model's own greedy decode of the audio is
the reference: what the model hears, against what the transcript claims was said. Words present in
the decode and absent from the transcript are unaccounted-for speech. Still one model, one forward
pass, no new licence, and no dependence on Silero.

**The noise floor is the decode's own error rate**, which is why `decoded_words` is reported
beside the figure and why substitutions are counted separately from deletions. A decode that
mishears a word produces a *substitution*; a transcript that omits one produces a *deletion*. Only
deletions count against coverage, which is what separates a summarised transcript from an
imperfect decode.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any

import numpy as np

#: Below this many decoded words the comparison is noise: a decode of two words cannot say
#: anything useful about whether a transcript is complete.
MIN_DECODED_WORDS = 8


@dataclass(frozen=True)
class DecodedWord:
    """A word the model heard, and where. The frames are what let coverage say *where* speech is

    unaccounted for, which is what a report needs: "about 9 words near 3:12 are not in the
    transcript" is actionable in a way that "80% coverage" is not.
    """

    text: str
    start_frame: int
    end_frame: int


@dataclass(frozen=True)
class Coverage:
    """What share of the decoded speech the transcript accounts for.

    `fraction` is None when the question has no answer -- too little decoded speech to compare
    against. **None is not 1.0 and not 0.0.** A clip the model hears nothing in cannot tell us
    whether a transcript is complete, and reporting that as complete would let an empty
    transcript of an empty recording read like a faithful transcript of a full one.
    """

    fraction: float | None
    decoded_words: int
    missing_words: int
    substituted_words: int
    #: The longest run of consecutive decoded words the transcript does not account for. A
    #: transcript that drops one whole clause and one that drops a word here and there can share
    #: a fraction, and the run is what a viewer actually notices.
    longest_missing_run: int
    #: When the longest missing run starts, in seconds from the part's own beginning. `None`
    #: when nothing is missing. This is the field a report quotes.
    longest_missing_at: float | None = None
    #: A few of the missing words, for a human reading the record. Never the whole list: this
    #: goes in a result object, not a log.
    examples: list[str] = field(default_factory=list)

    @property
    def why(self) -> str:
        if self.fraction is None:
            return (
                f"only {self.decoded_words} words decoded from the audio, too few to judge "
                f"whether the transcript is complete"
            )
        where = (
            "" if self.longest_missing_at is None
            else f" starting about {self.longest_missing_at:.0f}s in"
        )
        return (
            f"coverage {self.fraction:.0%}: {self.missing_words} of {self.decoded_words} "
            f"decoded words are not in the transcript "
            f"(longest run {self.longest_missing_run}{where}, "
            f"{self.substituted_words} misheard)"
        )


def decode_greedy(
    log_probs: np.ndarray, blank_id: int, to_tokens: Any, word_delimiter: str = "|"
) -> list[DecodedWord]:
    """What the model itself hears: argmax per frame, repeats collapsed, blanks dropped.

    This is standard CTC greedy decoding and it is the reference coverage compares against. It
    is not a transcript anybody should read -- it has no punctuation and the model's own errors
    -- but it is an *independent* account of the audio, which is exactly what the supplied
    transcript is not.
    """
    if log_probs.ndim != 2:
        raise ValueError(f"expected (frames, vocabulary), got {log_probs.shape}")
    if not len(log_probs):
        return []
    best = np.argmax(log_probs, axis=1)
    #: Collapse runs before dropping blanks, in that order. A repeated letter in a real word is
    #: separated by a blank frame in CTC, so dropping blanks first would turn "LETTER" into
    #: "LETER". The frame each surviving symbol came from is kept, which is what gives a
    #: missing run a position.
    collapsed: list[tuple[int, int]] = [(int(best[0]), 0)]
    for frame, token_id in enumerate(best[1:], start=1):
        if int(token_id) != collapsed[-1][0]:
            collapsed.append((int(token_id), frame))

    kept = [(token_id, frame) for token_id, frame in collapsed if token_id != blank_id]
    symbols = to_tokens([token_id for token_id, _frame in kept])

    words: list[DecodedWord] = []
    letters: list[str] = []
    first_frame = 0
    last_frame = 0
    for symbol, (_token_id, frame) in zip(symbols, kept, strict=True):
        if symbol == word_delimiter:
            if letters:
                words.append(DecodedWord("".join(letters), first_frame, last_frame))
                letters = []
            continue
        if not letters:
            first_frame = frame
        letters.append(symbol)
        last_frame = frame
    if letters:
        words.append(DecodedWord("".join(letters), first_frame, last_frame))
    return words


def measure(
    decoded: list[DecodedWord],
    transcript: list[str],
    frames_per_second: float = 50.0,
    *,
    examples: int = 5,
) -> Coverage:
    """Coverage of the transcript against the model's own decode.

    Only **deletions** count against coverage. A decode that mishears a word yields a
    substitution and says nothing about completeness; a transcript that omits one yields a
    deletion, which is precisely the failure being measured.
    """
    if len(decoded) < MIN_DECODED_WORDS:
        return Coverage(None, len(decoded), 0, 0, 0)

    #: Case-folded: the decode is uppercase (the model's alphabet) and a transcript need not be.
    #: Comparing them raw would report every word as missing.
    matcher = difflib.SequenceMatcher(
        None,
        [word.text.upper() for word in decoded],
        [word.upper() for word in transcript],
        autojunk=False,
    )

    missing: list[DecodedWord] = []
    substituted = 0
    longest_run = 0
    longest_at: float | None = None

    def note(run: list[DecodedWord]) -> None:
        nonlocal longest_run, longest_at
        missing.extend(run)
        if len(run) > longest_run:
            longest_run = len(run)
            longest_at = run[0].start_frame / frames_per_second

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "delete":
            note(decoded[i1:i2])
        elif tag == "replace":
            #: A replace is a mishearing where the counts match, and extra deletion where they
            #: do not -- so only the excess on the decode's side is unaccounted-for speech.
            substituted += min(i2 - i1, j2 - j1)
            excess = (i2 - i1) - (j2 - j1)
            if excess > 0:
                note(decoded[i2 - excess : i2])

    return Coverage(
        #: No `max(0.0, ...)`: `missing` is built from disjoint slices of `decoded`, so it can
        #: never be longer, and a floor that cannot be reached reads as protection and provides
        #: none. A mutation removing it changed nothing, which is how it was found.
        fraction=1.0 - len(missing) / len(decoded),
        decoded_words=len(decoded),
        missing_words=len(missing),
        substituted_words=substituted,
        longest_missing_run=longest_run,
        longest_missing_at=longest_at,
        examples=[word.text for word in missing[:examples]],
    )
