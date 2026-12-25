"""Reading the audio and the manifest, writing the result."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np


def _bucket_and_object(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError(f"not a gs:// URI: {uri[:60]}")
    bucket, _, name = uri[5:].partition("/")
    if not bucket or not name:
        raise ValueError(f"incomplete gs:// URI: {uri[:60]}")
    return bucket, name


def read_json(uri: str) -> dict[str, Any]:
    from google.cloud import storage

    bucket, name = _bucket_and_object(uri)
    blob = storage.Client().bucket(bucket).blob(name)
    return json.loads(blob.download_as_bytes())


def write_json(uri: str, payload: dict[str, Any]) -> None:
    from google.cloud import storage

    bucket, name = _bucket_and_object(uri)
    blob = storage.Client().bucket(bucket).blob(name)
    blob.upload_from_string(json.dumps(payload), content_type="application/json")


def read_audio(uri: str, sample_rate: int) -> np.ndarray:
    """The audio as mono float32 at `sample_rate`."""
    from google.cloud import storage

    bucket, name = _bucket_and_object(uri)
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / "in"
        storage.Client().bucket(bucket).blob(name).download_to_filename(str(source))
        raw = Path(work) / "out.f32"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(source),
                "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", str(raw),
            ],
            check=True,
            timeout=600,
        )
        if not raw.exists() or raw.stat().st_size == 0:
            #: Checking the output rather than only the exit code.
            raise RuntimeError(f"ffmpeg wrote no audio for {name}")
        return np.frombuffer(raw.read_bytes(), dtype=np.float32)
