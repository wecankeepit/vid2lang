"""Google access tokens for the worker, by way of the `gog` CLI.

the owner keeps one broad refresh token for you@example.com in gog's encrypted
keyring, and the standing rule is that tools use that rather than each growing an OAuth flow
of its own — "no per-pipeline --auth flows, no competing tokens". The Node version of this
lives at ``outboxer/src/lib/google-auth.ts`` and this is its Python counterpart, with one
addition.

**The token is far broader than anything vid2lang should be able to do.** It carries Gmail,
Contacts, Calendar, Docs and Sheets alongside Drive. Holding it and promising to call only
Drive would be a convention, not a boundary: the same credential opens a mailbox, and a
docstring does not stop it.

So this module never holds a broad access token. Google honours a narrowed ``scope`` on the
refresh grant — asked for Drive alone, it returns Drive alone — and that was confirmed
against Google's own ``tokeninfo`` endpoint rather than assumed::

    no scope param  -> drive gmail.modify contacts calendar documents spreadsheets …
    scope=drive     -> https://www.googleapis.com/auth/drive

The access token this returns is therefore *rejected* at Gmail rather than merely unused
there. The broad refresh token still exists in the keyring; what changes is that vid2lang
never has a credential capable of reaching the owner's mail, not even for the hour one lives.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .log import get

log = get("google-auth")

GOG_BIN = os.environ.get("GOG_BIN", "/opt/homebrew/bin/gog")
GOG_ACCOUNT = os.environ.get("GOG_ACCOUNT", "you@example.com")
GOG_CREDENTIALS = Path(
    os.environ.get("GOG_CREDENTIALS")
    or Path.home() / "Library" / "Application Support" / "gogcli" / "credentials.json"
)

TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"

#: The only scope this worker ever asks for. Named here rather than passed in, so a caller
#: cannot widen it by accident — the narrowing is the security property, and a parameter
#: would make it a default rather than a rule.
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"

#: Refresh a little before the hour is up. A token that expires mid-upload turns one 401 into
#: a parked report, and sixty seconds of margin costs nothing.
EXPIRY_MARGIN_SECONDS = 120


class GoogleAuthError(RuntimeError):
    """Why a Google token could not be obtained, in terms someone can act on.

    Every message here names the command that fixes it. This runs unattended on the owner's
    Mac; an error that says "invalid_grant" and stops is an error nobody acts on.
    """


@dataclass
class AccessToken:
    value: str
    expires_at: float

    @property
    def stale(self) -> bool:
        return time.time() >= self.expires_at - EXPIRY_MARGIN_SECONDS


def unavailable() -> str | None:
    """Why Drive is not reachable from this machine, or None when it is.

    Checked without minting anything, so `doctor` can answer the question offline and a
    caller can park a sync with a readable reason instead of a stack trace.
    """
    if not Path(GOG_BIN).is_file():
        return (
            f"gog is not installed at {GOG_BIN}. Install gogcli, or set GOG_BIN if it lives "
            f"somewhere else."
        )
    if not GOG_CREDENTIALS.is_file():
        return (
            f"no OAuth client at {GOG_CREDENTIALS}. That file is gog's; installing and "
            f"authorizing gog creates it."
        )
    return None


def _client_credentials() -> tuple[str, str]:
    problem = unavailable()
    if problem:
        raise GoogleAuthError(problem)
    try:
        data = json.loads(GOG_CREDENTIALS.read_text(encoding="utf-8"))
        return data["client_id"], data["client_secret"]
    except (OSError, ValueError, KeyError) as error:
        raise GoogleAuthError(
            f"{GOG_CREDENTIALS} is not a readable "
            f"{{client_id, client_secret}} document: {error}"
        ) from error


def _refresh_token() -> str:
    """Ask gog to export the refresh token, and clean up after it.

    gog exports to a file rather than to stdout, so the secret touches the disk. It goes to a
    private temp file that is unlinked in a `finally` — including when the export itself
    fails, because a failed export can still have written a partial file.
    """
    problem = unavailable()
    if problem:
        raise GoogleAuthError(problem)

    handle, path = tempfile.mkstemp(prefix="vid2lang-gog-", suffix=".json")
    os.close(handle)
    try:
        subprocess.run(
            [GOG_BIN, "auth", "tokens", "export", GOG_ACCOUNT, "--out", path, "--overwrite"],
            check=True,
            capture_output=True,
            timeout=20,
        )
        token = json.loads(Path(path).read_text(encoding="utf-8")).get("refresh_token")
        if not token:
            raise GoogleAuthError(
                f"gog exported no refresh_token for {GOG_ACCOUNT}. Re-authorize with "
                f"`gog auth add {GOG_ACCOUNT} --services drive`."
            )
        return str(token)
    except subprocess.TimeoutExpired as error:
        # Almost always a locked keyring waiting on a prompt nobody is there to answer.
        raise GoogleAuthError(
            "gog did not answer within 20s. The keyring may be locked and waiting for a "
            "password that nothing is going to type."
        ) from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or b"").decode(errors="replace").strip()[:300]
        raise GoogleAuthError(
            f"gog could not export a token for {GOG_ACCOUNT}: {detail or error}. "
            f"Check `gog auth list`."
        ) from error
    finally:
        Path(path).unlink(missing_ok=True)


class DriveCredentials:
    """A Drive-only access token, refreshed when it goes stale.

    Held for the life of the process rather than minted per request: each mint shells out to
    gog, which touches the keyring and writes the refresh token to disk, and doing that once
    per uploaded file would be both slow and a larger exposure than doing it once an hour.
    """

    def __init__(self) -> None:
        self._token: AccessToken | None = None

    def token(self) -> str:
        if self._token is None or self._token.stale:
            self._token = self._mint()
        return self._token.value

    def invalidate(self) -> None:
        """Drop the cached token, so the next call mints a fresh one.

        For the 401 that happens anyway: a token can stop working before it expires — the
        grant revoked, the password changed — and retrying with the same string forever is
        not a retry.
        """
        self._token = None

    def _mint(self) -> AccessToken:
        client_id, client_secret = _client_credentials()
        body = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": _refresh_token(),
                "grant_type": "refresh_token",
                # The whole point of this module. See the header.
                "scope": DRIVE_SCOPE,
            }
        ).encode()

        request = urllib.request.Request(
            TOKEN_ENDPOINT,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:300]
            raise GoogleAuthError(
                f"Google refused the refresh token ({error.code}): {detail}. If this says "
                f"invalid_grant the authorization was revoked; `gog auth add {GOG_ACCOUNT} "
                f"--services drive` re-establishes it."
            ) from error
        except urllib.error.URLError as error:
            raise GoogleAuthError(f"could not reach Google to refresh: {error.reason}") from error

        granted = str(payload.get("scope") or "")
        # Checked rather than trusted. If a future change to Google's token endpoint stopped
        # honouring the narrowing, the symptom would be vid2lang silently holding a token
        # that opens the owner's mailbox — nothing would look wrong. Refusing is the only
        # honest response: the feature is not worth that.
        if granted.split() != [DRIVE_SCOPE]:
            raise GoogleAuthError(
                f"refused a token carrying more than Drive. Asked for {DRIVE_SCOPE}, was "
                f"granted: {granted or '(nothing stated)'}. vid2lang will not hold a "
                f"credential that can read this account's mail."
            )

        log.debug("minted a Drive-only access token, %ss", payload.get("expires_in"))
        return AccessToken(
            value=str(payload["access_token"]),
            expires_at=time.time() + float(payload.get("expires_in") or 3600),
        )
