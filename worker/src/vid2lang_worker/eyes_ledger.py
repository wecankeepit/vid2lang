"""The between-window ledger for agentic eyes.

A check made once at the start cannot see what the windows have since billed, and usage written
at the end is lost when a run fails halfway. So this asks again before every window, and writes
each window's usage as it lands.
"""

from __future__ import annotations

from typing import Any

from google.cloud import firestore

from . import budget as budget_module
from . import eyes as eyes_module
from .budget import Verdict

#: Why a run stopped, as a code a report can switch on. The sentence is for a person; this is
#: for a program, so neither has to parse the other.
REASON_CAP = "budget_cap"
REASON_UNREADABLE = "budget_unreadable"


class EyesLedger:
    """Hooks for `eyes.run`, and the record of what they did."""

    def __init__(self, db: Any, run_ref: Any, run_id: str, engine: str = "gemini") -> None:
        self.db = db
        self.run_ref = run_ref
        self.run_id = run_id
        self.engine = engine
        #: Set only when the run actually STOPPED. `None` is "never stopped", not "unknown".
        self.stopped: Verdict | None = None
        #: `on_partial` promotes it when a run really does stop.
        self.refused: Verdict | None = None

        self.windows_done = 0
        self.windows_planned = 0

    def before_window(self, index: int, start: float, end: float) -> str | None:
        verdict = budget_module.window_verdict(
            self.db,
            self.engine,
            self.run_ref,
            self.run_id,
            eyes_module.window_cap_usd(start, end),
        )
        if verdict.allowed:
            self.refused = None
            return None
        self.refused = verdict
        return verdict.reason or "the monthly cap leaves no room for the next window"

    def after_window(self, used: eyes_module.Usage) -> None:
        """Write one window, now.

        `update` and not `set(merge=True)`, for the reason the old end-of-run write gave: a
        dotted key in a `set` becomes a literal field called "usage.inputTokens".

        Six decimals rather than four. Rounding every window to four and summing could drift
        from the old once-per-run figure by up to half a hundredth of a cent per window, and
        the point of this change is that the figures stay the same, only earlier.
        """
        self.windows_done += 1
        self.run_ref.update(
            {
                "usage.inputTokens": firestore.Increment(used.input_tokens),
                "usage.outputTokens": firestore.Increment(used.output_tokens),
                "usage.estimatedCostUsd": firestore.Increment(round(used.cost_usd, 6)),
                "usage.paidEquivalentUsd": firestore.Increment(round(used.cost_usd, 6)),
                "usage.eyesCostUsd": firestore.Increment(round(used.cost_usd, 6)),
            }
        )

    def on_partial(self, done: int, planned: int, reason: str) -> None:
        self.windows_done = done
        self.windows_planned = planned
        self.stopped = self.refused

    def partial_record(self) -> dict[str, Any] | None:
        """What the run document says about a run that stopped early, or None if it did not."""
        if self.stopped is None:
            return None
        return {
            "reason": REASON_UNREADABLE if self.stopped.unknown else REASON_CAP,
            "detail": self.stopped.reason,
            "windowsDone": self.windows_done,
            "windowsPlanned": self.windows_planned,
            "spentUsd": round(self.stopped.spent_usd, 4),
            "capUsd": self.stopped.cap_usd,
            "wouldAddUsd": round(self.stopped.would_add_usd, 4),
        }


def finish_fields(path: str, partial: dict[str, Any] | None) -> dict[str, Any]:
    """What the end of an eyes run writes. **No `usage.*` key, by design.**

    Every window wrote its own usage as it landed, so adding the run's totals here would
    count each paid window twice. This is a function, rather than a literal inside the task,
    so that property can be asserted on the dict instead of on the source text around it.
    """
    fields: dict[str, Any] = {
        "stage": "rendering",
        "eyesPath": path,
        "error": None,
        "failureKind": None,
    }
    if partial is not None:
        #: Set only when the run stopped short, so its presence is the signal and a reader
        #: never has to tell "complete" from "we did not record it".
        fields["eyesPartial"] = partial
    return fields


def pause_fields(partial: dict[str, Any]) -> dict[str, Any]:
    """A run stopped before its first window: paused, as the check at the top pauses it.

    Not an empty report. Rendering "no shots" would read as a video with nothing in it.
    """
    return {
        "stage": "paused",
        "error": partial["detail"],
        "failureKind": None,
        "budget": {
            "spentUsd": partial["spentUsd"],
            "capUsd": partial["capUsd"],
            "wouldAddUsd": partial["wouldAddUsd"],
            "unreadable": partial["reason"] == REASON_UNREADABLE,
        },
    }
