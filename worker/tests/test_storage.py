from __future__ import annotations

from pathlib import Path

import pytest

from vid2lang_worker.storage import LocalStorage, latest_report_path, report_path, transcript_path


def test_paths_match_the_bucket_layout() -> None:
    # These strings are duplicated in packages/shared/src/storage.ts and types/firestore.ts.
    # If either side changes, the local mirror stops being a mirror.
    assert transcript_path("abc") == "transcripts/abc.json"
    assert report_path("abc", "gemini", "run1") == "reports/abc/gemini/run1.md"
    assert latest_report_path("abc", "gemini") == "reports/abc/gemini/latest.md"


def test_round_trips_a_transcript(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    payload = {"source": "youtube_manual", "segments": [], "language": "en", "detail": None}
    storage.write_transcript("abc", payload)
    assert storage.read_transcript("abc") == payload
    assert (tmp_path / "transcripts" / "abc.json").is_file()


def test_a_missing_transcript_is_none_rather_than_an_error(tmp_path: Path) -> None:
    assert LocalStorage(tmp_path).read_transcript("nope") is None


def test_refuses_to_escape_the_root(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    with pytest.raises(ValueError, match="refusing to write outside"):
        storage.write_json("../escaped.json", {})
