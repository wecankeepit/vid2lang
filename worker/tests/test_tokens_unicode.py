"""The comparator could not see any script but Latin.

`tokens()` was `re.sub(r"[^a-z0-9' ]", " ", text.lower()).split()`. It keeps ASCII letters,
digits and apostrophes and replaces everything else with a space, so a Greek transcript
reduced to its numerals: `f8gJH7nmCKI`'s 9,289 words became **127 tokens, 1.37%**, every one
a numeral. Its `whisper_agreement` of 0.63 was Whisper and YouTube agreeing about numbers, and
a Whisper transcript was discarded on that basis.

`agreement()` is the only caller, and it feeds both `check_agreement` (manual vs auto) and
`check_whisper` (Whisper vs auto). So before this fix, every agreement score this project
holds for a non-Latin video was a score about numbers.

**The English half of this suite is the important half.** The 0.80 and 0.35 floors were
measured with the old tokeniser. A fix that quietly moved English scores would invalidate
them, so the new tokeniser is built to be identical on text with no non-Latin characters —
apostrophe edge cases included — and that is asserted here rather than hoped for.
"""

from __future__ import annotations

import re

from vid2lang_worker.validation import tokens, word_count


def old_tokens(text: str) -> list[str]:
    """The tokeniser as it was, kept so "English did not move" is a test, not a claim."""
    return [w for w in re.sub(r"[^a-z0-9' ]", " ", text.lower()).split() if w]


class TestEnglishIsUntouched:
    """Token for token, because the floors depend on it."""

    LINES = [
        "He was born on April 27th, 1903, in Adrianople.",
        "doing crazy [ __ ] with Israeli Prime",
        "he doesn't just break the chains",
        "'cause dogs' bones are 'round here",
        "Wait -- what? 100% of it; really...",
        "CARPL.ai and AIIMS on PACS and CT angiography",
        "",
    ]

    def test_every_line_tokenises_exactly_as_before(self):
        for line in self.LINES:
            assert tokens(line) == old_tokens(line), line

    def test_including_the_apostrophe_edge_cases(self):
        """A leading or trailing apostrophe stays attached, as it always did.

        An earlier version of the fix used `[^\\W_]+(?:'[^\\W_]+)*`, which looks more correct
        and silently dropped the outer apostrophes — `'cause` became `cause`. Four English
        transcripts moved on that alone.
        """
        assert tokens("'cause dogs'") == ["'cause", "dogs'"]


class TestTheCensorshipMarker:
    """`\\w` contains `_`, and YouTube censors profanity as `[ __ ]`.

    Left in, `__` becomes a token on both sides of the comparison and junk scores as content.
    Found because two transcripts containing no non-ASCII text at all moved — a score with no
    reason to change.
    """

    def test_underscores_are_not_words(self):
        assert tokens("wants to break the [ __ ] chains") == [
            "wants", "to", "break", "the", "chains",
        ]

    def test_an_underscore_never_survives_alone(self):
        assert tokens("__ ___ _") == []


class TestGreek:
    """The script that cost a transcript."""

    def test_greek_produces_greek_tokens(self):
        assert tokens("Δεν υπάρχει η απόλυτη αλήθεια.") == [
            "δεν", "υπαρχει", "η", "απολυτη", "αληθεια",
        ]

    def test_the_line_that_reduced_to_two_numerals(self):
        line = "Ο Νίκος Ζαχαριάδης γεννήθηκε στις 27 Απριλίου 1903 στην Αδριανούπολη."
        assert old_tokens(line) == ["27", "1903"]
        assert len(tokens(line)) == 10

    def test_accents_do_not_count_as_disagreement(self):
        """Two ASR systems disagree about Greek accents constantly. That is not content."""
        assert tokens("απόδραση") == tokens("αποδραση") == ["αποδραση"]

    def test_final_sigma_folds(self):
        """`casefold`, not `lower`: `lower()` leaves ς and σ distinct."""
        assert tokens("Ελλάδας") == tokens("Ελλάδασ") == ["ελλαδασ"]
        assert "Ελλάδας".lower() != "Ελλάδασ".lower()


class TestOtherScripts:
    def test_cyrillic(self):
        assert tokens("Он родился в Адрианополе") == ["он", "родился", "в", "адрианополе"]

    def test_cjk_is_tokenised_per_character(self):
        """Otherwise a whole sentence is one token and agreement becomes exact-sentence match.

        Not linguistically a word, but the right granularity for comparing two transcriptions
        of the same audio, which is all this is for.
        """
        assert tokens("他出生于") == ["他", "出", "生", "于"]

    def test_kana_too(self):
        assert tokens("彼は生まれた") == ["彼", "は", "生", "ま", "れ", "た"]

    def test_mixed_scripts_split_at_the_boundary(self):
        assert tokens("Greece 希腊 Ελλάδα") == ["greece", "希", "腊", "ελλαδα"]


class TestWordCount:
    """Counting, which is a different job from comparing.

    Deliberately not `len(tokens(...))`: these counts feed thresholds measured on English
    (`REPAIR_MIN_AUTO_WORDS`, `SPEECH_COVERAGE_MAX_WORDS`), and `tokens` folds accents and
    strips punctuation, which would move English counts and invalidate those numbers.
    """

    def test_it_is_exactly_split_for_anything_without_a_spaceless_script(self):
        for line in [
            "He was born on April 27th, 1903, in Adrianople.",
            "Ο Νίκος Ζαχαριάδης γεννήθηκε στις 27 Απριλίου 1903",
            "Он родился в Адрианополе",
            "",
            "   ",
        ]:
            assert word_count(line) == len(line.split()), line

    def test_a_dense_chinese_window_is_not_one_word(self):
        """The false positive this fixes: 36 characters counted as 1 word reads as empty,
        and `speech_coverage` sends the repair at audio that is already correct."""
        line = "他出生于一九零三年四月二十七日在阿德里安堡这是一个很长的句子包含很多内容"
        assert len(line.split()) == 1
        assert word_count(line) == 36

    def test_mixed_text_counts_both_halves(self):
        assert word_count("Greece 希腊 and Ελλάδα") == 5  # Greece, 希, 腊, and, Ελλάδα

    def test_the_real_thai_case_from_the_corpus(self):
        """`ZionrLcKmoI` — Whisper rendered "Greece" as `เพรece`, three Thai characters and
        a Latin fragment. The only count in 3,686 stored windows that this change moves."""
        assert word_count("เพรece to gain access to the") == 9
        assert len(["เพรece", "to", "gain", "access", "to", "the"]) == 6


class TestComparableWindowsAreNotSharedWindows:
    """The detail string used to overstate its own evidence.

    `f8gJH7nmCKI` was rejected with "0.63 of tokens across **128** windows". 128 was the count
    of time windows the two transcripts had in common — not the count the score was computed
    from. Under the ASCII-only tokeniser only **43** of them held a token on both sides. The
    number that sounds like evidence was three times the evidence.

    A window is only comparable when *both* sides yield a token. One side falling silent, or
    holding only punctuation, or holding only script the tokeniser cannot see, makes the
    window uncountable rather than a disagreement.
    """

    @staticmethod
    def seg(start: float, text: str):
        from dataclasses import make_dataclass

        S = make_dataclass("S", ["start_seconds", "end_seconds", "text"])
        return S(start, start + 29.0, text)

    class T:
        """A transcript, as these checks consume one: just `.segments`."""

        def __init__(self, segments):
            self.segments = segments

    def test_a_window_empty_on_one_side_is_shared_but_not_comparable(self):
        from vid2lang_worker.validation import agreement

        left = [self.seg(0.0, "the same words here"), self.seg(30.0, "...")]
        right = [self.seg(0.0, "the same words here"), self.seg(30.0, "something spoken")]

        result = agreement(left, right)
        assert result.shared == 2, "both transcripts have segments in both windows"
        assert result.comparable == 1, "but only one window has tokens on both sides"
        assert result.score == 1.0, "and the score comes only from the comparable one"

    def test_the_two_counts_reach_the_detail_text(self):
        from vid2lang_worker.validation import check_whisper

        whisper = self.T([self.seg(0.0, "the same words here"), self.seg(30.0, "???")])
        auto = self.T([self.seg(0.0, "the same words here"), self.seg(30.0, "something spoken")])
        check = check_whisper(whisper, auto)
        assert "over 1 comparable windows (of 2)" in check.detail, check.detail

    def test_neither_side_has_a_word_is_not_a_failure(self):
        """An empty denominator is not a measurement.

        A score from zero comparable windows is 0.0 by construction. Rejecting a transcript
        on it is a rejection with no evidence under it, and while the tokeniser was ASCII-only
        every non-Latin transcript was one empty-token run from that path.
        """
        from vid2lang_worker.validation import check_whisper

        check = check_whisper(self.T([self.seg(0.0, "!!!")]), self.T([self.seg(0.0, "???")]))
        assert check.passed, "no evidence either way must not discard the transcript"
        assert check.detail == "neither transcript has a word in any shared window"

    def test_whisper_silent_where_the_auto_track_has_words_is_a_failure(self):
        """The music-video case, and the hole in the first version of this fix.

        Whisper emits "♪" in every window while the automatic track carries the lyrics. Every
        shared window is one-sided, so `comparable` is 0 — identical, as a number, to having
        no evidence at all. It is the opposite: it is the strongest disagreement there is.

        Nothing else catches it. The score skips one-sided windows on purpose because
        `window_coverage` is meant to own them, but `window_coverage` never fails — it
        reports repairs. Passing here would let a transcript of music symbols replace the
        lyrics.
        """
        from vid2lang_worker.validation import check_whisper

        whisper = self.T([self.seg(float(i) * 30.0, "♪") for i in range(4)])
        auto = self.T([
            self.seg(float(i) * 30.0, "these are the real lyrics of the song")
            for i in range(4)
        ])
        check = check_whisper(whisper, auto)
        assert not check.passed, "a wholly one-sided comparison is a disagreement, not a gap"
        assert "Whisper has no words in 4 window(s)" in check.detail, check.detail
        assert "keeping the automatic track" in check.detail

    def test_an_empty_auto_track_is_no_case_against_whisper(self):
        """The mirror image, which must NOT fail.

        Whisper has the words and the comparison track is the empty one. An empty track the
        guard was meant to check against is not evidence that Whisper is wrong.
        """
        from vid2lang_worker.validation import check_whisper

        whisper = self.T([
            self.seg(float(i) * 30.0, "real speech transcribed here") for i in range(3)
        ])
        auto = self.T([self.seg(float(i) * 30.0, "...") for i in range(3)])
        check = check_whisper(whisper, auto)
        assert check.passed, "an empty comparison track must not discard Whisper"
        assert "the automatic track has no words in 3 shared window(s)" in check.detail

    def test_the_manual_track_silent_against_the_auto_track_fails(self):
        """`check_agreement` gets the same rule, with the manual track as the empty side."""
        from vid2lang_worker.validation import check_agreement

        manual = self.T([self.seg(float(i) * 30.0, "♪") for i in range(2)])
        auto = self.T([self.seg(float(i) * 30.0, "the words that were spoken") for i in range(2)])
        check = check_agreement(manual, auto)
        assert not check.passed
        assert "the caption track has no words in 2 window(s)" in check.detail, check.detail

    def test_check_agreement_reports_the_same_way(self):
        """`MIN_AGREEMENT` shares the helper, so it gets the same treatment."""
        from vid2lang_worker.validation import check_agreement

        manual = self.T([self.seg(0.0, "the same words here"), self.seg(30.0, "...")])
        auto = self.T([self.seg(0.0, "the same words here"), self.seg(30.0, "something spoken")])
        assert "over 1 comparable windows (of 2)" in check_agreement(manual, auto).detail
