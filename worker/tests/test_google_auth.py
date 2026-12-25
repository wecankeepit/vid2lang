"""The one thing in the Drive path that is a security property rather than a feature.

gog holds a single refresh token for the owner's account carrying Gmail, Contacts, Calendar,
Docs, Sheets and Drive. vid2lang needs Drive. The narrowing on the refresh grant is what
turns "we only call Drive" from a convention into something Google enforces, so the test that
matters is the one about what happens when the narrowing does not hold.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from vid2lang_worker import google_auth
from vid2lang_worker.google_auth import (
    DRIVE_SCOPE,
    AccessToken,
    DriveCredentials,
    GoogleAuthError,
)


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_: Any) -> None:
        return None


@pytest.fixture
def google(monkeypatch):
    """Stand in for gog and for Google's token endpoint, and record what was asked for."""
    asked: dict[str, Any] = {}
    granted = {"scope": DRIVE_SCOPE}

    monkeypatch.setattr(google_auth, "_client_credentials", lambda: ("id", "secret"))
    monkeypatch.setattr(google_auth, "_refresh_token", lambda: "refresh-token")

    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        asked["body"] = dict(
            pair.split("=", 1) for pair in request.data.decode().split("&")
        )
        return FakeResponse(
            {"access_token": "at-1", "expires_in": 3600, **granted}
        )

    monkeypatch.setattr(google_auth.urllib.request, "urlopen", fake_urlopen)
    return asked, granted


def test_the_refresh_asks_for_drive_and_nothing_else(google):
    asked, _ = google
    DriveCredentials().token()
    # URL-encoded, so `:` and `/` arrive escaped. The point is that a scope was sent at all
    # and that it is the Drive one.
    assert asked["body"]["scope"] == DRIVE_SCOPE.replace(":", "%3A").replace("/", "%2F")
    assert asked["body"]["grant_type"] == "refresh_token"


def test_a_token_carrying_more_than_drive_is_refused(google):
    """The failure that would otherwise be invisible.

    If Google ever stopped honouring the narrowing, everything would keep working — and
    vid2lang would be holding a credential that opens the owner's mailbox, with nothing looking
    wrong anywhere. Refusing is the only honest response; the feature is not worth that.
    """
    _, granted = google
    granted["scope"] = f"{DRIVE_SCOPE} https://www.googleapis.com/auth/gmail.modify"

    with pytest.raises(GoogleAuthError) as raised:
        DriveCredentials().token()
    assert "more than Drive" in str(raised.value)
    assert "gmail" in str(raised.value)


def test_a_token_that_states_no_scope_is_refused_too(google):
    # Silence is not permission to assume. A response with no `scope` could be carrying
    # everything, and treating "unstated" as "narrowed" is the same mistake with better odds.
    _, granted = google
    granted["scope"] = ""

    with pytest.raises(GoogleAuthError):
        DriveCredentials().token()


def test_the_token_is_cached_rather_than_minted_per_call(google):
    asked, _ = google
    credentials = DriveCredentials()
    credentials.token()
    asked.clear()
    credentials.token()
    # Each mint shells out to gog, which opens the keyring and writes the refresh token to
    # disk. Doing that per uploaded file would be slow and a wider exposure than once an hour.
    assert asked == {}


def test_invalidate_forces_a_fresh_mint(google):
    asked, _ = google
    credentials = DriveCredentials()
    credentials.token()
    asked.clear()
    credentials.invalidate()
    credentials.token()
    assert asked != {}


def test_a_token_near_expiry_counts_as_stale():
    # A token that expires mid-upload turns one 401 into a parked report.
    assert AccessToken("x", expires_at=time.time() + 30).stale
    assert not AccessToken("x", expires_at=time.time() + 600).stale


def test_unavailable_names_the_fix_rather_than_the_symptom(monkeypatch, tmp_path):
    monkeypatch.setattr(google_auth, "GOG_BIN", str(tmp_path / "nope"))
    why = google_auth.unavailable()
    assert why and "gogcli" in why.lower() or "gog is not installed" in (why or "")
