"""The worker's client for bloomwinnow's text asks (§15.18, §15.19 A).

Phase 16 moves vid2lang's inference onto bloomwinnow. This is the worker half; the Functions
half is `functions/src/lib/bloomwinnow.ts` and the two share one switch, the Firestore
document `config/bloomwinnow`, so neither can be on while the other is off by accident.

The key comes from the same secrets file as every other credential here — never the ambient
shell, for the reason `config.secret` already gives about the personal Gemini key.

Nothing here runs while the switch is off, and `client_for` returns None before it reads
anything when there is no key.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .log import get
from .router import RouterError

log = get("bloomwinnow")

BASE_URL = "https://bloomwinnow.web.app/v1"

#: The longest Hosting will hold a request open for (§15.18).
MAX_WAIT_SECONDS = 45

#: The characters a requestId may carry (§15.19 A), and its length limit.
_ID_ALLOWED = re.compile(r"[^A-Za-z0-9._:-]")
_ID_MAX = 128


class BloomwinnowError(RouterError):
    """A failure the caller can read, carrying the gateway's code where there is one.

    A `RouterError`, so a caller written against the router catches it without knowing which
    backend raised it. The argument order is this client's own (`code` before `status`) and is
    kept, because callers and tests construct it positionally.
    """

    def __init__(self, message: str, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message, status=status, code=code)


@dataclass
class TextAnswer:
    """One answer, in the shapes a caller has to act on differently."""

    answer: str | None = None
    model: str | None = None
    schema_ok: bool | None = None
    #: Set when a batch ask was held rather than started; read it later by this id.
    held_id: str | None = None
    #: Set when an interactive ask found no plan free. `until` is the earliest reset stated.
    unavailable_reason: str | None = None
    until: str | None = None
    #: Still running when the deadline passed.
    pending_run_id: str | None = None
    usage: Any = None
    #: Set when a run ceiling refused the ask (§15.2). **Not a failure**: the runs come back
    #: at 00:00 UTC. "key" is this key's own daily ceiling, which the owner can raise on
    #: bloomwinnow's keys screen; "account" is the account-wide allowance, which raising the
    #: key's ceiling would not move — so the two are reported in different words.
    ceiling_kind: str | None = None
    ceiling_message: str | None = None


def next_utc_midnight(now: datetime | None = None) -> str:
    """When a daily run ceiling resets."""
    at = now or datetime.now(UTC)
    reset = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return reset.isoformat().replace("+00:00", "Z")


def ceiling_words(answer: TextAnswer) -> str:
    """The ceiling in words, for a log line a person reads."""
    if answer.ceiling_kind == "account":
        return (
            "the account-wide daily allowance, not this key's ceiling: raising the key's "
            "ceiling will not move it"
        )
    return "this key's daily run ceiling, which can be raised on bloomwinnow's keys screen"


def request_id(*parts: Any) -> str:
    """A stable id for one unit of work, so a repeat rejoins its first run."""
    joined = ":".join(_ID_ALLOWED.sub("-", str(p)) for p in parts)
    return joined[:_ID_MAX]


class BloomwinnowText:
    """Text asks on the owner's subscriptions. Free, and rate-limited by runs, not dollars."""

    def __init__(self, key: str, base_url: str = BASE_URL, db: Any = None) -> None:
        if not key:
            raise BloomwinnowError("no bloomwinnow key")
        self._key = key
        self._base = base_url.rstrip("/")
        #: Where started runs are counted. Optional so the client is usable without Firestore.
        self._db = db

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        if path.startswith("/v1/") or path == "/v1":
            # BASE_URL already ends in /v1, so a caller repeating it produces /v1/v1/ask and a
            # 404 that reads like the gateway is down. Cheaper to say so here: this happened.
            raise BloomwinnowError(f"path {path!r} repeats the /v1 already in {self._base}")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(f"{self._base}{path}", data=data, method=method)
        request.add_header("Authorization", f"Bearer {self._key}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=MAX_WAIT_SECONDS + 15) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read() or b"{}")
            except Exception:  # noqa: BLE001 - a non-JSON body is still a status
                payload = {}
            return error.code, payload

    def ask(
        self,
        prompt: str,
        request_id_value: str,
        urgency: str = "interactive",
        output_schema: dict[str, Any] | None = None,
        wait_seconds: int = MAX_WAIT_SECONDS,
    ) -> TextAnswer:
        """Make one ask. **The create is never retried** — only reads repeat.

        A system instruction has to be folded into `prompt`: `POST /v1/ask` takes prompt,
        panel, level, channel and wait, and refuses anything else by name.
        """
        body: dict[str, Any] = {
            "prompt": prompt,
            "requestId": request_id_value,
            "kind": "text",
            "wait": min(wait_seconds, MAX_WAIT_SECONDS),
        }
        if urgency:
            body["urgency"] = urgency
        if output_schema is not None:
            body["outputSchema"] = output_schema

        status, payload = self._call("POST", "/ask", body)

        if status == 429:
            error = payload.get("error") or {}
            message = str(error.get("message") or "over the daily run ceiling")[:300]
            # bloomwinnow names the account-wide allowance in words. That distinction is the
            # point of reading the message: one has a remedy and the other does not.
            account_wide = re.search(r"free runs?", message, re.IGNORECASE) is not None
            return TextAnswer(
                ceiling_kind="account" if account_wide else "key",
                ceiling_message=message,
                until=next_utc_midnight(),
            )
        if status == 503:
            error = payload.get("error") or {}
            return TextAnswer(
                unavailable_reason=error.get("reason") or "unavailable", until=error.get("until")
            )
        if status == 202 and payload.get("held") is True:
            return TextAnswer(
                held_id=str(payload.get("ask_id") or ""),
                unavailable_reason=payload.get("reason"),
                until=payload.get("until"),
            )
        if status >= 400:
            error = payload.get("error") or {}
            raise BloomwinnowError(
                str(error.get("message") or f"bloomwinnow answered {status}")[:300],
                code=error.get("code"),
                status=status,
            )
        # A run was started, so it has spent one of the key's daily runs. The refusals above
        # start nothing and are given back, which is why they are not counted.
        self._count_ask()

        if payload.get("finished") is True:
            return _answer_from(payload)
        run_id = payload.get("run_id")
        if not run_id:
            raise BloomwinnowError("bloomwinnow answered without a run to read")
        return TextAnswer(pending_run_id=str(run_id))

    def count_started(self) -> None:
        """Count one started run for a caller that made the ask itself (the general ask)."""
        self._count_ask()

    def _count_ask(self) -> None:
        """Count one started run, in a counter of its own.

        Not spend: a subscription ask costs nothing, and writing it as $0 would leave the cap
        blind to text usage altogether. The scarce resource is runs a day against the key's
        ceiling, so the counter is per UTC day — the window the ceiling is measured in.
        """
        if self._db is None:
            return
        try:
            from google.cloud import firestore as gcf

            day = datetime.now(UTC).date().isoformat()
            self._db.collection("bloomwinnowAsks").document(day).set(
                {"asks": gcf.Increment(1), "lastAt": gcf.SERVER_TIMESTAMP}, merge=True
            )
        except Exception as error:  # noqa: BLE001 - the work is done; the count is not worth it
            log.warning("could not count a bloomwinnow ask: %s", error)

    def read(self, run_id: str, wait_seconds: int = MAX_WAIT_SECONDS) -> TextAnswer:
        """Read a run again. A read, so this one may be repeated."""
        wait = min(wait_seconds, MAX_WAIT_SECONDS)
        status, payload = self._call(
            "GET", f"/ask/{urllib.parse.quote(run_id, safe='/')}?wait={wait}"
        )
        if status >= 400:
            raise BloomwinnowError(f"bloomwinnow answered {status} reading {run_id}", status=status)
        if payload.get("finished") is True:
            return _answer_from(payload)
        return TextAnswer(pending_run_id=run_id)

    def ask_and_wait(
        self,
        prompt: str,
        request_id_value: str,
        deadline_seconds: float,
        **kw: Any,
    ) -> TextAnswer:
        """Ask, then poll within a deadline. Returns `pending_run_id` if it runs out."""
        import time

        until = time.monotonic() + deadline_seconds
        first = self.ask(prompt, request_id_value, **kw)
        if not first.pending_run_id:
            return first
        latest = first
        while time.monotonic() < until:
            left = int(until - time.monotonic())
            if left <= 0:
                break
            latest = self.read(first.pending_run_id, min(left, MAX_WAIT_SECONDS))
            if not latest.pending_run_id:
                return latest
        return latest


def _answer_from(payload: dict[str, Any]) -> TextAnswer:
    answer = payload.get("answer")
    return TextAnswer(
        answer=answer if isinstance(answer, str) else None,
        model=_model_from(payload),
        schema_ok=payload.get("schemaOk") if isinstance(payload.get("schemaOk"), bool) else None,
        usage=payload.get("usage"),
    )


def _model_from(payload: dict[str, Any]) -> str | None:
    """What answered, for the record. A label, not a model id: a default seat names none."""
    seats = payload.get("seats") or []
    if not isinstance(seats, list) or not seats:
        return None
    writer = payload.get("writer")
    seat = next((s for s in seats if isinstance(s, dict) and s.get("seat") == writer), None)
    if seat is None:
        seat = seats[0] if isinstance(seats[0], dict) else None
    if seat is None:
        return None
    harness, model = seat.get("harness"), seat.get("model")
    if harness and model:
        return f"{harness} ({model})"
    return harness or model


def enabled(db: Any) -> bool:
    """Whether the shared switch is on. Unreadable means off: fail closed."""
    try:
        snapshot = db.document("config/bloomwinnow").get()
        return bool((snapshot.to_dict() or {}).get("text")) if snapshot.exists else False
    except Exception as error:  # noqa: BLE001 - a blip must not move traffic
        log.warning("could not read the bloomwinnow switch; staying on Gemini: %s", error)
        return False


def client_for(config: Any, db: Any) -> BloomwinnowText | None:
    """The client when there is a key and the switch is on, else None.

    Cheapest gate first: with no key this returns None having read nothing at all, which is
    the state today and why no path does work it did not do before.
    """
    key = getattr(config, "bloomwinnow_key", None)
    if not key:
        return None
    if not enabled(db):
        return None
    return BloomwinnowText(key, db=db)
