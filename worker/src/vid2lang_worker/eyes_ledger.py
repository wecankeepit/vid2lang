"""The between-window ledger for agentic eyes.

Two things were wrong with how a multi-window paid run reached the monthly cap:

1. **The cap was checked once, before the first window**, on an estimate for the whole video.
   An agentic window is not bounded by its estimate -- bloomwinnow checks `capUsd` once,
   against its own estimate, and stops nothing partway; two real asks billed 1.12x and 2.75x
   the flat $0.35 -- so a run admitted with room could spend straight through the cap.
2. **Usage was written once, after the last window.** A run that failed on window 5 of 9 had
   billed four windows that appeared on no document, and a run in flight was invisible to
   every other reader of the month's total.

This asks again before every window, and writes each window's usage as it lands. The only
other multi-window paid path, the windowed analysis, asks `["web","cli"]` with
`processing: "static"`, so it cannot pay and does not need this; Arm A (Functions) increments
tokens per chunk already.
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
        #: The latest refusal of the paid leg, which is not a stop: a window a seat can answer
        #: is still asked of the seat. `on_partial` promotes it when a run really does stop.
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

    def after_window(self, total: eyes_module.Usage, paid: eyes_module.Usage) -> None:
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
                "usage.inputTokens": firestore.Increment(total.input_tokens),
                "usage.outputTokens": firestore.Increment(total.output_tokens),
                #: The paid half only: a window a seat answered for nothing charges the cap
                #: nothing. Written as zero rather than skipped, so the field exists.
                "usage.estimatedCostUsd": firestore.Increment(round(paid.cost_usd, 6)),
                "usage.paidEquivalentUsd": firestore.Increment(round(total.cost_usd, 6)),
                "usage.eyesCostUsd": firestore.Increment(round(paid.cost_usd, 6)),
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
