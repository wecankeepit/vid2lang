"""Which backends may answer for whom: the bucket, the plan, and the router built from them.

The Python twin of `packages/shared/src/router.ts` (`bucketOf`, `effectiveConnections`,
`inferencePlan`), kept to the same rules so the two sides cannot send one user down different
roads. `docs/MULTI-USER.md` §1 and §2:

| bucket | connected | who answers the AI |
|---|---|---|
| i | OpenRouter only | OpenRouter |
| ii | bloomwinnow only | bloomwinnow |
| iii | both | bloomwinnow, then OpenRouter as the paid backup; or OpenRouter only on the toggle |

**Nothing changes for the owner until they connect OpenRouter.** The owner's bloomwinnow is
implied by the deployment's own key, so with no OpenRouter connection the plan is `bloomwinnow`
alone and `router_for` hands back **the very router it was given**: no OpenRouter backend exists,
the key store is never read, and KMS is never called. A test holds that, and the wire goldens
hold the rest.

A user is found by the task's `uid`. A task with none (every task today, because the data model
is not per-user yet) is the deployment's owner, and if the owner cannot be read it still gets the
router that was passed in. A task that names a user who cannot be read gets none: the router
passed in is the owner's, and nobody else may reach it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import router as r
from .connection_keys import KeyAccess, Unwrap, key_is_stored, kms_unwrap_for
from .log import get
from .router_openrouter import OpenRouterBackend
from .spend_ledger import SpendLedger, monthly_cap_usd

log = get("routing")

BUCKET_I, BUCKET_II, BUCKET_III, BUCKET_NONE = "i", "ii", "iii", "none"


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


def effective_connections(user: dict[str, Any] | None) -> dict[str, Any]:
    """The stored connections, plus bloomwinnow implied for the owner (see `router.ts`)."""
    stored = dict((user or {}).get("connections") or {})
    if (user or {}).get("owner") is True and not stored.get("bloomwinnow"):
        stored["bloomwinnow"] = {"source": "owner-config"}
    return stored


def bucket_of(connections: dict[str, Any] | None, now: datetime | None = None) -> str:
    moment = now or datetime.now(UTC)
    router = openrouter_valid((connections or {}).get("openrouter"), moment)
    bloom = bool((connections or {}).get("bloomwinnow"))
    if router and bloom:
        return BUCKET_III
    if router:
        return BUCKET_I
    if bloom:
        return BUCKET_II
    return BUCKET_NONE


def inference_plan(bucket: str, route: str = "auto", machine_online: bool = True) -> list[str]:
    """`inferencePlan(...).inference`: backends in the order they are tried."""
    if bucket == BUCKET_I:
        return [r.ROUTE_OPENROUTER]
    if bucket == BUCKET_II:
        return [r.ROUTE_BLOOMWINNOW]
    if bucket == BUCKET_III:
        if not machine_online:
            return [r.ROUTE_OPENROUTER]
        if route == "openrouter":
            return [r.ROUTE_OPENROUTER]
        return [r.ROUTE_BLOOMWINNOW, r.ROUTE_OPENROUTER]
    return []


@dataclass(frozen=True)
class Plan:
    bucket: str
    inference: list[str]
    user: dict[str, Any]
    uid: str | None


def plan_for(
    user: dict[str, Any] | None, *, uid: str | None = None, now: datetime | None = None,
    machine_online: bool = True,
) -> Plan:
    doc = user or {}
    bucket = bucket_of(effective_connections(doc), now)
    settings = doc.get("settings") or {}
    route = "openrouter" if settings.get("inferenceRoute") == "openrouter" else "auto"
    return Plan(bucket, inference_plan(bucket, route, machine_online), doc, uid)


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
    except Exception as error:  # noqa: BLE001 - a blip must not move paid traffic
        log.warning("could not read the user for routing; staying on the given router: %s", error)
        return uid, None


class BilledToUser:
    """A backend whose paid answers go on a user's own spend ledger (`users/{uid}/spend`).

    For a user with their **own** bloomwinnow: when it answers on its paid tier, the money is
    theirs, so the entry is written where the one user cap (`settings.spendCapUsd`) sums it, with
    `backend: "bloomwinnow"`, and the answer says `ledgered` so no pot adds it a second time.
    Everything else (`name`, `measure`, anything the client has) is the inner backend's own.

    **Not wired into `router_for` yet:** nobody but the owner holds a bloomwinnow backend in this
    process (see `owns_bloomwinnow`), and the owner's paid spend is the owner's pot. Wrap the
    `held` backend there, for a non-owner, when a user's own bloomwinnow exists.
    """

    def __init__(
        self,
        inner: Any,
        ledger: Any,
        *,
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._inner = inner
        self._ledger = ledger
        self._task_id = task_id
        self._run_id = run_id
        self.name = inner.name

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def ask(self, ask: r.Ask) -> r.Answer:
        return self._bill(self._inner.ask(ask), ask.request_id)

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return self._bill(self._inner.read(answer, wait_s), answer.request_id)

    def _bill(self, answer: r.Answer, request_id: str | None) -> r.Answer:
        cost = answer.cost_usd
        paid = not answer.free and answer.answered_by.tier == r.TIER_PAID
        if (
            not answer.finished
            or answer.ledgered
            or not paid
            or not request_id
            or not isinstance(cost, int | float)
            or isinstance(cost, bool)
            or cost <= 0
        ):
            return answer
        try:
            self._ledger.record(
                request_id,
                model=answer.model or answer.answered_by.model or "",
                cost_usd=float(cost),
                cost_complete=bool(answer.cost_complete),
                estimate_usd=float(cost),
                kind=answer.kind or "video",
                generation_id=None,
                task_id=self._task_id,
                run_id=self._run_id,
                backend="bloomwinnow",
            )
            # Written now, or already written by an earlier read of this same answer: either
            # way the user's ledger holds it and the pot must not.
            answer.ledgered = True
        except Exception as error:  # noqa: BLE001 - the cost is known; losing it is logged, loud
            log.error("could not write a paid bloomwinnow spend for %s: %s", request_id, error)
        return answer


def router_for(
    config: Any,
    db: Any,
    given: r.Router | None,
    *,
    uid: str | None = None,
    task_id: str | None = None,
    run_id: str | None = None,
    unwrap: Unwrap | None = None,
    machine_online: bool = True,
    now: datetime | None = None,
) -> r.Router | None:
    """The router this user's task should use, given the bloomwinnow-only one the daemon built.

    Returns `given` itself, untouched, unless the plan names OpenRouter. So today, for the owner,
    this is the identity function behind one Firestore read.
    """
    cloud = bool(getattr(config, "cloud", False))
    if cloud:
        #: The cloud worker has no seats and is never handed any: whatever was passed in, the
        #: only backend it may use is the user's own OpenRouter.
        given = None
    found_uid, user = _user_of(db, uid)
    if user is None:
        #: `given` holds the owner's seats. A task that names somebody we cannot read may not
        #: be the owner's, so it gets none; one that names nobody is the owner's by definition.
        return given if uid is None else None
    plan = plan_for(user, uid=found_uid, now=now, machine_online=machine_online)
    #: The deployment's bloomwinnow key is the owner's. Another user's bloomwinnow is their own
    #: connection (a later stage); until it exists, their asks never ride on the owner's seats.
    owns_bloomwinnow = user.get("owner") is True and not cloud
    if r.ROUTE_OPENROUTER not in plan.inference or found_uid is None:
        return given if owns_bloomwinnow else None

    backends: dict[str, r.Backend] = {}
    order: list[str] = []
    for name in plan.inference:
        if name == r.ROUTE_BLOOMWINNOW:
            held = (
                given.backend_named(r.ROUTE_BLOOMWINNOW)
                if given is not None and owns_bloomwinnow
                else None
            )
            if held is not None:
                backends[name] = held
                order.append(name)
        elif name == r.ROUTE_OPENROUTER:
            if not key_is_stored(db, found_uid):
                #: A connection on the user's document with no key behind it is not one: no
                #: backend, so a task is told to connect before anything is fetched.
                continue
            connection = (user.get("connections") or {}).get("openrouter")
            backends[name] = OpenRouterBackend(
                key=KeyAccess(db, found_uid, unwrap or kms_unwrap_for(config)),
                ledger=SpendLedger(db, found_uid),
                cap_usd=monthly_cap_usd(connection),
                task_id=task_id,
                run_id=run_id,
            )
            order.append(name)
    if not order:
        return None
    return r.Router(backends, route="->".join(order))
