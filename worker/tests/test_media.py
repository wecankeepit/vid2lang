"""Where an uploaded file's bytes come from, and what we can tell about them.

Every other path in this worker starts with yt-dlp and a URL. An upload has neither, and the
things that had been yt-dlp's job — how long is it, does it have a picture, give me the audio
— have to come from the file itself.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from vid2lang_worker import media


def has_ffmpeg() -> bool:
    return media.shutil.which("ffmpeg") is not None and media.shutil.which("ffprobe") is not None


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    """Twelve seconds of blue with a tone over it."""
    if not has_ffmpeg():
        pytest.skip("ffmpeg is not installed")
    out = tmp_path_factory.mktemp("media") / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:d=6",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "-y", str(out)],
        check=True, capture_output=True,
    )
    return out


class TestSource:
    def test_a_video_document_with_an_upload_path_is_an_upload(self) -> None:
        source = media.source_for("up_1", {"uploadPath": "uploads/u/up_1/a.mp4"})
        assert source.is_upload
        assert source.upload_path == "uploads/u/up_1/a.mp4"

    def test_a_youtube_document_is_not(self) -> None:
        source = media.source_for("abc", {"url": "https://youtube.com/watch?v=abc"})
        assert not source.is_upload

    def test_fetch_refuses_a_non_upload_rather_than_guessing(self) -> None:
        # The two paths are genuinely different; falling through to a download here would
        # hide a caller that reached for the wrong one.
        with pytest.raises(media.MediaError):
            media.fetch(media.source_for("abc", {}), None, Path("/tmp"))

    def test_a_swept_upload_says_so_instead_of_raising_a_stack_trace(self) -> None:
        # Retention removes processed uploads, so a re-run after that window is a thing
        # someone will do. It deserves a sentence.
        class Gone:
            @staticmethod
            def download_to(_path: str, _dest: Path) -> Path:
                raise FileNotFoundError("gone")

        source = media.source_for("up_1", {"uploadPath": "uploads/u/up_1/a.mp4"})
        with pytest.raises(media.MediaError) as caught:
            media.fetch(source, Gone(), Path("/tmp"))
        assert "no longer in the bucket" in str(caught.value)
        assert caught.value.kind == "unsupported_media"


class TestProbe:
    def test_it_reads_duration_and_dimensions(self, clip: Path) -> None:
        probed = media.probe(clip)
        assert 5.5 < probed["durationSeconds"] < 6.5
        assert probed["width"] == 320
        assert probed["height"] == 180
        assert probed["hasVideo"] and probed["hasAudio"]

    def test_a_file_ffprobe_cannot_read_is_a_media_error_not_a_crash(self, tmp_path) -> None:
        junk = tmp_path / "not-a-video.mp4"
        junk.write_bytes(b"this is not a video")
        with pytest.raises(media.MediaError) as caught:
            media.probe(junk)
        assert caught.value.kind == "unsupported_media"

    def test_duration_is_required_because_the_cost_model_rests_on_it(self, tmp_path) -> None:
        # A run priced from a duration of zero would pass any budget check, whatever the
        # file turned out to be.
        empty = tmp_path / "empty.mp4"
        empty.write_bytes(b"")
        with pytest.raises(media.MediaError):
            media.probe(empty)


class TestExtract:
    def test_audio_comes_out_as_mp3_for_whisper(self, clip: Path, tmp_path) -> None:
        # The same shape `download_audio` produces for a URL, so an uploaded transcript and
        # a YouTube one are the same kind of artefact.
        audio = media.extract_audio(clip, tmp_path)
        assert audio.suffix == ".mp3"
        assert audio.stat().st_size > 0

    def test_a_frame_comes_out_as_a_jpeg(self, clip: Path, tmp_path) -> None:
        frame = media.extract_frame(clip, tmp_path, 6.0)
        assert frame is not None
        assert frame.suffix == ".jpg"
        assert frame.stat().st_size > 0

    def test_a_file_with_no_picture_returns_none_quietly(self, tmp_path) -> None:
        # An mp3 having no frames is the least surprising fact about it. Logging a stack
        # trace for it on every run is how a log stops being read.
        assert media.extract_frame(tmp_path / "any.mp3", tmp_path, 5.0, has_video=False) is None

    def test_the_frame_is_taken_from_inside_the_video(self) -> None:
        # The first frame of a recording is very often black, a slate, or somebody reaching
        # for the stop button.
        assert 0 < media.THUMBNAIL_AT_FRACTION < 0.5
