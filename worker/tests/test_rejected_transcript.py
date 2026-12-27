"""A transcript the agreement guard rejects is kept, not destroyed.

`f8gJH7nmCKI` was rejected at 0.63 by a comparator that could not see Greek at all. The
transcript that would settle whether that was a true or a false rejection is gone: it was never
written anywhere. The same principle the drop filter follows: a stored transcript cannot contain
what was removed from it.
"""

from __future__ import annotations

from pathlib import Path

import vid2lang_worker.transcript as module
from vid2lang_worker.validation import Check


def make(monkeypatch, passed: bool):
    auto = module.Transcript(
        source="youtube_auto",
        segments=[module.Segment(0.0, 5.0, "the automatic track")],
        language="el",
    )
    heard = module.Transcript(
        source="bloomwinnow_audio",
        segments=[module.Segment(0.0, 5.0, "what the seat actually heard")],
        language="el",
    )
    monkeypatch.setattr(
        module, "fetch_tracks",
        lambda *a, **k: module.CaptionTracks(auto=auto, duration_seconds=10.0),
    )
    monkeypatch.setattr(module, "download_audio", lambda *a, **k: Path("x.mp3"))
    monkeypatch.setattr(
        module, "check_whisper", lambda *a, **k: Check("whisper_agreement", passed, "detail")
    )
    monkeypatch.setattr(
        module, "validate_manual",
        lambda *a, **k: module.Validation(manual_accepted=False, note="no manual caption track"),
    )
    return heard


def test_the_rejected_transcript_is_handed_over(monkeypatch):
    heard = make(monkeypatch, passed=False)
    kept: list = []
    result = module.for_video(
        "vid", on_rejected=kept.append, transcriber=lambda audio, auto, lang: heard
    )
    assert result.source == "youtube_auto", "the guard still keeps the automatic track"
    assert kept == [heard], "the rejected transcript must be handed to the hook"


def test_nothing_is_handed_over_when_the_guard_passes(monkeypatch):
    heard = make(monkeypatch, passed=True)
    kept: list = []
    result = module.for_video(
        "vid", on_rejected=kept.append, transcriber=lambda audio, auto, lang: heard
    )
    assert result.source == "bloomwinnow_audio"
    assert kept == [], "a kept transcript is not a rejected one"


def test_a_failing_hook_cannot_take_the_transcript_down(monkeypatch):
    """Archival, so it must never be fatal."""
    heard = make(monkeypatch, passed=False)

    def boom(_):
        raise OSError("bucket is on fire")

    result = module.for_video("vid", on_rejected=boom, transcriber=lambda audio, auto, lang: heard)
    assert result.source == "youtube_auto", "the run survives a failed archival write"
