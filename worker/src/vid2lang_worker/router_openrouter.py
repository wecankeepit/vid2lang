"""The router's OpenRouter backend: a generic ask mapped onto OpenRouter's chat completions.

Stage 3 of `docs/MULTI-USER.md` (§3.3): the paid backup for a user who has connected their own
OpenRouter account, and the only backend for one who has nothing else. **The user pays**, through
their own key; vid2lang never resells inference, and the key is opened for one task and let go
(`connection_keys.py`).

What it sends, from the OpenRouter docs read 2026-12-19 (`docs/MULTI-USER.md` stage 0 will test
each against a live key; nothing here has been):

* **video** as a `video_url` part on `/api/v1/chat/completions`: a **YouTube link** as it stands,
  for the one provider that takes one (Google AI Studio; the request pins that provider), or the
  file as a **base64 data URL**. A link a model cannot take, with no way to fetch the file, is a
  `bad_input` that says to upload the file instead;
* **audio to be transcribed** as `POST /api/v1/audio/transcriptions` with `verbose_json` and
  segment timestamps (`input_audio: {data, format}`); **audio to be read** as an `input_audio`
  part in a chat completion;
* **cost** from the response's `usage.cost`, then `GET /api/v1/generation?id=`: `cost_complete`
  is true **only when `/generation` answered**.

**The model table holds measured rows only** (`MODEL_TABLE`, from `docs/MULTI-USER.md` §3.3a,
stage 0 on 2026-12-19) and the text rows, which are by price. A (level, shape) with no row ends
`failed` with `no_model`, in words, before anything is sent: a table of guesses would be a bill.

**Status.** A 402 or 429 is `failed` with a reason and nothing is retried. A provider's content
block (a 403 `content_policy_violation` or `moderation`, or a 200 whose `finish_reason` is
`content_filter` or whose message carries a `refusal`) is `refused`: final, never sent on.

**Money.** Before the ask it checks the estimate against the ask's ceiling and the user's
monthly cap (`spend_ledger`), and after it writes what it cost, once, to the user's own ledger,
on every outcome that cost anything. The owner's pot is not touched.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

from . import router as r
from .connection_keys import ConnectionKeyError, Secret
from .log import get
from .spend_ledger import SpendLedger, check_budget

log = get("router_openrouter")

BASE_URL = "https://openrouter.ai/api/v1"
ROUTE_PAID = "openrouter-api"
GOOGLE_AI_STUDIO = "google-ai-studio"
DEFAULT_OUTPUT_TOKENS = 8192
HTTP_TIMEOUT_S = 600
GENERATION_TRIES = 4
GENERATION_WAIT_S = 1.5
#: How much of a file this will pull into memory to send as base64. A model's own limit is
#: lower or higher (stage 0 measures it, and the table says so); this is the worker's.
HARD_INLINE_LIMIT_BYTES = 64 * 1024 * 1024

#: Shapes an ask can take, which is what a model is chosen by (with the level).
SHAPE_TEXT, SHAPE_VIDEO, SHAPE_AUDIO, SHAPE_TRANSCRIPT = "text", "video", "audio", "transcript"

_AUDIO_FORMATS = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/aac": "aac",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
}


@dataclass(frozen=True)
class Model:
    """One model that may serve one (level, shape), and what it costs.

    Every number here is a **measurement stage 0 makes**, not a guess made here; the defaults
    that are not prices (`*_tokens_per_s`) exist only so an estimate can be made at all, and err
    high, because an estimate that is too low lets an ask past a cap it should have stopped at.
    """

    slug: str
    prompt_usd_per_token: float = 0.0
    completion_usd_per_token: float = 0.0
    #: `transcription` models are priced by the second of audio instead.
    usd_per_audio_second: float | None = None
    #: Accepts a YouTube link as a `video_url`. True only for Google AI Studio's Gemini.
    youtube: bool = False
    #: Accepts a base64 video. `None` leaves it to the worker's hard limit.
    max_inline_bytes: int | None = None
    video_tokens_per_s: float = 400.0
    audio_tokens_per_s: float = 50.0
    #: False when the model's times are too loose to serve an ask for a tight time at all (a
    #: boundary every second, whatever was in the video): that ask goes up a level instead.
    serves_tight_time: bool = True
    #: True when the model does answer, but its times are whole seconds: the answer says
    #: `meets_time` False to an ask for a tight time, and the caller decides what that means.
    time_coarse: bool = False


#: `(level, shape) -> Model`. Rows come from stage 0's measurements (`docs/MULTI-USER.md`
#: §3.3a, 2026-12-19, $0.0866) except the text rows, which are chosen **by price and not
#: measured**. Prices are OpenRouter's listing read the same day, USD per token.
#:
#: **Video.** The link is billed like base64, at about 91 video tokens a second (measured), so the
#: estimate uses that. `3.5-flash` placed 7/7 cuts in a Chaplin film within 1 s by YouTube link
#: and 6/7 from a 30 s base64 window. `3.1-flash-lite` put a boundary every second whatever was
#: on screen: descriptions only. There is no `best` row yet (`gemini-4-neon` is not measured), so
#: an ask for `best` (eyes asks for it) is served by `standard`, the best row there is.
#:
#: **Transcript.** `whisper-1`: 4.8% word disagreement, segment starts a median 0.2 s off, every
#: time a whole second, $0.006 a minute. **A Gemini model never goes in a transcript slot**: its
#: audio times drifted up to 30 s early, and a test says so. No `fast` or `best` row yet.
GEMINI_VIDEO_TOKENS_PER_S = 91.0
MODEL_TABLE: dict[tuple[str, str], Model] = {
    (r.LEVEL_FAST, SHAPE_VIDEO): Model(
        "google/gemini-3.1-flash-lite",
        prompt_usd_per_token=0.25e-6,
        completion_usd_per_token=1.5e-6,
        youtube=True,
        video_tokens_per_s=GEMINI_VIDEO_TOKENS_PER_S,
        serves_tight_time=False,
    ),
    (r.LEVEL_STANDARD, SHAPE_VIDEO): Model(
        "google/gemini-3.5-flash",
        prompt_usd_per_token=1.5e-6,
        completion_usd_per_token=9e-6,
        youtube=True,
        video_tokens_per_s=GEMINI_VIDEO_TOKENS_PER_S,
    ),
    (r.LEVEL_STANDARD, SHAPE_TRANSCRIPT): Model(
        "openai/whisper-1", usd_per_audio_second=0.006 / 60, time_coarse=True
    ),
    (r.LEVEL_FAST, SHAPE_TEXT): Model(
        "google/gemini-3.1-flash-lite",
        prompt_usd_per_token=0.25e-6,
        completion_usd_per_token=1.5e-6,
    ),
    (r.LEVEL_STANDARD, SHAPE_TEXT): Model(
        "google/gemini-3.5-flash", prompt_usd_per_token=1.5e-6, completion_usd_per_token=9e-6
    ),
    (r.LEVEL_BEST, SHAPE_TEXT): Model(
        "google/gemini-4-neon", prompt_usd_per_token=3e-6, completion_usd_per_token=15e-6
    ),
}


def is_tight(ask: r.Ask) -> bool:
    """Whether the ask needs times good to a second or better, or frame-exact ones."""
    time = ask.need.time
    if time is None:
        return False
    return bool(time.frame_exact) or (time.precision_s is not None and time.precision_s <= 1.0)


class OpenRouterBackend:
    """`Backend` for OpenRouter. Built per user, for one task."""

    name = r.ROUTE_OPENROUTER

    def __init__(
        self,
        *,
        key: Callable[[], Secret | None],
        ledger: SpendLedger,
        cap_usd: float,
        models: Mapping[tuple[str, str], Model] | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        base_url: str = BASE_URL,
        referer: str = "https://your-project-id.web.app",
    ) -> None:
        self._key = key
        self._ledger = ledger
        self._cap = cap_usd
        self._models = MODEL_TABLE if models is None else models
        self._task_id = task_id
        self._run_id = run_id
        self._sleep = sleep
        self._base = base_url.rstrip("/")
        self._referer = referer

    # ---------------------------------------------------------------------- the entry points

    def ask(self, ask: r.Ask) -> r.Answer:
        kind = _kind_of(ask)
        shape = _shape_of(ask, kind)
        model = self._model_for(ask, shape)
        if model is None:
            return _declined(
                kind,
                "no_model",
                f"no OpenRouter model is set for level {ask.need.level or r.LEVEL_STANDARD!r} "
                f"and {shape}"
                + (" with a tight time" if is_tight(ask) else "")
                + " yet, so nothing was sent",
            )
        if not ask.spend.allow_paid:
            return _declined(
                kind, "unavailable", "OpenRouter is a paid route and this ask does not allow paid"
            )
        try:
            seconds = _seconds_of(ask, shape)
        except r.RouterError as error:
            return _declined(kind, "bad_input", str(error))
        estimate = _estimate_usd(ask, model, shape, seconds)

        refusal = self._check_money(ask, kind, estimate)
        if refusal is not None:
            return refusal

        try:
            secret = self._key()
        except ConnectionKeyError as error:
            return _declined(
                kind, "unavailable", f"the OpenRouter key could not be opened: {error}"
            )
        if secret is None:
            return _declined(kind, "no_key", "no OpenRouter key is stored for this user")

        try:
            if shape == SHAPE_TRANSCRIPT:
                answer, generation_hint = self._transcribe(ask, model, secret, seconds)
            else:
                answer, generation_hint = self._chat(ask, model, secret, shape, kind)
        except _Declined as stop:
            return _declined(kind, stop.reason, stop.message)

        self._settle(ask, answer, model, kind, estimate, generation_hint, secret)
        _scrub(answer, secret)
        return answer

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        # OpenRouter answers synchronously, so there is never a job to read.
        return answer

    def measure(self, ask: r.Ask) -> r.Estimate:
        kind = _kind_of(ask)
        shape = _shape_of(ask, kind)
        model = self._model_for(ask, shape)
        if model is None:
            raise r.RouterError("no OpenRouter model is set for this ask yet", code="no_model")
        seconds = _seconds_of(ask, shape)
        estimate = _estimate_usd(ask, model, shape, seconds)
        return r.Estimate(
            budget_usd=estimate,
            estimated_cost_usd=estimate,
            model=model.slug,
            duration_s=seconds,
            max_output_tokens=ask.max_output_tokens or DEFAULT_OUTPUT_TOKENS,
            price={
                "promptUsdPerToken": model.prompt_usd_per_token,
                "completionUsdPerToken": model.completion_usd_per_token,
            },
        )

    def _model_for(self, ask: r.Ask, shape: str) -> Model | None:
        """The model for this ask's level and shape.

        * A level with a row gets it, unless the model cannot serve a tight time
          (`serves_tight_time` False) and the ask needs one: then the next level up that can.
          Paying for boundaries that are wrong is the one thing a tight ask must not do.
        * A level with **no** row gets the best row *below* it, never one above: asking for
          `best` where only `standard` is measured is served by `standard` (the answer names the
          model that answered), and asking for `fast` where only `standard` is measured is not
          served by a dearer model nobody asked for.
        """
        level = ask.need.level or r.LEVEL_STANDARD
        if level not in r.LEVELS:
            model = self._models.get((level, shape))
            return model
        tight = is_tight(ask)
        position = r.LEVELS.index(level)
        own = self._models.get((level, shape))
        if own is not None:
            if own.serves_tight_time or not tight:
                return own
            above = r.LEVELS[position + 1 :]
        else:
            above = ()
            for lower in reversed(r.LEVELS[:position]):
                model = self._models.get((lower, shape))
                if model is not None and (model.serves_tight_time or not tight):
                    return model
        for candidate in above:
            model = self._models.get((candidate, shape))
            if model is not None and model.serves_tight_time:
                return model
        return None

    # ------------------------------------------------------------------------------ money

    def _check_money(self, ask: r.Ask, kind: str, estimate: float) -> r.Answer | None:
        """A declined answer when the ask must not be made, else None. Nothing is spent here."""
        ceiling = ask.spend.ceiling_usd
        if ceiling is not None and estimate > ceiling:
            return _declined(
                kind,
                "over_cap",
                f"this ask is estimated at ${estimate:.2f}, over its ${ceiling:.2f} ceiling",
            )
        if self._ledger.recorded(ask.request_id):
            # OpenRouter has no id to rejoin the first job by, so asking again would pay twice
            # for an answer that was already paid for and not kept.
            return _declined(
                kind, "other", "this ask was already made and paid for under the same id"
            )
        spent = self._ledger.spent_usd()
        if not check_budget(spent, self._cap, estimate):
            return _declined(
                kind,
                "month_cap",
                f"${spent:.2f} spent of a ${self._cap:.2f} monthly OpenRouter cap, and this ask "
                f"is estimated at ${estimate:.2f}",
            )
        return None

    def _settle(
        self,
        ask: r.Ask,
        answer: r.Answer,
        model: Model,
        kind: str,
        estimate: float,
        generation_id: str | None,
        secret: Secret,
    ) -> None:
        """Price what happened from OpenRouter's own books, and write it to the user's ledger."""
        usage_cost = answer.cost_usd
        generation = self._generation(generation_id, secret) if generation_id else None
        total = generation.get("total_cost") if generation else None
        if isinstance(total, int | float) and not isinstance(total, bool):
            cost, complete = float(total), True
        elif usage_cost is not None:
            cost, complete = float(usage_cost), False
        elif answer.status == r.STATUS_DONE or generation_id:
            # An answer came back (or a generation was made) and nobody told us the price: the
            # estimate is the best figure there is, and the answer says it is not the bill.
            cost, complete = estimate, False
        else:
            # A 402, a 429 or a plain error: no generation was made, so nothing was billed.
            cost, complete = 0.0, True
        answer.cost_usd = cost
        answer.cost_complete = complete
        answer.answered_by.cost_usd = cost
        answer.answered_by.cost_complete = complete
        answer.over_cap = bool(ask.spend.ceiling_usd is not None and cost > ask.spend.ceiling_usd)
        if generation and generation.get("provider_name"):
            answer.answered_by.surface = str(generation["provider_name"])
        if cost > 0 or answer.status == r.STATUS_DONE:
            answer.ledgered = self._ledger.record(
                ask.request_id,
                model=model.slug,
                cost_usd=cost,
                cost_complete=complete,
                estimate_usd=estimate,
                kind=kind,
                generation_id=generation_id,
                task_id=self._task_id,
                run_id=self._run_id,
            )

    def _generation(self, generation_id: str, secret: Secret) -> dict[str, Any] | None:
        """`GET /generation?id=`: OpenRouter's own record of the cost. It can lag, so it is tried
        a few times; if it never answers, the answer says its cost is not complete."""
        url = f"{self._base}/generation?id={quote(generation_id, safe='-')}"
        for attempt in range(GENERATION_TRIES):
            status, body = self._http("GET", url, secret, None, timeout=30)
            data = body.get("data") if isinstance(body, dict) else None
            if status == 200 and isinstance(data, dict):
                return data
            if attempt + 1 < GENERATION_TRIES:
                self._sleep(GENERATION_WAIT_S * (attempt + 1))
        return None

    # ----------------------------------------------------------------------------- the calls

    def _chat(
        self, ask: r.Ask, model: Model, secret: Secret, shape: str, kind: str
    ) -> tuple[r.Answer, str | None]:
        parts: list[dict[str, Any]] = [{"type": "text", "text": _prompt_of(ask)}]
        provider: dict[str, Any] | None = None
        if shape == SHAPE_VIDEO:
            assert ask.media is not None
            if _is_youtube(ask.media.url):
                if not model.youtube:
                    raise _Declined(
                        "bad_input",
                        "this model cannot read a YouTube link and the file is not here to "
                        "send: upload the video instead",
                    )
                parts.append({"type": "video_url", "video_url": {"url": ask.media.url}})
                provider = {"order": [GOOGLE_AI_STUDIO], "allow_fallbacks": False}
            else:
                parts.append(
                    {
                        "type": "video_url",
                        "video_url": {"url": self._data_url(ask.media, model, "video/mp4")},
                    }
                )
        elif shape == SHAPE_AUDIO:
            assert ask.media is not None
            data, fmt = self._audio_bytes(ask.media, model)
            parts.append({"type": "input_audio", "input_audio": {"data": data, "format": fmt}})

        payload: dict[str, Any] = {
            "model": model.slug,
            "messages": [{"role": "user", "content": parts}],
            "max_tokens": ask.max_output_tokens or DEFAULT_OUTPUT_TOKENS,
        }
        if ask.output_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "answer", "strict": True, "schema": ask.output_schema},
            }
        if provider is not None:
            payload["provider"] = provider

        status, body = self._http("POST", f"{self._base}/chat/completions", secret, payload)
        return self._chat_answer(ask, model, kind, status, body)

    def _chat_answer(
        self, ask: r.Ask, model: Model, kind: str, status: int, body: Any
    ) -> tuple[r.Answer, str | None]:
        failed = _failure_of(status, body, kind, model)
        if failed is not None:
            return failed, None
        choice = (body.get("choices") or [{}])[0] if isinstance(body, dict) else {}
        message = choice.get("message") or {}
        generation_id = body.get("id") if isinstance(body.get("id"), str) else None
        refusal = message.get("refusal")
        if choice.get("finish_reason") == "content_filter" or refusal:
            return (
                _refused(kind, model, str(refusal or "the model's content filter")),
                generation_id,
            )
        if isinstance(body.get("error"), dict):
            failed = _failed(kind, model, "other", _brief(body["error"].get("message")))
            return failed, generation_id
        content = message.get("content")
        text = content if isinstance(content, str) else None
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        answer = r.Answer(
            kind=kind,
            status=r.STATUS_DONE if text else r.STATUS_FAILED,
            finished=True,
            answer=text,
            reason=None if text else "other",
            error=None if text else "OpenRouter returned no text",
            usage=_usage_map(usage),
            cost_usd=usage.get("cost") if isinstance(usage.get("cost"), int | float) else None,
            answered_by=_answered_by(model, usage),
            backend_status="done",
            model=model.slug,
            route=ROUTE_PAID,
            way="file" if ask.media else None,
            fps=None,
            raw_reply=None,
        )
        if text and ask.output_schema is not None:
            answer.schema_ok = _parses(text)
        return answer, generation_id

    def _transcribe(
        self, ask: r.Ask, model: Model, secret: Secret, seconds: float
    ) -> tuple[r.Answer, str | None]:
        assert ask.media is not None
        data, fmt = self._audio_bytes(ask.media, model)
        payload = {
            "model": model.slug,
            "input_audio": {"data": data, "format": fmt},
            "response_format": "verbose_json",
            "timestamp_granularities": ["segment"],
        }
        status, body = self._http("POST", f"{self._base}/audio/transcriptions", secret, payload)
        failed = _failure_of(status, body, r.KIND_AUDIO, model)
        if failed is not None:
            return failed, None
        offset = float(ask.media.start_s or 0.0)
        segments = [
            {
                "start": round(offset + float(seg["start"]), 3),
                "end": round(offset + float(seg["end"]), 3),
                "text": str(seg.get("text") or "").strip(),
            }
            for seg in (body.get("segments") or [])
            if isinstance(seg, dict)
            and isinstance(seg.get("start"), int | float)
            and isinstance(seg.get("end"), int | float)
        ]
        text = body.get("text") if isinstance(body.get("text"), str) else None
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        answer = r.Answer(
            kind=r.KIND_AUDIO,
            status=r.STATUS_DONE if text is not None else r.STATUS_FAILED,
            finished=True,
            answer=text,
            segments=segments,
            #: Timed only when OpenRouter returned segments: plain `text` is a transcript
            #: with no times, which a caller that needs times must not take for one.
            timed=bool(segments),
            #: Whole-second times are not what a tight ask wanted. Said `False`, never guessed
            #: `True` for a model that is not coarse: no time asked, or no claim, stays `None`.
            meets_time=False if model.time_coarse and is_tight(ask) else None,
            notes=[r.NOTE_TIMES_COARSE] if model.time_coarse else [],
            reason=None if text is not None else "other",
            error=None if text is not None else "OpenRouter returned no transcript",
            usage=_usage_map(usage),
            cost_usd=usage.get("cost") if isinstance(usage.get("cost"), int | float) else None,
            answered_by=_answered_by(model, usage),
            backend_status="done",
            model=model.slug,
            route=ROUTE_PAID,
            way="file",
        )
        return answer, body.get("id") if isinstance(body.get("id"), str) else None

    # --------------------------------------------------------------------------- the wire

    def _http(
        self,
        method: str,
        url: str,
        secret: Secret,
        payload: dict[str, Any] | None,
        timeout: float = HTTP_TIMEOUT_S,
    ) -> tuple[int, Any]:
        """One request. Returns `(status, parsed JSON or None)`; never raises on an HTTP status.

        The key goes into the `Authorization` header here and nowhere else: not into a log line,
        an error message or a returned value. A transport failure is reported by its type only,
        because a library's message can carry the request it was sending.
        """
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(  # noqa: S310 - fixed https base
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {secret.reveal()}",
                "Content-Type": "application/json",
                "HTTP-Referer": self._referer,
                "X-Title": "vid2lang",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                return response.status, _json(response.read())
        except urllib.error.HTTPError as error:
            try:
                return error.code, _json(error.read())
            finally:
                error.close()
        except TimeoutError:
            raise _Declined("timeout", "OpenRouter did not answer in time") from None
        except (urllib.error.URLError, OSError) as error:
            raise _Declined(
                "unavailable", f"could not reach OpenRouter ({type(error).__name__})"
            ) from None

    def _fetch(self, url: str, limit: int) -> bytes:
        """The bytes behind a handoff link, bounded. Used only for a file we must send inline."""
        request = urllib.request.Request(url, method="GET")  # noqa: S310
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:  # noqa: S310
                blob = response.read(limit + 1)
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise _Declined(
                "bad_input", f"the file could not be read to send it ({type(error).__name__})"
            ) from None
        if len(blob) > limit:
            raise _Declined(
                "bad_input", f"the file is over {limit // (1024 * 1024)} MB, too big to send inline"
            )
        return blob

    def _limit(self, model: Model) -> int:
        return min(model.max_inline_bytes or HARD_INLINE_LIMIT_BYTES, HARD_INLINE_LIMIT_BYTES)

    def _data_url(self, media: r.Media, model: Model, default_mime: str) -> str:
        blob = self._fetch(media.url, self._limit(model))
        return f"data:{media.mime or default_mime};base64,{base64.b64encode(blob).decode()}"

    def _audio_bytes(self, media: r.Media, model: Model) -> tuple[str, str]:
        blob = self._fetch(media.url, self._limit(model))
        fmt = _AUDIO_FORMATS.get((media.mime or "").lower(), "mp3")
        return base64.b64encode(blob).decode(), fmt


# --------------------------------------------------------------------------------- helpers


class _Declined(Exception):
    """An ask that ended before it could be answered, with the reason code and the words."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _scrub(answer: r.Answer, secret: Secret) -> None:
    """The key out of every text field of an answer, in case a provider echoed it back."""
    plain = secret.reveal()
    if not plain:
        return
    for name in ("error", "refusal_detail", "answer", "raw_reply"):
        value = getattr(answer, name, None)
        if isinstance(value, str) and plain in value:
            setattr(answer, name, value.replace(plain, "[key]"))


def _kind_of(ask: r.Ask) -> str:
    modalities = ask.need.modalities_in
    if r.MODALITY_VIDEO in modalities:
        return r.KIND_VIDEO
    if r.MODALITY_AUDIO in modalities:
        return r.KIND_AUDIO
    return r.KIND_TEXT


def _shape_of(ask: r.Ask, kind: str) -> str:
    if kind == r.KIND_VIDEO:
        return SHAPE_VIDEO
    if kind == r.KIND_AUDIO:
        return SHAPE_TRANSCRIPT if ask.need.modality_out == r.OUT_TRANSCRIPT else SHAPE_AUDIO
    return SHAPE_TEXT


def _seconds_of(ask: r.Ask, shape: str) -> float:
    if shape == SHAPE_TEXT:
        return 0.0
    media = ask.media
    if media is None:
        raise r.RouterError("an ask about media carries the media")
    if shape == SHAPE_VIDEO and _is_youtube(media.url):
        # A link is read whole and billed whole, whatever part of it the prompt asks about.
        if not media.duration_s or media.duration_s <= 0:
            raise r.RouterError(
                "the length of the whole video is not known, so what a link to it would cost "
                "cannot be checked"
            )
        return float(media.duration_s)
    if media.start_s is None or media.end_s is None or media.end_s <= media.start_s:
        raise r.RouterError(
            "the length of the media is not known, so what it would cost cannot be checked"
        )
    return float(media.end_s - media.start_s)


def _estimate_usd(ask: r.Ask, model: Model, shape: str, seconds: float) -> float:
    if shape == SHAPE_TRANSCRIPT and model.usd_per_audio_second is not None:
        return seconds * model.usd_per_audio_second
    media_tokens = 0.0
    if shape == SHAPE_VIDEO:
        media_tokens = seconds * model.video_tokens_per_s
    elif shape in (SHAPE_AUDIO, SHAPE_TRANSCRIPT):
        media_tokens = seconds * model.audio_tokens_per_s
    prompt_tokens = len(_prompt_of(ask)) / 4 + media_tokens
    output_tokens = ask.max_output_tokens or DEFAULT_OUTPUT_TOKENS
    return (
        prompt_tokens * model.prompt_usd_per_token
        + output_tokens * model.completion_usd_per_token
    )


def _prompt_of(ask: r.Ask) -> str:
    """The prompt, with the transcript lines the caller sent along, as text."""
    lines = ask.media.transcript if ask.media is not None else r.UNSET
    if lines is r.UNSET or lines is None:
        return ask.prompt
    return f"{ask.prompt}\n\nTranscript lines (seconds of the original video):\n{json.dumps(lines)}"


def _is_youtube(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com"}


def _json(blob: bytes) -> Any:
    try:
        return json.loads(blob.decode("utf-8", "replace"))
    except ValueError:
        return None


def _parses(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _brief(value: Any, limit: int = 300) -> str:
    return str(value or "no detail")[:limit]


def _usage_map(usage: dict[str, Any]) -> dict[str, Any]:
    """OpenRouter's usage in the keys every caller already reads (`inputTokens`, ...)."""
    details = usage.get("completion_tokens_details")
    cached = usage.get("prompt_tokens_details")
    out: dict[str, Any] = {}
    for ours, theirs in (
        ("inputTokens", usage.get("prompt_tokens", usage.get("input_tokens"))),
        ("outputTokens", usage.get("completion_tokens", usage.get("output_tokens"))),
        ("totalTokens", usage.get("total_tokens")),
        ("thoughtTokens", details.get("reasoning_tokens") if isinstance(details, dict) else None),
        ("cachedTokens", cached.get("cached_tokens") if isinstance(cached, dict) else None),
    ):
        if isinstance(theirs, int | float) and not isinstance(theirs, bool):
            out[ours] = int(theirs)
    return out


def _answered_by(model: Model, usage: dict[str, Any]) -> r.AnsweredBy:
    return r.AnsweredBy(
        tier=r.TIER_PAID,
        surface="openrouter",
        channel="api",
        model=model.slug,
        way="file",
        usage=_usage_map(usage) or None,
    )


def _who(model: Model) -> r.AnsweredBy:
    return r.AnsweredBy(tier=r.TIER_PAID, surface="openrouter", channel="api", model=model.slug)


def _declined(kind: str, reason: str, message: str) -> r.Answer:
    """Nothing was sent and nothing was billed."""
    return r.Answer(
        kind=kind,
        status=r.STATUS_FAILED,
        finished=True,
        reason=reason,
        error=message,
        declined=True,
        cost_usd=0.0,
        backend_status="failed",
        backend=r.ROUTE_OPENROUTER,
    )


def _failed(kind: str, model: Model, reason: str, message: str) -> r.Answer:
    """The call was made and did not give an answer."""
    return r.Answer(
        kind=kind,
        status=r.STATUS_FAILED,
        finished=True,
        reason=reason,
        error=message,
        model=model.slug,
        answered_by=_who(model),
        backend_status="failed",
    )


def _refused(kind: str, model: Model, detail: str) -> r.Answer:
    """A content refusal: final, and the reason a caller must never take to another backend."""
    return r.Answer(
        kind=kind,
        status=r.STATUS_REFUSED,
        finished=True,
        reason="content",
        refusal_kind=r.CONTENT_REFUSALS[0],
        refusal_detail=_brief(detail),
        error=_brief(detail),
        model=model.slug,
        answered_by=_who(model),
        backend_status="refused",
    )


def _failure_of(status: int, body: Any, kind: str, model: Model) -> r.Answer | None:
    """The answer for an HTTP status that is not a success, or None for a 2xx."""
    if 200 <= status < 300:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    meta = error.get("metadata") if isinstance(error, dict) else None
    message = _brief(error.get("message") if isinstance(error, dict) else None)
    error_type = meta.get("error_type") if isinstance(meta, dict) else None
    if status == 403 and (
        error_type == "content_policy_violation"
        or (isinstance(meta, dict) and ("reasons" in meta or "flagged_input" in meta))
    ):
        return _refused(kind, model, message)
    if status == 402:
        return _failed(
            kind,
            model,
            "over_cap",
            f"OpenRouter says the key's limit or the account's credits are used up: {message}",
        )
    if status == 429:
        failed = _failed(kind, model, "unavailable", f"OpenRouter is rate limiting: {message}")
        failed.retryable = True
        return failed
    if status in (408, 504, 524):
        return _failed(kind, model, "timeout", f"OpenRouter timed out (HTTP {status}): {message}")
    if status == 401:
        return _failed(kind, model, "no_key", "OpenRouter would not accept the stored key")
    if status in (400, 413, 422):
        return _failed(
            kind, model, "bad_input", f"OpenRouter refused the request ({status}): {message}"
        )
    return _failed(kind, model, "unavailable", f"OpenRouter failed (HTTP {status}): {message}")
