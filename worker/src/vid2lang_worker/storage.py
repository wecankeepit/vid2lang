"""Where the worker writes artifacts.

The layout mirrors the Cloud Storage bucket exactly — `transcripts/{videoId}.json`,
`reports/{videoId}/{engine}/{runId}.md` — because switching between the two must be a
configuration change and not a migration. The TypeScript side writes the same paths under
the same root.

Separately from this, and by design, the worker keeps a second copy of each report laid out
by channel under `~/vid2lang/reports`. That one is for a human with grep, not for the app.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Protocol

from .log import get

log = get("storage")

DEFAULT_BUCKET = "your-project-id.firebasestorage.app"


def storage_root() -> Path:
    """Root of the bucket mirror. Matches the TypeScript `LocalStorageWriter` default."""
    override = os.environ.get("VID2LANG_REPORT_ROOT")
    return Path(override).expanduser() if override else Path.home() / "vid2lang" / "storage"


def transcript_path(video_id: str) -> str:
    return f"transcripts/{video_id}.json"


def report_path(video_id: str, engine: str, run_id: str) -> str:
    return f"reports/{video_id}/{engine}/{run_id}.md"


def latest_report_path(video_id: str, engine: str) -> str:
    return f"reports/{video_id}/{engine}/latest.md"


class Storage(Protocol):
    """Where the worker publishes artifacts the Cloud Functions read back."""

    def write_json(self, storage_path: str, payload: Any) -> str: ...

    def write_bytes(self, storage_path: str, data: bytes, content_type: str) -> str: ...
    def read_bytes(self, storage_path: str) -> bytes | None: ...
    def read_json(self, storage_path: str) -> Any | None: ...
    def write_text(self, storage_path: str, text: str) -> str: ...

    def read_text(self, storage_path: str) -> str | None: ...

    def download_to(self, storage_path: str, dest: Path) -> Path: ...

    def upload_file(self, local_path: Path, storage_path: str, content_type: str) -> str: ...

    def signed_url(self, storage_path: str, hours: int = 2) -> str: ...

    def delete(self, storage_path: str) -> None: ...

    def write_transcript(self, video_id: str, transcript: dict[str, Any]) -> str: ...
    def read_transcript(self, video_id: str) -> dict[str, Any] | None: ...


class LocalStorage:
    """The filesystem implementation of the same layout the bucket uses."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or storage_root()).resolve()

    def _resolve(self, storage_path: str) -> Path:
        full = (self.root / storage_path).resolve()
        if full != self.root and self.root not in full.parents:
            raise ValueError(f"refusing to write outside {self.root}: {storage_path}")
        return full

    def write_json(self, storage_path: str, payload: Any) -> str:
        full = self._resolve(storage_path)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        log.debug("wrote %s", full)
        return storage_path

    def write_bytes(self, storage_path: str, data: bytes, content_type: str) -> str:
        del content_type  # the filesystem has no place to record it
        full = self._resolve(storage_path)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(data)
        log.debug("wrote %s (%d bytes)", full, len(data))
        return storage_path

    def read_bytes(self, storage_path: str) -> bytes | None:
        full = self._resolve(storage_path)
        return full.read_bytes() if full.is_file() else None

    def read_json(self, storage_path: str) -> Any | None:
        full = self._resolve(storage_path)
        if not full.is_file():
            return None
        return json.loads(full.read_text(encoding="utf-8"))

    def read_text(self, storage_path: str) -> str | None:
        full = self._resolve(storage_path)
        return full.read_text(encoding="utf-8") if full.is_file() else None

    def download_to(self, storage_path: str, dest: Path) -> Path:
        import shutil

        full = self._resolve(storage_path)
        if not full.is_file():
            raise FileNotFoundError(storage_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(full, dest)
        return dest

    def write_text(self, storage_path: str, text: str) -> str:
        full = self._resolve(storage_path)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
        return storage_path

    def write_transcript(self, video_id: str, transcript: dict[str, Any]) -> str:
        return self.write_json(transcript_path(video_id), transcript)

    def read_transcript(self, video_id: str) -> dict[str, Any] | None:
        return self.read_json(transcript_path(video_id))


    def upload_file(self, local_path: Path, storage_path: str, content_type: str) -> str:
        destination = self._path(storage_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(local_path.read_bytes())
        return storage_path

    def signed_url(self, storage_path: str, hours: int = 2) -> str:
        """There is no signing without a bucket.

        A local mirror cannot produce a URL a third party can fetch, and returning a
        `file://` path that bloomwinnow would fail to download is worse than saying so: the
        failure would arrive inside a paid job rather than here.
        """
        raise NotImplementedError(
            "a signed URL needs the real bucket; local storage cannot produce one"
        )

    def delete(self, storage_path: str) -> None:
        self._path(storage_path).unlink(missing_ok=True)


class CloudStorage:
    """The same layout in the project's Storage bucket.

    The worker runs on a personal machine but publishes to where the Cloud Functions read.
    Without this, a deployed system would have the worker writing transcripts and analyses to
    a laptop while the renderer looked in the bucket and found nothing — the failure would be
    silent and would look like the trigger never fired.
    """

    def __init__(
        self,
        bucket_name: str | None = None,
        credentials_path: str | None = None,
        adc: bool = False,
    ) -> None:
        from google.cloud import storage as gcs
        from google.oauth2 import service_account

        self.bucket_name = bucket_name or os.environ.get("VID2LANG_BUCKET", DEFAULT_BUCKET)
        #: Cloud Run's attached service account, with no key file: signing then goes through
        #: IAM (`signBlob`) instead of a private key. See `signed_url`.
        self._adc = adc
        if adc:
            client = gcs.Client(project="your-project-id")
        elif credentials_path:
            credentials = service_account.Credentials.from_service_account_file(credentials_path)
            client = gcs.Client(project="your-project-id", credentials=credentials)
        else:
            client = gcs.Client()
        self._bucket = client.bucket(self.bucket_name)

    def upload_file(self, local_path: Path, storage_path: str, content_type: str) -> str:
        blob = self._bucket.blob(storage_path)
        blob.upload_from_filename(str(local_path), content_type=content_type)
        return storage_path

    def signed_url(self, storage_path: str, hours: int = 2) -> str:
        """A V4 signed GET URL on storage.googleapis.com.

        Signing needs a private key, which means the service-account file; application
        default credentials cannot sign, and the failure is an unhelpful one deep in the
        client. So this says plainly what is missing rather than letting a paid job discover
        it.
        """
        from datetime import timedelta

        try:
            if self._adc:
                # No private key on Cloud Run: ask IAM to sign as the attached service account.
                # That needs `roles/iam.serviceAccountTokenCreator` on that account, granted to
                # itself. Refreshed per call: the token is short-lived and a signed link is not
                # made often enough for the extra round trip to matter.
                import google.auth
                from google.auth.transport.requests import Request

                credentials, _project = google.auth.default()
                credentials.refresh(Request())
                return self._bucket.blob(storage_path).generate_signed_url(
                    version="v4",
                    expiration=timedelta(hours=hours),
                    method="GET",
                    service_account_email=credentials.service_account_email,
                    access_token=credentials.token,
                )
            return self._bucket.blob(storage_path).generate_signed_url(
                version="v4", expiration=timedelta(hours=hours), method="GET"
            )
        except Exception as error:  # noqa: BLE001 - the cause matters more than the type
            raise RuntimeError(
                "could not sign a URL for this object; signing needs the service-account "
                f"key rather than application default credentials: {error}"
            ) from error

    def delete(self, storage_path: str) -> None:
        self._bucket.blob(storage_path).delete()

    def write_json(self, storage_path: str, payload: Any) -> str:
        self._bucket.blob(storage_path).upload_from_string(
            json.dumps(payload, ensure_ascii=False), content_type="application/json"
        )
        log.debug("wrote gs://%s/%s", self.bucket_name, storage_path)
        return storage_path

    def write_bytes(self, storage_path: str, data: bytes, content_type: str) -> str:
        self._bucket.blob(storage_path).upload_from_string(data, content_type=content_type)
        log.debug("wrote gs://%s/%s (%d bytes)", self.bucket_name, storage_path, len(data))
        return storage_path

    def read_bytes(self, storage_path: str) -> bytes | None:
        """An object as bytes, not decoded.

        A PDF put through `read_text` would not raise — it would come back as mojibake that
        uploads cleanly and opens as a corrupt document, which is a failure discovered in
        somebody's PDF viewer rather than here.
        """
        blob = self._bucket.blob(storage_path)
        return blob.download_as_bytes() if blob.exists() else None

    def read_json(self, storage_path: str) -> Any | None:
        blob = self._bucket.blob(storage_path)
        if not blob.exists():
            return None
        return json.loads(blob.download_as_text())

    def read_text(self, storage_path: str) -> str | None:
        blob = self._bucket.blob(storage_path)
        return blob.download_as_text() if blob.exists() else None

    def download_to(self, storage_path: str, dest: Path) -> Path:
        """Pull an object to a local file.

        Streamed to disk rather than into memory: this is how uploaded media reaches the
        worker, and an upload may be two gigabytes.
        """
        blob = self._bucket.blob(storage_path)
        if not blob.exists():
            raise FileNotFoundError(f"gs://{self.bucket_name}/{storage_path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        blob.download_to_filename(str(dest))
        log.info(
            "downloaded gs://%s/%s (%.1f MB)",
            self.bucket_name,
            storage_path,
            dest.stat().st_size / 1024**2,
        )
        return dest

    def write_text(self, storage_path: str, text: str) -> str:
        self._bucket.blob(storage_path).upload_from_string(
            text, content_type="text/markdown; charset=utf-8"
        )
        return storage_path

    def write_transcript(self, video_id: str, transcript: dict[str, Any]) -> str:
        return self.write_json(transcript_path(video_id), transcript)

    def read_transcript(self, video_id: str) -> dict[str, Any] | None:
        return self.read_json(transcript_path(video_id))


def storage_for(config) -> Storage:  # noqa: ANN001 - Config, imported lazily to avoid a cycle
    """Pick the backend the same way the Cloud Functions do.

    Against the emulator, the filesystem; otherwise the bucket. Derived rather than
    configured because the wrong choice is invisible: a worker writing to disk while the
    deployed renderer reads the bucket produces no error anywhere, just reports that never
    appear. ``VID2LANG_STORAGE`` overrides in either direction.
    """
    override = os.environ.get("VID2LANG_STORAGE")
    use_cloud = override == "cloud" if override else not os.environ.get("FIRESTORE_EMULATOR_HOST")

    if not use_cloud:
        return LocalStorage()
    return CloudStorage(
        credentials_path=str(config.service_account) if config.service_account else None,
        adc=bool(getattr(config, "cloud", False)),
    )
