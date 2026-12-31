"""The monthly spend cap, worker side.

The same rule the Cloud Function applies, applied again here because the worker is the other
place money gets spent. Arm B bills by the analysed minute and the worker will happily drain
a queue overnight; a cap enforced only in the dispatcher would not see any of it.

Spend is derived from the run documents rather than a counter, for the same reason as on the
TypeScript side: a counter drifts and cannot be checked, while summing what the runs recorded
is slower and always right.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from google.cloud import firestore

from .log import get

log = get("budget")

#: Matches DEFAULT_MONTHLY_CAP_USD in packages/shared/src/budget.ts.
DEFAULT_CAP_USD = {"gemini": 10.0, "twelvelabs": 10.0}

#: Which report kinds draw on which engine's cap.
#:
#: **`engine` on a run document is the report kind, not the budget it spends from.** They
#: were the same string until `agentic` arrived: an agentic run calls Gemini's models on
#: Gemini's key and spends from the Gemini cap, but is written with `engine: "agentic"`, so
#: an equality filter counted none of it — $7.2070 of agentic against $3.5611 of gemini in
#: November, against a cap meant to describe one AI Studio prepay balance.
#:
#: Mirrors `kindsBillingTo` in packages/shared/src/pricing.ts. `free` is absent because a
#: free report buys nothing and writes no run with a cost on it.
KINDS_BILLING_TO = {
    "gemini": ("gemini", "agentic"),
    "twelvelabs": ("twelvelabs",),
}

#: Stages whose spend has happened or is happening. A paused run cost nothing.
BILLED_STAGES = frozenset({"downloading", "analyzing", "rendering", "uploading", "done", "failed"})


def month_start(now: datetime | None = None) -> datetime:
    at = now or datetime.now(UTC)
    return datetime(at.year, at.month, 1, tzinfo=UTC)


@dataclass
class Verdict:
    allowed: bool
    spent_usd: float
    cap_usd: float
    would_add_usd: float
    reason: str | None
    #: True when the cap could not be evaluated at all — the spend query failed rather than
    #: coming back over budget. Held back either way, but for a different reason and with a
    #: different fix.
    unknown: bool = False


#: The collection step D's eyes requests write their paid spend to, one document per attempt,
#: `{eyesId}__{attempt}` (`eyesSpendDocId` in packages/shared). Not on a run document: an eyes
#: request is not a report and has no run, and a `fresh` or retried request reuses its id, so a
#: total kept on the request would be reset by the next attempt and the pool would forget it.
EYES_SPEND = "eyesSpend"


def pot_share_usd(total: Any, ledgered: Any) -> float:
    """The part of a recorded cost that belongs in the owner's shared pot.

    The twin of `potShareUsd` in packages/shared/src/router.ts, to the letter. `ledgered` is the
    part a user's own ledger already holds (an OpenRouter charge, `Answer.ledgered`): counting it
    here as well would count one dollar twice. Absent, zero, negative or not a finite number
    means the whole figure, so every document written before multi-user sums as it did; and a
    ledgered figure larger than the total cannot create credit.
    """
    spent = float(total) if _finite(total) else 0.0
    held = float(ledgered) if _finite(ledgered) and ledgered > 0 else 0.0
    if held == 0.0:
        return spent
    return max(0.0, spent - min(held, spent))


def _finite(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and value == value  # noqa: PLR0124 - NaN
        and value not in (float("inf"), float("-inf"))
    )


def billed_to_user(data: dict[str, Any]) -> bool:
    """An `eyesSpend` attempt a user's own means paid for: `billedToUid`, a non-empty string.

    The twin of the check in `functions/src/lib/budget.ts`. Owner attempts carry no such field.
    """
    value = data.get("billedToUid")
    return isinstance(value, str) and bool(value)


def eyes_month(now: datetime | None = None) -> str:
    """`YYYY-MM` in UTC: the month an eyes attempt's money is counted in.

    Mirrors `eyesMonth` in packages/shared/src/types/eyesApi.ts, so Functions and the worker
    bucket a month the same way.
    """
    at = (now or datetime.now(UTC)).astimezone(UTC)
    return f"{at.year}-{at.month:02d}"


def eyes_spent_this_month_usd(
    db: firestore.Client,
    now: datetime | None = None,
    exclude_doc_id: str | None = None,
) -> float:
    """Paid dollars the month's eyes requests have billed: the sum of `eyesSpend.paidUsd`.

    **Part of the Gemini month**: it is the same AI Studio balance, and the cap is one pool
    that the API shares . `exclude_doc_id` is the caller's own attempt, for
    the reason `exclude_run_id` exists.
    """
    query = db.collection(EYES_SPEND).where(
        filter=firestore.FieldFilter("month", "==", eyes_month(now))
    )
    total = 0.0
    for doc in query.stream():
        if exclude_doc_id and doc.id == exclude_doc_id:
            continue
        data = doc.to_dict() or {}
        if billed_to_user(data):
            continue
        total += pot_share_usd(data.get("paidUsd") or 0.0, data.get("ledgeredUsd"))
    return total


def spent_this_month_usd(
    db: firestore.Client,
    engine: str,
    now: datetime | None = None,
    exclude_run_id: str | None = None,
    exclude_eyes_doc_id: str | None = None,
) -> float:
    """Month-to-date spend for one engine.

    ``exclude_run_id`` keeps a run from counting itself: it already carries its own estimate
    from job creation, and counting it as both spend and as what it would add makes the cap
    behave as though it were smaller than it says. ``exclude_eyes_doc_id`` is the same for an
    eyes request's own `eyesSpend` document.

    For the Gemini engine the month also includes what eyes requests billed (`eyesSpend`):
    left out, an API caller's spend would be invisible to a cap that is meant to be one pool.
    """
    # `in`, not `==` — see KINDS_BILLING_TO. The existing runs COLLECTION_GROUP index on
    # (engine, startedAt) serves this: Firestore runs `in` as a disjunction of equality
    # queries, each using that index. Verified against production, not assumed.
    query = (
        db.collection_group("runs")
        .where(
            filter=firestore.FieldFilter(
                "engine", "in", list(KINDS_BILLING_TO.get(engine, (engine,)))
            )
        )
        .where(filter=firestore.FieldFilter("startedAt", ">=", month_start(now)))
    )
    total = 0.0
    for doc in query.stream():
        data = doc.to_dict() or {}
        if exclude_run_id and data.get("runId") == exclude_run_id:
            continue
        if data.get("ownerUid"):
            # A run for a user with their own means is billed to them, not to this pot.
            continue
        if data.get("stage") not in BILLED_STAGES:
            continue
        usage = data.get("usage") or {}
        total += pot_share_usd(usage.get("estimatedCostUsd") or 0.0, usage.get("ledgeredUsd"))
    if engine == "gemini":
        total += eyes_spent_this_month_usd(db, now, exclude_eyes_doc_id)
    return total


def cap_for(db: firestore.Client, engine: str) -> float:
    """The owner's cap.

    Pinned to one account on purpose: the accounts share a pot rather than each holding a
    budget, so the spend is summed across everyone and the ceiling comes from one place. This
    read the first *allowlisted* account, which was the same thing while there was one of them.
    """
    from . import owner as owner_module

    # `OwnerError` is deliberately not caught: a cap that cannot be read is not evidence of
    # room in the budget, and the caller already holds rather than spends when this raises.
    # The owner's document, never the caller's. Every account carries a
    # `monthlySpendCapUsd` because the auth trigger writes the default onto all of them, so
    # on a non-owner it is dormant data — reading the caller here would turn three inert
    # defaults into three real caps without anyone deciding to.
    configured = (owner_module.owner(db)[1].get("settings") or {}).get("monthlySpendCapUsd")
    if isinstance(configured, dict):
        value = configured.get(engine)
        if isinstance(value, int | float) and value >= 0:
            return float(value)
    return DEFAULT_CAP_USD.get(engine, 10.0)


def verdict(
    db: firestore.Client,
    engine: str,
    would_add_usd: float,
    now: datetime | None = None,
    exclude_run_id: str | None = None,
) -> Verdict:
    """May this run proceed?

    The estimate is part of the comparison, not just the spend so far: allowing a run because
    the cap is not *yet* breached, and blowing past it on that run, would make the cap a
    suggestion.
    """
    try:
        spent = spent_this_month_usd(db, engine, now, exclude_run_id)
        cap = cap_for(db, engine)
    except Exception as error:  # noqa: BLE001 - the failure mode is the point
        # A spend guard that cannot read the spend must not shrug and carry on. Failing
        # closed is the only safe direction; what matters is that the reason says the budget
        # was unreadable rather than exceeded, because the fix is completely different.
        log.error("could not evaluate the budget for %s: %s", engine, error)
        return Verdict(
            allowed=False,
            spent_usd=0.0,
            cap_usd=0.0,
            would_add_usd=would_add_usd,
            unknown=True,
            reason=(
                f"Could not read this month's {engine} spend, so the run is held rather than "
                f"risked: {str(error)[:200]}"
            ),
        )

    allowed = spent + would_add_usd <= cap

    if not allowed:
        log.warning(
            "run held back by the monthly cap: $%.2f spent of $%.2f, this run ~$%.2f",
            spent,
            cap,
            would_add_usd,
        )

    return Verdict(
        allowed=allowed,
        spent_usd=spent,
        cap_usd=cap,
        would_add_usd=would_add_usd,
        reason=None
        if allowed
        else (
            f"${spent:.2f} spent of a ${cap:.2f} monthly cap, and this run is estimated at "
            f"${would_add_usd:.2f}. Raise the cap in settings or wait for the month to turn "
            "over."
        ),
    )


def _not_this_pots(next_window_cap_usd: float) -> Verdict:
    """The verdict for a request a user's own means pay for: the owner's month has no say.

    Nothing is read, so nothing can fail. That user's own cap, which the backend enforces
    before each ask (`spend_ledger.py`), is the gate.
    """
    return Verdict(
        allowed=True,
        spent_usd=0.0,
        cap_usd=0.0,
        would_add_usd=next_window_cap_usd,
        reason=None,
    )


def window_verdict(
    db: firestore.Client,
    engine: str,
    run_ref: Any,
    run_id: str,
    next_window_cap_usd: float,
    now: datetime | None = None,
) -> Verdict:
    """May this run issue its next window?

    **The check `verdict` cannot make.** `verdict` runs once, before a run's first window, on
    an estimate for the whole video. But an agentic window is not bounded by its estimate --
    bloomwinnow checks `capUsd` once, against *its* estimate, before the call and stops nothing
    partway, and two real asks billed 1.12x and 2.75x the flat figure -- so a run admitted with
    room can spend through a cap that nothing re-reads. This is asked again before every
    window.

    Three terms, all read fresh:

    * **the month, without this run** (`exclude_run_id`), as every other reader sees it;
    * **this run's own `usage.estimatedCostUsd`**, which already holds the analysis half and
      every eyes window written so far. Read from the run document rather than kept in a local
      so it cannot drift from what other readers see, and so the month is not counted twice:
      the run is excluded from the first term and added back once in this one;
    * **the next window's `capUsd`**, *not its estimate*. The cap is what the window may be
      admitted at, and it is the larger of the two, which is the safe direction for a figure
      that has been shown to run over.

    Fails closed like `verdict`: a spend that cannot be read is not evidence of room.
    """
    try:
        run_data = run_ref.get().to_dict() or {}
        if run_data.get("ownerUid"):
            return _not_this_pots(next_window_cap_usd)
        spent_elsewhere = spent_this_month_usd(db, engine, now, exclude_run_id=run_id)
        this_usage = run_data.get("usage") or {}
        this_run = pot_share_usd(
            this_usage.get("estimatedCostUsd") or 0.0, this_usage.get("ledgeredUsd")
        )
        cap = cap_for(db, engine)
    except Exception as error:  # noqa: BLE001 - the failure mode is the point
        log.error("could not evaluate the window budget for %s: %s", engine, error)
        return Verdict(
            allowed=False,
            spent_usd=0.0,
            cap_usd=0.0,
            would_add_usd=next_window_cap_usd,
            unknown=True,
            reason=(
                f"Could not read this month's {engine} spend, so the next window was not "
                f"asked: {str(error)[:200]}"
            ),
        )
    spent = spent_elsewhere + this_run
    allowed = spent + next_window_cap_usd <= cap
    return Verdict(
        allowed=allowed,
        spent_usd=spent,
        cap_usd=cap,
        would_add_usd=next_window_cap_usd,
        reason=None
        if allowed
        else (
            f"${spent:.2f} spent of a ${cap:.2f} monthly cap, and the next window may be "
            f"admitted at up to ${next_window_cap_usd:.2f}."
        ),
    )


def eyes_window_verdict(
    db: firestore.Client,
    eyes_doc_id: str,
    own_paid_usd: float,
    next_window_cap_usd: float,
    now: datetime | None = None,
    billed_to_uid: str | None = None,
) -> Verdict:
    """May this eyes request issue its next paid window?

    `window_verdict` for a request that has no run document. Three terms, read fresh:

    * the Gemini month, **without this attempt's own `eyesSpend` document** (every run's
      estimate, plus every other attempt's `paidUsd`);
    * **this attempt's paid spend so far**, which the caller holds because it wrote it, added
      back once -- so the month is not counted twice and the attempt's own windows are counted;
    * the next window's **cap**, not its estimate (the larger, the safe direction for a figure
      that has been shown to run over).

    Fails closed like every other verdict: a spend that cannot be read is not evidence of room.
    A request billed to a user (`billed_to_uid`) is not asked about this pot at all.
    A closed verdict does not fail the request -- the caller falls to a seat, and only a seat
    that declines ends it (`spend_held`).
    """
    if billed_to_uid:
        return _not_this_pots(next_window_cap_usd)
    try:
        spent_elsewhere = spent_this_month_usd(
            db, "gemini", now, exclude_eyes_doc_id=eyes_doc_id
        )
        cap = cap_for(db, "gemini")
    except Exception as error:  # noqa: BLE001 - the failure mode is the point
        log.error("could not evaluate the eyes window budget: %s", error)
        return Verdict(
            allowed=False,
            spent_usd=0.0,
            cap_usd=0.0,
            would_add_usd=next_window_cap_usd,
            unknown=True,
            reason=(
                f"Could not read this month's gemini spend, so the next window was not "
                f"asked: {str(error)[:200]}"
            ),
        )
    spent = spent_elsewhere + own_paid_usd
    allowed = spent + next_window_cap_usd <= cap
    return Verdict(
        allowed=allowed,
        spent_usd=spent,
        cap_usd=cap,
        would_add_usd=next_window_cap_usd,
        reason=None
        if allowed
        else (
            f"${spent:.2f} spent of a ${cap:.2f} monthly cap, and the next window may be "
            f"admitted at up to ${next_window_cap_usd:.2f}."
        ),
    )
