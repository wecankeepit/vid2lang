"""Deciding whether a manual caption track is a transcript of this video.

A manual track is the best transcript there is *when it is one*. YouTube serves three other
things through the same field, and all three look identical from the outside:

  - machine translations of a transcript into another language,
  - uploader-written abridgements: a plot summary, a song list, a description,
  - tracks for a different cut of the video entirely.

Taking any of those as the floor puts words in the report that were never spoken, and every
downstream comparison between the two arms then argues about the caption file rather than
the video. So a manual track is checked before it is trusted, and what it was checked
against is recorded rather than left to be guessed from the source name later.

Thresholds come from the six calibration videos, whose manual tracks are all genuine — see
each constant for the measured range it has to admit. They are deliberately loose: the
genuine range is wide, so these catch gross failures, not subtle ones.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from .log import get

log = get("validation")

#: Window for the manual-vs-auto text comparison. Chosen so a caption track that is offset
#: by a few seconds still lands in the same bucket as the audio it describes.
WINDOW_SECONDS = 30.0

#: Token overlap below which a manual track is not a transcript of this audio.
#:
#: Measured at a 30-second window. Genuine manual tracks against the same video's ASR:
#: 0.991 (rYyJm1tD3d0) and 0.741 (vY3Y6m16J-I, all-caps with speaker labels and covering
#: only the half of the video that has dialogue). A real machine translation — the same
#: concert's Portuguese track against its English one — scores **0.030**. The genuine floor
#: and the translation ceiling are twenty-five times apart, so the threshold sits between
#: them with room on both sides rather than being fitted to either.
MIN_AGREEMENT = 0.35

#: Token overlap below which **Whisper's own output** is not a transcript of this audio.
#:
#: Separate from `MIN_AGREEMENT` above, and the fact that it was not is the whole defect.
#: `check_whisper` borrowed that constant, which was measured for a different question —
#: "is this manual caption track a transcript, or a translation into another language?" —
#: where genuine tracks score 0.741-0.991 and a real translation scores 0.030. For *that*
#: question 0.35 sits sensibly between the two populations.
#:
#: Whisper-against-ASR is a different population entirely. Measured over every stored
#: transcript on 2026-10-14:
#:
#:   - **31 transcribed before 2026-09-16: median 0.94, minimum 0.840, none below 0.80.**
#:   - 18 transcribed after the `hotwords` regression: median 0.76, **13 below 0.80**,
#:     the worst 0.46 — a transcript missing 86% of its words.
#:
#: So 0.35 was **2.4x below the worst genuine case** and could never fire. It passed every
#: one of the 13, including the 0.46. A guard that cannot fail is not a guard.
#:
#: The gap between the populations is 0.840 (lowest genuine) and 0.790 (worst of the 13),
#: which is 0.050 wide. 0.80 sits inside it: **0.010 above the worst bad case and 0.040
#: below the lowest genuine one.** The margin is deliberately larger on the genuine side,
#: because failing keeps the automatic track instead — a complete transcript, just not
#: Whisper's — so a false failure costs quality while a false pass costs a third of the
#: words. Five of the 18 post-regression transcripts still pass at 0.80; the per-window
#: repair in `transcript.py` is what addresses those, not this threshold.
MIN_WHISPER_AGREEMENT = 0.80

#: A track shorter than this is a label, not a transcript, whatever its timings say.
MIN_SEGMENTS = 5

#: Fraction of the video's running time between the first and last caption.
#:
#: Genuine range across the six: 0.501 (vY3Y6m16J-I, whose captions stop when the dialogue
#: does) to 0.998. Half the calibration set sits above 0.95, but the floor has to admit the
#: 0.50 case, which leaves this a weak check on its own — it is here to catch a track that
#: covers the first minute of a fifty-minute video, not to grade coverage.
MIN_SPAN_RATIO = 0.25

#: Characters of caption per second of video.
#:
#: Genuine range: 2.04 (a 22-minute hiking vlog, mostly walking) to 17.81 (a 53-second
#: narrated explainer). The floor is four times below the sparsest genuine track, because
#: what it is for is the ten-line summary pasted onto a fifty-minute concert.
MIN_CHARS_PER_SECOND = 0.5

#: How thin a manual track may be relative to the ASR of the same audio.
#:
#: Only applied when a real auto track exists. Genuine manual/auto character ratios: 0.97
#: and 0.61 — a human transcript is usually a little shorter than ASR, which transcribes
#: filler. An abridgement is very much shorter.
MIN_DENSITY_RATIO = 0.25


@dataclass
class Check:
    name: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


#: How many dropped segments are recorded in full, and how much of each one's text.
#:
#: Bounded because one transcript dropped 137 segments and a validation block is read by a
#: person, not archived. The count is always exact; the list is a sample when it has to be.
MAX_RECORDED_DROPS = 50
MAX_RECORDED_TEXT = 300


@dataclass
class DroppedSegment:
    """A segment the hallucination filter removed, kept so a reader can see it.

    Exists because the filter deleted 89 real words from `bxv4IkobUPI` at 0.00-0.04 s and the
    only record was a log line that rotates. Worse, re-running the measurement afterwards is
    impossible: the stored transcript cannot contain what was removed from it, so the filter
    destroys the evidence of its own cost. Querying the corpus for the segments the clock
    branch targets returned 9 hits before the filter existed and **0** after — not because it
    stopped happening, but because those are exactly the segments now being deleted.
    """

    text: str
    start_seconds: float
    end_seconds: float
    words: int
    #: Which test dropped it: `confidence`, `clock`, `loop` or `duplicate`.
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text[:MAX_RECORDED_TEXT],
            "startSeconds": round(self.start_seconds, 2),
            "endSeconds": round(self.end_seconds, 2),
            "words": self.words,
            "reason": self.reason,
        }


@dataclass
class LongSegments:
    """How many segments are a whole window long, and how dense they are.

    Stored on every Whisper transcript because it is the cheapest detector this project has
    for the 2026-09-16 hint regression: free, computable from the transcript alone, and it
    needs no automatic track — so it ranks all 19 affected videos where the token-overlap
    method could only rank the 9 whose auto tracks could be fetched.

    **The count is the instrument; the rate is context.** Per-segment words-per-second looks
    like it should separate "paraphrased window" from "real speech", and it does not: all
    seven long segments in the pre-regression corpus fall under 1.5 w/s and none is a
    paraphrase — `"Okay."` spanning 62.5 s of silence, and genuine speech at 1.48 w/s — while
    post-regression collapsed windows run as high as 4.57. A long segment with a low rate is
    just as likely to be the voice-activity filter merging across music. The rates are
    recorded because they are useful to a person reading the transcript, not because a
    threshold can be put on them.
    """

    count: int
    longest_seconds: float
    #: Words a second inside each long segment, lowest first. Bounded like the drop list.
    rates: list[float] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "longestSeconds": round(self.longest_seconds, 1),
            "wordsPerSecond": [round(r, 2) for r in self.rates[:MAX_RECORDED_DROPS]],
        }


#: **Detector, recorded for history**: under the old hint, 4 or more long segments in one
#: transcript caught 18 of the 19 damaged ones and raised zero false alarms across the 33
#: pre-regression transcripts, which held at most 3 each. That property is true and was how
#: the nineteen were found. It is *not* the gate, for the reason below.
LONG_SEGMENT_DETECTOR_COUNT = 4

#: Long segments as a **fraction of all segments**, above which a transcript is anomalous.
#:
#: A count cannot be the gate, and `woz75jR3wzs` is why. It is the 2026 Maryland Gubernatorial
#: Debate, and after the fix it holds **28** long segments — 20 of them genuine continuous
#: answers carrying 1,957 words at about 3 words a second, plus 7 reads of the station
#: watermark `"MarylandPublicTV.com"`. A debate is a format where somebody talks for thirty
#: seconds without a pause long enough to split a segment, so **no small count can gate
#: without flagging that format**. The old limit of 3 flagged 6 of the 19 repaired
#: transcripts, every one of them with agreement 0.87 or better.
#:
#: The fraction separates where the count does not. Measured across the same nineteen, before
#: the fix and after:
#:
#:   - **before: up to 98.8%**, with 16 of 19 above 10% (`woz75jR3wzs` 84 of 85 segments).
#:   - **after: 4.3% at the very worst** — that is the debate — and everything else at 3.2%
#:     or below, with 11 of 19 at zero.
#:
#: So 10% flags **16 of 19 before and 0 of 19 after**: better than two times the headroom
#: above the worst healthy transcript, and it still catches every badly damaged one. The three
#: it misses before the fix are `GbvPSdMPoTM` (0%, genuinely clean), `fTB6-T9jlG8` (4.5%, a
#: language misdetection rather than hint damage) and `F-tcJSYr2FA` (8.4%, damaged mildly and
#: recovered 17% of its words).
#:
#: Calibrated against output from **the configuration that ships** — the short hint — and not
#: against the no-hint corpus. The limit of 3 was the other way round, which is the error this
#: project wrote down as a rule and then made twice more. See CALIBRATION.md.
LONG_SEGMENT_FRACTION_LIMIT = 0.10

#: Below this many segments a fraction is not a measurement. Two segments both long is 100%
#: and says nothing; the smallest transcript in the corpus has 48.
LONG_SEGMENT_MIN_SEGMENTS = 10

#: This **flags**; it does not discard. A failing check here is recorded on the transcript and
#: nothing else — `check_whisper` is the only check whose failure swaps in the automatic track.
#: A transcript with 28 long segments is still the best record of that audio.
LONG_SEGMENT_LIMIT = LONG_SEGMENT_DETECTOR_COUNT - 1

#: A segment at least this long is a window, not a sentence. Windows are 30 s; the two seconds
#: of slack are for a segment that starts a hair late and still spans one.
LONG_SEGMENT_SECONDS = 28.0


def long_segments(segments: Any) -> LongSegments:
    """Census of whole-window segments, for the transcript's own record."""
    rates: list[float] = []
    longest = 0.0
    for segment in segments:
        start = float(getattr(segment, "start_seconds", getattr(segment, "start", 0.0)) or 0.0)
        end = float(getattr(segment, "end_seconds", getattr(segment, "end", start)) or start)
        duration = end - start
        if duration < LONG_SEGMENT_SECONDS:
            continue
        longest = max(longest, duration)
        words = len(str(getattr(segment, "text", "") or "").split())
        rates.append(words / duration if duration else 0.0)
    return LongSegments(count=len(rates), longest_seconds=longest, rates=sorted(rates))


def check_segment_lengths(segments: Any) -> tuple[Check, LongSegments]:
    """Whether this transcript is mostly whole-window segments.

    Judged as a fraction, not a count. A count flags the Maryland debate, which talks in
    thirty-second answers and is not damaged; a fraction does not.
    """
    census = long_segments(segments)
    total = sum(1 for _ in segments)
    share = census.count / total if total else 0.0
    detail = (
        f"{census.count} of {total} segments are {LONG_SEGMENT_SECONDS:.0f} s or longer "
        f"({share:.1%})"
    )
    if total < LONG_SEGMENT_MIN_SEGMENTS or share <= LONG_SEGMENT_FRACTION_LIMIT:
        return Check("segment_lengths", True, detail), census
    return (
        Check(
            "segment_lengths",
            False,
            f"{detail}, over {LONG_SEGMENT_FRACTION_LIMIT:.0%} — a window transcribed as one "
            "segment is usually a paraphrase of that window rather than a transcription of it",
        ),
        census,
    )


@dataclass
class Validation:
    manual_accepted: bool
    checks: list[Check] = field(default_factory=list)
    note: str | None = None
    #: Segments the filter removed. Only those long enough to have been real speech.
    dropped: list[DroppedSegment] = field(default_factory=list)
    #: Exact count, even when `dropped` holds a sample.
    dropped_total: int = 0
    #: Whole-window segment census. Written on every Whisper transcript, including clean ones,
    #: because a detector that is only present when it fires cannot be used to say "clean".
    long_segments: LongSegments | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "manualAccepted": self.manual_accepted,
            "checks": [c.as_dict() for c in self.checks],
            "note": self.note,
        }
        # Omitted entirely when empty rather than written as `[]`, so every transcript stored
        # before these existed reads identically to one with nothing to report.
        if self.dropped_total:
            out["droppedSegments"] = [d.as_dict() for d in self.dropped[:MAX_RECORDED_DROPS]]
            out["droppedSegmentCount"] = self.dropped_total
        if self.long_segments is not None:
            out["longSegments"] = self.long_segments.as_dict()
        return out

    @property
    def failures(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]


def base_language(code: str | None) -> str | None:
    """`en-US` and `en-orig` are both English; `pt` is not."""
    if not code:
        return None
    return re.split(r"[-_]", code.strip().lower(), maxsplit=1)[0] or None


#: Scripts written without spaces between words.
#:
#: CJK ideographs, kana, and Thai. For these a "word" is not delimited by anything, so both
#: splitting on whitespace and matching `\w+` return the whole sentence as a single unit —
#: which turns token overlap into exact-sentence match and a word count into 1. Each character
#: is treated as its own token instead. That is not linguistically a word, but it is the right
#: granularity for *comparing two transcriptions of the same audio*, which is all these
#: functions do.
_SPACELESS_SCRIPT = re.compile(
    "["
    "\u3040-\u30ff"  # hiragana, katakana
    "\u3400-\u4dbf"  # CJK extension A
    "\u4e00-\u9fff"  # CJK unified ideographs
    "\uf900-\ufaff"  # CJK compatibility ideographs
    "\u0e00-\u0e7f"  # Thai
    "]"
)

#: Everything that is not part of a word becomes a separator.
#:
#: Deliberately the same *shape* as the rule it replaces — the old body replaced
#: `[^a-z0-9' ]` with a space — so that for text with no non-Latin characters the token list
#: is **identical**, apostrophe edge cases included. That matters: the 0.80 and 0.35 floors
#: were measured on the old tokeniser, and a fix that silently shifted English scores would
#: invalidate them.
#:
#: Two refinements on top. `\w` replaces `a-z0-9`, which is the actual fix. And `_` is
#: excluded although `\w` contains it, because YouTube's automatic captions censor profanity
#: as `[ __ ]`: left in, `__` becomes a token on both sides and junk scores as content. That
#: one was found by two English transcripts with no non-ASCII text in them moving at all —
#: a score with no reason to change is a defect, however small the change.
_NOT_WORDISH = re.compile(r"[^\w']|_")


def tokens(text: str) -> list[str]:
    r"""Comparable tokens, for measuring how far two transcripts of one audio agree.

    **This was ASCII-only and silently discarded every non-Latin script.** The old body was
    `re.sub(r"[^a-z0-9' ]", " ", text.lower()).split()`, which keeps ASCII letters, digits and
    apostrophes and replaces everything else with a space. On a Greek transcript that leaves
    the numbers: `f8gJH7nmCKI`'s 9,289 words reduced to **127 tokens, 1.37%**, every one of
    them a numeral. Its `whisper_agreement` score of 0.63 was Whisper and YouTube agreeing
    about numbers, and a Whisper transcript was rejected on that basis. Every agreement score
    this project holds for a non-Latin video, before this fix, is a score about numbers.

    The normalisation, in order, and each step earns its place:

      - **NFKD then drop combining marks**, so `απόδραση` and `αποδραση` are the same token.
        Two ASR systems disagree about Greek accents constantly and that is not a disagreement
        about what was said.
      - **`casefold()`**, which folds Greek final sigma `ς` to `σ` as well as lowercasing.
        `lower()` alone does not: `Ελλάδας` and `Ελλάδασ` would stay distinct.
      - **`\w` rather than `a-z0-9`**, which is the actual fix.
      - **Per-character tokens for scripts written without spaces** — see `_SPACELESS_SCRIPT`.
    """
    folded = unicodedata.normalize("NFKD", str(text or ""))
    folded = "".join(c for c in folded if not unicodedata.combining(c)).casefold()
    # Spaced out so the `\w+` pass below cannot glue a whole CJK sentence into one token.
    folded = _SPACELESS_SCRIPT.sub(lambda m: f" {m.group()} ", folded)
    return _NOT_WORDISH.sub(" ", folded).split()


def word_count(text: Any) -> int:
    """Words in a line, for the per-window coverage guards.

    Whitespace splitting, **plus** one per character of a space-less script. Without the
    second half a dense 36-character Chinese window counts as one word and
    `speech_coverage` flags it as empty — a false positive that would send the repair at a
    window which is already correct, on every window of every CJK video.

    Deliberately *not* `len(tokens(text))`: these counts feed thresholds measured on English
    (`REPAIR_MIN_AUTO_WORDS`, `SPEECH_COVERAGE_MAX_WORDS`), and `tokens` strips punctuation
    and folds accents, which would move English counts and invalidate those numbers. This
    function is exactly `str.split()` for any text with no space-less script in it.
    """
    raw = str(text or "")
    spaceless = len(_SPACELESS_SCRIPT.findall(raw))
    return len(_SPACELESS_SCRIPT.sub(" ", raw).split()) + spaceless


class Agreement(NamedTuple):
    """A score, how much evidence is behind it, and which side the evidence is on.

    `shared` counts time windows present in both transcripts. `comparable` counts the ones
    that actually had a token on **both** sides, which is the only kind the score is computed
    from. They used to be the same number in the detail text, and they are not the same thing:
    `f8gJH7nmCKI`'s rejection read "0.63 of tokens across **128** windows" when the comparator
    could see tokens in only **43** of them. The detail overstated its own evidence threefold,
    in the direction that makes a bad score look well founded.

    **`left_only` and `right_only` exist because "no comparable window" has two meanings and
    only one of them is harmless.** Neither side having a word is an empty denominator — no
    evidence either way. One side having every word and the other none is the opposite: it is
    the strongest possible disagreement, and it scores zero comparable windows exactly like
    the harmless case. A music video where Whisper emits "♪" in every window while the
    automatic track carries the lyrics lands here.

    **Nothing else catches that.** Windows empty on one side are skipped by the score on
    purpose, because `window_coverage` is supposed to own them — but `window_coverage` is
    always `passed=True`; it reports repairs, it does not fail. So when *every* window is
    one-sided, no check owns them and a transcript of music symbols can replace the lyrics.
    Coverage is not a backstop here.
    """

    score: float
    comparable: int
    shared: int
    #: Shared windows where only the left transcript had a token, and the tokens in them.
    left_only: int = 0
    left_only_tokens: int = 0
    #: Shared windows where only the right transcript had a token, and the tokens in them.
    right_only: int = 0
    right_only_tokens: int = 0


def agreement(left: Any, right: Any, window: float = WINDOW_SECONDS) -> Agreement:
    """Token overlap between two transcripts, compared inside aligned time windows.

    Windowed rather than whole-text on purpose: two tracks of the same audio share almost
    all their vocabulary *in the same places*, while a translation shares only scattered
    proper nouns and numbers, and a bag-of-words comparison over a whole video blurs that
    difference. Scored against the shorter side in each window so that ASR's filler words do
    not count against a human transcript that leaves them out.
    """

    def bucket(segments: Any) -> dict[int, set[str]]:
        out: dict[int, set[str]] = {}
        for segment in segments:
            out.setdefault(int(segment.start_seconds // window), set()).update(
                tokens(segment.text)
            )
        return out

    left_windows, right_windows = bucket(left), bucket(right)
    shared_keys = set(left_windows) & set(right_windows)
    numerator = denominator = comparable = 0
    left_only = left_only_tokens = right_only = right_only_tokens = 0
    for key in shared_keys:
        a, b = left_windows[key], right_windows[key]
        if a and not b:
            left_only += 1
            left_only_tokens += len(a)
            continue
        if b and not a:
            right_only += 1
            right_only_tokens += len(b)
            continue
        if not a and not b:
            continue
        comparable += 1
        numerator += len(a & b)
        denominator += min(len(a), len(b))
    return Agreement(
        numerator / denominator if denominator else 0.0,
        comparable,
        len(shared_keys),
        left_only,
        left_only_tokens,
        right_only,
        right_only_tokens,
    )


def check_language(
    manual_language: str | None,
    detected_language: str | None,
    source: str,
) -> Check:
    """The manual track's language against the language actually spoken.

    YouTube reports what it detected in the audio through the automatic-captions list: a
    native ASR track is named for its own language, and a translated one is named "X from Y",
    where Y is what was spoken. A manual track in a language nobody speaks in the video is a
    translation, however it is labelled.
    """
    manual, detected = base_language(manual_language), base_language(detected_language)
    if detected is None:
        return Check("language", True, f"no {source} language to compare against ({manual})")
    if manual is None:
        return Check("language", False, f"caption track has no language code; audio is {detected}")
    if manual != detected:
        return Check(
            "language",
            False,
            f"captions are {manual} but the audio is {detected} ({source}) — a translation",
        )
    return Check("language", True, f"{manual} matches the {source} language")


def check_coverage(manual: Any, duration_seconds: float | None, auto: Any | None) -> Check:
    """Does the track look like it covers the video, or like a description of it."""
    segments = list(manual.segments)
    if len(segments) < MIN_SEGMENTS:
        return Check("coverage", False, f"{len(segments)} segments, fewer than {MIN_SEGMENTS}")

    if not duration_seconds or duration_seconds <= 0:
        return Check("coverage", True, f"{len(segments)} segments; no duration to compare against")

    first = segments[0].start_seconds
    last = max((s.end_seconds or s.start_seconds) for s in segments)
    span_ratio = max(0.0, (last - first)) / duration_seconds
    chars_per_second = manual.characters / duration_seconds

    if span_ratio < MIN_SPAN_RATIO:
        return Check(
            "coverage",
            False,
            f"captions span {span_ratio:.0%} of the video, under {MIN_SPAN_RATIO:.0%}",
        )
    if chars_per_second < MIN_CHARS_PER_SECOND:
        return Check(
            "coverage",
            False,
            f"{chars_per_second:.2f} characters a second, under {MIN_CHARS_PER_SECOND}",
        )
    if auto is not None and auto.characters:
        ratio = manual.characters / auto.characters
        if ratio < MIN_DENSITY_RATIO:
            return Check(
                "coverage",
                False,
                f"{ratio:.0%} as much text as the automatic track, under {MIN_DENSITY_RATIO:.0%}",
            )

    return Check(
        "coverage",
        True,
        f"{len(segments)} segments, {span_ratio:.0%} of the running time, "
        f"{chars_per_second:.1f} characters a second",
    )


def check_agreement(manual: Any, auto: Any) -> Check:
    """Does the manual track say what the ASR heard?"""
    result = agreement(manual.segments, auto.segments)
    score, comparable, shared = result.score, result.comparable, result.shared
    if not shared:
        return Check("agreement", True, "no overlapping time windows to compare")
    if not comparable:
        # Zero comparable windows has two meanings. Neither side holding a word is an empty
        # denominator and no evidence either way. The automatic track holding every word
        # while the caption track holds none is the strongest disagreement there is, and it
        # produces the same zero. See `Agreement` for why nothing else catches it.
        if result.right_only:
            return Check(
                "agreement",
                False,
                f"the caption track has no words in {result.right_only} window(s) where the "
                f"automatic track has {result.right_only_tokens} — different words for the "
                f"same audio",
            )
        if result.left_only:
            # The automatic track is the empty side. An empty comparison track is no case
            # against the caption track it was meant to check.
            return Check(
                "agreement",
                True,
                f"the automatic track has no words in {result.left_only} shared window(s); "
                f"nothing to compare against",
            )
        return Check(
            "agreement", True, "neither track has a word in any shared window"
        )
    if score < MIN_AGREEMENT:
        return Check(
            "agreement",
            False,
            f"{score:.2f} token overlap with the automatic track over {comparable} "
            f"comparable windows (of {shared}), under {MIN_AGREEMENT} — different words "
            f"for the same audio",
        )
    return Check(
        "agreement",
        True,
        f"{score:.2f} token overlap with the automatic track over {comparable} "
        f"comparable windows (of {shared})",
    )


def validate_manual(
    manual: Any,
    auto: Any | None,
    duration_seconds: float | None,
    detected_language: str | None,
    declared_language: str | None,
) -> Validation:
    """Every check that applies, run in full so the report can show all of them.

    Deliberately not short-circuited: knowing a track failed on language *and* coverage is
    worth more than knowing it failed on the first thing tried.
    """
    if manual is None:
        return Validation(manual_accepted=False, checks=[], note="no manual caption track")

    if auto is not None:
        language_source = "detected"
        compare_language = detected_language
    else:
        # Check 4 in the policy: with no ASR track to compare against, the video's declared
        # language is the only statement about what is spoken, so it is what we have.
        language_source = "declared"
        compare_language = declared_language

    checks = [
        check_language(manual.language, compare_language, language_source),
        check_coverage(manual, duration_seconds, auto),
    ]
    if auto is not None:
        checks.append(check_agreement(manual, auto))

    accepted = all(c.passed for c in checks)
    if not accepted:
        why = ", ".join(c.detail for c in checks if not c.passed)
        log.info("manual captions rejected: %s", why)
    return Validation(manual_accepted=accepted, checks=checks)


def check_whisper(whisper: Any, auto: Any) -> Check:
    """Whisper's output against the ASR track, as a hallucination guard.

    faster-whisper on silence or music will happily invent fluent sentences, and it does it
    with no signal in the output that anything went wrong. Where YouTube has already
    transcribed the same audio there is a free second opinion, so use it: if the two
    disagree about what was said, the one that is not a guess wins.
    """
    result = agreement(whisper.segments, auto.segments)
    score, comparable, shared = result.score, result.comparable, result.shared
    if not shared:
        return Check("whisper_agreement", True, "no overlapping time windows to compare")
    if not comparable:
        # See `check_agreement` and `Agreement`. The case that matters here is a music video:
        # Whisper emits "♪" or "..." in every window, the automatic track carries the lyrics,
        # and every shared window is one-sided. That is zero comparable windows and it is the
        # strongest possible disagreement, not an absence of evidence.
        if result.right_only:
            return Check(
                "whisper_agreement",
                False,
                f"Whisper has no words in {result.right_only} window(s) where the automatic "
                f"track has {result.right_only_tokens} — keeping the automatic track",
            )
        if result.left_only:
            # Whisper has the words and the automatic track is empty. An empty comparison
            # track is no case against Whisper.
            return Check(
                "whisper_agreement",
                True,
                f"the automatic track has no words in {result.left_only} shared window(s); "
                f"nothing to compare against",
            )
        return Check(
            "whisper_agreement", True, "neither transcript has a word in any shared window"
        )
    if score < MIN_WHISPER_AGREEMENT:
        return Check(
            "whisper_agreement",
            False,
            f"Whisper agrees with the automatic track on only {score:.2f} of tokens over "
            f"{comparable} comparable windows (of {shared}), under "
            f"{MIN_WHISPER_AGREEMENT} — keeping the automatic track",
        )
    return Check(
        "whisper_agreement",
        True,
        f"{score:.2f} token overlap with the automatic track over {comparable} "
        f"comparable windows (of {shared})",
    )
