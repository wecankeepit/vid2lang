"""The worker's client for bloomwinnow's video asks (§15.20).

Separate from `bloomwinnow.py` for the same reason as on the TypeScript side: a text ask is
free and rationed by runs a day, while a video ask spends real money on Google's own API and
is rationed by a per-ask cap and a monthly one. Sharing a module invites sharing a code path,
and the spend rules are precisely what must not be shared by accident.

The worker needs only the agentic half — eyes stays here — but the client is written to the
whole contract so the static path does not have to be invented twice.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .log import get
from .router import (  # noqa: F401 - re-exported: these names have always lived here
    HELD_REASONS,
    OVER_CAP_STOPPED,
    PLUMBING_CODE,
    PLUMBING_REASONS,
    POLL_DEADLINE_SECONDS,
    TRANSCRIPT_MAX_BYTES,
    RouterError,
    gateway_fallback_reason,
    is_held_reason,
    plumbing_reason,
    scrub_gateway_ids,
    transcript_lines,
)

log = get("bloomwinnow.video")

BASE_URL = "https://bloomwinnow.web.app/v1"
MAX_WAIT_SECONDS = 45

#: The per-ask ceiling the contract enforces. Ours must never ask for more.
MAX_CAP_USD = 15.0

#: Every basis a measurement may carry. `a3bb538` renamed one and added another, so this has
#: already changed once: an unrecognised basis is a hard error, never a default.
BASES = ("static", "agentic-calibrated", "count")


class BloomwinnowVideoError(RouterError):
    """A failure the caller can read, from bloomwinnow's video and audio asks.

    A `RouterError` (see there for what `code`, `reason` and the refusal fields carry), so a
    caller written against the router catches it without knowing which backend raised it.
    §15.20 (0bc3304) says to key on the code, and gives one code three wordings: no Google key
    at all ("add your Google AI key ..."), a shared key that cannot be opened (the live
    refusal of 2026-12-15, "no sealed copy of account google-... from onebrowser") and the
    vid2lang entry not being offered. A rule written against any one of those misses the
    other two.
    """


@dataclass
class Measurement:
    tokens: int
    estimated_cost_usd: float
    basis: str
    static_estimated_cost_usd: float | None = None
    agentic_minutes: float | None = None


@dataclass
class VideoJob:
    status: str = "unknown"
    finished: bool = False
    video_id: str | None = None
    answer: str | None = None
    schema_ok: bool | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = None
    over_cap: bool | None = None
    measured: Measurement | None = None
    #: bloomwinnow's own ratio, billed / estimate. Not ours — see `input_token_ratio`.
    #:
    #: `costUsd` ÷ the measured estimate, per job. On the job read as of §15.20 at `5c8b4c8`.
    #:
    #: It was missing at first — only on bloomwinnow's own 90-day comparison record — which is
    #: why vid2lang's first real video job saw `null`, and which they called a gap rather than a
    #: design. **Still optional here**: a job answered before their deploy of that change carries
    #: none, and None must read as "this job did not carry one" rather than as a ratio of zero,
    #: which would look like a free call.
    #:
    #: **Not comparable across processing modes.** Group by `measured.basis` before reading it;
    #: no per-mode figure is published to compare against, so the grouping is ours. On the first
    #: real video job their figure was 0.5888, agreeing with our own actual-over-estimate.
    ratio: float | None = None
    #: Which key paid, as the answer reports it: ``{"from": "sealed"|"store", "accountId"?,
    #: "fellBack"?}``. Parsed because it *is* in the contract's answer and we were dropping it:
    #: the first real video job's payment row had to be read out of the raw body by hand.
    payment: dict[str, Any] = field(default_factory=dict)
    refusal_kind: str | None = None
    refusal_detail: str | None = None
    reason: str | None = None
    retryable: bool | None = None
    error: str | None = None

    # --- the channel the job ran on (§15.20 "Video on the owner's subscriptions") ---------
    #: `"web"` or `"api"`, as the job reports its own channel. Not what we asked for.
    channel: str | None = None
    #: Which channel's answer this is, on a `done` job. **This, never the request, is what any
    #: statement about cost or frame rate must follow.** A web job is a subscription seat: it
    #: samples about one frame a second with no `fps` control, reports `costUsd: 0`, and
    #: carries `usage` only if the seat reports it — "and a chat site does not". Printing our
    #: requested fps, or reading that 0 as a measured cost, would describe a call that did not
    #: happen.
    answered_by: str | None = None
    #: True when the channel list moved on; `passed_over` says why, one entry per channel.
    fell_over: bool = False
    passed_over: list[dict[str, Any]] = field(default_factory=list)
    #: The seat that answered a web job: ``{surface, mode, model, level}``. A seat label is
    #: not a model id — see `gateway_model_label` on the text side for why that distinction
    #: is load-bearing rather than pedantic.
    seat: dict[str, Any] = field(default_factory=dict)
    #: `"file"` on this build. There is no `saw: "link"`: a YouTube link on `web` is passed
    #: over or refused, which is why this route exists only where a file already does.
    saw: str | None = None
    #: The request fields a web job ignored — `fps`, `resolution`, `processing`, `measure`.
    #: Present and non-empty is normal, not a fault.
    ignored: list[str] = field(default_factory=list)
    #: Where the clip really started, after a stream copy began at the keyframe at or before
    #: the asked start. **Provenance only** (§15.20): times in the answer are already the
    #: original video's, so nothing downstream adds this to anything.
    offset_seconds: float | None = None
    #: Whether `offsetSeconds` is the exact cut point or a rounded one, from `offsetExact`.
    #:
    #: Read because a consumer that adds `offsetSeconds` to a seat's times needs to know
    #: whether that offset is the real one. **None means we were told nothing**, which is not
    #: the same as False -- the usual rule. It was missing from this client entirely until the
    #: first answered turn, when it could not be reported and an absence in our read would have
    #: looked like an absence in bloomwinnow's answer.
    offset_exact: bool | None = None
    cut: list[dict[str, Any]] = field(default_factory=list)
    #: On `schemaOk: false` from a web job: `"json-invalid"` or `"prose"`, and the reply's
    #: first 2000 characters. **We never retry either on the paid channel** — see
    #: `schema_failure_is_final`.
    reply_shape: str | None = None
    raw_reply: str | None = None
    #: True when bloomwinnow's one repair request produced the answer.
    repaired: bool = False

    # --- contact sheets (§15.20 "Video as contact sheets") --------------------------------
    #: `"file"` or `"frames"`: which way a subscription seat answered by. Absent on an `api`
    #: answer. This is how the move from file to frames shows, since it is deliberately not a
    #: fallover.
    way: str | None = None
    #: The frame rate actually used for the sheets, which is **not** the rate we asked for —
    #: a video ask's `fps` is ignored on a subscription seat. The sheets target 1 frame a
    #: second and drop lower when a layout cannot hold them all. Anything printed about frame
    #: rate must come from here.
    fps: float | None = None
    #: How many frames went into the sheets, and how many sheets were sent.
    frames: int | None = None
    sheets: int | None = None
    #: Whether the seat had the sound. True when a hearing seat was given the file, or when a
    #: transcript line of ours fell inside the window. **False is not a fault** — it is the
    #: normal state for a seat that reads frames, and for a file seat that cannot hear. It is
    #: the field that says whether a report was made with any knowledge of speech at all.
    heard: bool | None = None
    #: Whether the seat ran a web search while answering, from `searched` on the job read.
    #:
    #: **`None` is not `False`.** True means a search is named in `seat.tools`; False means the
    #: seat reported tools and none of them was a search; **None means the seat reported no
    #: tools at all**, which is silence, not a denial. Collapsing None to False would assert
    #: "this seat did not search" about every seat that never says what it did -- the same
    #: mistake as reading an absent `saw` as "video".
    #:
    #: It matters because a video ask sends `acceptSiteSearch: true` and the prompt tells the
    #: seat to answer only from the file. This is how we find out whether it obeyed.
    searched: bool | None = None
    #: `seat.tools` verbatim, as given. Kept raw because `searched` is our reading of it, and a
    #: reading that turns out to be wrong should be checkable against what arrived.
    tools: list[Any] | None = None
    #: The seats a *placement* passed over, with reasons — distinct from `passed_over`, which
    #: is about channels and ways.
    placed_passed_over: list[dict[str, Any]] = field(default_factory=list)



#: The two channels this client asks for once `VIDEO_SUB` is on.
CHANNEL_WEB = "web"
CHANNEL_API = "api"
#: The subscription leg restricted to the program surfaces. A real request channel since
#: 2026-12-16; before that the contract refused it.
CHANNEL_CLI = "cli"
#: The channels that reach a subscription seat rather than the paid call.
SUBSCRIPTION_CHANNELS = (CHANNEL_WEB, CHANNEL_CLI)

#: The plans `avoid` names, by the owner's own names, plus the two ids the contract also reads.
#: Checked here so a typo is refused before anything is sent: an unknown name is refused by the
#: gateway too, but a name silently dropped on our side would run the very ask we meant to
#: avoid -- on this route that means a Google seat answering a proof that Google was avoided.
AVOID_PLANS = ("google", "openai", "opencode", "claude", "hermes", "anthropic", "nous")
ANSWERED_BY_CLI = "cli"

#: Which way a subscription seat answered by: it watched the file, or it read a contact sheet
#: of frames. Reported as `way` on a done subscription job, absent on an `api` answer. The
#: move between ways is deliberately **not** a fallover — see `route_of`.
WAY_FILE = "file"
WAY_FRAMES = "frames"

DIAGNOSTIC_MAX_CHARS = 2000

WEB_MAX_BYTES = 419_430_400
WEB_MAX_SECONDS = 3600


def _detail_text(detail: Any) -> str | None:
    """`refusal.detail` as text, whatever shape it arrived in.

    §15.20 gives it two shapes: a seat error carries words, and the mini's `file_refused`
    carries an object (`detail.kind`: type, size, count, fetch, hash or site). This was slicing
    whichever arrived, so an object refusal raised `TypeError: unhashable`-style failures from
    inside the parser -- a refusal reported as a crash, on the path whose whole job is to tell
    a caller why it was refused.
    """
    if detail is None:
        return None
    if isinstance(detail, str):
        return detail[:DIAGNOSTIC_MAX_CHARS] or None
    #: An object is kept as JSON rather than str(), so `kind` is readable by a caller and not
    #: just by a human squinting at a Python repr in a log line.
    try:
        return json.dumps(detail, separators=(",", ":"))[:DIAGNOSTIC_MAX_CHARS]
    except (TypeError, ValueError):
        return str(detail)[:DIAGNOSTIC_MAX_CHARS]



#: The routes an inference request can take, most preferred first. Mirrors `GatewayRoute` in
#: `packages/shared`; the comment is the link between them, as everywhere else in this worker.
#:
#: ``ROUTE_SUBSCRIPTION`` is step C and does not exist yet. It is named now so that the two
#: routes that do exist are already spelled as members of a list rather than as a boolean, and
#: so a ``gatewayFallback`` written today reads the same way after step C ships. Routes, not
#: providers: the paid API and the on-subscription seats are both bloomwinnow and they fail for
#: different reasons.
ROUTE_SUBSCRIPTION = "bloomwinnow-subscription"
ROUTE_API = "bloomwinnow-api"
ROUTE_DIRECT = "gemini-direct"

#: bloomwinnow's own account ids, which have no meaning to a reader of ours.
_ACCOUNT_ID = re.compile(r"\b(google|openai|anthropic)-[0-9a-f]{4,}\b", re.IGNORECASE)







def video_object(
    url: str,
    start: float | None = None,
    end: float | None = None,
    fps: float | None = None,
    resolution: str | None = None,
    processing: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """The `video` object, with our own invariants enforced before it is sent.

    These raise rather than letting the gateway decide, because its failure modes here are
    expensive or misleading. An agentic ask with **no window** is not refused: the minutes
    come from the counted tokens and err long, so a three-hour video estimates near $30.70
    and is refused by the $15 cap — a missing field that reads as a spend problem. And `fps`
    with agentic is refused outright, which is a 400 for every window.
    """
    kind = processing or "static"
    if kind == "agentic":
        if fps is not None:
            raise BloomwinnowVideoError("fps is refused with agentic processing")
        if start is None or end is None:
            raise BloomwinnowVideoError(
                "an agentic ask must declare its window: without one the estimate is taken "
                "from the counted tokens and errs long, and a long video is then refused"
            )
    out: dict[str, Any] = {"url": url}
    if start is not None:
        out["start"] = start
    if end is not None:
        out["end"] = end
    if kind == "static" and fps is not None:
        out["fps"] = fps
    if resolution:
        out["resolution"] = resolution
    if processing:
        out["processing"] = processing
    if model:
        out["model"] = model
    return out


def _basis(value: Any) -> str:
    if isinstance(value, str) and value in BASES:
        return value
    raise BloomwinnowVideoError(
        f"unknown measurement basis {value!r}; expected one of {', '.join(BASES)}"
    )


def _measurement(payload: dict[str, Any]) -> Measurement:
    tokens, cost = payload.get("tokens"), payload.get("estimatedCostUsd")
    if not isinstance(tokens, (int, float)) or not isinstance(cost, (int, float)):
        raise BloomwinnowVideoError("a measurement without tokens or a cost is not a measurement")
    static = payload.get("staticEstimatedCostUsd")
    minutes = payload.get("agenticMinutes")
    return Measurement(
        tokens=int(tokens),
        estimated_cost_usd=float(cost),
        basis=_basis(payload.get("basis")),
        static_estimated_cost_usd=float(static) if isinstance(static, (int, float)) else None,
        agentic_minutes=float(minutes) if isinstance(minutes, (int, float)) else None,
    )


def _job(payload: dict[str, Any]) -> VideoJob:
    refusal = payload.get("refusal") or {}
    measured = payload.get("measured")
    return VideoJob(
        status=str(payload.get("status") or "unknown"),
        finished=payload.get("finished") is True,
        video_id=payload.get("video_id"),
        answer=payload.get("answer") if isinstance(payload.get("answer"), str) else None,
        schema_ok=payload.get("schemaOk") if isinstance(payload.get("schemaOk"), bool) else None,
        usage=payload.get("usage") or {},
        cost_usd=payload.get("costUsd")
        if isinstance(payload.get("costUsd"), (int, float))
        else None,
        over_cap=payload.get("overCap") if isinstance(payload.get("overCap"), bool) else None,
        measured=_measurement(measured) if isinstance(measured, dict) else None,
        ratio=payload.get("ratio") if isinstance(payload.get("ratio"), (int, float)) else None,
        payment=payload.get("payment") if isinstance(payload.get("payment"), dict) else {},
        refusal_kind=refusal.get("kind") if isinstance(refusal, dict) else None,
        refusal_detail=_detail_text(refusal.get("detail")) if isinstance(refusal, dict) else None,
        reason=payload.get("reason"),
        retryable=payload.get("retryable") if isinstance(payload.get("retryable"), bool) else None,
        error=(payload.get("error") or "")[:DIAGNOSTIC_MAX_CHARS] if payload.get("error") else None,
        channel=payload.get("channel") if isinstance(payload.get("channel"), str) else None,
        answered_by=payload.get("answeredBy")
        if isinstance(payload.get("answeredBy"), str)
        else None,
        fell_over=payload.get("fellOver") is True,
        passed_over=[p for p in (payload.get("passedOver") or []) if isinstance(p, dict)],
        seat=payload.get("seat") if isinstance(payload.get("seat"), dict) else {},
        saw=payload.get("saw") if isinstance(payload.get("saw"), str) else None,
        ignored=[i for i in (payload.get("ignored") or []) if isinstance(i, str)],
        offset_exact=payload.get("offsetExact")
        if isinstance(payload.get("offsetExact"), bool)
        else None,
        offset_seconds=payload.get("offsetSeconds")
        if isinstance(payload.get("offsetSeconds"), (int, float))
        else None,
        cut=[c for c in (payload.get("cut") or []) if isinstance(c, dict)],
        reply_shape=payload.get("replyShape")
        if isinstance(payload.get("replyShape"), str)
        else None,
        raw_reply=payload.get("rawReply") if isinstance(payload.get("rawReply"), str) else None,
        repaired=payload.get("repaired") is True,
        way=payload.get("way") if isinstance(payload.get("way"), str) else None,
        fps=float(payload["fps"]) if isinstance(payload.get("fps"), (int, float)) else None,
        frames=int(payload["frames"]) if isinstance(payload.get("frames"), int) else None,
        sheets=int(payload["sheets"]) if isinstance(payload.get("sheets"), int) else None,
        heard=payload.get("heard") if isinstance(payload.get("heard"), bool) else None,
        searched=payload.get("searched") if isinstance(payload.get("searched"), bool) else None,
        tools=_seat_tools(payload),
        placed_passed_over=[
            p for p in (payload.get("placedPassedOver") or []) if isinstance(p, dict)
        ],
    )


def input_token_ratio(job: VideoJob) -> float | None:
    """Our detector, kept beside theirs.

    `job.ratio` is billed over the *estimate*, and the estimate carries `maxOutputTokens` as a
    worst-case output allowance, so it is diluted by a term with nothing to do with the frame
    rate. This is billed input tokens over measured input tokens: **0.884** when the two
    described the same request, **1.97** for the three months they did not. None when either
    side is missing, because a missing field is not a zero and would read as a huge saving.
    """
    billed = job.usage.get("inputTokens") if isinstance(job.usage, dict) else None
    measured = job.measured.tokens if job.measured else None
    if not isinstance(billed, (int, float)) or not measured:
        return None
    return float(billed) / float(measured)


class BloomwinnowVideo:
    def __init__(self, key: str, base_url: str = BASE_URL) -> None:
        if not key:
            raise BloomwinnowVideoError("no bloomwinnow key")
        self._key = key
        self._base = base_url.rstrip("/")

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        if path.startswith("/v1/") or path == "/v1":
            # BASE_URL already ends in /v1, so a caller repeating it produces /v1/v1/ask and a
            # 404 that reads like the gateway is down. Cheaper to say so here: this happened.
            raise BloomwinnowVideoError(f"path {path!r} repeats the /v1 already in {self._base}")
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

    def _body(self, prompt: str, video: dict[str, Any], request_id: str, **kw: Any) -> dict:
        out: dict[str, Any] = {
            "kind": "video",
            "prompt": prompt,
            "video": video,
            "requestId": request_id,
        }
        if kw.get("measure"):
            out["measure"] = True
        else:
            cap = kw.get("cap_usd")
            if not cap or cap <= 0:
                raise BloomwinnowVideoError("a video ask needs a spend cap above 0")
            if cap > MAX_CAP_USD:
                raise BloomwinnowVideoError(
                    f"a cap of ${cap:.2f} is over the ${MAX_CAP_USD:.0f} per-ask ceiling"
                )
            out["spend"] = {"capUsd": cap}
        #: A word or a list in order, §15.20: `["web","api"]` is "a subscription seat first,
        #: the paid call only if none can take it". `api` may come only last and only with a
        #: cap, which the branch above has already required for every ask this client makes.
        #: `urgency` is deliberately never sent from here: left out, a video ask whose first
        #: channel is `web` is `batch`, which is what a report chunk wants — it waits up to
        #: 150 s for an away bridge instead of passing over to the paid call at once.
        channel = kw.get("channel")
        if channel:
            out["channel"] = channel
        #: Only with `web` in the channel. §15.20 **refuses** a transcript on an ask with no
        #: web channel — "the paid call hears the sound itself" — so sending it on a paid-only
        #: ask would turn every one of them into a 400. The empty list is not sent either: it
        #: carries no information the absent field does not, and `heard` is computed from
        #: whether a line fell in the window, not from whether the key was present.
        #:
        transcript = kw.get("transcript")
        if transcript and channel and CHANNEL_WEB in channel:
            out["video"]["transcript"] = transcript
        #: Which ways a subscription seat may answer by: `["file"]`, `["frames"]`, or both.
        #:
        #: **Left out means both**, which is what the owner chose for reports, so the default
        #: behaviour of every existing caller is unchanged by this field existing.
        #:
        #: Refused locally rather than by the gateway, like every other invariant here:
        #: §15.20 says "`accept` without `web` in `channel` is refused", so an ask naming
        #: `cli` alone with an `accept` is a 400 before a seat is ever consulted. Worth
        #: raising on our side because the two read as though they went together -- a frames
        #: ask wants the program surfaces, and `cli` is the leg that means "programs only" --
        #: but the frames way **already** puts programs before chat sites internally
        #: (`FRAMES_CHANNELS`), so `channel: ["web"]` with `accept: ["frames"]` is how you
        #: get a program first, and naming `cli` instead only breaks the ask.
        accept = kw.get("accept")
        if accept:
            #: **`web` or `cli`.** This required `web` alone, which was right when written and
            #: stopped being right on 2026-12-16: §15.20 (9a9f29f) now reads "`accept` without
            #: `web` or `cli` in `channel` is refused". Left as it was, it would have refused
            #: the codex proof -- `accept: ["frames"]` on `channel: ["cli"]` -- on our side,
            #: for a rule the gateway no longer has.
            if not channel or not any(c in SUBSCRIPTION_CHANNELS for c in channel):
                raise BloomwinnowVideoError(
                    "accept needs web or cli in the channel; §15.20 refuses it otherwise "
                    f"(channel={channel!r}).",
                )
            unknown = [w for w in accept if w not in (WAY_FILE, WAY_FRAMES)]
            if unknown:
                raise BloomwinnowVideoError(
                    f"accept takes only {WAY_FILE!r} and {WAY_FRAMES!r}, not {unknown!r}",
                )
            out["accept"] = list(accept)

        #: **`avoid`: the plans whose seats neither way may use.**
        #:
        #: This is how each non-Google seat is proved on purpose, which is the owner's
        #: requirement -- the frames probe of 2026-12-16 reached Antigravity (a Google seat)
        #: and so proved the mechanism without proving independence from Google.
        #:
        #: Every invariant below is the gateway's, enforced here so a bad ask costs nothing
        #: and, more to the point, so it cannot quietly become a *different* ask: a name we
        #: dropped silently would run the Google seat whose avoidance is the whole proof.
        avoid = kw.get("avoid")
        if avoid is not None:
            if not avoid:
                raise BloomwinnowVideoError("avoid cannot be an empty list; leave it out")
            if not channel or not any(c in SUBSCRIPTION_CHANNELS for c in channel):
                raise BloomwinnowVideoError(
                    "avoid needs web or cli in the channel; a paid-only ask has no seats to "
                    f"avoid (channel={channel!r})",
                )
            #: `["google"]` with `api` in the channel is refused in words, because the paid
            #: call *is* Google's: the ask would avoid every Google seat and then pay Google.
            if "google" in avoid and CHANNEL_API in channel:
                raise BloomwinnowVideoError(
                    "avoid google with api in the channel is refused: the paid call is "
                    "Google's, so the ask would avoid every Google seat and then pay Google",
                )
            unknown = [name for name in avoid if name not in AVOID_PLANS]
            if unknown:
                raise BloomwinnowVideoError(
                    f"avoid takes plan names from {AVOID_PLANS!r}, not {unknown!r}",
                )
            if len(set(avoid)) != len(avoid):
                raise BloomwinnowVideoError(f"avoid repeats a plan: {list(avoid)!r}")
            out["avoid"] = list(avoid)
        if kw.get("output_schema") is not None:
            out["outputSchema"] = kw["output_schema"]
        if kw.get("max_output_tokens"):
            out["maxOutputTokens"] = kw["max_output_tokens"]
        return out

    @staticmethod
    def _error(payload: dict[str, Any], status: int, what: str) -> BloomwinnowVideoError:
        """One error from a body, carrying ``code`` as well as the message.

        One place, so a path cannot quietly keep less than the others — ``read`` used to raise
        a bare status without reading the body at all.
        """
        error = payload.get("error") or {}
        code = error.get("code")
        return BloomwinnowVideoError(
            str(error.get("message") or f"bloomwinnow answered {status} {what}")[:300],
            status=status,
            code=str(code) if isinstance(code, str) else None,
        )

    def measure(
        self, prompt: str, video: dict[str, Any], request_id: str, **kw: Any
    ) -> Measurement:
        """What a request would cost. Free, starts no job, needs no cap."""
        status, payload = self._call(
            "POST", "/ask", self._body(prompt, video, request_id, measure=True, **kw)
        )
        if status >= 400:
            raise self._error(payload, status, "measuring")
        return _measurement(payload)

    def ask(
        self,
        prompt: str,
        video: dict[str, Any],
        request_id: str,
        cap_usd: float,
        wait_seconds: int = MAX_WAIT_SECONDS,
        **kw: Any,
    ) -> VideoJob:
        """Create one paid ask. **Never retried, by anyone.**

        A repeat from here would be a second paid job, not a second attempt at the first: the
        contract says an interrupted start fails rather than retrying. `request_id` is what
        makes a deliberate repeat safe.
        """
        body = self._body(prompt, video, request_id, cap_usd=cap_usd, **kw)
        body["wait"] = min(wait_seconds, MAX_WAIT_SECONDS)
        status, payload = self._call("POST", "/ask", body)
        if status == 429:
            message = str((payload.get("error") or {}).get("message") or "over the run ceiling")
            kind = "account" if re.search(r"free runs?", message, re.IGNORECASE) else "key"
            return VideoJob(status="refused", reason=f"ceiling:{kind}", error=message[:300])
        if status >= 400:
            raise self._error(payload, status, "asking")
        return _job(payload)

    def read(self, video_id: str, wait_seconds: int = 0) -> VideoJob:
        """Read a job. A read, so this one may be repeated."""
        wait = min(wait_seconds, MAX_WAIT_SECONDS)
        path = f"/ask/video/{urllib.parse.quote(video_id, safe='')}"
        if wait > 0:
            path = f"{path}?wait={wait}"
        status, payload = self._call("GET", path)
        # A read carries the code too: the key can lapse between the create and the read, and
        # a read that raised a bare status hid which kind of failure it was.
        if status >= 400:
            raise self._error(payload, status, f"reading video job {video_id}")
        return _job(payload)


def _seat_tools(payload: dict[str, Any]) -> list[Any] | None:
    """`seat.tools` as given, or None when the seat reported none.

    An empty list is kept as an empty list, not folded to None: "reported no tools" and
    "reported an empty tool list" are the difference between `searched` being None and False,
    and this is the field a reader checks that distinction against.
    """
    seat = payload.get("seat")
    if not isinstance(seat, dict):
        return None
    tools = seat.get("tools")
    return tools if isinstance(tools, list) else None


def video_sub_enabled(db: Any) -> bool:
    """Whether to offer a report's file to a subscription seat before the paid call.

    **Requires the video switch too.** `videoSub` alone means nothing: it chooses between
    `["web","api"]` and `api` for asks that are only made when `video` is on, so reading it
    on its own would suggest a route that cannot run.

    False on any read error, like every other switch here. The failure direction matters more
    than the read: not reaching Firestore must leave paid traffic exactly where it was, never
    move it onto a seat whose state we could not check.
    """
    try:
        snapshot = db.document("config/bloomwinnow").get()
    except Exception as error:  # noqa: BLE001 - a blip must not move traffic either way
        log.warning("could not read the bloomwinnow videoSub switch; staying on api: %s", error)
        return False
    data = (snapshot.to_dict() or {}) if snapshot.exists else {}
    return data.get("video") is True and data.get("videoSub") is True


def web_route_reason(size_bytes: int, duration_seconds: float | None) -> tuple[bool, str]:
    """Whether a whole file could be taken by a subscription seat, and why not when it cannot.

    **This path asks about a whole file, with no window.** §15.20's size rule is "refused
    before a byte is read *unless a window is asked for: then the window is what must fit*" —
    so on a windowless ask it is the whole file that has to fit, both in bytes and in seconds.

    A refusal here is not a failure: the caller asks `api` alone instead, which is what it
    does today. The reason to check at all is that a `file_refused` of kind `size` falls over
    to the next channel, so letting bloomwinnow discover an oversize file would turn a free
    "no" into a paid "yes".

    An unknown duration is allowed through. The byte cap is the one that actually bites (a
    400 MB file is rarely an hour of video), and refusing every file whose probe failed would
    quietly disable the whole route on a bad probe.
    """
    if size_bytes > WEB_MAX_BYTES:
        return False, (
            f"the file is {size_bytes / 1024**2:.0f} MB, over the "
            f"{WEB_MAX_BYTES / 1024**2:.0f} MB a subscription seat takes"
        )
    if duration_seconds is not None and duration_seconds > WEB_MAX_SECONDS:
        return False, (
            f"the video is {duration_seconds / 60:.0f} minutes, over the "
            f"{WEB_MAX_SECONDS // 60} a subscription seat takes in one go"
        )
    return True, ""


def answered_free(job: VideoJob) -> bool:
    """Whether this answer cost nothing, strictly enough to zero a cap figure on it.

    **All three, and a missing field is not one of them.** The cap exists to bound real money,
    so under-counting is the failure that matters and every ambiguity counts as paid:

    - a subscription seat answered (`route_of`: `answeredBy` is `web` or `cli`, never the
      channel we asked for, and never a job that reports no channel at all);
    - the job's own `costUsd` is exactly 0, not merely falsy -- `None` is "did not say";
    - the job carries no payment row. `payment` is which key paid; anything in it means
      something was billed, whatever `costUsd` says.

    Not "did we ask a seat" and not "is this route the free one": those are requests and
    labels. This is the three things the gateway reports about what actually happened.
    """
    if route_of(job) != ROUTE_SUBSCRIPTION:
        return False
    if job.cost_usd is None or job.cost_usd != 0:
        return False
    return not job.payment


def route_of(job: VideoJob) -> str:
    """The route name for a finished job, from `answeredBy` and never from what we asked.

    **Three values, not two.** `answeredBy` is `"web" | "cli" | "api"`, and `cli` means a
    *program* surface answered — one of the owner's subscriptions, reached through a program
    rather than a chat site. It is the subscription route. Mapping only `web` would book a
    free answer as a paid call, which is the expensive direction of this mistake: it would
    make the route look like it was not working and invite turning it off.

    A job that reports no channel at all is the paid route. Every job before `VIDEO_SUB` was
    one, and reading a missing field as "subscription" would credit a saving that never
    happened.

    Note what this does *not* read: `way`. Moving from the file way to the frames way is not
    a change of route, and bloomwinnow says so in our terms — `fellOver` is "true only when
    the paid `api` answered ... since vid2lang's route field is subscription vs api".
    """
    if job.answered_by in (CHANNEL_WEB, ANSWERED_BY_CLI) or job.channel == CHANNEL_WEB:
        return ROUTE_SUBSCRIPTION
    return ROUTE_API


def model_claim(route: str, seat: dict[str, Any] | None, asked: str) -> dict[str, Any]:
    """What may honestly be recorded about which model answered.

    **`asked` is only ever right for the paid route.** On the paid call we name the model and
    Google runs it, so the ask and the answer agree by construction. On a subscription seat
    the program picks, and antigravity's catalog holds Gemini *and* Claude models -- so
    writing the asked model there claims something nobody measured. vid2lang wrote
    `gemini_file.MODEL` unconditionally until 2026-12-16, which meant every on-sub run in
    Firestore asserted a model on no evidence. The three on-sub jobs that day did in fact run
    on `gemini-4-neon-high`, but that was learned by asking bloomwinnow, not from anything in
    the job, and being accidentally right is not the same as being right.

    So: the seat's own `model` when it reports one, `None` when it does not -- never a guess,
    and never a fallback to `asked`, because a plausible wrong answer is worse here than a
    missing one. `modelSurface` is recorded either way, since the surface IS known and is what
    a reader needs to ask the next question.

    `modelIsDefault` is the seat's `default`: whether the program chose the model itself. A
    default can change under us between runs without anything in vid2lang changing, which is
    exactly the kind of thing a later comparison of two runs needs to know.
    """
    if route != ROUTE_SUBSCRIPTION:
        return {"model": asked, "modelSurface": None, "modelIsDefault": None}

    fields = seat if isinstance(seat, dict) else {}
    reported = fields.get("model")
    is_default = fields.get("default")
    return {
        #: A non-string (a number, a dict, anything) is treated as absent rather than
        #: stringified. `str(None)` is `"None"`, and a report saying the model was "None"
        #: would be a claim rather than a gap.
        "model": reported if isinstance(reported, str) and reported else None,
        "modelSurface": fields.get("surface") if isinstance(fields.get("surface"), str) else None,
        #: `null` is not `false`. "The seat did not say" and "the seat said it was not the
        #: default" are different facts and the project has conflated them before.
        "modelIsDefault": is_default if isinstance(is_default, bool) else None,
    }


def schema_failure_is_final(job: VideoJob) -> bool:
    """Whether a `schemaOk: false` must stop here rather than be retried on the paid call.

    **Always true, for both shapes**, which is a decision rather than a reading of the
    contract — §15.20 leaves it to the caller ("the caller decides whether to retry on `api`
    itself"). The three reasons, in the order they matter:

    1. `prose` is "usually a refusal or an apology", and a content refusal "would refuse on
       the API too and cost money".
    2. `json-invalid` has **already had bloomwinnow's one repair request** against the same
       site, quoting the schema and the errors. Our schema is identical on both channels, so
       a second failure points at our prompt or our schema, not at the seat — and paying
       Google to fail the same way is the worst of the available outcomes.
    3. An automatic paid retry on a *formatting* error is exactly the silent spend this
       whole route exists to avoid.

    So the chunk fails with `replyShape` recorded and the existing deferral machinery
    surfaces it. Revisit once about ten web jobs have landed: if `json-invalid` turns out
    common and benign, an opt-in retry is a small change *then*, with a measured rate
    instead of a guess.
    """
    return job.schema_ok is False


def client_for(config: Any, db: Any) -> BloomwinnowVideo | None:
    """The client when there is a key and the video switch is on, else None."""
    key = getattr(config, "bloomwinnow_key", None)
    if not key:
        return None
    try:
        snapshot = db.document("config/bloomwinnow").get()
        if not snapshot.exists or not (snapshot.to_dict() or {}).get("video"):
            return None
    except Exception as error:  # noqa: BLE001 - a blip must not move paid traffic
        log.warning("could not read the bloomwinnow video switch; staying on Gemini: %s", error)
        return None
    return BloomwinnowVideo(key)
