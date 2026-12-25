"""Whether a manual caption track is a transcript of this video.

The thresholds these pin come from the six calibration videos and one real translation pair;
the measured numbers are in the assertions rather than in prose, so a threshold that drifts
away from what was measured fails here rather than quietly changing which transcript a
report is built on.
"""

from __future__ import annotations

from vid2lang_worker import validation
from vid2lang_worker.transcript import Segment, Transcript


def track(source: str, texts: list[tuple[float, str]], language: str | None = "en") -> Transcript:
    return Transcript(
        source=source,
        language=language,
        segments=[Segment(start_seconds=t, end_seconds=t + 3.0, text=x) for t, x in texts],
    )


def speech(seconds: int, language: str = "en", step: float = 5.0) -> Transcript:
    """A dense, plausible track covering a whole video."""
    lines = {
        "en": "the quick brown fox jumps over the lazy dog again and again today",
        "pt": "a rapida raposa marrom salta sobre o cachorro preguicoso outra vez hoje",
    }[language]
    return track(
        "youtube_manual",
        [(i * step, lines) for i in range(int(seconds / step))],
        language=language,
    )


class TestLanguage:
    def test_a_manual_track_in_the_spoken_language_passes(self) -> None:
        check = validation.check_language("en-US", "en", "detected")
        assert check.passed
        assert "en" in check.detail

    def test_regional_variants_are_the_same_language(self) -> None:
        assert validation.check_language("en-GB", "en-US", "detected").passed
        assert validation.check_language("en-orig", "en", "detected").passed

    def test_a_translation_fails(self) -> None:
        # The failing case for check 1: English captions on Japanese audio. YouTube says the
        # audio is Japanese through its own ASR track; the manual track says English.
        check = validation.check_language("en", "ja", "detected")
        assert not check.passed
        assert "translation" in check.detail

    def test_nothing_to_compare_against_is_not_a_failure(self) -> None:
        # Check 4: with no ASR track and no declared language there is no evidence either
        # way, and inventing a verdict from no evidence is worse than passing and saying so.
        check = validation.check_language("en", None, "declared")
        assert check.passed
        assert "no declared language" in check.detail


class TestCoverage:
    def test_a_genuine_track_passes(self) -> None:
        # Modelled on okpGffmFs_Q: 235 segments over 607 seconds, 99.8% span, 14.9 chars/s.
        assert validation.check_coverage(speech(600), 607, None).passed

    def test_the_sparsest_genuine_track_in_the_set_still_passes(self) -> None:
        # U5ezFQC2LpM is the floor of the calibration set: a 22-minute hiking vlog with 63
        # segments and 2.04 characters a second. If the thresholds ever stop admitting this,
        # they have stopped admitting genuine tracks.
        sparse = track(
            "youtube_manual",
            [(i * 20.0, "we are almost at the top now") for i in range(63)],
        )
        check = validation.check_coverage(sparse, 1309, None)
        assert check.passed, check.detail

    def test_a_track_that_stops_when_the_dialogue_does_passes(self) -> None:
        # vY3Y6m16J-I covers only 50.1% of its running time — the captions end when the
        # speech does. That is the widest genuine case and the reason MIN_SPAN_RATIO is low.
        partial = track(
            "youtube_manual", [(i * 3.0, "and then they drove away") for i in range(28)]
        )
        assert validation.check_coverage(partial, 164, None).passed

    def test_a_description_pasted_in_as_captions_fails(self) -> None:
        # The failing case for check 2: a handful of lines describing a 50-minute video.
        blurb = track(
            "youtube_manual",
            [(0.0, "Acoustic Nights Part II"), (10.0, "Recorded live"), (20.0, "Enjoy!")],
        )
        check = validation.check_coverage(blurb, 2959, None)
        assert not check.passed
        assert "segments" in check.detail

    def test_captions_covering_only_the_opening_fail(self) -> None:
        opening = track(
            "youtube_manual", [(i * 2.0, "welcome back to the channel") for i in range(10)]
        )
        check = validation.check_coverage(opening, 2959, None)
        assert not check.passed

    def test_a_track_far_thinner_than_the_asr_fails(self) -> None:
        # Dense enough per second to clear the absolute floor, but a small fraction of what
        # the ASR of the same audio produced — an outline against a transcript.
        thin = track(
            "youtube_manual",
            [(i * 30.0, f"section {i}: what they talk about here") for i in range(20)],
        )
        dense = speech(600)
        assert thin.characters / 607 > validation.MIN_CHARS_PER_SECOND
        check = validation.check_coverage(thin, 607, dense)
        assert not check.passed
        assert "automatic track" in check.detail


class TestAgreement:
    def test_two_transcripts_of_the_same_audio_agree(self) -> None:
        manual = speech(300)
        auto = track(
            "youtube_auto",
            [
                (i * 5.0, "the quick brown fox jumps over the lazy dog again today um")
                for i in range(60)
            ],
        )
        check = validation.check_agreement(manual, auto)
        assert check.passed

    def test_a_real_translation_fails(self) -> None:
        # The failing case for check 3, and the one that set the threshold. The same
        # concert's Portuguese and English manual tracks — a genuine machine translation
        # pair — score 0.030 token overlap in 30-second windows, against 0.741 and 0.991 for
        # genuine transcripts of the same audio. This stands in for that measurement.
        check = validation.check_agreement(speech(300, "pt"), speech(300, "en"))
        assert not check.passed
        assert "different words for the same audio" in check.detail

    def test_the_measured_separation_is_wider_than_the_threshold(self) -> None:
        # Guards the constant itself: the genuine floor observed was 0.741 and the
        # translation ceiling 0.030, so the threshold has to sit strictly between them with
        # room on both sides. Fitting it to either edge is what would make it brittle.
        assert 0.030 < validation.MIN_AGREEMENT < 0.741
        assert validation.MIN_AGREEMENT > 0.030 * 4
        assert validation.MIN_AGREEMENT < 0.741 / 2


class TestSelection:
    def test_every_applicable_check_runs_even_after_one_fails(self) -> None:
        # Not short-circuited: a track that fails on language *and* coverage should say so,
        # because "it is a translation" and "it is a summary" are different problems.
        result = validation.validate_manual(
            manual=track("youtube_manual", [(0.0, "resumo"), (5.0, "fim")], language="pt"),
            auto=speech(300),
            duration_seconds=2959,
            detected_language="en",
            declared_language=None,
        )
        assert not result.manual_accepted
        assert set(result.failures) == {"language", "coverage", "agreement"}

    def test_a_genuine_track_is_accepted(self) -> None:
        result = validation.validate_manual(
            manual=speech(600),
            auto=speech(600),
            duration_seconds=607,
            detected_language="en",
            declared_language="en",
        )
        assert result.manual_accepted
        assert [c.name for c in result.checks] == ["language", "coverage", "agreement"]

    def test_with_no_auto_track_only_the_first_two_checks_apply(self) -> None:
        result = validation.validate_manual(
            manual=speech(600),
            auto=None,
            duration_seconds=607,
            detected_language=None,
            declared_language="en",
        )
        assert result.manual_accepted
        assert [c.name for c in result.checks] == ["language", "coverage"]

    def test_no_manual_track_is_not_an_acceptance(self) -> None:
        result = validation.validate_manual(None, None, 100, None, None)
        assert not result.manual_accepted
        assert result.note == "no manual caption track"


class TestWhisperGuard:
    def test_whisper_agreeing_with_the_asr_passes(self) -> None:
        assert validation.check_whisper(speech(300), speech(300)).passed

    def test_whisper_inventing_a_different_script_fails(self) -> None:
        # faster-whisper on music or silence produces fluent sentences with nothing in the
        # output to say they are invented. Where YouTube has transcribed the same audio,
        # that is a free second opinion, and the one that is not a guess wins.
        check = validation.check_whisper(speech(300, "pt"), speech(300, "en"))
        assert not check.passed
        assert "keeping the automatic track" in check.detail
