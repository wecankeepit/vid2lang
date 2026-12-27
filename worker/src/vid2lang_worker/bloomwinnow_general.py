"""bloomwinnow's general ask (run-contract §15.22): say what is needed, not where to get it.

The router's `Ask` is already in those terms (`need`, `spend`, the media). Until this module
the bloomwinnow backend turned it back into the old fields, `kind` / `channel` / `accept` /
`panel` / `level`, because those were the only ones bloomwinnow took. §15.22 takes `need` and
`spend` directly and chooses the seats, the way (file or frames), the frame rate and the paid
leg itself, so this is the second mapping: the same `Ask`, a different request, and an answer
in one shape for text, video and audio.

**Off until the owner turns it on, by a switch.** The switch
is `config/bloomwinnow.generalAsk` (`enabled`), read once when a router is built and failing
closed: unreadable is off. With it off nothing in this module runs, and
`tests/test_router_golden.py` holds the old requests byte for byte. With it on, only an ask
that **seats may answer** is sent this way (`expressible`); see that function for the ones
that stay on the old fields and why.

What this changes for a caller: nothing. `Ask` and `Answer` are the same; the mapping is the
only thing that moved. What it changes on the wire is the point of the side-by-side run
(`general_ask_harness.py`): bloomwinnow now picks the seat and the way, so a caller no longer
says `web` or `cli`, and the placement it gave is dropped.

Everything in the answer that the old shapes carried and this one may not (`heard`, `saw`,
`searched`, `tools`, `frames`, `sheets`, `cut`, `offsetSeconds`) is read **if the payload has it
and left `None` if not**. `None` has always meant "nothing was reported"; the harness prints which
of them arrived, because the stored provenance is worth less without them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from typing import Any

from . import router as r
from .bloomwinnow import MAX_WAIT_SECONDS, next_utc_midnight
from .bloomwinnow_audio import _segments
from .bloomwinnow_video import (
    BASE_URL,
    MAX_CAP_USD,
    ROUTE_API,
    ROUTE_SUBSCRIPTION,
    BloomwinnowVideo,
    BloomwinnowVideoError,
)

log = logging.getLogger(__name__)

SWITCH_FIELD = "generalAsk"

#: What a general ask's request id ends with. bloomwinnow rejoins a request id within 24 hours,
#: and a job made with `need` is *marked*: the same id asked in the old fields would rejoin a job
#: of the other shape and be read in the wrong one. So the two never share an id. The suffix is
#: here and not in the callers (who build the id from what distinguishes the ask, and still do).
ID_SUFFIX = ":ga"
ID_MAX = 128

#: A `failed` reason that means **nothing ran**: our own checks, the old shapes' `refused`.
#: `order_exhausted`, `over_cap_stopped`, `timeout` and `error` are jobs that ran.
DECLINED_REASONS = frozenset(
    {
        "over_cap", "month_cap", "unknown_price", "no_key", "key_unusable", "bad_file",
        "bad_mime", "part_too_long", "unknown_length", "file_refused",
    }
)

#: `need.level` takes the word as well as the number, and the word is what the callers say.
LEVEL_WORDS = {r.LEVEL_FAST: "fast", r.LEVEL_STANDARD: "standard", r.LEVEL_BEST: "best"}

_HANDLE_KEYS = ("video_id", "audio_id", "run_id", "id")


# ------------------------------------------------------------------------------ the switch


def enabled(db: Any) -> bool:
    """Whether the owner has turned the general ask on. Unreadable means off: fail closed."""
    try:
        snapshot = db.document("config/bloomwinnow").get()
        data = (snapshot.to_dict() or {}) if snapshot.exists else {}
        return data.get(SWITCH_FIELD) is True
    except Exception as error:  # noqa: BLE001 - a blip must not move traffic onto a new wire
        log.warning("could not read the bloomwinnow generalAsk switch; staying on old fields: %s",
                    error)
        return False


def client_for(config: Any, db: Any) -> BloomwinnowGeneral | None:
    """The client when there is a key and the switch is on, else None.

    Cheapest gate first, as the other clients do: with no key nothing is read.
    """
    key = getattr(config, "bloomwinnow_key", None)
    if not key or db is None:
        return None
    if not enabled(db):
        return None
    return BloomwinnowGeneral(key)


# ----------------------------------------------------------------------------- the mapping


def paid_only(ask: r.Ask, kind: str) -> bool:
    """Whether this ask wants the paid call alone, with no seat tried first.

    A video or audio ask that names no surface: `Placement(())` with paid allowed, or **no
    placement at all**, which the old fields read as "send no `channel`", the gateway's default
    and the paid call alone for a video ask (a cap named, `allow_paid` not, since the old fields
    never said it). Sending plain `allowPaid` for either would walk the seats a second time after
    they had just been tried, so it is spelled `spend.paidOnly` (§15.22), which goes straight to
    the paid tier. It needs a cap to send; an ask with none cannot be spelled. Text has no such
    spelling and is refused one.
    """
    if kind == r.KIND_TEXT:
        return False
    if ask.placement is None:
        cap = ask.spend.ceiling_usd
        return cap is not None and cap > 0
    return len(ask.placement.surfaces) == 0 and ask.spend.allow_paid


def expressible(ask: r.Ask, kind: str) -> bool:
    """Whether this ask can be sent as `need` and `spend`.

    Text always (it is always the programs). Video and audio when a seat may answer
    (`placement` names a surface) or when it is the paid call alone, which is `paidOnly`. What
    is left is an ask that may not pay and names no seat: nothing could answer it, so it keeps
    the old fields, which say so in their own words.
    """
    if kind == r.KIND_TEXT:
        return True
    if paid_only(ask, kind):
        return True
    return ask.placement is not None and len(ask.placement.surfaces) > 0


def request_id_for(request_id: str) -> str:
    """The id a general ask is sent under: the caller's, marked, within 128 characters."""
    marked = f"{request_id}{ID_SUFFIX}"
    if len(marked) <= ID_MAX:
        return marked
    digest = hashlib.sha256(request_id.encode()).hexdigest()[:40]
    return f"{request_id[:ID_MAX - len(ID_SUFFIX) - 41]}:{digest}{ID_SUFFIX}"


def need_object(ask: r.Ask, kind: str | None = None) -> dict[str, Any]:
    """`need`: the level, what goes in, what comes back, the timing, the crowd.

    **No `time` on the paid call alone unless the caller named an `fps`.** A tight time need
    makes bloomwinnow's paid call sample at 10 fps unless `video.fps` says otherwise (§15.22),
    and the old paid-alone asks sent no fps: the same ask would bill about ten times the frames.
    The timing is a reason to choose the frames way on a seat; with no seat to choose it has
    nothing to say, and the cap would be the only thing standing between it and the bill.
    """
    need = ask.need
    keep_time = not (
        kind is not None
        and paid_only(ask, kind)
        and (ask.media is None or ask.media.fps is None)
    )
    out = need.modality_out
    if ask.media is not None and ask.media.kind == r.MODALITY_AUDIO:
        out = r.OUT_TRANSCRIPT
    elif ask.output_schema is not None:
        out = r.OUT_JSON
    if out == r.OUT_JSON and ask.output_schema is None:
        raise r.RouterError("need.out json goes with an output schema, and none was given")
    body: dict[str, Any] = {}
    if need.level:
        body["level"] = LEVEL_WORDS[need.level]
    body["in"] = list(need.modalities_in)
    body["out"] = out
    if need.crowd != r.CROWD_OFF:
        body["crowd"] = need.crowd
    if need.time is not None and keep_time:
        time: dict[str, Any] = {}
        if need.time.precision_s is not None:
            time["precisionS"] = need.time.precision_s
        if need.time.frame_exact:
            time["frameExact"] = need.time.frame_exact
        if time:
            body["time"] = time
    return body


def spend_object(ask: r.Ask, kind: str | None = None) -> dict[str, Any] | None:
    """`spend`: absent is "subscriptions only". A cap goes only with `allowPaid`.

    `paidOnly: true` rides with them for the paid call alone (`paid_only`), and only then.
    """
    if not ask.spend.allow_paid and not (kind is not None and paid_only(ask, kind)):
        return None
    cap = ask.spend.ceiling_usd
    if cap is None or cap <= 0:
        raise r.RouterError("a paid ask needs a spend cap above 0")
    if cap > MAX_CAP_USD:
        raise r.RouterError(f"a cap of ${cap:.2f} is over the ${MAX_CAP_USD:.0f} per-ask ceiling")
    spend: dict[str, Any] = {"allowPaid": True, "capUsd": round(cap, 4)}
    if kind is not None and paid_only(ask, kind):
        spend["paidOnly"] = True
    return spend


def measure_body(body: dict[str, Any]) -> dict[str, Any]:
    """`body` asking for the free walk: `spend.measure: true`, the rest of `spend` untouched."""
    return {**body, "spend": {**(body.get("spend") or {}), "measure": True}}


def ask_body(
    ask: r.Ask,
    kind: str,
    attachment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The request body for one ask. `attachment` is the already-built `video` or `audio` object.

    No `kind`, `channel`, `accept`, `panel` or `level` of the old fields: §15.22 refuses them
    beside `need`. The kind comes from what is attached.
    """
    body: dict[str, Any] = {"prompt": ask.prompt, "need": need_object(ask, kind)}
    if kind == r.KIND_AUDIO and not ask.prompt:
        del body["prompt"]
    elif kind == r.KIND_AUDIO:
        body["prompt"] = ask.prompt[:2000]
    if attachment is not None:
        body[kind] = attachment
    spend = spend_object(ask, kind)
    if spend is not None:
        body["spend"] = spend
    if ask.output_schema is not None:
        body["outputSchema"] = ask.output_schema
    if ask.max_output_tokens:
        body["maxOutputTokens"] = int(ask.max_output_tokens)
    if ask.urgency:
        body["urgency"] = ask.urgency
    if kind != r.KIND_AUDIO:
        body["wait"] = MAX_WAIT_SECONDS
    body["requestId"] = request_id_for(ask.request_id)
    return body


# ------------------------------------------------------------------------------ the answer


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [x for x in (value or []) if isinstance(x, dict)] if isinstance(value, list) else []


def _handle(payload: dict[str, Any]) -> str | None:
    for key in _HANDLE_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _error_text(payload: dict[str, Any]) -> str | None:
    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    return str(error)[:600] if error else None


def _refusal(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """`(kind, detail)` of a content refusal. A `refused` is content by contract, so a kind that
    is not one of ours still reads as one: it is kept in the detail and the kind is `content`.
    """
    raw = payload.get("refusal")
    kind = detail = None
    if isinstance(raw, dict):
        kind, detail = _text(raw.get("kind")), _text(raw.get("detail")) or _text(raw.get("words"))
    elif isinstance(raw, str):
        detail = raw
    if kind not in r.CONTENT_REFUSALS:
        detail = f"{kind}: {detail}" if kind and detail else (detail or kind)
        kind = r.REFUSAL_CONTENT
    return kind, detail


def answer_from(payload: dict[str, Any], kind: str) -> r.Answer:
    """The `Answer` for one general-ask payload, from the POST or from a GET."""
    raw = str(payload.get("status") or "unknown")
    by = payload.get("answeredBy")
    by = by if isinstance(by, dict) else {}
    reason = _text(payload.get("reason"))
    if raw in ("queued", "running", "measuring", "started"):
        status = r.STATUS_RUNNING
    elif raw == "done":
        status = r.STATUS_DONE
    elif raw == "refused":
        status = r.STATUS_REFUSED
    elif raw == "failed":
        status = r.STATUS_FAILED
    else:
        status = r.STATUS_RUNNING if payload.get("finished") is not True else r.STATUS_FAILED
    finished = status != r.STATUS_RUNNING

    tier = _text(by.get("tier")) if status == r.STATUS_DONE else None
    cost = _number(payload.get("costUsd"))
    complete = payload.get("costComplete")
    if not isinstance(complete, bool):
        complete = not (tier == r.TIER_PAID and cost is None)
    refusal_kind = refusal_detail = None
    if status == r.STATUS_REFUSED:
        refusal_kind, refusal_detail = _refusal(payload)
        reason = reason or "content"
    declined = status == r.STATUS_FAILED and reason in DECLINED_REASONS

    surface = _text(by.get("surface"))
    channel = _text(by.get("channel"))
    model = _text(by.get("model"))
    way = _text(by.get("way"))
    fps = _number(by.get("fps"))
    usage = by.get("usage") if isinstance(by.get("usage"), dict) else None
    if usage is None and isinstance(payload.get("usage"), dict):
        usage = payload["usage"]
    seat: dict[str, Any] = {}
    if surface:
        seat["surface"] = surface
    if model:
        seat["model"] = model

    answer = r.Answer(
        kind=kind,
        status=status,
        finished=finished,
        handle=_handle(payload),
        answer=payload.get("answer") if isinstance(payload.get("answer"), str) else None,
        segments=_segments(payload.get("segments")),
        timed=payload.get("timed") if isinstance(payload.get("timed"), bool) else None,
        schema_ok=payload.get("schemaOk") if isinstance(payload.get("schemaOk"), bool) else None,
        answered_by=r.AnsweredBy(
            tier=tier,
            surface=surface,
            channel=channel,
            model=model,
            way=way,
            fps=fps,
            cost_usd=_number(by.get("costUsd")) if by.get("costUsd") is not None else cost,
            usage=usage or None,
            cost_complete=complete,
            plan=_text(by.get("plan")),
        ),
        cost_usd=cost,
        cost_complete=complete,
        over_cap=payload.get("overCap") if isinstance(payload.get("overCap"), bool) else None,
        usage=usage or {},
        reason=reason,
        error=_error_text(payload),
        retryable=payload.get("retryable") if isinstance(payload.get("retryable"), bool) else None,
        declined=declined,
        refusal_kind=refusal_kind,
        refusal_detail=refusal_detail,
        paid_option=payload.get("paidOption") if isinstance(payload.get("paidOption"), dict)
        else None,
        backend_status=raw,
        model=model,
        seat=seat,
        passed_over=_dicts(payload.get("passedOver")),
        placed_passed_over=_dicts(payload.get("placedPassedOver")),
        free=tier == r.TIER_SUB and cost == 0 and complete,
        route=(ROUTE_SUBSCRIPTION if tier == r.TIER_SUB else ROUTE_API),
        schema_failure_final=payload.get("schemaOk") is False,
        way=way,
        fps=fps,
        frames=payload.get("frames") if isinstance(payload.get("frames"), int) else None,
        sheets=payload.get("sheets") if isinstance(payload.get("sheets"), int) else None,
        saw=_text(payload.get("saw")),
        heard=payload.get("heard") if isinstance(payload.get("heard"), bool) else None,
        searched=payload.get("searched") if isinstance(payload.get("searched"), bool) else None,
        tools=payload.get("tools") if isinstance(payload.get("tools"), list) else None,
        ignored=[i for i in (payload.get("ignored") or []) if isinstance(i, str)],
        offset_seconds=_number(payload.get("offsetSeconds")),
        offset_exact=payload.get("offsetExact")
        if isinstance(payload.get("offsetExact"), bool) else None,
        cut=_dicts(payload.get("cut")),
        reply_shape=_text(payload.get("replyShape")),
        raw_reply=_text(payload.get("rawReply")),
        repaired=payload.get("repaired") is True,
        request_id=_text(payload.get("requestId")),
        meets_time=payload.get("meetsTime") if isinstance(payload.get("meetsTime"), bool)
        else None,
        notes=[n for n in (payload.get("notes") or []) if isinstance(n, str)],
        general=True,
    )
    if kind == r.KIND_TEXT and status == r.STATUS_DONE:
        answer.model = f"{surface} ({model})" if surface and model else (surface or model)
    return answer


def _ceiling_answer(kind: str, payload: dict[str, Any]) -> r.Answer:
    """A 429: a run ceiling, held work and not a failure. The same words as the old shapes."""
    message = str((payload.get("error") or {}).get("message") or "over the run ceiling")[:300]
    which = "account" if re.search(r"free runs?", message, re.IGNORECASE) else "key"
    return r.Answer(
        kind=kind, status=r.STATUS_FAILED, finished=True, declined=True,
        reason=f"ceiling:{which}", ceiling_kind=which, ceiling_message=message, error=message,
        until=next_utc_midnight(), general=True,
    )


def _unavailable_answer(kind: str, payload: dict[str, Any]) -> r.Answer:
    """A 503 (no plan free right now) or a held batch ask: declined, with its reset if stated."""
    error = payload.get("error") or {}
    held = payload.get("held") is True
    return r.Answer(
        kind=kind, status=r.STATUS_FAILED, finished=True, declined=True,
        reason=_text(payload.get("reason")) or _text(error.get("reason")) or
        ("held" if held else "unavailable"),
        until=_text(payload.get("until")) or _text(error.get("until")),
        handle=_text(payload.get("ask_id")) if held else None, general=True,
    )


# ------------------------------------------------------------------------------- the client


class BloomwinnowGeneral:
    """One request and one read, in §15.22's shape. Nothing here retries a create."""

    def __init__(
        self,
        key: str,
        base_url: str = BASE_URL,
        call: Callable[[str, str, Any], tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        if not key:
            raise BloomwinnowVideoError("no bloomwinnow key")
        self._call = call or BloomwinnowVideo(key, base_url)._call

    def ask(self, body: dict[str, Any], kind: str) -> r.Answer:
        """Make one ask. **The create is never retried**: a repeat id rejoins, but a second send
        of a paid ask under a fresh id would be a second bill."""
        status, payload = self._call("POST", "/ask", body)
        if status == 429:
            return _ceiling_answer(kind, payload)
        if status == 503 or (status == 202 and payload.get("held") is True):
            return _unavailable_answer(kind, payload)
        if status >= 400:
            raise BloomwinnowVideo._error(payload, status, "asking")
        return answer_from(payload, kind)

    def measure(self, body: dict[str, Any]) -> dict[str, Any]:
        """The free walk: what the ask would do, in order, and what it would cost. Runs nothing.

        `measure` is a field of `spend` (§15.22), not of the body: a top-level `measure` is the
        old fields' spelling and the server refuses it beside `need`. A body with no `spend`
        (subscriptions only) gets one holding only the measure.
        """
        status, payload = self._call("POST", "/ask", measure_body(body))
        if status >= 400:
            raise BloomwinnowVideo._error(payload, status, "measuring")
        return payload

    def read(self, kind: str, handle: str, wait_s: int = 0) -> r.Answer:
        """Read a job again. A read, so this one may be repeated."""
        wait = min(wait_s, MAX_WAIT_SECONDS)
        if kind == r.KIND_VIDEO:
            path = f"/ask/video/{_quote(handle)}"
        elif kind == r.KIND_AUDIO:
            path = f"/ask/audio/{_quote(handle)}"
        else:
            path = f"/ask/{_quote(handle, safe='/')}"
        if wait > 0:
            path = f"{path}?wait={wait}"
        status, payload = self._call("GET", path, None)
        if status >= 400:
            raise BloomwinnowVideo._error(payload, status, f"reading {kind} job {handle}")
        return answer_from(payload, kind)

    def ask_and_wait(self, body: dict[str, Any], kind: str, deadline_s: float) -> r.Answer:
        """Ask, then read within a deadline. A still-running answer comes back with its handle."""
        import time

        until = time.monotonic() + deadline_s
        latest = self.ask(body, kind)
        while not latest.finished and latest.handle and time.monotonic() < until:
            left = int(until - time.monotonic())
            if left <= 0:
                break
            latest = self.read(kind, latest.handle, min(left, MAX_WAIT_SECONDS))
        return latest


def _quote(value: str, safe: str = "") -> str:
    import urllib.parse

    return urllib.parse.quote(value, safe=safe)


def dump(body: dict[str, Any]) -> str:
    """A body as it would go on the wire, for the harness's side-by-side print."""
    return json.dumps(body, indent=2, sort_keys=False)
