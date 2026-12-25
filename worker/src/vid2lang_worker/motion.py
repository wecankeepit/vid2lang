"""How much this video actually moves, and how much it changes.

Some of what this archive processes is not really video. A podcast published as a still cover
image with two hours of audio over it is charged as video by Gemini — 71 tokens a second for
frames that are all the same frame — and analysed as video, which is how a report comes back
describing the album art in detail and the conversation not at all.

Two measures, because one is not enough. This was built with one — the mean absolute
difference between frames half a second apart — and it put five conference talks *below* a
podcast that is genuinely a single JPEG. Looking at the frames said why: those talks are a
slide deck with a webcam inset in the corner. At any instant almost nothing moves. Between
one minute and the next the entire slide is different, and the slides are most of what the
talk is about.

So:

  `motion` is frame-to-frame difference at half-second spacing. It answers "is anything
  moving right now".

  `drift` is the difference between frames minutes apart. It answers "is this the same
  picture it was earlier".

A still cover image is low on both, and is the only case where sending audio and one
representative frame loses nothing. A slide deck is low on motion and high on drift, and
sending one frame of it would throw away the deck. Ordinary video is high on both.

Sampling is windowed rather than continuous. Decoding a two-hour video end to end to find out
it is a still image costs more than the analysis it saves, and short windows at intervals
answer both questions from a few range requests.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from statistics import median
from typing import Any

from .log import get

log = get("motion")

#: Where to look. Spread across the video because a talk that opens on a title card and a
#: podcast that opens on a clip both look like the other one for their first thirty seconds.
WINDOWS = 12

#: How much of each window to watch, and how often to sample inside it. Two frames a second
#: for three seconds gives six frames at half-second spacing — close enough together that a
#: difference between them is motion rather than a cut.
WINDOW_SECONDS = 3.0
WINDOW_FPS = 2.0

#: Working resolution. Small enough to be free, large enough that a talking head in a corner
#: inset is a few pixels across. Grey, because a still image that fades colour is still a
#: still image.
SAMPLE_WIDTH = 64
SAMPLE_HEIGHT = 36
FRAME_BYTES = SAMPLE_WIDTH * SAMPLE_HEIGHT

#: Per window. A window that has not decoded in this long is one ffmpeg is stuck on.
WINDOW_TIMEOUT_SECONDS = 60


class MotionError(RuntimeError):
    pass


@dataclass
class Motion:
    """What the sampling saw. All differences are mean absolute grey levels, out of 255.

    `motion` is the median frame-to-frame difference at half-second spacing: is anything
    moving. `drift` is the median difference between the first frames of consecutive windows,
    minutes apart: is this still the same picture. `motion_p90` catches the video that is
    still for most of its length and not for the rest.
    """

    motion: float
    motion_p90: float
    drift: float
    drift_max: float
    samples: int
    windows: int
    duration_seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "motion": round(self.motion, 4),
            "motionP90": round(self.motion_p90, 4),
            "drift": round(self.drift, 4),
            "driftMax": round(self.drift_max, 4),
            "samples": self.samples,
            "windows": self.windows,
            "durationSeconds": round(self.duration_seconds, 2),
        }


def available() -> bool:
    """Whether ffmpeg and ffprobe are on the path. Absence is a skipped measurement."""
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def duration_seconds(source: str) -> float:
    """The video's length, from ffprobe."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", source],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise MotionError(f"ffprobe could not read the source: {error}") from error
    try:
        return float(json.loads(out.stdout)["format"]["duration"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise MotionError("ffprobe reported no duration") from error


def window_starts(duration: float, windows: int = WINDOWS) -> list[float]:
    """Where to sample, in seconds.

    Placed inside the video rather than at its ends: the first and last seconds of a talk are
    a title card and an end card, which are still images in videos that are not.
    """
    if duration <= 0:
        raise MotionError("cannot sample a video of no length")
    usable = max(0.0, duration - WINDOW_SECONDS)
    if usable <= 0:
        return [0.0]
    # A short video gets fewer windows rather than overlapping ones measuring the same frames
    # twice and reporting it as agreement. The `- 1` is what makes the spacing hold: windows
    # are laid out at `usable / (count + 1)` intervals, so `count` has to leave room for the
    # gaps between them as well as the windows themselves.
    count = max(1, min(windows, int(usable // WINDOW_SECONDS) - 1))
    if count == 1:
        return [usable / 2]
    step = usable / (count + 1)
    return [round(step * (i + 1), 3) for i in range(count)]


def difference(a: bytes, b: bytes) -> float:
    """Mean absolute difference between two grey frames, in grey levels."""
    if not a or len(a) != len(b):
        raise MotionError("frames of different sizes cannot be differenced")
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile. No interpolation: the value is one the video produced."""
    if not values:
        raise MotionError("no samples")
    ordered = sorted(values)
    rank = max(1, min(len(ordered), round(fraction * len(ordered))))
    return ordered[rank - 1]


def split_frames(raw: bytes) -> list[bytes]:
    """Raw grey output into whole frames, discarding a truncated tail."""
    whole = len(raw) // FRAME_BYTES
    return [raw[i * FRAME_BYTES : (i + 1) * FRAME_BYTES] for i in range(whole)]


def _sample_window(source: str, start: float) -> list[bytes]:
    """The frames of one window, as raw 64×36 grey.

    Raw rather than an encoded still: the bytes are the measurement, and asking ffmpeg for
    PNGs would mean decoding them again to get back to the same numbers.
    """
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                # Before -i, so a remote source is seeked with a range request rather than
                # decoded from the beginning and thrown away.
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{WINDOW_SECONDS:.3f}",
                "-i",
                source,
                "-vf",
                f"fps={WINDOW_FPS},format=gray,scale={SAMPLE_WIDTH}:{SAMPLE_HEIGHT}",
                "-an",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            timeout=WINDOW_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.debug("window at %.1fs failed: %s", start, error)
        return []
    return split_frames(result.stdout)


def measure(source: str, windows: int = WINDOWS) -> Motion:
    """Sample `source` and report how much it moves and how much it changes.

    `source` is anything ffmpeg can open: a local file or a direct media URL.
    """
    if not available():
        raise MotionError("ffmpeg and ffprobe are needed to measure motion")

    duration = duration_seconds(source)
    starts = window_starts(duration, windows)

    within: list[float] = []
    firsts: list[bytes] = []
    sampled = 0
    for start in starts:
        frames = _sample_window(source, start)
        if not frames:
            continue
        sampled += 1
        firsts.append(frames[0])
        within.extend(difference(a, b) for a, b in zip(frames, frames[1:], strict=False))

    if not within:
        raise MotionError("no window produced a pair of frames to compare")

    # Consecutive windows only. Differencing every pair would weight the ends of a video
    # against each other, which for anything with a title card is a measurement of the title
    # card.
    across = [difference(a, b) for a, b in zip(firsts, firsts[1:], strict=False)]

    result = Motion(
        motion=median(within),
        motion_p90=percentile(within, 0.9),
        drift=median(across) if across else 0.0,
        drift_max=max(across) if across else 0.0,
        samples=len(within),
        windows=sampled,
        duration_seconds=duration,
    )
    log.info(
        "motion %.3f (p90 %.3f), drift %.3f over %d samples in %d/%d windows",
        result.motion,
        result.motion_p90,
        result.drift,
        result.samples,
        sampled,
        len(starts),
    )
    return result


#: Above this median grey-level difference between frames minutes apart, the picture is not
#: the same picture.
#:
#: Five videos confirmed still by looking at them top out at 0.308. The nearest thing above
#: them is a 2.5-hour audiobook at 1.441 — a single illustration whose *chapter caption*
#: changes, which is a real thing to keep and the reason it belongs on the `slides` side.
#: The cut is the geometric centre of that gap: 2.3× above the stills, 2.1× below the
#: audiobook. See docs/CALIBRATION.md.
STILL_DRIFT = 0.7

#: Above this 90th-percentile frame-to-frame difference, something is moving.
#:
#: Nothing that is not real video reaches 0.860 (that audiobook again, its caption fading in);
#: the least active real video across 37 measurements is 3.146. Nothing at all falls between.
#: The cut is the centre of that gap: 1.7× above one, 2.1× below the other.
STILL_MOTION_P90 = 1.5


def classify(motion: Motion) -> str:
    """`still`, `slides`, or `video`.

    `still` is one picture for the whole runtime — a podcast published as a cover image. It
    is the only class where sending audio and a single representative frame loses nothing.

    `slides` is a deck, a screen recording, or a talk with a webcam inset: frozen at any
    instant, completely different a minute later. Sending one frame of it would throw away
    the deck, which for a conference talk is most of what the talk is about. This class
    exists because the first version of this measure did not have it and put five such talks
    below a video that really is a single JPEG.

    `video` is everything else.
    """
    if motion.motion_p90 >= STILL_MOTION_P90:
        return "video"
    return "still" if motion.drift < STILL_DRIFT else "slides"
