"""The router's bloomwinnow backend: generic asks mapped onto today's exact request fields.

This is the only place that knows bloomwinnow's words: `kind`, `channel` (`web`, `cli`, `api`),
`spend.capUsd`, the `video` object. Everything above it speaks `router`'s vocabulary. In stage 2
(bloomwinnow's general ask, `need` / `spend.allowPaid`) **this file's mapping changes and no
caller does**.

**Stage 1 changes nothing on the wire.** Each mapping below reproduces, field for field and key
for key, the request a caller built for itself before the router existed, and
`tests/test_router_golden.py` holds the bytes. Two orderings are load-bearing and easy to
break: the `video` object's keys (`video_object`'s order, then `mime` last, as the callers
appended it) and the `channel` list's order (a video ask offers `web` then `cli`, an audio ask
`cli` then `web`, and the paid call is always last).

The three clients (text, video, audio) stay as they are; this wraps them. A `BloomwinnowBackend`
is built with whichever of the three a caller has, and an ask of a kind it has none for is
refused in words rather than raising a bare `AttributeError`.
"""

from __future__ import annotations

from typing import Any

from . import bloomwinnow_general as general
from . import router as r
from .bloomwinnow import TextAnswer
from .bloomwinnow_audio import AudioJob, audio_object
from .bloomwinnow_video import (
    CHANNEL_API,
    CHANNEL_CLI,
    CHANNEL_WEB,
    ROUTE_API,
    ROUTE_SUBSCRIPTION,
    VideoJob,
    answered_free,
    input_token_ratio,
    route_of,
    schema_failure_is_final,
    video_object,
)

#: The paid model an explicit level names. A level that is not here means "the backend's own
#: default model", which is what every ask without a `model` got before. `best` is the model
#: eyes has always named; a test pins it to `eyes.MODEL` so the two cannot drift.
PAID_MODELS = {r.LEVEL_BEST: "gemini-4-neon"}

_CHANNEL_OF_SURFACE = {r.SURFACE_SITE: CHANNEL_WEB, r.SURFACE_PROGRAM: CHANNEL_CLI}


def kind_of(ask: r.Ask) -> str:
    """Which of bloomwinnow's three kinds of ask this is, from what goes in and what comes out."""
    if r.MODALITY_AUDIO in ask.need.modalities_in:
        return r.KIND_AUDIO
    if r.MODALITY_VIDEO in ask.need.modalities_in:
        return r.KIND_VIDEO
    return r.KIND_TEXT


def channels_of(ask: r.Ask) -> list[str] | None:
    """The `channel` list: the placement's surfaces in order, then `api` if paid may answer.

    **`None` is not `[]` and is not `["api"]`.** No placement is "send no `channel`", which the
    gateway reads as its default (the paid call alone for a video ask) and which is a different
    request on the wire from `["api"]`. Both are in use, and both are pinned by a golden.
    """
    if ask.placement is None:
        return None
    out = [_CHANNEL_OF_SURFACE[s] for s in ask.placement.surfaces]
    if ask.spend.allow_paid:
        out.append(CHANNEL_API)
    if not out:
        raise r.RouterError("nothing may answer this ask: no surface is allowed and paid is off")
    return out


def video_of(ask: r.Ask) -> dict[str, Any]:
    """The `video` object, built by the function that holds its invariants, then `mime` last."""
    media = ask.media
    if media is None or media.kind != r.MODALITY_VIDEO:
        raise r.RouterError("a video ask carries video media")
    model = PAID_MODELS.get(ask.need.level or "")
    video = video_object(
        media.url,
        start=media.start_s,
        end=media.end_s,
        fps=media.fps,
        resolution=media.resolution,
        processing=media.processing,
        model=model,
    )
    if media.mime:
        video["mime"] = media.mime
    return video


# ------------------------------------------------------------------------ the answers


def _cost_complete(status: str, tier: str | None, cost: float | None, reason: str | None) -> bool:
    """False when the cost is only a best reading.

    A cancelled `over_cap_stopped` job billed what ran and reports a floor; a paid answer that
    names no cost has not told us what it cost. A subscription answer and a refusal that never
    started anything have nothing to under-report.
    """
    if reason == r.OVER_CAP_STOPPED:
        return False
    if status == r.STATUS_DONE and tier == r.TIER_PAID:
        return cost is not None
    return True


def _generic_status(finished: bool, raw: str, content_refusal: bool) -> tuple[str, bool]:
    """`(status, declined)`. `declined` is the backend's own "refused", whatever it was about.

    **Read from the backend's status, not from `finished`.** A refused or failed job has ended
    whatever the flag says: callers have always read the outcome from the status, so that a
    refusal is never reported as "returned no output" because `finished` was false.
    """
    declined = raw == "refused"
    if raw in ("refused", "failed"):
        return (r.STATUS_REFUSED if content_refusal else r.STATUS_FAILED), declined
    if not finished:
        return r.STATUS_RUNNING, False
    return r.STATUS_DONE, False


def _opt(job: Any, name: str, default: Any = None) -> Any:
    """A provenance field of a job, or `default` when the job does not carry it.

    Real jobs carry all of them (they are dataclass fields). This is for the fields a caller
    never needed to branch on: a stand-in job written for what a caller reads, or a later
    version of the backend that drops one, must not turn a finished answer into an
    `AttributeError`. The core fields (status, answer, reason, ...) are read directly, so a
    typo there still fails loudly, and a test builds a real job with every field set to pin
    this mapping to the right names.
    """
    value = getattr(job, name, default)
    return default if value is None else value


def _video_answer(job: VideoJob) -> r.Answer:
    content = job.refusal_kind in r.CONTENT_REFUSALS
    status, declined = _generic_status(job.finished, job.status, content)
    route = route_of(job)
    tier = None
    if status == r.STATUS_DONE:
        tier = r.TIER_SUB if route == ROUTE_SUBSCRIPTION else r.TIER_PAID
    measured = (
        {
            "tokens": job.measured.tokens,
            "estimatedCostUsd": job.measured.estimated_cost_usd,
            "basis": job.measured.basis,
            "staticEstimatedCostUsd": job.measured.static_estimated_cost_usd,
            "agenticMinutes": job.measured.agentic_minutes,
        }
        if job.measured
        else {}
    )
    seat = job.seat or {}
    return r.Answer(
        kind=r.KIND_VIDEO,
        status=status,
        finished=job.finished,
        handle=job.video_id,
        answer=job.answer,
        schema_ok=job.schema_ok,
        answered_by=r.AnsweredBy(
            tier=tier,
            surface=seat.get("surface") if isinstance(seat.get("surface"), str) else None,
            channel=job.answered_by,
            model=seat.get("model") if isinstance(seat.get("model"), str) else None,
            way=job.way,
            fps=job.fps,
            cost_usd=job.cost_usd,
            usage=job.usage or None,
            cost_complete=_cost_complete(status, tier, job.cost_usd, job.reason),
        ),
        cost_usd=job.cost_usd,
        cost_complete=_cost_complete(status, tier, job.cost_usd, job.reason),
        over_cap=job.over_cap,
        usage=job.usage if isinstance(job.usage, dict) else {},
        reason=job.reason,
        error=job.error,
        retryable=job.retryable,
        declined=declined,
        refusal_kind=job.refusal_kind,
        refusal_detail=job.refusal_detail,
        backend_status=job.status,
        seat=seat,
        passed_over=_opt(job, "passed_over", []),
        placed_passed_over=_opt(job, "placed_passed_over", []),
        fell_over=bool(_opt(job, "fell_over", False)),
        free=answered_free(job),
        route=route,
        schema_failure_final=schema_failure_is_final(job),
        input_token_ratio=input_token_ratio(job),
        way=job.way,
        fps=job.fps,
        frames=_opt(job, "frames"),
        sheets=_opt(job, "sheets"),
        saw=job.saw,
        heard=job.heard,
        searched=_opt(job, "searched"),
        tools=_opt(job, "tools"),
        ignored=_opt(job, "ignored", []),
        offset_seconds=_opt(job, "offset_seconds"),
        offset_exact=_opt(job, "offset_exact"),
        cut=_opt(job, "cut", []),
        reply_shape=job.reply_shape,
        raw_reply=job.raw_reply,
        repaired=bool(_opt(job, "repaired", False)),
        measured=measured,
        ratio=job.ratio,
        payment=_opt(job, "payment", {}),
    )


def _audio_answer(job: AudioJob) -> r.Answer:
    #: Any refusal detail, or the contract's own `refused` reason, is a content refusal for
    #: audio: its refusal kinds are not the video list's, and `_typed_failure` has always read
    #: them as one.
    content = bool(job.refusal_kind) or job.reason == "refused"
    status, declined = _generic_status(job.finished, job.status, content)
    paid = job.answered_by == CHANNEL_API
    route = ROUTE_API if paid or job.answered_by is None else ROUTE_SUBSCRIPTION
    tier = (r.TIER_PAID if paid else r.TIER_SUB) if status == r.STATUS_DONE else None
    seat = job.seat or {}
    return r.Answer(
        kind=r.KIND_AUDIO,
        status=status,
        finished=job.finished,
        handle=job.audio_id,
        answer=job.answer,
        segments=job.segments,
        timed=job.timed,
        schema_ok=job.schema_ok,
        answered_by=r.AnsweredBy(
            tier=tier,
            surface=seat.get("site") or seat.get("surface"),
            channel=job.answered_by,
            model=job.model or seat.get("model"),
            cost_usd=job.cost_usd,
            usage=job.usage or None,
            cost_complete=_cost_complete(status, tier, job.cost_usd, job.reason),
        ),
        cost_usd=job.cost_usd,
        cost_complete=_cost_complete(status, tier, job.cost_usd, job.reason),
        over_cap=job.over_cap,
        usage=job.usage,
        reason=job.reason,
        error=job.error,
        retryable=job.retryable,
        declined=declined,
        refusal_kind=job.refusal_kind,
        refusal_detail=job.refusal_detail,
        paid_option=job.paid_option,
        backend_status=job.status,
        model=job.model,
        seat=seat,
        passed_over=job.passed_over,
        route=route,
        measured=job.measured,
        offset_seconds=job.offset_seconds,
        reply_shape=job.reply_shape,
        raw_reply=job.raw_reply,
        repaired=job.repaired,
        request_id=job.request_id,
    )


def _text_answer(answer: TextAnswer) -> r.Answer:
    """A text ask's answer. Held and ceiling states are `failed`, declined, with their reset."""
    base = r.Answer(kind=r.KIND_TEXT, model=answer.model, schema_ok=answer.schema_ok)
    if answer.ceiling_kind:
        base.status, base.finished, base.declined = r.STATUS_FAILED, True, True
        base.reason = f"ceiling:{answer.ceiling_kind}"
        base.ceiling_kind = answer.ceiling_kind
        base.ceiling_message = answer.ceiling_message
        base.error = answer.ceiling_message
        base.until = answer.until
        return base
    if answer.held_id or answer.unavailable_reason:
        base.status, base.finished, base.declined = r.STATUS_FAILED, True, True
        base.reason = answer.unavailable_reason or "held"
        base.until = answer.until
        base.handle = answer.held_id or None
        return base
    if answer.pending_run_id:
        base.status, base.finished, base.handle = r.STATUS_RUNNING, False, answer.pending_run_id
        return base
    base.status, base.finished = r.STATUS_DONE, True
    base.answer = answer.answer
    base.usage = answer.usage if isinstance(answer.usage, dict) else {}
    base.cost_usd, base.cost_complete = 0.0, True
    base.free, base.route = True, ROUTE_SUBSCRIPTION
    base.answered_by = r.AnsweredBy(
        tier=r.TIER_SUB, model=answer.model, cost_usd=0.0, cost_complete=True
    )
    return base


def answer_from(job: Any) -> r.Answer:
    """The `Answer` for one of this backend's own jobs, whichever kind."""
    if isinstance(job, VideoJob):
        return _video_answer(job)
    if isinstance(job, AudioJob):
        return _audio_answer(job)
    if isinstance(job, TextAnswer):
        return _text_answer(job)
    raise r.RouterError(f"{type(job).__name__} is not a job this backend answers with")


# ------------------------------------------------------------------------- the backend


class BloomwinnowBackend:
    """bloomwinnow, reached through the three clients this worker already has."""

    name = "bloomwinnow"

    def __init__(
        self, text: Any = None, video: Any = None, audio: Any = None, general: Any = None
    ) -> None:
        self._text, self._video, self._audio = text, video, audio
        #: The general ask's client (§15.22), present only while its switch is on. It changes
        #: the **wire** and never who may ask: a kind with no client of its own is still refused.
        self._general = general

    def _need(self, client: Any, kind: str) -> Any:
        if client is None:
            raise r.RouterError(f"this worker has no bloomwinnow client for {kind} asks")
        return client

    def ask(self, ask: r.Ask) -> r.Answer:
        kind = kind_of(ask)
        if self._general is not None and general.expressible(ask, kind):
            return self._ask_general(ask, kind)
        if kind == r.KIND_TEXT:
            return self._ask_text(ask)
        if kind == r.KIND_VIDEO:
            return self._ask_video(ask)
        return self._ask_audio(ask)

    def _ask_text(self, ask: r.Ask) -> r.Answer:
        client = self._need(self._text, "text")
        if ask.deadline_s is None:
            raise r.RouterError("a text ask names how long to wait for its answer")
        answer = client.ask_and_wait(
            ask.prompt,
            ask.request_id,
            deadline_seconds=ask.deadline_s,
            urgency=ask.urgency,
            output_schema=ask.output_schema,
        )
        return _text_answer(answer)

    def _ask_video(self, ask: r.Ask) -> r.Answer:
        client = self._need(self._video, "video")
        kwargs: dict[str, Any] = {
            "prompt": ask.prompt,
            "video": video_of(ask),
            "request_id": ask.request_id,
            "cap_usd": ask.spend.ceiling_usd,
            "output_schema": ask.output_schema,
            "channel": channels_of(ask),
        }
        # Only what the caller gave: an absent transcript and a `None` one are different
        # keyword arguments, and a stand-in written against either must keep seeing it.
        assert ask.media is not None
        if ask.media.transcript is not r.UNSET:
            kwargs["transcript"] = ask.media.transcript
        if ask.max_output_tokens is not None:
            kwargs["max_output_tokens"] = ask.max_output_tokens
        return _video_answer(client.ask(**kwargs))

    def _ask_audio(self, ask: r.Ask) -> r.Answer:
        client = self._need(self._audio, "audio")
        media = ask.media
        if media is None or media.kind != r.MODALITY_AUDIO:
            raise r.RouterError("an audio ask carries audio media")
        channel = channels_of(ask)
        if channel is None:
            raise r.RouterError("an audio ask names which capacity may answer it")
        job = client.ask_audio(
            media.url,
            ask.request_id,
            channel,
            start=media.start_s or 0.0,
            mime=media.mime,
            cap_usd=ask.spend.ceiling_usd if CHANNEL_API in channel else None,
        )
        return _audio_answer(job)

    def _build_general(self, ask: r.Ask, kind: str) -> dict[str, Any]:
        attachment: dict[str, Any] | None = None
        if kind == r.KIND_VIDEO:
            attachment = video_of(ask)
            assert ask.media is not None
            sent = ask.media.transcript
            surfaces = ask.placement.surfaces if ask.placement else ()
            # The old rule, in generic words: lines go along only where a chat site may answer.
            if sent is not r.UNSET and sent and r.SURFACE_SITE in surfaces:
                attachment["transcript"] = sent
        elif kind == r.KIND_AUDIO:
            media = ask.media
            if media is None or media.kind != r.MODALITY_AUDIO:
                raise r.RouterError("an audio ask carries audio media")
            attachment = audio_object(media.url, media.start_s or 0.0, media.mime)
        return general.ask_body(ask, kind, attachment)

    def _ask_general(self, ask: r.Ask, kind: str) -> r.Answer:
        """The same ask as `need` and `spend` (§15.22). The old clients still gate it: the video
        and audio switches, the key and the text switch decide whether this kind may be asked at
        all, and this only changes the request they would have made."""
        self._need({r.KIND_TEXT: self._text, r.KIND_VIDEO: self._video,
                    r.KIND_AUDIO: self._audio}[kind], kind)
        body = self._build_general(ask, kind)
        if kind != r.KIND_TEXT:
            return self._general.ask(body, kind)
        if ask.deadline_s is None:
            raise r.RouterError("a text ask names how long to wait for its answer")
        answer = self._general.ask_and_wait(body, kind, ask.deadline_s)
        if not answer.declined:
            counter = getattr(self._text, "count_started", None)
            if counter is not None:
                counter()
        return answer

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        if answer.handle is None:
            raise r.RouterError("there is nothing to read: the answer carries no handle")
        if answer.general:
            if self._general is None:
                raise r.RouterError("this job was made by the general ask, which is now off")
            return self._general.read(answer.kind, answer.handle, wait_s)
        if answer.kind == r.KIND_VIDEO:
            return _video_answer(self._need(self._video, "video").read(answer.handle, wait_s))
        if answer.kind == r.KIND_AUDIO:
            return _audio_answer(self._need(self._audio, "audio").read_audio(answer.handle, wait_s))
        return _text_answer(self._need(self._text, "text").read(answer.handle, wait_s))

    def general_request(self, ask: r.Ask) -> dict[str, Any] | None:
        """The body the general ask would send for this ask, or None where it cannot be spelled
        (the paid call alone) or there is no general client. Sends nothing."""
        kind = kind_of(ask)
        if self._general is None or not general.expressible(ask, kind):
            return None
        return self._build_general(ask, kind)

    def walk(self, ask: r.Ask) -> dict[str, Any]:
        """§15.22's free `measure`: the walk the ask would make, in order, and what it costs.

        Runs nothing and counts nothing, and answers in about a second. For the side-by-side
        harness; no caller of the daemon reads it.
        """
        body = self.general_request(ask)
        if body is None:
            raise r.RouterError("this ask has no general-ask form to measure")
        return self._general.measure(body)

    def measure(self, ask: r.Ask) -> r.Estimate:
        if kind_of(ask) != r.KIND_AUDIO:
            raise r.RouterError("only an audio ask is measured through the router so far")
        client = self._need(self._audio, "audio")
        media = ask.media
        if media is None or media.kind != r.MODALITY_AUDIO:
            raise r.RouterError("an audio ask carries audio media")
        measured = client.measure_audio(media.url, start=media.start_s or 0.0, mime=media.mime)
        return r.Estimate(
            budget_usd=measured.budget_usd,
            estimated_cost_usd=measured.estimated_cost_usd,
            model=measured.model,
            tokens=measured.tokens,
            duration_s=measured.duration_sec,
            max_output_tokens=measured.max_output_tokens,
            price=measured.price,
        )


# ------------------------------------------------------------------------ the entry points


def _router(config: Any = None, db: Any = None, **clients: Any) -> r.Router | None:
    if all(client is None for client in clients.values()):
        return None
    # After the legacy clients, so a worker with no key or a switch off reads nothing more.
    return r.Router(
        {"bloomwinnow": BloomwinnowBackend(**clients, general=general.client_for(config, db))}
    )


def comparison_routers(key: str) -> tuple[r.Router, r.Router]:
    """Two routers over the same bloomwinnow key, for the side-by-side harness: the old fields
    and the general ask. Built from the key alone, deliberately **not** gated by the daemon's
    switches (`videoSub`, `generalAsk`): the harness exists to measure before they are flipped."""
    from . import bloomwinnow, bloomwinnow_audio, bloomwinnow_video

    def clients() -> dict[str, Any]:
        return {
            "text": bloomwinnow.BloomwinnowText(key),
            "video": bloomwinnow_video.BloomwinnowVideo(key),
            "audio": bloomwinnow_audio.BloomwinnowAudio(key),
        }

    old = r.Router({"bloomwinnow": BloomwinnowBackend(**clients())})
    new = r.Router(
        {"bloomwinnow": BloomwinnowBackend(**clients(), general=general.BloomwinnowGeneral(key))}
    )
    return old, new


def text_router(config: Any, db: Any) -> r.Router | None:
    """The router for text asks, or None when the key or the text switch is off."""
    from . import bloomwinnow

    return _router(config, db, text=bloomwinnow.client_for(config, db))


def video_router(config: Any, db: Any) -> r.Router | None:
    """The router for video asks, or None when the key or the video switch is off."""
    from . import bloomwinnow_video

    return _router(config, db, video=bloomwinnow_video.client_for(config, db))


def audio_router(config: Any, db: Any = None) -> r.Router | None:
    """The router for audio asks, or None when there is no key.

    `db` is only for the general ask's switch: without it the old fields are always used.
    """
    from . import bloomwinnow_audio

    return _router(config, db, audio=bloomwinnow_audio.client_for(config))
