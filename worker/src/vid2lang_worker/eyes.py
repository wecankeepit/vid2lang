"""The eyes arm, on the worker.

Arm A produces the analysis; this produces the shot list beside it. It runs here rather than
in a Cloud Function for one reason: an agentic call over a five-minute window measured 171 to
491 seconds, and an event-driven Function has a 540-second ceiling. A ten-minute video is two
windows and a two-hour video is twenty-four, so the work has to live somewhere without one.

Each window is asked on its own, by absolute time in the prompt and with timestamps measured
from the window's start. Agentic processing takes no offsets — the object form accepts only
`static`, and `start_offset` at the part level is a 400 — so the window travels in the words.
That is also why the merge adds the offset back on: the model's answer is window-relative by
construction.

Not every window is retried here. A window that returns nothing is a failed task, because a
gap in the middle of a timeline is worse than a report that says it failed: the reader would
scroll past it without knowing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .log import get
from .render import load_prompts, load_schema

log = get("eyes")

MODEL = "gemini-4-neon"

#: Five minutes, the length the prompt was measured on: 74 entries, 100% coverage, longest
#: 14 seconds. Longer windows save requests and lose the plot; shorter ones pay the fixed
#: cost of the agentic loop more often.
WINDOW_SECONDS = 300

#: Neon's published rates on 2026-11-29, dollars per million tokens. Duplicated from
#: `pricing.ts` because the worker is Python; the comment is the link between them.
USD_PER_MILLION_INPUT = 3.0
USD_PER_MILLION_OUTPUT = 15.0

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class EyesError(RuntimeError):
    def __init__(self, message: str, kind: str = "internal") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.total_tokens += other.total_tokens

    @property
    def cost_usd(self) -> float:
        # Tool-use tokens are where an agentic run's cost actually lands, and they bill as
        # input. Thinking tokens bill as output.
        return (
            self.input_tokens * USD_PER_MILLION_INPUT + self.output_tokens * USD_PER_MILLION_OUTPUT
        ) / 1_000_000


@dataclass
class WindowResult:
    shots: list[dict[str, Any]]
    usage: Usage
    started_at: float
    ended_at: float
    clipped: int = 0
    dropped_outside: int = 0


def video_uri(video: dict[str, Any], video_id: str) -> tuple[str | None, str]:
    """The URI to hand the interactions API, and the platform it came from.

    `VideoDoc.url` is written only where the URL cannot be derived from the id — Facebook,
    mainly. A YouTube row stores no `url` at all, because `watch?v=<id>` is a pure function of
    the id. Treating a missing `url` as "this is not a URL video" failed every YouTube job
    with "needs a public video URL" on its first run.
    """
    platform = str(video.get("platform") or "youtube")
    if platform == "upload":
        return None, platform
    stored = video.get("url")
    if stored:
        return str(stored), platform
    if platform == "youtube":
        return f"https://www.youtube.com/watch?v={video_id}", platform
    return None, platform


def estimate_cost_usd(duration_seconds: float) -> float:
    """The same line as `estimateEyesUsd` in the shared package, for the spend guard.

    Fitted to measurements, not derived: 31 s cost $0.28, 5 min $0.59, and 11 min of
    fast-cut footage $1.91. Density moves the cost and cannot be known before the run, so
    the slope follows the densest measurement and quiet videos are over-estimated.
    """
    minutes = max(0.0, duration_seconds) / 60.0
    return max(0.35, 0.17 * minutes + 0.1)


#: `VIDEO_AGENTIC_OVERRUN` on their side. A paid `processing: "agentic"` ask is *budgeted* at
#: this multiple of its estimate, and the budget -- not the estimate -- is what `capUsd`, the
#: month's cap and the key's daily cap are checked against. So the cap we send has to be at
#: least this multiple, or the ask is refused `over_cap` at $0 and there is no paid leg at all.
#:
#: Measured against: agentic billed 1.12x and 2.75x its flat $0.35 estimate on two 60 s clips.
AGENTIC_OVERRUN = 3.0

#: The most one window is ever reserved for, whatever its estimate.
MAX_CAP_USD = 15.0


def window_cap_usd(start: float, end: float) -> float:
    """The `capUsd` a window is sent with, and so the figure the ledger reserves for it.

    **The agentic budget: `AGENTIC_OVERRUN` times the fitted estimate**, held under the
    per-ask ceiling. $2.85 for a 300 s window ($0.95 estimated). One definition, read by both
    the ask and the ledger, so the reserve is exactly what the window may be budgeted at.

    Computed here rather than read from a measure's `budgetUsd`: this ask does not measure
    first, and measuring would be a round trip per window to learn a number that is a fixed
    multiple of one we already have. If their multiple changes, change `AGENTIC_OVERRUN`.

    Was `max(1, 2x estimate)` -- a ceiling we were willing to accept, which stopped being
    enough when the budget became 3x. The $1 floor is gone with it: the estimate's own floor
    is $0.35, so 3x never goes below $1.05.

    Still **not a bound on the bill** on its own; their mid-run cancel is (best effort, and it
    bills what ran -- see `EyesOverCapStopped`). The ledger reserves this cap for the next
    window and then charges what each window billed.
    """
    return min(MAX_CAP_USD, AGENTIC_OVERRUN * estimate_cost_usd(end - start))


def windows(duration_seconds: float) -> list[tuple[float, float]]:
    spans: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_seconds:
        end = min(start + WINDOW_SECONDS, duration_seconds)
        if end - start < 2:
            break
        spans.append((start, end))
        start = end
    return spans


def _fill(template: str, start: float, end: float) -> str:
    return (
        template.replace("{start}", str(int(start)))
        .replace("{end}", str(int(end)))
        .replace("{duration}", str(int(end - start)))
    )


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN


def _clean(text: str) -> str:
    return _FENCE.sub("", text.strip())


def analyze_window(
    api_key: str,
    uri: str,
    start: float,
    end: float,
    system_instruction: str,
    user_template: str,
    schema: dict[str, Any],
) -> WindowResult:
    """One window, normalized to seconds from the start of the video."""
    # Deferred, like the other Gemini path: the SDK is heavy and Pyright cannot see the
    # `google.genai` re-export from the namespace package.
    from google import genai

    client = genai.Client(api_key=api_key)
    interaction = client.interactions.create(
        model=MODEL,
        system_instruction=system_instruction,
        input=[
            {"type": "video", "uri": uri, "resolution": "low", "processing": "agentic"},
            {"type": "text", "text": _fill(user_template, start, end)},
        ],
        response_format={"type": "text", "mime_type": "application/json", "schema": schema},
    )

    text = getattr(interaction, "output_text", None)
    if not text:
        raise EyesError("the model returned no output", "invalid_output")
    return _shots_from(text, start, end, _usage(interaction))


def _shots_from(
    text: str,
    start: float,
    end: float,
    usage: Usage,
) -> WindowResult:
    """The window's shots, validated."""
    try:
        parsed = json.loads(_clean(text))
    except json.JSONDecodeError as error:
        raise EyesError(
            f"the model returned text that is not JSON: {_clean(text)[:200]}", "invalid_output"
        ) from error

    raw = parsed.get("shots") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        raise EyesError("the model returned no shots list", "invalid_output")

    #: What a relative 0 in the answer means.
    base = start
    clipped = 0
    dropped = 0
    raw_spans: list[tuple[float, float]] = []
    shots: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        visible = str(item.get("visible") or "").strip()
        shot_start = _number(item.get("start"))
        shot_end = _number(item.get("end"))
        if not visible or shot_start is None or shot_end is None:
            continue
        #: Absolute first, then judged against the window that was ASKED for.
        #:
        #: There was a clamp to the clip's span here, before any of this. It is gone, and the
        #: reason is worth keeping: it SILENTLY destroyed an entry past the clip's end. A model
        #: answering 40-50 s about a 32 s clip had both figures pulled to 32, and the result was
        #: dropped by the length rule below with nothing recorded -- an entry outside the window
        #: vanishing with no trace, which is the exact thing this guard exists to prevent.
        #: Clipping to `end` does the same arithmetic (`end` IS `base + span`) and counts it.
        #: Kept so the guard below can test the other reading of the same answer.
        raw_spans.append((shot_start, shot_end))
        absolute_start = base + shot_start
        absolute_end = base + shot_end
        #: Too short to be an entry at all: a pre-existing rule about length, not about the
        #: window, so it is not counted as dropped-outside.
        if absolute_end - absolute_start < 0.2:
            continue
        #: Held to the asked window, which covers both ways an entry can fall outside it: a
        #: keyframe-early clip really can contain seconds before `start`, and a model really can
        #: answer past the clip's end. Neither may reach a report's Seen entries as a
        #: motion claim about this window.
        #:
        #: An entry WHOLLY outside needs no branch of its own, and this is the second time I
        #: have had to establish that. Clipping it leaves zero or negative width, so the check
        #: below drops it and moves the count from `clipped` to `dropped` -- exactly what a
        #: separate `absolute_end <= start or absolute_start >= end` branch did, which is why
        #: three mutations against that branch all survived. Measured, not assumed: before,
        #: after and straddling each give the same kept-entries and the same counts without it.
        #: What stopped an out-of-window entry vanishing silently was removing the span clamp,
        #: not this branch.
        if absolute_start < start or absolute_end > end:
            clipped += 1
            absolute_start = max(absolute_start, start)
            absolute_end = min(absolute_end, end)
            if absolute_end - absolute_start < 0.2:
                dropped += 1
                clipped -= 1
                continue
        screen = item.get("on_screen_text") or []
        shots.append(
            {
                "start": round(absolute_start, 3),
                "end": round(absolute_end, 3),
                "visible": visible,
                "on_screen_text": (
                    [str(value).strip() for value in screen if str(value).strip()]
                    if isinstance(screen, list)
                    else []
                ),
            }
        )
    shots.sort(key=lambda shot: shot["start"])

    if not shots:
        #: **An answer that ignored the prompt and used absolute video times.**
        #:
        #: The prompt says "Timestamps are seconds measured from the start of that span, not
        #: from the start of the video", so `base` is added above. An answer that gave video
        #: times instead has `base` added to times that already carried it, lands a whole
        #: window beyond `end`, and every entry is dropped -- which until now surfaced as
        #: "produced no usable shots", a message that sends the reader looking for an empty
        #: answer rather than a well-formed one that was thrown away.
        #:
        #: **Refused, never shifted.** Subtracting `base` would turn this into a silent repair,
        #: and the same arithmetic would equally "fix" an answer that was simply wrong about
        #: when things happened -- a motion claim about the wrong seconds, reaching a report or
        #: the Seen entries with no trace. A window that cannot be trusted is refused by
        #: name, and the caller decides.
        #:
        #: `base` needs no test of its own here: at base 0 the two readings are the same
        #: arithmetic, so an answer whose spans fit the window is kept and this is never
        #: reached. A `base > 0` condition stood here until a mutation to `>= 0` changed
        #: nothing any test could observe -- a condition with no behaviour rather than an
        #: untested one, like the "wholly outside needs no branch" finding above.
        if raw_spans and all(start <= s and e <= end for s, e in raw_spans):
            raise EyesError(
                f"window {int(start)}-{int(end)}: the answer used absolute video times, not "
                f"times measured from the start of the span as the prompt asks. All "
                f"{len(raw_spans)} entries were dropped rather than shifted, because shifting "
                f"them would equally 'correct' an answer that was wrong about when things "
                f"happened.",
                "invalid_output",
            )
        raise EyesError(
            f"window {int(start)}-{int(end)} produced no usable shots", "invalid_output"
        )
    return WindowResult(
        shots=shots,
        usage=usage,
        started_at=start,
        ended_at=end,
        clipped=clipped,
        dropped_outside=dropped,
    )


def _usage(interaction: Any) -> Usage:
    usage = getattr(interaction, "usage", None)
    if usage is None:
        return Usage()

    def read(name: str) -> int:
        value = getattr(usage, name, 0)
        return int(value) if isinstance(value, (int, float)) else 0

    return Usage(
        input_tokens=read("total_input_tokens") + read("total_tool_use_tokens"),
        output_tokens=read("total_output_tokens") + read("total_thought_tokens"),
        total_tokens=read("total_tokens"),
    )


def run(
    api_key: str,
    uri: str,
    duration_seconds: float,
    report_language: str | None = None,
    #: `before_window(index, start, end)` returns a reason to STOP, or None to go on. It runs
    #: before every window, because a check made once at the start cannot see what the
    #: windows have since billed -- an agentic window can bill 2.75x its estimate.
    before_window: Callable[[int, float, float], str | None] | None = None,
    #: `after_window(usage)` is given each window's own usage the moment it lands, so the
    #: caller can write it down then. Written at the end of the run instead, a run that failed
    #: on window 5 of 9 had billed four windows that appeared nowhere.
    after_window: Callable[[Usage], None] | None = None,
    #: `on_partial(done, planned, reason)`, called once when `before_window` stopped the run.
    on_partial: Callable[[int, int, str], None] | None = None,
) -> tuple[list[dict[str, Any]], Usage]:
    """Every window of the video, merged into one continuous list, and what they used."""
    prompts = load_prompts()
    schema = load_schema("eyes")
    spans = windows(duration_seconds)
    if not spans:
        raise EyesError("video is too short to cut into shots", "unsupported_media")

    # The reader's language is a setting, not a prompt variant, exactly as on the analysis
    # side: the same words with one paragraph substituted. Without this the shot list would
    # be English in a French report while every other section was not.
    system = prompts["eyesSystem"]
    if report_language:
        from .translate import language_name

        template = prompts.get("eyesOutputLanguage") or ""
        if template:
            system = f"{system}\n\n{template.replace('{language}', language_name(report_language))}"

    merged: list[dict[str, Any]] = []
    total = Usage()
    for index, (start, end) in enumerate(spans):
        stop = before_window(index, start, end) if before_window is not None else None
        if stop:
            log.warning("eyes stopped before window %d/%d: %s", index + 1, len(spans), stop)
            if on_partial is not None:
                on_partial(index, len(spans), stop)
            break
        log.info(
            "eyes window %d/%d of %.0fs: %.0f-%.0fs",
            index + 1,
            len(spans),
            duration_seconds,
            start,
            end,
        )
        result = analyze_window(
            api_key, uri, start, end, system, prompts["eyesUser"], schema
        )
        merged.extend(result.shots)
        total.add(result.usage)
        if after_window is not None:
            after_window(result.usage)
        log.info(
            "eyes window %d/%d: %d shots, %.1fs-%.1fs, %d tokens",
            index + 1,
            len(spans),
            len(result.shots),
            result.shots[0]["start"],
            result.shots[-1]["end"],
            result.usage.total_tokens,
        )

    merged.sort(key=lambda shot: shot["start"])
    return merged, total
