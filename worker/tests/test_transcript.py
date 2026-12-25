from __future__ import annotations

import json
from pathlib import Path

from vid2lang_worker import transcript


def write_json3(path: Path, events: list[dict]) -> Path:
    path.write_text(json.dumps({"events": events}), encoding="utf-8")
    return path


def test_parses_json3_events(tmp_path: Path) -> None:
    path = write_json3(
        tmp_path / "vid.en.json3",
        [
            {"tStartMs": 0, "dDurationMs": 2000, "segs": [{"utf8": "Hello"}, {"utf8": " there"}]},
            {"tStartMs": 2000, "dDurationMs": 1500, "segs": [{"utf8": "General Kenobi"}]},
        ],
    )
    result = transcript._parse_json3(path)
    assert [s.text for s in result.segments] == ["Hello there", "General Kenobi"]
    assert result.segments[0].start_seconds == 0
    assert result.segments[0].end_seconds == 2.0
    assert result.segments[1].start_seconds == 2.0


def test_skips_events_with_no_text_or_no_start(tmp_path: Path) -> None:
    # YouTube emits both: spacer events with no segs, and window-definition events with
    # no tStartMs at all.
    path = write_json3(
        tmp_path / "vid.en.json3",
        [
            {"wWinId": 1},
            {"tStartMs": 100, "segs": [{"utf8": "\n"}]},
            {"tStartMs": 200, "dDurationMs": 500, "segs": [{"utf8": "real text"}]},
        ],
    )
    result = transcript._parse_json3(path)
    assert [s.text for s in result.segments] == ["real text"]


def test_rolling_auto_captions_lose_their_repeated_prefix() -> None:
    # Automatic captions repeat the previous cue's tail so the text scrolls on screen;
    # read as a transcript that repetition is noise.
    segments = [
        transcript.Segment(start_seconds=0, text="the quick brown"),
        transcript.Segment(start_seconds=1, text="the quick brown fox jumps"),
        transcript.Segment(start_seconds=2, text="over the lazy dog"),
    ]
    merged = transcript._merge_rolling(segments)
    assert [s.text for s in merged] == ["the quick brown", "fox jumps", "over the lazy dog"]


def test_a_cue_that_only_repeats_is_dropped_entirely() -> None:
    segments = [
        transcript.Segment(start_seconds=0, text="hello world"),
        transcript.Segment(start_seconds=1, text="hello world"),
    ]
    assert [s.text for s in transcript._merge_rolling(segments)] == ["hello world"]


def test_the_original_audio_track_is_the_asr_track() -> None:
    # YouTube marks the original-audio track with -orig precisely when translations exist
    # beside it, which makes the suffix the one definitive signal in the whole list.
    info = {
        "automatic_captions": {
            "ja-orig": [{"name": "Japanese (Original)", "ext": "json3"}],
            "en": [{"name": "English", "ext": "json3"}],
            "fr": [{"name": "French", "ext": "json3"}],
        }
    }
    assert transcript._native_auto_language(info) == "ja-orig"


def test_auto_dubbing_does_not_make_an_english_talk_arabic() -> None:
    # YouTube's multi-language dubbing gives a video one -orig track per dubbed language.
    # A talk on an English channel came back with eighteen, from Arabic to Ukrainian, and
    # taking the first alphabetically reported the audio as Arabic — the same mistake as
    # taking the shortest key, wearing a different hat. Only the declared language breaks
    # the tie.
    #
    # Worse, the dubbed tracks appear intermittently: two identical requests for the same
    # video returned eighteen -orig keys and then one. The bug was random, not absent.
    info = {
        "language": "en-US",
        "automatic_captions": {
            code: [{"name": f"{name} (Original)", "ext": "json3"}]
            for code, name in [
                ("ar-orig", "Arabic"),
                ("bn-orig", "Bangla"),
                ("en-orig", "English"),
                ("uk-orig", "Ukrainian"),
            ]
        },
    }
    assert transcript._native_auto_language(info) == "en-orig"


def test_dubs_that_exclude_the_declared_language_yield_nothing() -> None:
    # Dubbed into languages that do not include the one the uploader declared. There is no
    # way to say which track is the real audio, and guessing picks one at random.
    info = {
        "language": "en",
        "automatic_captions": {
            "ar-orig": [{"name": "Arabic (Original)", "ext": "json3"}],
            "uk-orig": [{"name": "Ukrainian (Original)", "ext": "json3"}],
        },
    }
    assert transcript._native_auto_language(info) is None


def test_a_single_original_track_needs_no_tiebreak() -> None:
    info = {"automatic_captions": {"ja-orig": [{"name": "Japanese (Original)", "ext": "json3"}]}}
    assert transcript._native_auto_language(info) == "ja-orig"


def test_the_declared_language_settles_it_when_there_is_no_orig_track() -> None:
    info = {
        "language": "ja",
        "automatic_captions": {
            "ja": [{"name": "Japanese", "ext": "json3"}],
            "en": [{"name": "English", "ext": "json3"}],
        },
    }
    assert transcript._native_auto_language(info) == "ja"


def test_a_regional_declared_language_falls_back_to_its_base() -> None:
    info = {
        "language": "en-US",
        "automatic_captions": {"en": [{"name": "English", "ext": "json3"}]},
    }
    assert transcript._native_auto_language(info) == "en"


def test_a_full_translation_list_with_nothing_to_anchor_it_yields_nothing() -> None:
    # The bug this replaced: every one of YouTube's ~160 translation targets is named plainly
    # ("Bengali", "Afrikaans") and offered as json3, so nothing in the list distinguishes ASR
    # from translation. The old "shortest key" fallback reported the audio as Afar. A wrong
    # detected language is worse than none — it turns the language check from a translation
    # detector into a random rejector of genuine captions.
    info = {
        "automatic_captions": {
            code: [{"name": name, "ext": "json3"}]
            for code, name in [("aa", "Afar"), ("bn", "Bengali"), ("en", "English")]
        }
    }
    assert transcript._native_auto_language(info) is None


def test_unnamed_translation_targets_are_not_an_asr_track() -> None:
    # Four of the six calibration videos expose exactly this: unnamed, vtt-only entries that
    # mirror the manual subtitle languages. They are not ASR, and reading them as ASR made a
    # 49-minute English concert with Portuguese subtitles report Portuguese audio.
    info = {
        "subtitles": {"en-US": [], "pt": []},
        "automatic_captions": {
            "en-US": [{"name": None, "ext": "vtt"}],
            "pt": [{"name": None, "ext": "vtt"}],
        },
    }
    assert transcript._native_auto_language(info) is None


def test_an_original_audio_track_wins_over_a_regional_variant() -> None:
    info = {
        "automatic_captions": {
            "en": [{"name": "English", "ext": "json3"}],
            "en-orig": [{"name": "English (Original)", "ext": "json3"}],
        }
    }
    assert transcript._native_auto_language(info) == "en-orig"


def test_a_video_with_no_automatic_captions_has_no_detected_language() -> None:
    assert transcript._native_auto_language({"automatic_captions": {}}) is None
    assert transcript._native_auto_language({}) is None


def test_transcript_serializes_to_the_shared_schema_shape() -> None:
    result = transcript.Transcript(
        source="youtube_manual",
        language="en",
        detail="vid.en.json3",
        segments=[transcript.Segment(start_seconds=1.2345, end_seconds=3.0, text="hi")],
    )
    payload = result.as_dict()
    assert payload["source"] == "youtube_manual"
    assert payload["segments"][0] == {
        "start_seconds": 1.234,
        "end_seconds": 3.0,
        "text": "hi",
        "speaker": None,
    }
    assert result.characters == 2


class TestSelectionOrder:
    """The policy: validated manual, then the audio transcript, then the automatic track."""

    def _tracks(self, manual=None, auto=None, duration=600.0, detected="en", declared="en"):
        return transcript.CaptionTracks(
            manual=manual,
            auto=auto,
            detected_language=detected,
            declared_language=declared,
            duration_seconds=duration,
        )

    DEFAULT_TEXT = "the quick brown fox jumps over the lazy dog today"

    def _speech(self, source, seconds=600, language="en", text=DEFAULT_TEXT):
        return transcript.Transcript(
            source=source,
            language=language,
            segments=[
                transcript.Segment(start_seconds=i * 5.0, end_seconds=i * 5.0 + 4, text=text)
                for i in range(int(seconds / 5))
            ],
        )

    def _patch(self, monkeypatch, tracks, whisper=None, spy=None):
        """`whisper` is what the transcriber returns (the name is kept from the old suite)."""
        monkeypatch.setattr(transcript, "fetch_tracks", lambda *a, **k: tracks)
        monkeypatch.setattr(transcript, "download_audio", lambda *a, **k: Path("audio.mp3"))

        def fake_transcriber(*args, **kwargs):
            if spy is not None:
                spy.append(True)
            if whisper is None:
                raise AssertionError("the transcriber should not have run")
            return whisper

        self.transcriber = fake_transcriber

    def test_a_validated_manual_track_wins_and_whisper_never_runs(self, monkeypatch) -> None:
        manual = self._speech("youtube_manual")
        self._patch(monkeypatch, self._tracks(manual=manual, auto=self._speech("youtube_auto")))
        result = transcript.for_video("vid", transcriber=self.transcriber)
        assert result.source == "youtube_manual"
        assert result.validation.manual_accepted

    def test_whisper_runs_when_the_manual_track_is_a_translation(self, monkeypatch) -> None:
        # The rule the change is for: an auto track existing is not a reason to skip Whisper.
        # Before this, a rejected manual track fell through to the auto track and stopped.
        manual = self._speech(
            "youtube_manual", language="pt", text="a rapida raposa marrom salta hoje"
        )
        whisper = self._speech("whisper_large_v3")
        ran: list[bool] = []
        self._patch(
            monkeypatch,
            self._tracks(manual=manual, auto=self._speech("youtube_auto")),
            whisper=whisper,
            spy=ran,
        )
        result = transcript.for_video("vid", transcriber=self.transcriber)
        assert ran, "Whisper should run when there is no validated manual track"
        assert result.source == "whisper_large_v3"

    def test_whisper_runs_when_there_are_no_captions_at_all(self, monkeypatch) -> None:
        whisper = self._speech("whisper_large_v3")
        self._patch(monkeypatch, self._tracks(), whisper=whisper)
        result = transcript.for_video("vid", transcriber=self.transcriber)
        assert result.source == "whisper_large_v3"

    def test_the_automatic_track_is_published_before_whisper_runs(self, monkeypatch) -> None:
        # A long video's Whisper run takes about as long as the video. The report should not
        # be empty for that whole time when YouTube has already transcribed the audio.
        auto = self._speech("youtube_auto")
        interim: list[str] = []
        self._patch(monkeypatch, self._tracks(auto=auto), whisper=self._speech("whisper_large_v3"))
        result = transcript.for_video(
            "vid", on_interim=lambda t: interim.append(t.source), transcriber=self.transcriber
        )
        assert interim == ["youtube_auto"]
        assert result.source == "whisper_large_v3"

    def test_whisper_is_skipped_above_the_length_setting(self, monkeypatch) -> None:
        auto = self._speech("youtube_auto")
        self._patch(monkeypatch, self._tracks(auto=auto, duration=3 * 60 * 60))
        result = transcript.for_video(
            "vid", max_whisper_minutes=120, transcriber=self.transcriber
        )
        assert result.source == "youtube_auto"
        assert "transcription skipped: over length setting" in result.validation.note

    def test_whisper_that_disagrees_with_the_asr_is_discarded(self, monkeypatch) -> None:
        # The hallucination guard. Whisper on music invents fluent sentences and gives no
        # signal that it has; where YouTube transcribed the same audio, the one that is not
        # a guess wins.
        auto = self._speech("youtube_auto")
        invented = self._speech("whisper_large_v3", text="a rapida raposa marrom salta hoje")
        self._patch(monkeypatch, self._tracks(auto=auto), whisper=invented)
        result = transcript.for_video("vid", transcriber=self.transcriber)
        assert result.source == "youtube_auto"
        assert "keeping the automatic track" in result.validation.note
        assert [c.name for c in result.validation.checks][-1] == "audio_agreement"

    def test_whisper_is_kept_when_there_is_no_asr_to_check_it_against(self, monkeypatch) -> None:
        whisper = self._speech("whisper_large_v3")
        self._patch(monkeypatch, self._tracks(auto=None), whisper=whisper)
        result = transcript.for_video("vid", transcriber=self.transcriber)
        assert result.source == "whisper_large_v3"
        assert "audio_agreement" not in [c.name for c in result.validation.checks]


