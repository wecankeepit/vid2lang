"""Measure frame-to-frame motion across the corpus, for docs/CALIBRATION.md.

Not part of the worker. Run by hand to establish where the dynamic population sits, so the
static threshold can be put in the gap between the two populations rather than guessed at.

    .venv/bin/python scripts/measure_motion.py targets.json out.json

`targets.json` is a list of `{"id": ..., "url": ..., "expect": "dynamic"|"static"}`.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from vid2lang_worker import motion  # noqa: E402


def direct_url(page_url: str) -> tuple[str | None, str]:
    """The smallest playable stream, so a measurement costs range requests and not a file."""
    import yt_dlp

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "format": "worstvideo[ext=mp4]/worstvideo/worst",
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(page_url, download=False) or {}
    except Exception as error:  # noqa: BLE001 - a video we cannot reach is a skipped row
        return None, str(error)[:120]
    url = info.get("url")
    if not url and info.get("requested_formats"):
        url = info["requested_formats"][0].get("url")
    note = f"{info.get('width')}x{info.get('height')} {info.get('vcodec')}"
    return (url, note) if url else (None, "no direct url")


def main() -> int:
    targets = json.loads(Path(sys.argv[1]).read_text())
    out = Path(sys.argv[2])
    rows: list[dict] = []
    for target in targets:
        label = target["id"]
        started = time.monotonic()
        url, note = direct_url(target["url"])
        if not url:
            print(f"{label:20} SKIP  {note}", flush=True)
            rows.append({**target, "error": note})
            out.write_text(json.dumps(rows, indent=2))
            continue
        try:
            measured = motion.measure(url)
        except motion.MotionError as error:
            print(f"{label:20} FAIL  {str(error)[:80]}", flush=True)
            rows.append({**target, "error": str(error)[:200]})
            out.write_text(json.dumps(rows, indent=2))
            continue
        rows.append({**target, **measured.as_dict(), "format": note})
        print(
            f"{label:20} {target.get('expect', ''):8} motion {measured.motion:8.3f}  "
            f"p90 {measured.motion_p90:8.3f}  drift {measured.drift:8.3f}  "
            f"{measured.windows:2d}w  {time.monotonic() - started:5.1f}s  {note}",
            flush=True,
        )
        out.write_text(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
