"""A thin client for the HTTPS API, and the `vid2lang api` command that wraps it.

Thin on purpose. This is not a second way to do the work — it is the shortest path between a
terminal and the same endpoints a script would call, so that the README can show a one-line
"process this URL and print the report" and the reader can see exactly which request it makes.

The key comes from the same secrets file everything else here reads, so nobody has to invent
a second convention for where credentials live.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .log import get

log = get("api")

#: Hosting rewrites /api/** to the function, so this URL is stable across redeploys in a way
#: the generated Cloud Run hostname is not. VID2LANG_API_BASE_URL overrides it for the
#: emulator or for a second project.
DEFAULT_BASE_URL = "https://your-project-id.web.app/api/v1"


class ApiClientError(RuntimeError):
    """A failure the caller can read. Carries the server's error code where there is one."""

    def __init__(self, message: str, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class ApiClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
        if not api_key:
            raise ApiClientError(
                "No API key. Set VID2LANG_API_KEY in ~/.config/vid2lang/secrets.env, "
                "or create one on the Settings page."
            )
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        query: dict[str, Any] | None = None,
        body: Any = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if query:
            clean = {k: str(v) for k, v in query.items() if v is not None}
            if clean:
                url = f"{url}?{urllib.parse.urlencode(clean)}"

        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.api_key}")
        if data:
            request.add_header("Content-Type", "application/json")

        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                return json.loads(response.read().decode() or "null")
        except urllib.error.HTTPError as error:
            payload = _error_body(error)
            code = (payload.get("error") or {}).get("code")
            message = (payload.get("error") or {}).get("message") or error.reason

            # The one status worth handling rather than reporting. A rate limit says when to
            # come back, and a client that ignores that is a client that gets rate limited
            # again a second later.
            if code == "rate_limited":
                wait = int((payload.get("error") or {}).get("retryAfterSeconds") or 5)
                log.warning("rate limited; waiting %ds", wait)
                time.sleep(min(wait, 60))
                return self.request(method, path, query, body)

            raise ApiClientError(str(message), code=code, status=error.code) from error
        except urllib.error.URLError as error:
            raise ApiClientError(f"could not reach {self.base_url}: {error.reason}") from error

    # ----------------------------------------------------------------- endpoints

    def create_job(self, urls: list[str], engines: list[str] | None = None) -> Any:
        return self.request("POST", "/jobs", body={"urls": urls, "engines": engines or ["gemini"]})

    def job(self, job_id: str) -> Any:
        return self.request("GET", f"/jobs/{job_id}")

    def video(self, video_id: str) -> Any:
        return self.request("GET", f"/videos/{video_id}")

    def report(self, video_id: str, engine: str = "gemini", fmt: str = "md") -> Any:
        return self.request(
            "GET", f"/videos/{video_id}/report", query={"engine": engine, "format": fmt}
        )

    def reports(self, query: str | None = None, channel: str | None = None, page: int = 1) -> Any:
        return self.request(
            "GET", "/reports", query={"query": query, "channel": channel, "page": page}
        )

    def search(self, query: str, channel_id: str | None = None) -> Any:
        return self.request("GET", "/search", query={"query": query, "channelId": channel_id})

    def wait_for_job(self, job_id: str, timeout_seconds: float = 3600) -> Any:
        """Poll until every video in the job has finished, or give up saying so.

        Polling rather than anything cleverer because there is nothing to subscribe to over
        HTTP, and because a script that wants a report wants to block until there is one.
        """
        deadline = time.monotonic() + timeout_seconds
        delay = 5.0
        while True:
            job = self.job(job_id)
            counts = job.get("counts") or {}
            outstanding = (counts.get("queued") or 0) + (counts.get("running") or 0)
            if not outstanding:
                return job
            if time.monotonic() > deadline:
                raise ApiClientError(
                    f"job {job_id} still had {outstanding} video(s) outstanding after "
                    f"{timeout_seconds:.0f}s"
                )
            time.sleep(delay)
            # Backs off to a minute: a ninety-minute talk is not going to be ready in five
            # seconds, and asking every five is just noise in someone's rate limit.
            delay = min(delay * 1.5, 60.0)


def _error_body(error: urllib.error.HTTPError) -> dict:
    try:
        return json.loads(error.read().decode() or "{}")
    except (ValueError, OSError):
        return {}
