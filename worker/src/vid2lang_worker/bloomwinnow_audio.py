"""The audio ask, §15.21 of bloomwinnow's run contract: one part of audio, transcribed on the
owner's subscriptions, and last, only when asked, a capped paid Gemini call.

A thin client in the shape of `bloomwinnow_video`, and it shares that module's transport and
error type on purpose: one place that knows the base URL, the bearer key and how a refusal is
read. Everything audio-specific is here -- the body, the answer, the free measure.

**What the contract fixes, and this client therefore enforces before it sends:**

* `channel` takes `cli`, `web` and `api`; `api` (the paid call) only last. A subscription seat
  costs nothing per ask, so `spend`, `measure`, `maxOutputTokens` and `audio.model` are
  refused by the gateway without `api` -- refused here too, so a bad ask is a local error and
  never a 400 in the middle of a transcript.
* `spend.capUsd` is required with `api` (above 0, at most $15).
* No `wait` on the create: the contract lists the accepted fields and says no other is taken.
* Times in the answer are **absolute seconds of the original**: the part's `start` has been
  added by the gateway. This module never adds it again (`audio_transcript` checks the answer
  fell inside the part it asked for, which is how a second addition would show).
"""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from .bloomwinnow_video import (
    CHANNEL_API,
    CHANNEL_CLI,
    CHANNEL_WEB,
    DIAGNOSTIC_MAX_CHARS,
    MAX_CAP_USD,
    MAX_WAIT_SECONDS,
    BloomwinnowVideo,
    BloomwinnowVideoError,
)
from .log import get

log = get("bloomwinnow_audio")

#: A part is at most 15 minutes and "exactly 900 s is a part". The cutter stays well under.
MAX_PART_SECONDS = 900

#: The channel for a seats-only ask, and for one that may fall to the paid call. `api` is last
#: because the gateway refuses it anywhere else.
SEATS = [CHANNEL_CLI, CHANNEL_WEB]
SEATS_THEN_PAID = [CHANNEL_CLI, CHANNEL_WEB, CHANNEL_API]

#: The statuses after which a job will not change.
FINISHED_STATUSES = ("done", "refused", "failed")

#: `reason`s on a job that did not end `done`, which the caller branches on (§15.21).
REASON_ORDER_EXHAUSTED = "order_exhausted"
REASON_REFUSED = "refused"
#: The api leg's own: nothing was sent to the model, and each is words about money or the key.
PAID_HELD_REASONS = ("over_cap", "month_cap", "unknown_price", "no_key", "key_unusable")

#: The mime types the contract takes, by the extension we cut to.
MIME_BY_SUFFIX = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav"}


class BloomwinnowAudioError(BloomwinnowVideoError):
    """A failure the caller can read; the same shape as a video one (`status`, `code`)."""


@dataclass
class AudioMeasure:
    """The free measure of one part: what the paid leg would cost, nothing asked of a model."""

    model: str | None
    duration_sec: float | None
    tokens: int | None
    estimated_cost_usd: float
    budget_usd: float
    max_output_tokens: int | None = None
    price: dict[str, Any] = field(default_factory=dict)


@dataclass
class AudioJob:
    status: str = "unknown"
    finished: bool = False
    audio_id: str | None = None
    #: `[{start, end, text}]` in absolute seconds of the original, exactly as the gateway sent.
    segments: list[dict[str, Any]] = field(default_factory=list)
    #: True only when the seat's times were present, monotonic and inside the part. False means
    #: ONE segment spans the whole part holding the seat's text. None: the job carried no field.
    timed: bool | None = None
    schema_ok: bool | None = None
    answer: str | None = None
    #: `seat {surface, mode, model, level, site}` for a seat; empty for the paid call.
    seat: dict[str, Any] = field(default_factory=dict)
    #: `cli` or `web` for a seat, `api` for the paid call.
    answered_by: str | None = None
    channel: str | None = None
    model: str | None = None
    cost_usd: float | None = None
    over_cap: bool | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    measured: dict[str, Any] = field(default_factory=dict)
    offset_seconds: float | None = None
    duration_sec: float | None = None
    passed_over: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None
    retryable: bool | None = None
    error: str | None = None
    refusal_kind: str | None = None
    refusal_detail: str | None = None
    paid_option: dict[str, Any] | None = None
    reply_shape: str | None = None
    raw_reply: str | None = None
    repaired: bool = False
    request_id: str | None = None
    duration_ms: float | None = None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _segments(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        out.append(
            {"start": _number(item.get("start")), "end": _number(item.get("end")), "text": text}
        )
    return out


def audio_job(payload: dict[str, Any]) -> AudioJob:
    """The answer of `GET /ask/audio/{id}` (and of the create, which returns the same view)."""
    answered = payload.get("answeredBy")
    answered_by: str | None
    model = _text(payload.get("model"))
    if isinstance(answered, dict):
        #: The paid call: `answeredBy: { channel: "api", model }`.
        answered_by = _text(answered.get("channel"))
        model = _text(answered.get("model")) or model
    else:
        answered_by = _text(answered)
    refusal = payload.get("refusal")
    refusal = refusal if isinstance(refusal, dict) else {}
    status = str(payload.get("status") or "unknown")
    paid_option = payload.get("paidOption")
    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    return AudioJob(
        status=status,
        finished=payload.get("finished") is True or status in FINISHED_STATUSES,
        audio_id=_text(payload.get("audio_id")) or _text(payload.get("id")),
        segments=_segments(payload.get("segments")),
        timed=payload.get("timed") if isinstance(payload.get("timed"), bool) else None,
        schema_ok=payload.get("schemaOk") if isinstance(payload.get("schemaOk"), bool) else None,
        answer=_text(payload.get("answer")),
        seat=payload.get("seat") if isinstance(payload.get("seat"), dict) else {},
        answered_by=answered_by,
        channel=_text(payload.get("channel")),
        model=model,
        cost_usd=_number(payload.get("costUsd")),
        over_cap=payload.get("overCap") if isinstance(payload.get("overCap"), bool) else None,
        usage=payload.get("usage") if isinstance(payload.get("usage"), dict) else {},
        measured=payload.get("measured") if isinstance(payload.get("measured"), dict) else {},
        offset_seconds=_number(payload.get("offsetSeconds")),
        duration_sec=_number(payload.get("durationSec")),
        passed_over=[p for p in (payload.get("passedOver") or []) if isinstance(p, dict)],
        reason=_text(payload.get("reason")),
        retryable=payload.get("retryable") if isinstance(payload.get("retryable"), bool) else None,
        error=str(error)[:DIAGNOSTIC_MAX_CHARS] if error else None,
        refusal_kind=_text(refusal.get("kind")),
        refusal_detail=_text(refusal.get("detail")),
        paid_option=paid_option if isinstance(paid_option, dict) else None,
        reply_shape=_text(payload.get("replyShape")),
        raw_reply=_text(payload.get("rawReply")),
        repaired=payload.get("repaired") is True,
        request_id=_text(payload.get("requestId")),
        duration_ms=_number(payload.get("durationMs")),
    )


def audio_measure(payload: dict[str, Any]) -> AudioMeasure:
    estimate = _number(payload.get("estimatedCostUsd"))
    budget = _number(payload.get("budgetUsd"))
    if estimate is None:
        raise BloomwinnowAudioError("a measure without an estimated cost is not a measure")
    tokens = payload.get("tokens")
    return AudioMeasure(
        model=_text(payload.get("model")),
        duration_sec=_number(payload.get("durationSec")),
        tokens=int(tokens) if isinstance(tokens, (int, float)) else None,
        estimated_cost_usd=estimate,
        #: The budget IS the estimate for an audio call (no agentic mode), so a reply that
        #: names only the estimate is still a budget.
        budget_usd=budget if budget is not None else estimate,
        max_output_tokens=int(payload["maxOutputTokens"])
        if isinstance(payload.get("maxOutputTokens"), (int, float))
        else None,
        price=payload.get("price") if isinstance(payload.get("price"), dict) else {},
    )


def audio_object(url: str, start: float = 0.0, mime: str | None = None, model: str | None = None):
    """The `audio` object. `start` is the part's place in the original, in seconds."""
    if not url:
        raise BloomwinnowAudioError("an audio ask needs a link")
    if start < 0:
        raise BloomwinnowAudioError(f"an audio part cannot start before 0 (start={start})")
    out: dict[str, Any] = {"url": url, "start": round(float(start), 3)}
    if mime:
        out["mime"] = mime
    if model:
        out["model"] = model
    return out


def check_channel(channel: list[str]) -> None:
    """The contract's channel rules, raised locally: `api` only last, no repeats, known names."""
    if not channel:
        raise BloomwinnowAudioError("an audio ask needs a channel")
    unknown = [c for c in channel if c not in (CHANNEL_CLI, CHANNEL_WEB, CHANNEL_API)]
    if unknown:
        raise BloomwinnowAudioError(f"channel takes cli, web and api, not {unknown!r}")
    if len(set(channel)) != len(channel):
        raise BloomwinnowAudioError(f"channel repeats an entry: {channel!r}")
    if CHANNEL_API in channel and channel[-1] != CHANNEL_API:
        raise BloomwinnowAudioError(
            "api (the paid call) may come only last: nothing is sent to a paid seat and then "
            f"back to a subscription (channel={channel!r})"
        )


class BloomwinnowAudio(BloomwinnowVideo):
    """Audio asks over the video client's transport."""

    def _audio_body(
        self,
        audio: dict[str, Any],
        channel: list[str],
        *,
        request_id: str | None = None,
        cap_usd: float | None = None,
        measure: bool = False,
        max_output_tokens: int | None = None,
        prompt: str | None = None,
        urgency: str | None = None,
    ) -> dict[str, Any]:
        check_channel(channel)
        paid = CHANNEL_API in channel
        if not paid and (measure or cap_usd is not None or max_output_tokens or audio.get("model")):
            raise BloomwinnowAudioError(
                "spend, measure, maxOutputTokens and audio.model go only with api in the channel: "
                "a subscription seat costs nothing per ask"
            )
        body: dict[str, Any] = {"kind": "audio", "audio": audio, "channel": list(channel)}
        if request_id:
            body["requestId"] = request_id
        if measure:
            body["measure"] = True
        elif paid:
            if cap_usd is None or cap_usd <= 0:
                raise BloomwinnowAudioError("a paid audio ask needs a spend cap above 0")
            if cap_usd > MAX_CAP_USD:
                raise BloomwinnowAudioError(
                    f"a cap of ${cap_usd:.2f} is over the ${MAX_CAP_USD:.0f} per-ask ceiling"
                )
            body["spend"] = {"capUsd": round(cap_usd, 2)}
        if max_output_tokens:
            body["maxOutputTokens"] = int(max_output_tokens)
        if prompt:
            body["prompt"] = prompt[:2000]
        if urgency:
            body["urgency"] = urgency
        return body

    def measure_audio(
        self,
        url: str,
        start: float = 0.0,
        mime: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> AudioMeasure:
        """What the paid call would cost for this part. Free: no job, no spend row."""
        body = self._audio_body(
            audio_object(url, start, mime, model),
            [CHANNEL_API],
            measure=True,
            max_output_tokens=max_output_tokens,
        )
        status, payload = self._call("POST", "/ask", body)
        if status >= 400:
            raise self._audio_error(payload, status, "measuring")
        return audio_measure(payload)

    def ask_audio(
        self,
        url: str,
        request_id: str,
        channel: list[str],
        *,
        start: float = 0.0,
        mime: str | None = None,
        cap_usd: float | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
        prompt: str | None = None,
        urgency: str | None = None,
    ) -> AudioJob:
        """Create one audio ask. **Never retried here**: a repeat id rejoins its first job, so
        a deliberate repeat is safe and an accidental one is not a second paid call."""
        body = self._audio_body(
            audio_object(url, start, mime, model),
            channel,
            request_id=request_id,
            cap_usd=cap_usd,
            max_output_tokens=max_output_tokens,
            prompt=prompt,
            urgency=urgency,
        )
        status, payload = self._call("POST", "/ask", body)
        if status == 429:
            message = str((payload.get("error") or {}).get("message") or "over the run ceiling")
            return AudioJob(status="refused", finished=True, reason="ceiling", error=message[:300])
        if status >= 400:
            raise self._audio_error(payload, status, "asking")
        return audio_job(payload)

    def read_audio(self, audio_id: str, wait_seconds: int = 0) -> AudioJob:
        wait = min(wait_seconds, MAX_WAIT_SECONDS)
        path = f"/ask/audio/{urllib.parse.quote(audio_id, safe='')}"
        if wait > 0:
            path = f"{path}?wait={wait}"
        status, payload = self._call("GET", path)
        if status >= 400:
            raise self._audio_error(payload, status, f"reading audio job {audio_id}")
        return audio_job(payload)

    def _audio_error(
        self, payload: dict[str, Any], status: int, what: str
    ) -> BloomwinnowAudioError:
        base = self._error(payload, status, what)
        return BloomwinnowAudioError(str(base), status=base.status, code=base.code)


# ------------------------------------------------------------------------------- the paid switch

def transcript_paid_allowed(db: object) -> bool:
    """Whether the last resort, paid Gemini, may be named on a part.

    On unless `config/bloomwinnow.transcriptPaid` is exactly `false` (the owner's standing
    decision is that the last resort IS paid Gemini, capped). A read error is `False`: not
    reaching Firestore must never open a paid route.
    """
    try:
        snapshot = db.document("config/bloomwinnow").get()  # type: ignore[attr-defined]
    except Exception as error:  # noqa: BLE001
        log.warning("could not read transcriptPaid; the paid leg stays closed: %s", error)
        return False
    data = (snapshot.to_dict() or {}) if snapshot.exists else {}
    return data.get("transcriptPaid") is not False


def client_for(config: Any) -> BloomwinnowAudio | None:
    """The client when there is a key. The audio switch is the gateway's (`ASK_AUDIO`)."""
    key = getattr(config, "bloomwinnow_key", None)
    return BloomwinnowAudio(key) if key else None
