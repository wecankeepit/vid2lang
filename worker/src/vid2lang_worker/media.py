"""Where a video's bytes come from.

Until now every path started with yt-dlp and a URL. An uploaded file has neither: it is
already in our own bucket, put there by the browser. Rather than thread "or maybe it is
local" through the download, the probe, the audio extraction and the motion measurement,
each of those asks here for a file and gets one.

The distinction is a property of the video document, not of the task, because every task
touching one video needs the same answer.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .log import get

log = get("media")


class MediaError(RuntimeError):
    def __init__(self, message: str, kind: str = "internal") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class Source:
    """Where one video's media is, and what we already know about it."""

    video_id: str
    #: Set for an upload: the object in our bucket.
    upload_path: str | None = None
    #: Set for YouTube and Facebook: the page yt-dlp is pointed at.
    url: str | None = None
    original_name: str | None = None

    @property
    def is_upload(self) -> bool:
        return bool(self.upload_path)


def source_for(video_id: str, video: dict[str, Any]) -> Source:
    """Read the media source off a video document."""
    return Source(
        video_id=video_id,
        upload_path=video.get("uploadPath") or None,
        url=video.get("url") or None,
        original_name=video.get("uploadOriginalName") or None,
    )


def fetch(source: Source, storage: Any, dest_dir: Path) -> Path:
    """The media as a local file, whichever way it has to come.

    For an upload this is a bucket download; the caller gets the original container, whatever
    it was, because ffmpeg and the Files API both take it from there.
    """
    if not source.is_upload:
        raise MediaError("fetch() is for uploads; other platforms use yt-dlp")

    name = Path(source.upload_path or "").name or f"{source.video_id}.bin"
    dest = dest_dir / name
    try:
        return storage.download_to(source.upload_path, dest)
    except FileNotFoundError as error:
        # The retention sweep removes processed uploads. A re-run after that window is a
        # thing someone will do, and it deserves a sentence rather than a stack trace.
        raise MediaError(
            f"the uploaded file for {source.video_id} is no longer in the bucket; "
            "it was removed by upload retention after processing",
            "unsupported_media",
        ) from error


def probe(path: Path) -> dict[str, Any]:
    """Duration, dimensions and stream inventory, from ffprobe.

    This is what replaces yt-dlp's metadata for an upload: nobody else can tell us how long
    the file is, and the cost estimate, the chunk plan and the budget check all rest on it.
    """
    if not shutil.which("ffprobe"):
        raise MediaError("ffprobe is needed to read an uploaded file", "internal")
    try:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-show_entries",
                "stream=codec_type,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise MediaError(
            f"ffprobe could not read {path.name}: {error}", "unsupported_media"
        ) from error

    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError as error:
        raise MediaError(
            f"ffprobe returned no JSON for {path.name}", "unsupported_media"
        ) from error

    streams = data.get("streams") or []
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    duration = float((data.get("format") or {}).get("duration") or 0)

    if duration <= 0:
        raise MediaError(f"{path.name} reports no duration", "unsupported_media")
    if not video_streams and not audio_streams:
        raise MediaError(
            f"{path.name} has neither a video nor an audio stream", "unsupported_media"
        )

    first = video_streams[0] if video_streams else {}
    return {
        "durationSeconds": duration,
        "width": first.get("width"),
        "height": first.get("height"),
        "hasVideo": bool(video_streams),
        "hasAudio": bool(audio_streams),
    }


def extract_audio(path: Path, dest_dir: Path) -> Path:
    """An mp3 for Whisper, the same shape `download_audio` produces for a URL.

    Whisper is given the same input whatever the video came from, so a transcript of an
    upload and a transcript of a YouTube video are comparable in the way the corpus assumes.
    """
    if not shutil.which("ffmpeg"):
        raise MediaError("ffmpeg is needed to read an uploaded file", "internal")
    dest = dest_dir / f"{path.stem}.mp3"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(path),
                "-vn",
                "-acodec",
                "libmp3lame",
                "-b:a",
                "128k",
                str(dest),
            ],
            capture_output=True,
            timeout=1800,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise MediaError(
            f"could not extract audio from {path.name}: {error}", "unsupported_media"
        ) from error
    if not dest.is_file() or dest.stat().st_size == 0:
        raise MediaError(f"no audio came out of {path.name}", "unsupported_media")
    return dest


#: Where to cut the thumbnail from. A tenth of the way in, because the first frame of a
#: recording is very often black, a slate, or somebody reaching for the stop button.
THUMBNAIL_AT_FRACTION = 0.10


def extract_frame(
    path: Path, dest_dir: Path, duration_seconds: float, has_video: bool = True
) -> Path | None:
    """One representative frame as a JPEG, or None for a file with no picture.

    Never raises: a missing thumbnail is a gap in a list, and the same rule the platform
    thumbnail path already follows.

    `has_video` is passed rather than rediscovered because the caller has just probed the
    file. Without it an audio-only upload logs a stack trace on every run for the least
    surprising fact about it — that an mp3 has no frames — and a log that cries wolf about
    normal behaviour is one nobody reads when something is actually wrong.
    """
    if not has_video:
        log.debug("%s has no video stream; no thumbnail to cut", path.name)
        return None
    if not shutil.which("ffmpeg"):
        return None
    at = max(0.0, duration_seconds * THUMBNAIL_AT_FRACTION)
    dest = dest_dir / f"{path.stem}.jpg"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-ss",
                f"{at:.3f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                str(dest),
            ],
            capture_output=True,
            timeout=120,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("could not cut a frame from %s", path.name, exc_info=True)
        return None
    return dest if dest.is_file() and dest.stat().st_size > 0 else None
