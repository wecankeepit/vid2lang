"""Storing a thumbnail for platforms whose own thumbnail URLs expire.

YouTube needs none of this: `i.ytimg.com/vi/{id}/mqdefault.jpg` is public, permanent, and
derivable from the id, so the Reports list points an `<img>` straight at it. Facebook's
thumbnail URLs carry a signature and stop working, so a list built on them would show images
today and broken ones next week. The worker downloads one while it has the video in front of
it anyway, shrinks it, and puts it in the bucket beside the reports.

Small on purpose. The list shows these at 96 px wide and the report header at a few hundred;
a full-size still would be a megabyte of storage and bandwidth to render a thumbnail.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from .log import get

log = get("thumbnail")

#: Wide enough for a retina report header, small enough that the list is cheap to load.
TARGET_WIDTH = 480

#: Refuse anything larger than this before decoding it. A thumbnail URL that turns out to
#: serve a 50 MB image is not a thumbnail, and decoding it would be the worker's problem.
MAX_SOURCE_BYTES = 10 * 1024**2

#: What the stored file must come in under. JPEG quality is stepped down until it does.
MAX_STORED_BYTES = 100 * 1024

FETCH_TIMEOUT_SECONDS = 20


def fetch(url: str) -> bytes | None:
    """Download a thumbnail, or None when it cannot be had.

    Never raises: a missing thumbnail is a cosmetic gap in a list, and failing an analysis
    task over one would trade a report for a picture.
    """
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0 (vid2lang)"})  # noqa: S310
        with urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310
            declared = int(response.headers.get("Content-Length") or 0)
            if declared > MAX_SOURCE_BYTES:
                log.warning("thumbnail at %s is %d bytes; skipping", url[:80], declared)
                return None
            return response.read(MAX_SOURCE_BYTES + 1)
    except Exception:  # noqa: BLE001 - a thumbnail is never worth failing a task for
        log.warning("could not fetch a thumbnail from %s", url[:80], exc_info=True)
        return None


def shrink(raw: bytes, target_width: int = TARGET_WIDTH) -> bytes | None:
    """Resize to `target_width`, keeping aspect, and encode as JPEG under the size cap.

    Aspect is kept rather than cropped: a Facebook reel is 1080x1920, and cropping it to a
    landscape box would cut the middle out of every vertical video in the list. The list
    letterboxes instead.
    """
    try:
        from PIL import Image
    except ImportError:
        log.warning("Pillow is not installed; install the `thumbnails` extra")
        return None

    try:
        with Image.open(io.BytesIO(raw)) as image:
            image = image.convert("RGB")
            if image.width > target_width:
                height = max(1, round(image.height * target_width / image.width))
                image = image.resize((target_width, height), Image.LANCZOS)

            for quality in (82, 70, 60, 45):
                buffer = io.BytesIO()
                image.save(buffer, format="JPEG", quality=quality, optimize=True)
                if buffer.tell() <= MAX_STORED_BYTES:
                    return buffer.getvalue()
            # Four attempts and still too big means the image is pathological; better to
            # have no thumbnail than a 300 KB one on every row.
            log.warning("could not get a thumbnail under %d bytes", MAX_STORED_BYTES)
            return None
    except Exception:  # noqa: BLE001 - same reasoning as fetch
        log.warning("could not resize a thumbnail", exc_info=True)
        return None


def store(video_id: str, source_url: str | None, storage: Any) -> dict[str, str] | None:
    """Fetch, shrink and store one thumbnail. Returns the value for `video.thumbnail`.

    None means nothing was stored and the caller should leave the field alone, so a
    previously stored thumbnail is never replaced by an absence.
    """
    if not source_url:
        return None

    raw = fetch(source_url)
    if not raw:
        return None

    smaller = shrink(raw)
    if not smaller:
        return None

    path = f"thumbnails/{video_id}.jpg"
    storage.write_bytes(path, smaller, "image/jpeg")
    log.info("stored a thumbnail for %s (%.0f KB)", video_id, len(smaller) / 1024)
    return {"kind": "stored", "url": path}


def store_file(video_id: str, source: Any, storage: Any) -> dict[str, str] | None:
    """The same, for a frame already cut out of a local file.

    An uploaded video has no thumbnail URL to fetch — the picture has to come out of the
    media itself — but everything after that is identical, so this shares the shrink and the
    storage path rather than growing a second convention for where thumbnails live.
    """
    if not source:
        return None
    try:
        raw = Path(source).read_bytes()
    except OSError:
        log.warning("could not read the frame for %s", video_id, exc_info=True)
        return None
    if not raw:
        return None

    smaller = shrink(raw)
    if not smaller:
        return None

    path = f"thumbnails/{video_id}.jpg"
    storage.write_bytes(path, smaller, "image/jpeg")
    log.info(
        "stored a thumbnail for %s from its own frames (%.0f KB)", video_id, len(smaller) / 1024
    )
    return {"kind": "stored", "url": path}
