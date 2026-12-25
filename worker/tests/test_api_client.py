"""The client's behaviour around failures, which is the part worth pinning.

The happy path is one HTTP request and is covered by the live smoke. What a test can say
something useful about is what happens when the server says no: a rate limit that is waited
out rather than retried instantly, an error whose code survives to the caller, and a missing
key that produces a sentence rather than a traceback.
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from vid2lang_worker.api_client import ApiClient, ApiClientError


def http_error(status: int, code: str, message: str, extra: dict | None = None):
    body = json.dumps({"error": {"code": code, "message": message, **(extra or {})}}).encode()

    class Body:
        @staticmethod
        def read() -> bytes:
            return body

    error = urllib.error.HTTPError("http://x", status, message, {}, None)  # type: ignore[arg-type]
    error.read = Body.read  # type: ignore[method-assign]
    return error


class TestKey:
    def test_no_key_is_a_sentence_not_a_traceback(self) -> None:
        with pytest.raises(ApiClientError) as caught:
            ApiClient("")
        assert "secrets.env" in str(caught.value)
        assert "Settings page" in str(caught.value)

    def test_the_key_is_sent_as_a_bearer_token(self, monkeypatch) -> None:
        seen = {}

        def fake_urlopen(request, timeout=0):  # noqa: ANN001
            seen["auth"] = request.get_header("Authorization")
            seen["method"] = request.get_method()

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

                @staticmethod
                def read() -> bytes:
                    return b"{}"

            return Response()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        ApiClient("v2l_a_b").request("GET", "/jobs/x")
        assert seen["auth"] == "Bearer v2l_a_b"
        assert seen["method"] == "GET"


class TestErrors:
    def test_the_server_code_reaches_the_caller(self, monkeypatch) -> None:
        # A caller debugging a 403 wants to know it was `forbidden` and not
        # `unauthenticated`. Paraphrasing the server here would lose exactly that.
        def fake_urlopen(request, timeout=0):  # noqa: ANN001
            raise http_error(403, "forbidden", "This account is not on the allowlist.")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        with pytest.raises(ApiClientError) as caught:
            ApiClient("v2l_a_b").job("j1")
        assert caught.value.code == "forbidden"
        assert caught.value.status == 403
        assert "allowlist" in str(caught.value)

    def test_a_rate_limit_is_waited_out_rather_than_retried_immediately(self, monkeypatch) -> None:
        # A client that ignores retryAfterSeconds is a client that gets rate limited again a
        # second later, which is how one runaway loop becomes two.
        calls = {"n": 0}
        slept: list[float] = []

        def fake_urlopen(request, timeout=0):  # noqa: ANN001
            calls["n"] += 1
            if calls["n"] == 1:
                raise http_error(429, "rate_limited", "Slow down.", {"retryAfterSeconds": 3})

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

                @staticmethod
                def read() -> bytes:
                    return b'{"ok": true}'

            return Response()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
        assert ApiClient("v2l_a_b").job("j1") == {"ok": True}
        assert calls["n"] == 2
        assert slept == [3]

    def test_a_wait_is_capped_so_a_bad_header_cannot_hang_a_script(self, monkeypatch) -> None:
        slept: list[float] = []
        calls = {"n": 0}

        def fake_urlopen(request, timeout=0):  # noqa: ANN001
            calls["n"] += 1
            if calls["n"] == 1:
                raise http_error(429, "rate_limited", "Slow.", {"retryAfterSeconds": 100000})

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

                @staticmethod
                def read() -> bytes:
                    return b"{}"

            return Response()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
        ApiClient("v2l_a_b").job("j1")
        assert slept == [60]

    def test_an_unreachable_host_names_the_host(self, monkeypatch) -> None:
        def fake_urlopen(request, timeout=0):  # noqa: ANN001
            raise urllib.error.URLError("nodename nor servname provided")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        with pytest.raises(ApiClientError) as caught:
            ApiClient("v2l_a_b", base_url="https://example.invalid/api/v1").job("j1")
        assert "example.invalid" in str(caught.value)


class TestWaiting:
    def test_it_returns_when_nothing_is_outstanding(self, monkeypatch) -> None:
        client = ApiClient("v2l_a_b")
        states = [
            {"counts": {"queued": 1, "running": 0, "done": 0, "failed": 0}},
            {"counts": {"queued": 0, "running": 1, "done": 0, "failed": 0}},
            {"counts": {"queued": 0, "running": 0, "done": 1, "failed": 0}},
        ]
        monkeypatch.setattr(client, "job", lambda _id: states.pop(0))
        monkeypatch.setattr("time.sleep", lambda _s: None)
        assert client.wait_for_job("j1")["counts"]["done"] == 1

    def test_a_failed_video_still_counts_as_finished(self, monkeypatch) -> None:
        # Otherwise a job with one failure blocks a script until its timeout, for a job that
        # is as done as it is ever going to be.
        client = ApiClient("v2l_a_b")
        done = {"counts": {"queued": 0, "running": 0, "done": 0, "failed": 2}}
        monkeypatch.setattr(client, "job", lambda _id: done)
        assert client.wait_for_job("j1")["counts"]["failed"] == 2

    def test_it_gives_up_saying_what_was_outstanding(self, monkeypatch) -> None:
        client = ApiClient("v2l_a_b")
        stuck = {"counts": {"queued": 3, "running": 0, "done": 0, "failed": 0}}
        monkeypatch.setattr(client, "job", lambda _id: stuck)
        monkeypatch.setattr("time.sleep", lambda _s: None)
        with pytest.raises(ApiClientError) as caught:
            client.wait_for_job("j1", timeout_seconds=0)
        assert "3 video(s) outstanding" in str(caught.value)
