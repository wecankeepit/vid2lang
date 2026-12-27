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
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .bloomwinnow_video import CHANNEL_WEB
from .log import get
from .render import load_prompts, load_schema
from .router import OVER_CAP_STOPPED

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


class EyesSeatsDeclined(RuntimeError):
    """A window the paid leg is closed to, and no seat would answer.

    Raised only by a **seats-only** ask (see `analyze_window`), which is made when the monthly
    cap leaves no room for the paid leg. It is the signal to stop the run partial, and it is
    never a reason to pay: nothing in a seats-only window may fall through to the direct path.
    """


class EyesHeld(RuntimeError):
    """bloomwinnow refused the ask on spend, so the work is held rather than failed.

    `over_cap` and `month_cap` are bloomwinnow's own decisions and nothing was sent to Google.
    They are not failures: the cap is a ceiling that a later run, a smaller window or a new
    month moves. Failing the run would lose a report for a reason that will not be true
    tomorrow.
    """

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(detail or reason)
        self.reason = reason


class EyesError(RuntimeError):
    def __init__(self, message: str, kind: str = "internal") -> None:
        super().__init__(message)
        self.kind = kind


class EyesOverCapStopped(EyesError):
    """A paid window bloomwinnow cancelled partway for running past its budget.

    **Billed and partial.** Unlike `EyesHeld` (refused before Google saw anything, nothing
    spent) the part that ran was paid for, and the job reports it. `usage` is that, folded the
    same way as a finished window's, so `run` can hand it to the ledger before the window is
    failed -- the cap must see money that bought nothing. The partial answer is not used.

    An `EyesError` so that nothing treats it as plumbing: `gateway_fallback_reason` reads
    only a `BloomwinnowVideoError`, so the direct Gemini path -- a second payment for the same
    window -- is never taken from here.
    """

    def __init__(self, message: str, usage: Usage, billed_usd: float | None = None) -> None:
        super().__init__(message, "internal")
        self.usage = usage
        #: The job's own `costUsd`, kept beside the token-derived figure so a gap between the two
        #: can be seen rather than silently under-counted.
        self.billed_usd = billed_usd
        #: **Always true, and not a flag to be computed away.** bloomwinnow takes this window's
        #: `costUsd` from the last usage it saw before cancelling, and says the real bill may be
        #: higher: what we record is a floor. A window that finished has a final figure; this
        #: one never does.
        self.bill_uncertain = True


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    #: Dollars the tokens above do not explain, added to `cost_usd`. Zero for every window that
    #: finished. Set only when the gateway reports a bill larger than the usage it reported for
    #: the same job (a cancelled window's `costUsd` is "taken from the last usage seen", and the
    #: usage may be absent), so the ledger charges the bigger of the two rather than the one we
    #: happen to be able to price.
    extra_cost_usd: float = 0.0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.total_tokens += other.total_tokens
        self.extra_cost_usd += other.extra_cost_usd

    @property
    def token_cost_usd(self) -> float:
        # Tool-use tokens are where an agentic run's cost actually lands, and they bill as
        # input. Thinking tokens bill as output.
        return (
            self.input_tokens * USD_PER_MILLION_INPUT + self.output_tokens * USD_PER_MILLION_OUTPUT
        ) / 1_000_000

    @property
    def cost_usd(self) -> float:
        return self.token_cost_usd + self.extra_cost_usd


@dataclass
class WindowResult:
    shots: list[dict[str, Any]]
    usage: Usage
    started_at: float
    ended_at: float
    #: Set when the gateway could not pay Google and this window took the direct path. Carried
    #: on the result rather than logged, so the task that owns the run can record it where a
    #: person will see it: a lapsed key share that only shows up in Cloud Logging is a feature
    #: that is on, doing nothing, and saying nothing.
    gateway_fallback: str | None = None

    # --- what the window was made from (§15.20 "Video as contact sheets") -----------------
    #: `saw`, `way`, the rate actually used and whether the seat had the sound.
    #:
    #: Recorded so a report can say what it was made from, which stopped being obvious when a
    #: video ask became something a seat might answer from a **contact sheet of stills at
    #: about 1 frame a second** rather than by watching the video. Two readings of an eyes
    #: window are not interchangeable: "no movement between 70 s and 100 s" from agentic video
    #: and from ten tiled JPEGs are different claims, and only these fields distinguish them.
    #:
    #: All None today, because production eyes asks the paid channel and nothing here sends a
    #: channel list yet. Whether it should is an open question, not an oversight: `processing:
    #: agentic` is **ignored** on a subscription seat, so an eyes window there would be stills
    #: at 1 fps, which is not what an eyes window measures.
    saw: str | None = None
    way: str | None = None
    fps: float | None = None
    heard: bool | None = None
    #: Whether the seat searched the web while answering this window. **None is not False** --
    #: see `VideoJob.searched`. A video ask sends `acceptSiteSearch: true` and the prompt tells
    #: the seat to answer only from the file, so a motion claim from a seat that went looking at
    #: the web is not the same claim as one made from the frames, and a report must say which.
    searched: bool | None = None
    #: Where the clip the seat actually saw began, from `offsetSeconds`, and how many entries
    #: had to be clipped or dropped to keep them inside the window.
    #:
    #: §15.20 cuts on a keyframe, so "the window from 70 s" can hand the seat a clip starting
    #: at 68 s. **Provenance only.** It was once the base for converting times, on the
    #: assumption that a seat counts its span from the clip's first frame; three antigravity
    #: answers on 2026-12-18 counted from the asked start instead, so every time was converted
    #: a keyframe early. See `answer_origin`.
    #:
    clip_offset: float | None = None
    clipped: int = 0
    dropped_outside: int = 0
    #: Which model answered this window, and on which surface -- from the seat's own report,
    #: never from the model the ask named.
    #:
    #: A window can be answered by a different model from the one before it: the switch is
    #: re-read per window, and the program's default can change under us between windows
    #: without anything in vid2lang changing. So this is per window and not per job.
    #:
    #: `None` means the answer did not say, which is not the same as "the model we asked for".
    #: Writing the asked model here would be a claim on no evidence -- antigravity's catalog
    #: holds Claude models as well as Gemini ones.
    model: str | None = None
    model_surface: str | None = None
    #: Whether the program chose the model itself. `None` is "did not say", not `False`.
    model_is_default: bool | None = None
    #: Which channel answered THIS window, from the job's `answeredBy`. Not the channel
    #: offered: `channel` in `made_from` says that, and the two differ exactly when it matters.
    answered_by: str | None = None
    #: How many transcript lines this window was GIVEN. **Three answers, not two:**
    #:
    #: - `None` -- none was sent at all. The paid route, which gets no transcript.
    #: - `0` -- an empty one was sent: the video has no speech, or no transcript yet.
    #: - the field absent -- not recorded, which is every window written before 2026-12-16.
    #:
    #: `None` and absent both render no clause, and only `0` says "no words for this stretch",
    #: so the renderer never has to tell a stored null from a missing key.
    #:
    #: I collapsed `None` into `0` for one commit, on the claim that the difference could not
    #: survive storage. **That was wrong**: Firestore keeps an explicitly stored null as a
    #: present key with a null value, and only `.get()` flattens the two -- checked against a
    #: real run document (`reportRouteWhy` is a stored null and its key is present). So the
    #: three-way split is recordable, and it says more than the two-way one.
    #:
    #: It travels on the result because `made_from` is built in `run`, which cannot see the
    #: ask's locals.
    transcript_lines_sent: int | None = None
    #: Whether this window cost nothing, by `bloomwinnow_video.answered_free`'s three tests.
    #: Per window because a run is not homogeneous -- a seat can take the first windows and
    #: the paid call the rest -- so a run-level flag would be wrong for part of it.
    answered_free: bool = False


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


#: How far past its estimate an agentic window is allowed to run before bloomwinnow stops it:
#: `VIDEO_AGENTIC_OVERRUN` on their side. A paid `processing: "agentic"` ask is *budgeted* at this
#: multiple of its estimate, and the budget -- not the estimate -- is what `capUsd`, the month's
#: cap and the key's daily cap are checked against. So the cap we send has to be at least this
#: multiple, or the ask is refused `over_cap` at $0 and there is no paid leg at all.
#:
#: Measured against: agentic billed 1.12x and 2.75x its flat $0.35 estimate on two 60 s clips.
AGENTIC_OVERRUN = 3.0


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
    from .bloomwinnow_video import MAX_CAP_USD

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
    gateway: Any = None,
    channel: list[str] | None = None,
    transcript: dict[str, Any] | None = None,
    uri_key: str | None = None,
    seats_only: bool = False,
) -> WindowResult:
    """One window, normalized to seconds from the start of the video.

    ``seats_only`` closes the paid leg: the ask goes to `["web"]` alone, carries no
    `resolution` or `processing` (a web-only ask refuses both), and **cannot fall back to the
    direct path**, which is the paid call. Anything short of a seat's answer raises
    `EyesSeatsDeclined`. Used when the monthly cap has no room for this window's cap but a seat
    might answer it for nothing -- stopping the run there would waste a free window.
    """
    if seats_only:
        if gateway is None:
            raise EyesSeatsDeclined("no gateway to ask a seat through")
        try:
            return _analyze_window_via_gateway(
                gateway,
                uri,
                start,
                end,
                system_instruction,
                user_template,
                schema,
                channel,
                transcript,
                uri_key,
                seats_only=True,
            )
        except EyesError as error:
            #: A cancelled window was billed: its usage has to reach the ledger, so it is
            #: not "no seat answered".
            if error.kind == "content_blocked" or isinstance(error, EyesOverCapStopped):
                raise
            raise EyesSeatsDeclined(str(error)[:300]) from error
        except Exception as error:  # noqa: BLE001 - bounded by the isinstance check below
            #: A refusal, a held ask, a seat that was out: all mean "no seat answered", and
            #: none of them may become a paid call. Anything that is not the gateway's own
            #: failure (a TypeError in this module, say) is a bug and must not be dressed up as
            #: a budget stop.
            from .router import RouterError

            if isinstance(error, EyesHeld | RouterError):
                raise EyesSeatsDeclined(str(error)[:300]) from error
            raise
    fell_back: str | None = None
    if gateway is not None:
        from .router import gateway_fallback_reason, scrub_gateway_ids

        try:
            return _analyze_window_via_gateway(
                gateway,
                uri,
                start,
                end,
                system_instruction,
                user_template,
                schema,
                channel,
                transcript,
                #: Passed through, not re-derived. The request id is built in there and must
                #: not come from the signed URL -- see the comment on the `ask` below.
                uri_key,
            )
        except Exception as error:  # noqa: BLE001 - re-raised below unless it is plumbing
            # The gateway could not pay Google, so this window pays Google itself, below.
            # Falling *through* rather than returning from a handler: the direct path is the
            # rest of this function, and a copy of it in a handler would be two
            # implementations of one analysis. A content refusal, a ceiling and a 503 all
            # still leave here untouched.
            reason = gateway_fallback_reason(error)
            if reason is None:
                raise
            log.warning(
                "bloomwinnow could not pay Google for eyes (%s); using the direct path: %s",
                reason,
                scrub_gateway_ids(str(error))[:300],
            )
            fell_back = reason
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
    result = _shots_from(text, start, end, _usage(interaction))
    # `_shots_from` is shared with the gateway path and knows nothing about either; the
    # fallback is recorded here, where it is known.
    return replace(result, gateway_fallback=fell_back) if fell_back else result


def answer_origin(start: float, way: str | None) -> float:
    """The second of the video that a relative 0 in a window's answer means, by route.

    **Always the asked `start`, and each route is a separate claim with its own evidence.** An
    earlier rule took the earlier of the clip's real start and the asked start, on the argument
    that a seat shown a clip beginning at 68 s would count its span from 68. That was an
    assumption about our own wording and it was wrong where it was measured (2026-12-18,
    antigravity, three answers, $0):

    - **file way:** a clip the gateway cut from 0 for an ask of 4-22 s: a bar that appears at
      8 s and goes at 14 s was timed 4 and 10 (asked start 4), not 8 and 14; the 2-22 s sound
      ask timed two tones at 1-3 and 13-14 for tones at 3-5 and 15-16. And Chaplin 70-100 s on a
      clip that began at 68.68: the model's last shot ends at 30, which is 100.0 from the asked
      start and 98.68 from the clip's, the "lost last 1.3 s" every seat window showed.
    - **frames way:** the sheets are cut with an accurate seek at the asked time and the prompt
      says the same span, so tile 0 is the asked start. The one stored frames answer (Chaplin,
      2026-12-16) ran 0-30 for 70-100.
    - **paid / direct (`way` is None):** no clip is cut; Gemini is told the window by the
      prompt alone, so relative to the span, as it was before.

    Only antigravity has been measured on the file way. A seat that counted from the clip would
    produce an answer wholly shifted early, which no guard here can see; that is what the
    "absolute video times" refusal in `_shots_from` and a measurement per new seat are for.
    """
    return start


def _shots_from(
    text: str,
    start: float,
    end: float,
    usage: Usage,
    clip_start: float | None = None,
    way: str | None = None,
) -> WindowResult:
    """The window's shots, validated.

    Lifted out so the Gemini path and the bloomwinnow path are checked by the same code. The
    gateway's own schema check is a loose subset with no retry, so this is the validation that
    matters — and it is the same one that already stood behind Gemini's stricter
    `response_format`. Shot times arrive relative to the window and leave absolute.
    """
    try:
        parsed = json.loads(_clean(text))
    except json.JSONDecodeError as error:
        raise EyesError(
            f"the model returned text that is not JSON: {_clean(text)[:200]}", "invalid_output"
        ) from error

    raw = parsed.get("shots") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        raise EyesError("the model returned no shots list", "invalid_output")

    #: What a relative 0 in the answer means: see `answer_origin`. `clip_start` is where the
    #: clip a seat was shown really began, kept as provenance and **not used as the base**.
    base = answer_origin(start, way)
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
        clip_offset=clip_start,
        clipped=clipped,
        dropped_outside=dropped,
    )


def _usage_of(job: Any) -> Usage:
    """A gateway job's usage, folded the way a window is priced.

    The same folding as `_usage` for the Gemini shape, and for the same reason: an agentic
    run's cost lands in tool-use tokens, which bill as input, and thinking tokens bill as
    output. Keeping them in their own fields would under-report the cost of exactly the arm
    whose cost is hardest to predict. One function so a cancelled window and a finished one
    cannot be folded differently.
    """
    usage = job.usage if isinstance(job.usage, dict) else {}
    return Usage(
        input_tokens=int(usage.get("inputTokens") or 0) + int(usage.get("toolUseTokens") or 0),
        output_tokens=int(usage.get("outputTokens") or 0) + int(usage.get("thoughtTokens") or 0),
        total_tokens=int(usage.get("totalTokens") or 0),
    )


def _analyze_window_via_gateway(
    gateway: Any,
    uri: str,
    start: float,
    end: float,
    system_instruction: str,
    user_template: str,
    schema: dict[str, Any],
    channel: list[str] | None = None,
    transcript: dict[str, Any] | None = None,
    uri_key: str | None = None,
    seats_only: bool = False,
) -> WindowResult:
    """One window through bloomwinnow (§15.20), agentic, with a declared window.

    With ``seats_only`` the ask is `["web"]` and plain: no `resolution`, no `processing`,
    which a web-only ask refuses, and a request id of its own so it cannot rejoin a paid job
    for the same window.

    **The window is declared and also named in the prompt.** `start`/`end` reach the estimate
    and both caps and are never sent to Google, so the prompt still has to say which seconds
    it is about — which `user_template` already does. Sending no window is not refused: the
    minutes would come from the counted tokens, err long, and a long video would be refused by
    the $15 cap for what looks like a spend problem and is a missing field.

    There is no system instruction on a video ask, so it joins the prompt. The create is never
    retried; only the read repeats.
    """
    from . import router as r
    from .bloomwinnow import request_id
    from .bloomwinnow_video import model_claim

    router = r.as_router(gateway, "video")
    cap = window_cap_usd(start, end)

    #: **Held in a local so what we sent can be recorded, not just sent.** `made_from` said
    #: the way, the rate, the seat and the model, but never whether this window was given the
    #: transcript -- so the surfacing rule "say what we sent" could not be rendered from stored
    #: data, and every window would have had to claim "no transcript", which is false for the
    #: ones that had one.
    if seats_only:
        channel = [CHANNEL_WEB]
    sent_lines = r.transcript_lines(transcript, start, end) if channel else None
    placement, spend = r.from_channels(channel, cap)
    job = router.ask(
        r.Ask(
            prompt=f"{system_instruction}\n\n{_fill(user_template, start, end)}",
            #: `best` is the model eyes has always named (`MODEL`); a test pins the two.
            need=r.Need(
                level=r.LEVEL_BEST,
                modalities_in=(r.MODALITY_TEXT, r.MODALITY_VIDEO),
                modality_out=r.OUT_JSON,
                #: A shot's time is read to the second. Only bloomwinnow's general ask reads
                #: this (it picks the way and the rate from it); the old fields ignore it.
                time=r.Time(precision_s=1.0, frame_exact=r.FRAME_EXACT_PREFERRED),
            ),
            spend=spend,
            media=(
                r.Media(kind=r.MODALITY_VIDEO, url=uri, start_s=start, end_s=end,
                        transcript=sent_lines)
                if seats_only
                else r.Media(
                    kind=r.MODALITY_VIDEO,
                    url=uri,
                    start_s=start,
                    end_s=end,
                    resolution="low",
                    processing="agentic",
                    transcript=sent_lines,
                )
            ),
            #: **Never the signed URL.** `request_id` joins its parts and truncates at 128
            #: characters; a real V4 signed link is ~850, so the window bounds and the model
            #: fell off the end entirely and *every window of a run produced the same id*. A
            #: repeat id rejoins its first job by contract, so windows 2..N would each have
            #: been handed window 1's answer -- a shot list repeating the opening window for
            #: the whole video, with nothing raised. Measured at 850 characters and 1 distinct
            #: id across 4 windows before this argument existed.
            #:
            #: It also has to be stable across re-signings, now that the URL is re-minted per
            #: window below: an id derived from the signature would change on every mint and
            #: turn one window's retry into a second paid job.
            request_id=request_id(
                "eyes",
                uri_key or uri,
                int(start),
                int(end),
                MODEL,
                *(["seats"] if seats_only else []),
            ),
            output_schema=schema,
            #: `["web","api"]` when a subscription seat may take this window, else nothing.
            #: `resolution` and `processing: agentic` stay in the request: in a **list** they
            #: apply to the `api` leg and a web job names them in `ignored`. They would be
            #: refused outright on a `web`-only ask, which is why this never sends one.
            #:
            #: **This window's transcript lines, not the whole video's** (the media above).
            #: A window is 30-300 s of a video that can be half an hour, and sending the lot
            #: would spend the transcript budget on speech from somewhere else and trim away
            #: the part that matters -- `transcript_lines` trims from the end. Sent even now
            #: that antigravity hears: it costs nothing, and it gives the seat vid2lang's own
            #: checked words instead of its hearing. Sending nothing is not neutral -- the
            #: prompt then tells the seat there is no sound and not to guess, which is how a
            #: window of a talking video came back described from pictures alone. `[]` for a
            #: video with no transcript yet or no speech, which is a legitimate answer and is
            #: what makes `heard` false downstream rather than an error.
            placement=placement,
        )
    )
    # Reads repeat; the create never does — and they stop. This loop had no deadline at all,
    # and the worker has no platform timeout to end one for it: a job that never reported
    # itself finished would have been polled for good, with the task's heartbeat keeping
    # `release_stale` away from it. §15.20's own job limit is 45 minutes.
    deadline = time.monotonic() + r.POLL_DEADLINE_SECONDS
    while not job.finished and job.handle and time.monotonic() < deadline:
        job = router.read(job, 45)

    # Read before the unfinished and no-answer cases on purpose. Written while §15.20 was
    # silent on what `finished` is for a refused job, so the behaviour would be the same
    # whichever way bloomwinnow answered; `0bc3304` has since answered that it is true for every
    # end state, so the loop above does end on a refusal. Kept because `status` is what carries
    # the outcome: reading `finished` as "answered" reports a refusal as "returned no output",
    # which is the bug `finish_gateway_job` had.
    #: **Before every refusal branch, and before `answer` is looked at.** A cancelled window may
    #: carry a partial answer, which is not to be used; and it is not a refusal in the sense
    #: that matters here, because it was billed.
    if job.reason == r.OVER_CAP_STOPPED:
        stopped_usage = _usage_of(job)
        tokens_usd = stopped_usage.token_cost_usd
        reported_usd = job.cost_usd or 0.0
        #: **The larger of the two, not the tokens alone.** Their `costUsd` comes from the last
        #: usage they saw and may exceed (or, with no usage reported, be the only trace of) what
        #: the tokens price to; recording only the tokens under-counts exactly the window the
        #: month's cap most needs to see. Both are floors, so the bigger is the better floor.
        stopped_usage.extra_cost_usd = max(0.0, reported_usd - tokens_usd)
        if abs(reported_usd - tokens_usd) > 0.001:
            log.warning(
                "over_cap_stopped window: the job reports $%.4f and its usage prices to $%.4f; "
                "recording the larger, which is still a floor",
                reported_usd,
                tokens_usd,
            )
        raise EyesOverCapStopped(
            f"bloomwinnow stopped the window past its budget ({job.reason}): billed at least "
            f"${stopped_usage.cost_usd:.4f}",
            stopped_usage,
            job.cost_usd,
        )

    if job.declined:
        plumbing = r.plumbing_reason(job.reason)
        if plumbing:
            raise r.RouterError(
                f"bloomwinnow refused the window: {plumbing}", reason=plumbing
            )

    if job.refusal_kind:
        blocked = job.refusal_kind in r.CONTENT_REFUSALS
        detail = f" {job.refusal_detail}" if job.refusal_detail else ""
        raise EyesError(
            f"bloomwinnow refused the window: {job.refusal_kind}{detail}",
            "content_blocked" if blocked else "internal",
        )
    if job.declined:
        reason = job.reason or "no reason"
        if r.is_held_reason(reason):
            raise EyesHeld(reason, f"bloomwinnow refused the ask on spend: {reason}")
        raise EyesError(f"bloomwinnow refused the ask: {reason}", "internal")
    if not job.answer:
        raise EyesError(
            f"the gateway returned no output ({job.error or job.backend_status})",
            "invalid_output",
        )

    #: Follows `answeredBy`, never the request. A web answer reports `costUsd: 0` and carries
    #: usage only if the seat reports it -- "and a chat site does not" -- so printing those as
    #: measurements would describe a paid call that did not happen. `made_from` is what a
    #: reader needs instead: which way answered, at what rate, and whether it had the sound.
    log.info(
        "eyes window through bloomwinnow: answeredBy=%s made_from=%s cost=%s overCap=%s "
        "basis=%s ratio(ours)=%s ratio(theirs)=%s payment=%s",
        job.answered_by.channel or "api",
        f"{job.saw or 'video'}/{job.way or 'file'} fps={job.fps} heard={job.heard}",
        job.cost_usd,
        job.over_cap,
        job.measured.get("basis") if job.measured else None,
        job.input_token_ratio,
        # In words rather than as a bare None, so an absent field does not read as a gateway
        # that stopped reporting — but without naming a commit, because the field is contractual
        # now and "absent" should mean only "this job did not carry one". Compare it within a
        # single `measured.basis`: no per-mode figure is published to compare across.
        job.ratio if job.ratio is not None else "absent",
        job.payment or None,
    )

    #: Attached with `replace` rather than passed into `_shots_from`, because that helper is
    #: shared with the direct Gemini path below, and giving it gateway-only fields would make
    #: the direct path look as though it had reported them. The same trap as
    #: `gateway_fallback`, which was first written into the wrong `return` for this reason.
    #: `offsetSeconds` only when the gateway says it is exact. An inexact offset is a rounded
    #: figure, and basing every timestamp in the window on a rounded number would move them all
    #: by an unknown amount -- worse than basing them on the requested start, which is at least
    #: wrong by a bounded, knowable keyframe interval.
    clip_start = job.offset_seconds if job.offset_exact and job.offset_seconds is not None else None
    result = _shots_from(
        job.answer,
        start,
        end,
        _usage_of(job),
        clip_start,
        job.way,
    )
    claim = model_claim(job.route, job.seat, MODEL)
    return replace(
        result,
        answered_by=job.answered_by.channel,
        transcript_lines_sent=len(sent_lines) if sent_lines is not None else None,
        answered_free=job.free,
        saw=job.saw,
        way=job.way,
        fps=job.fps,
        heard=job.heard,
        searched=job.searched,
        model=claim["model"],
        model_surface=claim["modelSurface"],
        model_is_default=claim["modelIsDefault"],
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
    uri: str | Callable[[], str],
    duration_seconds: float,
    report_language: str | None = None,
    gateway: Any = None,
    on_gateway_fallback: Callable[[str], None] | None = None,
    channel: list[str] | Callable[[], list[str] | None] | None = None,
    on_made_from: Callable[[list[dict[str, Any]]], None] | None = None,
    transcript: dict[str, Any] | None = None,
    #: **Last on purpose.** Put between `duration_seconds` and `report_language`, it would
    #: have silently swallowed the positional report language that every caller passes.
    uri_key: str | None = None,
    #: The ledger's three hooks, all optional, all keyword-only after `uri_key` for the same
    #: reason `uri_key` is last. Without them `run` behaves exactly as it did.
    #:
    #: `before_window(index, start, end)` returns a reason to STOP, or None to go on. It runs
    #: before every window, because a check made once at the start cannot see what the
    #: windows have since billed -- an agentic window can bill 2.75x its estimate.
    before_window: Callable[[int, float, float], str | None] | None = None,
    #: `after_window(total, paid)` is given each window's own usage the moment it lands, so the
    #: caller can write it down then. Written at the end of the run instead, a run that failed
    #: on window 5 of 9 had billed four windows that appeared nowhere.
    after_window: Callable[[Usage, Usage], None] | None = None,
    #: `on_partial(done, planned, reason)`, called once when `before_window` stopped the run.
    on_partial: Callable[[int, int, str], None] | None = None,
) -> tuple[list[dict[str, Any]], Usage, Usage]:
    """Every window of the video, merged into one continuous list.

    ``channel`` may be a **callable**, re-read once per window rather than once per run. A
    switch that cannot stop a job already running is not a kill switch: eyes used to read
    `videoSub` once, before the first window, so a job past that read kept offering windows to
    seats for its whole life no matter what the switch said. A 1800 s video is six windows and
    several minutes of that.

    ``on_gateway_fallback`` is called at most once, with the reason, the first time a window
    could not go through the gateway and took the direct path instead. A callback rather than a
    third element in the return: the caller is the only thing that knows where a run document
    is, and every other caller of this function — the tests included — wants the pair it
    already returns.
    """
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
    #: One entry per window, so a report can say what each claim about motion was made
    #: from. Per window rather than per run because a run is not guaranteed to be
    #: homogeneous: a seat can take the first windows and fall over to the paid call for
    #: the rest, and a single label for the run would then be wrong for part of it.
    made_from: list[dict[str, Any]] = []
    total = Usage()
    paid = Usage()
    for index, (start, end) in enumerate(spans):
        #: Re-read per window. The callable is the caller's -- it is the only thing that knows
        #: whether this job even has a file to offer -- and it must not raise: a switch read
        #: that fails has to leave the window somewhere safe, not end the run.
        #:
        #: Read BEFORE the budget check, which needs to know whether a seat is on offer.
        window_channel = channel() if callable(channel) else channel
        #: **A refusal closes the paid leg; it does not end the run.** The check reserves this
        #: window's cap whatever answers it, so with less than a window's cap of room left it
        #: refuses even a window a seat would answer for nothing. Stopping there wastes free
        #: windows. So when a seat is on offer the window is asked of the seat alone, and the run
        #: stops only if no seat can answer -- which is the one thing the paid leg was for.
        stop = before_window(index, start, end) if before_window is not None else None
        seats_only = False
        if stop:
            if gateway is not None and window_channel and CHANNEL_WEB in window_channel:
                seats_only = True
                log.warning(
                    "eyes window %d/%d: the paid leg is closed (%s) -- asking a seat alone",
                    index + 1,
                    len(spans),
                    stop,
                )
            else:
                log.warning(
                    "eyes stopped before window %d/%d: %s", index + 1, len(spans), stop
                )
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
        #: Re-minted per window, for the same reason `channel` is re-read per window.
        #:
        #: One signature used to cover a whole run. A signed link is minted for 6 h and
        #: cannot be extended once issued, while a window may poll for up to
        #: `POLL_DEADLINE_SECONDS` (3000 s) and windows run one after another -- so only 7
        #: windows can reach their deadline inside one signature, and **56 of 240 production
        #: videos are longer than 7 windows** (the longest is 30, which at the deadline is 25
        #: hours against a 6-hour link). A lapsed signature does not fail, it *pays*: the
        #: fetch reads as `refused`/`bad_file`, and a refusal goes on to the next channel,
        #: which on `["web","api"]` is the paid call this route exists to avoid.
        #:
        #: Re-signing costs nothing and needs no network, so the per-window mint removes the
        #: expiry window entirely rather than trading it for a longer-lived link to private
        #: media -- which is the other thing this project does not want.
        window_uri = uri() if callable(uri) else uri
        try:
            result = analyze_window(
                api_key,
                window_uri,
                start,
                end,
                system,
                prompts["eyesUser"],
                schema,
                gateway=gateway,
                channel=window_channel,
                #: Stable across re-mints, so one window's repeat rejoins its own job.
                uri_key=uri_key,
                #: The whole transcript; `analyze_window` takes this window's slice from it.
                transcript=transcript,
                **({"seats_only": True} if seats_only else {}),
            )
        except EyesOverCapStopped as stopped:
            #: Billed and partial: write what ran, then fail the window. The partial answer is
            #: not merged -- half a window's shots would read as a complete description.
            #: Recorded before the raise because the ledger is the only thing that tells the
            #: month's cap about it; a failed run that hid its spend is the bug the per-window
            #: ledger exists to prevent.
            total.add(stopped.usage)
            paid.add(stopped.usage)
            if after_window is not None:
                after_window(stopped.usage, stopped.usage)
            #: The windows so far, and this one marked as what it is. Written on the failure
            #: path because the run document is where a person looks for what a failed run
            #: spent, and `billUncertain` is the one thing the figure alone cannot say.
            if on_made_from is not None:
                try:
                    on_made_from(
                        [
                            *made_from,
                            {
                                "start": start,
                                "end": end,
                                "stopped": OVER_CAP_STOPPED,
                                "billUncertain": stopped.bill_uncertain,
                                "billedUsd": round(stopped.usage.cost_usd, 6),
                                "channel": list(window_channel) if window_channel else None,
                                "seatsOnly": seats_only,
                            },
                        ]
                    )
                except Exception:  # noqa: BLE001 - the original failure is the one to raise
                    log.warning("could not record the stopped window's provenance", exc_info=True)
            log.error(
                "eyes window %d/%d was stopped past its budget and billed $%.4f; failing the run",
                index + 1,
                len(spans),
                stopped.billed_usd if stopped.billed_usd is not None else stopped.usage.cost_usd,
            )
            raise
        except EyesSeatsDeclined as declined:
            #: The paid leg was closed and no seat answered. The cap is what closed it, so the
            #: cap is what the run says stopped it.
            log.warning(
                "eyes stopped at window %d/%d: no seat answered and the paid leg is closed: %s",
                index + 1,
                len(spans),
                declined,
            )
            if on_partial is not None:
                on_partial(index, len(spans), stop or str(declined))
            break
        made_from.append(
            {
                "start": start,
                "end": end,
                #: `None` on every window that went to the paid call, which is every
                #: window today. Absent is not "video": it means the job said nothing,
                #: and a reader must not take silence for a watched video.
                "saw": result.saw,
                "way": result.way,
                "fps": result.fps,
                "heard": result.heard,
                #: **How many transcript lines this window was given.** `None` when none were
                #: sent at all (the paid route, which gets no transcript), `0` for a video
                #: with no transcript yet or no speech -- a real and different answer. Never
                #: read `heard` for this: it is bloomwinnow's published capability, not what
                #: we sent, and the two have already been confused once.
                "transcriptLines": result.transcript_lines_sent,
                "searched": result.searched,
                #: What the seat actually saw, when that was not what we asked for. §15.20
                #: cuts on a keyframe, so a clip can begin before the window; these three say
                #: how early, and what had to be clipped or dropped to keep the entries inside
                #: the seconds somebody actually asked about.
                "clipOffset": result.clip_offset,
                "clipped": result.clipped,
                "droppedOutside": result.dropped_outside,
                #: What this window was OFFERED, which is not what answered it -- `answeredBy`
                #: and `saw` say that. Recorded per window because the switch is re-read per
                #: window, so a run really can be half `["web","api"]` and half `["api"]`, and
                #: a job-level flag would be wrong for part of it.
                "channel": list(window_channel) if window_channel else None,
                #: Which model answered, from the seat's own report. See `model_claim`: the
                #: model the ask named is only ever right for the paid route, and vid2lang
                #: recorded it unconditionally until 2026-12-16.
                "model": result.model,
                "modelSurface": result.model_surface,
                "modelIsDefault": result.model_is_default,
                #: What ANSWERED, beside the `channel` that was offered above.
                "answeredBy": result.answered_by,
                "answeredFree": result.answered_free,
                #: True when the paid leg was closed by the monthly cap and a seat was asked
                #: alone. Present on every window so a reader never has to infer it.
                "seatsOnly": seats_only,
                #: A finished window's bill is final. Written on every window so a reader never
                #: has to tell "not uncertain" from "not recorded"; `True` appears only on the
                #: window bloomwinnow cancelled, whose figure is a floor.
                "billUncertain": False,
            }
        )
        if result.gateway_fallback and on_gateway_fallback is not None:
            # Once per run, not once per window: the first window says the share has lapsed,
            # and the next twelve would only say it again.
            on_gateway_fallback(result.gateway_fallback)
            on_gateway_fallback = None
        merged.extend(result.shots)
        total.add(result.usage)
        #: **The paid half, kept apart as it accrues.**
        #:
        #: Eyes prices a window from its tokens, not from the job's `costUsd`, so a window a
        #: seat answered for nothing still produced a figure -- and the cap reads that figure.
        #: A program seat reports real token counts (proof job 2: 27,164 input tokens, $0.0166
        #: on the analysis), so this was not theoretical; a chat site reports none and came to
        #: zero by luck rather than by rule.
        #:
        #: Summed per window rather than decided per run, because a half-free run is a real
        #: shape and the cap should be charged for exactly the half that was paid.
        if not result.answered_free:
            paid.add(result.usage)
        if after_window is not None:
            after_window(result.usage, Usage() if result.answered_free else result.usage)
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
    if on_made_from is not None:
        on_made_from(made_from)
    #: Three, not two: the shots, everything the windows measured, and the part of it that was
    #: actually paid for. The caller charges the cap the third and reports the second, which
    #: is the only way a half-free run is charged for exactly its paid half.
    return merged, total, paid
