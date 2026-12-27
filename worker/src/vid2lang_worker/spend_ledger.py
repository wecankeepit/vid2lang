"""One user's OpenRouter spend, in that user's own ledger.

`docs/MULTI-USER.md` §3.5: a user's spend never counts against another user's cap, and the
owner's pot (the Gemini and Twelve Labs runs plus the eyes spend) is not read or written here.
The Functions side holds the caps:

    users/{uid}/spend/{requestId}
      { backend, model, costUsd, costComplete, generationId, taskId, runId | null,
        kind: 'text' | 'video' | 'audio', at: serverTimestamp, month: 'YYYY-MM' (UTC),
        estimateUsd, requestId, via: 'worker' }

**Written once, with `create()`.** A second write under the same id is refused by Firestore, so a
retried task cannot count one ask twice, and `recorded()` is how the backend knows a paid ask
under this id has already happened and must not be made again: OpenRouter has no idempotency
key to rejoin the first job by, so a repeat would be a second bill for the same answer.

The cap is `users/{uid}.connections.openrouter.monthlyCapUsd` (server-written, 10 when absent)
and the check is `shared/budget.ts`'s `checkBudget(spent, cap, estimate)`: allowed when
`spent + estimate <= cap`.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from .log import get

log = get("spend_ledger")

DEFAULT_MONTHLY_CAP_USD = 10.0
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$")


def month_key(now: datetime | None = None) -> str:
    """`YYYY-MM` in UTC: the same key `monthKey()` makes in `packages/shared/src/budget.ts`."""
    moment = now or datetime.now(UTC)
    return f"{moment.year:04d}-{moment.month:02d}"


def check_budget(spent_usd: float, cap_usd: float, would_add_usd: float) -> bool:
    """`checkBudget(...).allowed`: the estimate counts, not only what is already spent."""
    return spent_usd + would_add_usd <= cap_usd


def monthly_cap_usd(connection: dict[str, Any] | None) -> float:
    """`openrouterMonthlyCapUsd(connection)`: the stored cap, or 10 when it says nothing usable."""
    value = (connection or {}).get("monthlyCapUsd")
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return DEFAULT_MONTHLY_CAP_USD
    return float(value)


def doc_id(request_id: str) -> str:
    """A Firestore-safe document id for a request id.

    The ids this worker makes are short and plain, so they are used as they are; anything with a
    `/` or a length Firestore will not take is hashed, deterministically, so the same ask always
    lands on the same document.
    """
    if _SAFE_ID.match(request_id) and not request_id.startswith("__"):
        return request_id
    return "h-" + hashlib.sha256(request_id.encode()).hexdigest()[:40]


class SpendLedger:
    def __init__(self, db: Any, uid: str, now: Any = None) -> None:
        self.db = db
        self.uid = uid
        self._now = now or (lambda: datetime.now(UTC))

    @property
    def _collection(self) -> Any:
        return self.db.collection(f"users/{self.uid}/spend")

    def month(self) -> str:
        return month_key(self._now())

    def spent_usd(self, month: str | None = None) -> float:
        """What this user has spent on OpenRouter this month, from their own ledger."""
        from google.cloud import firestore  # noqa: PLC0415

        query = self._collection.where(
            filter=firestore.FieldFilter("month", "==", month or self.month())
        )
        total = 0.0
        for entry in query.stream():
            value = (entry.to_dict() or {}).get("costUsd")
            if isinstance(value, int | float) and not isinstance(value, bool):
                total += float(value)
        return total

    def recorded(self, request_id: str) -> bool:
        return bool(self._collection.document(doc_id(request_id)).get().exists)

    def record(
        self,
        request_id: str,
        *,
        model: str,
        cost_usd: float,
        cost_complete: bool,
        estimate_usd: float,
        kind: str,
        generation_id: str | None,
        task_id: str | None,
        run_id: str | None,
        backend: str = "openrouter",
    ) -> bool:
        """Write the ask's cost once. False when this id was already recorded.

        `backend` is who billed it: `openrouter`, or `bloomwinnow` for a user's own paid
        bloomwinnow ask (the same collection, so the user's one cap sums both).
        """
        from google.api_core import exceptions as gcloud_exceptions  # noqa: PLC0415
        from google.cloud import firestore  # noqa: PLC0415

        identifier = doc_id(request_id)
        try:
            self._collection.document(identifier).create(
                {
                    "backend": backend,
                    "model": model,
                    "costUsd": round(float(cost_usd), 6),
                    "costComplete": bool(cost_complete),
                    "generationId": generation_id,
                    "taskId": task_id,
                    "runId": run_id,
                    "kind": kind,
                    "at": firestore.SERVER_TIMESTAMP,
                    "month": self.month(),
                    "estimateUsd": round(float(estimate_usd), 6),
                    "requestId": identifier,
                    "via": "worker",
                }
            )
        except gcloud_exceptions.AlreadyExists:
            log.warning("the spend for %s was already recorded; not counted twice", identifier)
            return False
        return True
