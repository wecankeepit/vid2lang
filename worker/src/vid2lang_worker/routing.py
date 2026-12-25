"""Who may ask the models, and with whose key: the router built from a user's own connection.

A user is found by the task's `uid`. A task with none is the deployment's owner. A user with no
OpenRouter connection, or one whose document cannot be read, gets no router, and the task that
needed one says so before anything is fetched.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import router as r
from .connection_keys import KeyAccess, Unwrap, key_is_stored, kms_unwrap_for
from .log import get
from .router_openrouter import OpenRouterBackend
from .spend_ledger import SpendLedger, monthly_cap_usd

log = get("routing")


def _millis(value: Any) -> float | None:
    """A stored time as epoch milliseconds, or None when it is absent or unreadable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.timestamp() * 1000
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
    to_millis = getattr(value, "timestamp", None)
    if callable(to_millis):
        return float(to_millis()) * 1000
    return None


def openrouter_valid(connection: dict[str, Any] | None, now: datetime) -> bool:
    """A key counts only if it exists and has not expired. An expiry we cannot read is expired."""
    if not connection:
        return False
    expires_at = connection.get("expiresAt")
    if expires_at is None:
        return True
    expires = _millis(expires_at)
    return expires is not None and expires > now.timestamp() * 1000


def is_owners_task(db: Any, uid: str | None) -> bool:
    """Whether a task is the deployment owner's: it names no user, or names the owner.

    For the one place that must not let someone else's task reach the owner's own Gemini key
    (a direct call with no router in front of it). Fails closed: a task that names a user and
    cannot be matched to the owner is not the owner's.
    """
    if uid is None:
        return True
    try:
        from . import owner as owner_module  # noqa: PLC0415

        owner_uid, _doc = owner_module.owner(db)
        return owner_uid == uid
    except Exception as error:  # noqa: BLE001 - not knowing is not a yes
        log.warning("could not read the owner to place a task: %s", error)
        return False


def _user_of(db: Any, uid: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """The task's user, or the deployment's owner when the task names none. None on any failure."""
    try:
        if uid is not None:
            snapshot = db.document(f"users/{uid}").get()
            return uid, (snapshot.to_dict() or {}) if snapshot.exists else None
        from . import owner as owner_module  # noqa: PLC0415

        owner_uid, owner_doc = owner_module.owner(db)
        return owner_uid, owner_doc
    except Exception as error:  # noqa: BLE001 - a blip is not a connection
        log.warning("could not read the user for routing; there is no router: %s", error)
        return uid, None


def router_for(
    config: Any,
    db: Any,
    *,
    uid: str | None = None,
    task_id: str | None = None,
    run_id: str | None = None,
    unwrap: Unwrap | None = None,
    now: datetime | None = None,
) -> r.Router | None:
    """The router for a task's user, or None when they have no usable OpenRouter connection."""
    found_uid, user = _user_of(db, uid)
    if user is None or found_uid is None:
        return None
    connection = (user.get("connections") or {}).get("openrouter")
    if not openrouter_valid(connection, now or datetime.now(UTC)):
        return None
    if not key_is_stored(db, found_uid):
        #: A connection on the user's document with no key behind it is not one: no router, so a
        #: task is told to connect before anything is fetched.
        return None
    return r.Router(
        OpenRouterBackend(
            key=KeyAccess(db, found_uid, unwrap or kms_unwrap_for(config)),
            ledger=SpendLedger(db, found_uid),
            cap_usd=monthly_cap_usd(connection),
            task_id=task_id,
            run_id=run_id,
        )
    )
