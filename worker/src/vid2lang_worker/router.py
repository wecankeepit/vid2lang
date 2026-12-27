"""The inference router: every AI ask the daemon makes goes through here.

Stage 1 of `docs/MULTI-USER.md` (§3.3). The daemon used to build bloomwinnow's request itself
in five places (transcription, analysis, eyes, eyes ranges, overview), each in bloomwinnow's
own terms: a `kind`, a `channel` list, a `panel`, a `spend` object. This module is the one
place that takes an ask in **generic terms** and hands back an answer in generic terms, so that
who answers (bloomwinnow today; OpenRouter in stage 3) is the router's business and not the
caller's.

**The ask** says what is needed, not where to get it:

* `need`: a level (`fast` | `standard` | `best`), the modalities going in and wanted back, how
  precise any time it gives must be, and whether a crowd of models should answer (`off` |
  `synthesize`; there is no `judge`, which the owner left out on 2026-12-19);
* `spend`: whether money may be spent, and the most one ask may cost;
* `placement`: which kinds of capacity may be tried, in order (stage 1's bridge, below);
* `media`: the file or link the ask is about, and how to read it;
* the prompt, the schema the answer must fit, and the request id.

**The answer** is modelled on bloomwinnow's general-ask draft (`docs/general-ask-draft.md` in
bloomwinnow, 2026-12-19) so that stage 2, switching the bloomwinnow backend to that
interface, is a change of *mapping* and not of any caller:

* `status` is `done`, `refused` or `failed` (or `running` while it is not finished). **`refused`
  means a content refusal and nothing else**: it is final and is never taken to a paid tier.
  Everything else that ended without an answer, a spend ceiling or "nothing could serve" or a
  bad input, is `failed` with a `reason` code;
* `answered_by`: one record of who answered, how and at what cost, the same shape for text,
  video and audio;
* `cost_usd`, `cost_complete` and `over_cap` on every outcome, a paid step that ran before the
  ask stopped included.

**What stage 1 does not do.** It changes nothing the owner sees. The only backend is
bloomwinnow (`router_bloomwinnow`), mapped onto exactly the `kind` / `channel` / `spend` /
`video` fields the callers sent before, and `tests/test_router_golden.py` holds the bytes to
that. Two things are bridges that stage 2 retires:

* `placement` is today's `channel` list in generic words (`site`, `program`, and paid when
  `spend.allow_paid`), because which seats may answer is still decided above the router (in
  `tasks.py`, from the size of the file and the owner's switches);
* a few detail fields on `Answer` (`way`, `saw`, `heard`, `payment`, ...) carry what bloomwinnow
  reports about how a seat read a video. They are provenance for the stored record; a backend
  that has no such thing leaves them `None`, and `None` means "nothing was reported".
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

# ------------------------------------------------------------------------ the vocabulary

LEVEL_FAST, LEVEL_STANDARD, LEVEL_BEST = "fast", "standard", "best"
LEVELS = (LEVEL_FAST, LEVEL_STANDARD, LEVEL_BEST)

MODALITY_TEXT, MODALITY_IMAGE, MODALITY_VIDEO, MODALITY_AUDIO = "text", "image", "video", "audio"
MODALITIES = (MODALITY_TEXT, MODALITY_IMAGE, MODALITY_VIDEO, MODALITY_AUDIO)

OUT_TEXT, OUT_JSON, OUT_TRANSCRIPT = "text", "json", "transcript"
OUTPUTS = (OUT_TEXT, OUT_JSON, OUT_TRANSCRIPT)

CROWD_OFF, CROWD_SYNTHESIZE = "off", "synthesize"
CROWDS = (CROWD_OFF, CROWD_SYNTHESIZE)

FRAME_EXACT_PREFERRED, FRAME_EXACT_REQUIRED = "preferred", "required"

#: Which tier answered. `sub` is the user's own subscriptions; `paid` is per-use money.
TIER_SUB, TIER_PAID = "sub", "paid"

#: Kinds of subscription capacity: a chat site, or a program on the user's machine.
SURFACE_SITE, SURFACE_PROGRAM = "site", "program"
SURFACES = (SURFACE_SITE, SURFACE_PROGRAM)

STATUS_DONE, STATUS_REFUSED, STATUS_FAILED, STATUS_RUNNING = "done", "refused", "failed", "running"

KIND_TEXT, KIND_VIDEO, KIND_AUDIO = "text", "video", "audio"

#: The route a job is given: who answers the AI. `docs/MULTI-USER.md` §2.
ROUTE_BLOOMWINNOW = "bloomwinnow"
#: In `Answer.notes` when a transcript's times are whole seconds (OpenRouter's whisper-1), so a
#: caller that did not ask for a tight time can still say what the times are.
NOTE_TIMES_COARSE = "times are whole seconds"
ROUTE_OPENROUTER = "openrouter"

#: Refusal kinds that are about the content. The only ones `status: "refused"` is made of.
#: `content` is bloomwinnow's general ask's word: its `refused` status is a content refusal and
#: nothing else, whatever kind the seat gave, so a kind it does not list still reads as one.
REFUSAL_CONTENT = "content"
CONTENT_REFUSALS = ("prohibited", "recitation", REFUSAL_CONTENT)

#: Reasons that are a ceiling that moves: nothing was spent and the work is held, not failed.
#: A run that treated `bad_file` as held would retry it on a clock forever.
HELD_REASONS = ("over_cap", "month_cap")

#: A paid agentic job cancelled partway because it ran past its budget. **Not held**: the money
#: is spent. See `Answer.cost_complete`.
OVER_CAP_STOPPED = "over_cap_stopped"

#: Reasons that mean the backend cannot pay for the ask on our behalf: plumbing, not content.
#: `over_cap` and `month_cap` are deliberately absent (the work is held, and falling back would
#: spend what the cap just declined), as are `unknown_price` and `bad_file`.
PLUMBING_REASONS = ("no_key", "key_unusable")
PLUMBING_CODE = "failed-precondition"

#: How long a caller may keep polling one job before calling it broken (§15.20's own job limit
#: is 45 minutes, plus a margin for the measure and whatever queue sits in front of it).
POLL_DEADLINE_SECONDS = 50 * 60

_ACCOUNT_ID = re.compile(r"\b(google|openai|anthropic)-[0-9a-f]{4,}\b", re.IGNORECASE)

#: The most a `video.transcript` may be as JSON (§15.20). Our transcripts routinely pass this on
#: a long video, so the trim is a normal path, not an error case.
TRANSCRIPT_MAX_BYTES = 200 * 1024


class RouterError(RuntimeError):
    """A failure the caller can read, whichever backend raised it.

    ``code`` is kept beside the message because the backend's own contract says to key on the
    code, and gives one code several wordings; a rule written against one wording misses the
    others. ``reason`` is set when this was raised from a refused or failed job rather than from
    a status.
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        code: str | None = None,
        reason: str | None = None,
        refusal_kind: str | None = None,
        refusal_detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.reason = reason
        #: What the job said about *why*, carried rather than left on the job. A `file_refused`
        #: is the one refusal a caller can act on (a window too big can be asked for again,
        #: shorter), and acting on it means reading the kind, not searching the message.
        self.refusal_kind = refusal_kind
        self.refusal_detail = refusal_detail


# ---------------------------------------------------------------------- reason helpers


def is_held_reason(reason: str | None) -> bool:
    """Whether a refusal is a ceiling that moves, in one place rather than three."""
    return reason in HELD_REASONS


def plumbing_reason(reason: str | None) -> str | None:
    """The fallback reason a refused job names, or None."""
    return reason if reason in PLUMBING_REASONS else None


def gateway_fallback_reason(error: BaseException) -> str | None:
    """Why this run should fall back to the direct Gemini path, or None to let it stand.

    **Keyed on ``code`` and ``status``, never on the message**, and deliberately narrow: a 400
    with any other code, or any other status, is not plumbing and must keep failing as it does.
    The one assumption is that ``failed-precondition`` is always about the key rather than the
    video; if that stops being true the fix is to narrow this, not to widen its callers.
    """
    if not isinstance(error, RouterError):
        return None
    if error.code == PLUMBING_CODE and error.status == 400:
        return PLUMBING_CODE
    return plumbing_reason(error.reason)


def scrub_gateway_ids(text: str) -> str:
    """The backend's account ids out of anything we store or show.

    The raw message still goes to the log, which is where a diagnosis belongs; Firestore and
    the UI get the sentence without an identifier from inside somebody else's system.
    """
    return _ACCOUNT_ID.sub(r"\1-[account]", text)


def transcript_lines(
    transcript: dict[str, Any] | None,
    start: float | None = None,
    end: float | None = None,
    max_bytes: int = TRANSCRIPT_MAX_BYTES,
) -> list[dict[str, Any]]:
    """The window's transcript lines in the shape a seat takes, trimmed to fit.

    `[{start, end, text}]` in **seconds of the original video**, not of the clip: every consumer
    is told "every time in the answer is in the original video's timeline", so clip-relative
    times would be silently wrong in a way no schema catches.

    This is what a seat that cannot hear is given instead of the sound, and most cannot.
    Sending nothing is not neutral: the prompt then tells the seat there is no sound and not to
    guess, so a report of a silent-looking video is the result. So the lines are worth trimming
    to fit rather than dropping, from the **end**, keeping whole lines (a truncated tail loses
    the least; cutting a line's text would hand over a sentence that stops mid-word).

    `[]` for a missing or empty transcript, which is a legitimate answer: a silent video, or one
    whose transcript has not been made yet. It is what makes `heard` false downstream rather
    than an error.
    """
    segments = (transcript or {}).get("segments") or []
    out: list[dict[str, Any]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        at = segment.get("start_seconds")
        to = segment.get("end_seconds")
        text = (segment.get("text") or "").strip()
        if not isinstance(at, (int, float)) or not text:
            continue
        #: A line with no end is given its own start, so a window test has something to use.
        #: Overlap rather than containment: a line that straddles the window's edge was partly
        #: spoken inside it, and dropping it would lose the sentence the window opens on.
        finish = float(to) if isinstance(to, (int, float)) else float(at)
        if start is not None and finish < start:
            continue
        if end is not None and at > end:
            continue
        out.append({"start": round(float(at), 3), "end": round(finish, 3), "text": text})

    while out and len(json.dumps(out, separators=(",", ":")).encode()) > max_bytes:
        out.pop()
    return out


# ------------------------------------------------------------------------------- the ask


class _Unset:
    """`transcript` was not given at all, as opposed to given as `None` or `[]`."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _Unset()


@dataclass(frozen=True)
class Time:
    """How exact the times in an answer must be.

    `precision_s` is the error the caller can accept on any time it is given. `frame_exact` is
    `required`, `preferred` or absent. **Stage 1's mapping does not read this**: the paid leg's
    frame rate is still set explicitly on the media (`Media.fps`), exactly as before. It is
    carried so a caller says what it needs, and stage 2 starts reading it deliberately.
    """

    precision_s: float | None = None
    frame_exact: str | None = None


@dataclass(frozen=True)
class Need:
    """What the ask needs, in generic terms."""

    level: str | None = None
    modalities_in: tuple[str, ...] = (MODALITY_TEXT,)
    modality_out: str = OUT_TEXT
    time: Time | None = None
    crowd: str = CROWD_OFF


@dataclass(frozen=True)
class Spend:
    """Whether money may be spent, and the most one ask may cost.

    `ceiling_usd` is independent of `allow_paid`: a video ask names its ceiling even when only
    subscriptions may answer (the backend checks it before any paid step it might take).
    """

    allow_paid: bool = False
    ceiling_usd: float | None = None


@dataclass(frozen=True)
class Placement:
    """Which kinds of subscription capacity may be tried, in order.

    **A stage-1 bridge.** Today `tasks.py` decides this from the file's size and the owner's
    switches, as a `channel` list; this is that list in generic words. The paid tier is not
    here: it is `Spend.allow_paid`, and it is always last. `Placement(())` with
    `allow_paid` is "paid only"; **no placement at all (`None`) is "the backend's default"**,
    which is a different request from paid-only on the wire and is kept different.
    """

    surfaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class Media:
    """The file or link an ask is about, and how to read it."""

    kind: str
    url: str
    start_s: float | None = None
    end_s: float | None = None
    mime: str | None = None
    #: How a video is read. Passed where a backend has the notion; ignored where it does not.
    resolution: str | None = None
    processing: str | None = None
    fps: float | None = None
    #: The lines of transcript sent along. `UNSET` is "not part of this ask at all".
    transcript: Any = UNSET
    #: The length of the whole video when `url` is a link to it rather than a file: a backend
    #: that reads a link is billed for all of it, and `start_s`/`end_s` then only name the part
    #: the prompt asks about. `None` for a file, where `end_s - start_s` is what is sent.
    duration_s: float | None = None


@dataclass(frozen=True)
class Ask:
    prompt: str
    need: Need
    spend: Spend
    request_id: str
    media: Media | None = None
    output_schema: dict[str, Any] | None = None
    placement: Placement | None = None
    max_output_tokens: int | None = None
    urgency: str | None = None
    #: How long to hold a text ask open waiting for its answer, in seconds.
    deadline_s: float | None = None


# ----------------------------------------------------------------------------- the answer


@dataclass
class AnsweredBy:
    """Who answered, how, and at what cost: one shape for text, video and audio."""

    tier: str | None = None
    #: The seat or the model host: `antigravity`, a chat site, `api`.
    surface: str | None = None
    #: The backend's own channel word for it (`cli`, `web`, `api`). Informational.
    channel: str | None = None
    model: str | None = None
    way: str | None = None
    fps: float | None = None
    cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    cost_complete: bool = True
    #: Whose plan it was (`google`, `openai`, ...), where the backend says. bloomwinnow's
    #: general ask does; the old fields' answers do not.
    plan: str | None = None


@dataclass
class Answer:
    kind: str = KIND_TEXT
    status: str = STATUS_RUNNING
    finished: bool = False
    #: What to read this ask by while it is running. `None` when there is nothing to read.
    handle: str | None = None
    answer: str | None = None
    #: For a transcript: `[{start, end, text}]` in absolute seconds, and whether they are timed.
    segments: list[dict[str, Any]] = field(default_factory=list)
    timed: bool | None = None
    schema_ok: bool | None = None
    answered_by: AnsweredBy = field(default_factory=AnsweredBy)
    cost_usd: float | None = None
    cost_complete: bool = True
    over_cap: bool | None = None
    usage: dict[str, Any] = field(default_factory=dict)

    #: Why it ended without an answer, and whether it was a decision taken before anything ran.
    reason: str | None = None
    error: str | None = None
    retryable: bool | None = None
    #: `failed` with nothing run and nothing billed: a ceiling, a missing key, a refused file.
    #: Distinguished from a job that ran and failed, because callers treat the two differently.
    declined: bool = False
    #: When a held ask may be tried again, where the backend says.
    until: str | None = None
    #: Which allowance ran out, `key` or `account`, where the backend says (text asks).
    ceiling_kind: str | None = None
    ceiling_message: str | None = None
    refusal_kind: str | None = None
    refusal_detail: str | None = None
    paid_option: dict[str, Any] | None = None
    #: The backend's own word for the status. For log lines and error text, **never branched on**.
    backend_status: str | None = None

    #: A text answer's label for what answered, and a transcript's model.
    model: str | None = None
    #: The seat that answered, as reported (`surface`, `model`, `default`, ...).
    seat: dict[str, Any] = field(default_factory=dict)
    passed_over: list[dict[str, Any]] = field(default_factory=list)
    placed_passed_over: list[dict[str, Any]] = field(default_factory=list)
    fell_over: bool = False

    # --- computed once by the backend from what it reported -------------------------------
    #: Whether this answer cost nothing, strictly: a subscription seat answered, the cost is
    #: exactly 0 (not merely falsy), and there is no payment row. A missing field is not one of
    #: the three, because the cap exists to bound real money and every ambiguity counts as paid.
    free: bool = False
    #: The route it came by, from what answered and never from what was asked for.
    route: str | None = None
    #: Whether a `schemaOk: false` must stop here rather than be retried on a paid tier.
    schema_failure_final: bool = False
    #: Billed input tokens over measured input tokens, where both exist.
    input_token_ratio: float | None = None

    # --- provenance: how a seat read a video (None = the backend reported nothing) ---------
    way: str | None = None
    fps: float | None = None
    frames: int | None = None
    sheets: int | None = None
    saw: str | None = None
    heard: bool | None = None
    searched: bool | None = None
    tools: list[Any] | None = None
    ignored: list[str] = field(default_factory=list)
    offset_seconds: float | None = None
    offset_exact: bool | None = None
    cut: list[dict[str, Any]] = field(default_factory=list)
    reply_shape: str | None = None
    raw_reply: str | None = None
    repaired: bool = False
    measured: dict[str, Any] = field(default_factory=dict)
    ratio: float | None = None
    payment: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    #: The backend wrote this ask's cost into the **user's own** spend ledger
    #: (`spend_ledger.py`). A caller that adds an answer's cost to a shared pot must not add it
    #: again when this is true.
    ledgered: bool = False
    #: Which of the router's backends sent this answer back (`bloomwinnow`, `openrouter`). Set by
    #: the router, so a read goes back to the backend that holds the job.
    backend: str | None = None
    #: Whether the time the ask needed (`Need.time`) was met by the way and rate that answered.
    #: `None` is "no time was asked, or the backend does not say": never read as `False`.
    meets_time: bool | None = None
    #: What the backend changed or ignored in the ask, in its own words.
    notes: list[str] = field(default_factory=list)
    #: The backend answered in its general-ask shape, so a read must use that shape's routes.
    general: bool = False

    @property
    def refused(self) -> bool:
        return self.status == STATUS_REFUSED

    @property
    def held(self) -> bool:
        """A spend ceiling that moves: nothing ran, nothing was billed, try again later."""
        return is_held_reason(self.reason) or (self.reason or "").startswith("ceiling:")


@dataclass
class Estimate:
    """What the paid tier would cost, from a free measure that runs nothing."""

    budget_usd: float
    estimated_cost_usd: float
    model: str | None = None
    tokens: int | None = None
    duration_s: float | None = None
    max_output_tokens: int | None = None
    price: dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------------- the fallback rule

#: bloomwinnow `failed` reasons that are about budget or availability, which is all that may go
#: on to OpenRouter (docs/MULTI-USER.md §1). `order_exhausted` is separate: see below.
FORWARD_REASONS = ("over_cap", "month_cap", "key_daily_cap", "timeout")

#: How a `passedOver` entry's own words say a seat declined for the content. The same pattern
#: the TypeScript side uses (`mayForwardToOpenRouter`), pinned by one shared fixture:
#: `packages/shared/test/fixtures/fallback-rule.json`.
REFUSAL_WORDS = re.compile(
    r"refus|block|safety|polic|recit|prohibit|content|declin|not allowed", re.IGNORECASE
)


def reads_as_refusal(entry: Any) -> bool:
    """Whether one `passedOver` entry says a seat declined on content.

    Any string in the entry counts, not one named field: bloomwinnow's entries have changed
    shape before, and a refusal missed because it sat under a new key would be sent on to a paid
    backend, which is the one mistake this rule exists to stop.
    """
    if isinstance(entry, str):
        return bool(REFUSAL_WORDS.search(entry))
    if isinstance(entry, Mapping):
        return any(reads_as_refusal(value) for value in entry.values())
    if isinstance(entry, list | tuple):
        return any(reads_as_refusal(value) for value in entry)
    return False


def may_forward_to_openrouter(
    status: str | None, reason: str | None, passed_over: list[Any] | None
) -> bool:
    """Whether an ask bloomwinnow could not answer may go on to OpenRouter.

    * `refused` is a content refusal and is final: never sent on.
    * `failed` goes on only for a budget or availability reason (`FORWARD_REASONS`).
    * `order_exhausted` goes on only when **no** `passedOver` entry reads as a refusal. Until
      bloomwinnow recognises a web seat's refusal on video and a text seat's refusal as content
      (2026-12-19), those arrive as `failed`, and sending them on would pay a second backend to
      be refused for the same content.
    * Anything else stops: a bad file, a missing key, a schema that failed. The same ask on
      another backend would fail the same way, and cost money doing it.
    """
    if status != STATUS_FAILED:
        return False
    if reason in FORWARD_REASONS:
        return True
    if reason == "order_exhausted":
        return not any(reads_as_refusal(entry) for entry in passed_over or [])
    return False


# ----------------------------------------------------------------------------- the router


class Backend(Protocol):
    """One place that can answer. bloomwinnow today; OpenRouter in stage 3."""

    name: str

    def ask(self, ask: Ask) -> Answer: ...

    def read(self, answer: Answer, wait_s: int) -> Answer: ...

    def measure(self, ask: Ask) -> Estimate: ...


class Router:
    """Takes an ask in generic terms, hands it to the backends the route names, in order.

    `route` is who answers the AI (`docs/MULTI-USER.md` §2): `bloomwinnow`, `openrouter`, or
    `bloomwinnow->openrouter` (bucket iii's default). A later backend is tried only when the
    one before could not answer **and** `may_forward_to_openrouter` says it may, **and** the
    ask allows paid, because every backend after the first is a paid one. A `refused` is never
    sent on.

    If the backend it falls to cannot take the ask at all (no model for it, no key), the first
    backend's answer is returned as it was, with a note in `passed_over`: the user sees what
    bloomwinnow said, not a complaint from a backend they may never have meant to use.
    """

    def __init__(self, backends: Mapping[str, Backend], route: str = ROUTE_BLOOMWINNOW) -> None:
        names = [part.strip() for part in route.split("->") if part.strip()]
        if not names:
            raise RouterError("a route names at least one backend")
        for name in names:
            if name not in backends:
                raise RouterError(f"no backend named {name!r} on this worker")
        if len(set(names)) != len(names):
            raise RouterError(f"route {route!r} names a backend twice")
        self.route = route
        self._order = names
        self._backends = {name: backends[name] for name in names}

    @property
    def backends(self) -> tuple[str, ...]:
        return tuple(self._order)

    def backend_named(self, name: str) -> Backend | None:
        """The backend of this name, so a router can be rebuilt around the ones it already has."""
        return self._backends.get(name)

    def _check(self, ask: Ask) -> None:
        if ask.need.crowd != CROWD_OFF:
            raise RouterError(f"crowd {ask.need.crowd!r} is not mapped to any backend yet")
        if ask.need.level is not None and ask.need.level not in LEVELS:
            raise RouterError(f"level takes {LEVELS!r}, not {ask.need.level!r}")
        if ask.need.modality_out not in OUTPUTS:
            raise RouterError(f"out takes {OUTPUTS!r}, not {ask.need.modality_out!r}")
        unknown = [m for m in ask.need.modalities_in if m not in MODALITIES]
        if unknown:
            raise RouterError(f"in takes {MODALITIES!r}, not {unknown!r}")

    def ask(self, ask: Ask) -> Answer:
        """Make one ask. **The create is never retried**: only reads repeat, and a fallback is a
        different backend being asked once, not the same one asked again."""
        self._check(ask)
        first_name = self._order[0]
        first = self._backends[first_name].ask(ask)
        first.backend = first_name
        answer = first
        for name in self._order[1:]:
            if not (
                ask.spend.allow_paid
                and may_forward_to_openrouter(answer.status, answer.reason, answer.passed_over)
            ):
                break
            carried = answer
            nxt = self._backends[name].ask(ask)
            nxt.backend = name
            if nxt.declined and not nxt.cost_usd:
                # Nothing ran there: say so on the answer the user would have seen anyway.
                note = {"surface": name, "why": nxt.reason or "unavailable"}
                carried.passed_over = [*carried.passed_over, note]
                answer = carried
                break
            nxt.passed_over = [
                *carried.passed_over,
                {"surface": carried.backend or first_name, "why": carried.reason or "failed"},
                *nxt.passed_over,
            ]
            #: Money spent on the way is still money spent: a timeout can have billed.
            nxt.cost_usd = (nxt.cost_usd or 0.0) + (carried.cost_usd or 0.0)
            nxt.cost_complete = nxt.cost_complete and carried.cost_complete
            answer = nxt
        return answer

    def read(self, answer: Answer, wait_s: int = 45) -> Answer:
        """Read a running ask again, from the backend that holds it. A read, so it may repeat."""
        name = answer.backend if answer.backend in self._backends else self._order[0]
        read = self._backends[name].read(answer, wait_s)
        read.backend = name
        return read

    def measure(self, ask: Ask) -> Estimate:
        """What the paid tier would cost. Free: nothing runs and nothing is counted."""
        self._check(ask)
        return self._backends[self._order[0]].measure(ask)


def as_router(gateway: Any, kind: str) -> Router:
    """A router for whatever a caller was handed.

    Production hands over a `Router`. A test hands over a stand-in for the backend's own
    client, which is wrapped, so the stand-in still sees exactly the calls it was written for
    and the caller still goes through the router.
    """
    if isinstance(gateway, Router):
        return gateway
    from .router_bloomwinnow import BloomwinnowBackend

    return Router({"bloomwinnow": BloomwinnowBackend(**{kind: gateway})})


def as_answer(job: Any) -> Answer:
    """An `Answer` for whatever a caller was handed: one already, or a backend's own job.

    The same courtesy as `as_router`, for the same reason: a test hands a finished backend job
    straight to a function that reads an answer.
    """
    if isinstance(job, Answer):
        return job
    from .router_bloomwinnow import answer_from

    return answer_from(job)


#: The words a `channel` list uses today, in this module only because `tasks.py` still decides
#: which capacity may answer (from the size of the file and the owner's switches) in those
#: words. **A stage-1 bridge, retired when that decision is made in generic terms.**
_CHANNEL_SITE, _CHANNEL_PROGRAM, _CHANNEL_PAID = "web", "cli", "api"


def from_channels(
    channel: list[str] | None, ceiling_usd: float | None = None
) -> tuple[Placement | None, Spend]:
    """Today's `channel` list as a placement and a spend.

    `None` stays `None` (the backend's default), and `["api"]` is a placement of nothing with
    paid allowed: the two are different requests on the wire and both are in use. `api` may
    only be last, as it is in the contract; a list that says otherwise is refused here rather
    than reordered, because reordering would change who is asked first.
    """
    if channel is None:
        return None, Spend(allow_paid=False, ceiling_usd=ceiling_usd)
    by_word = {_CHANNEL_SITE: SURFACE_SITE, _CHANNEL_PROGRAM: SURFACE_PROGRAM}
    unknown = [c for c in channel if c not in (*by_word, _CHANNEL_PAID)]
    if unknown:
        raise RouterError(f"channel takes web, cli and api, not {unknown!r}")
    if _CHANNEL_PAID in channel and channel[-1] != _CHANNEL_PAID:
        raise RouterError(f"api (the paid call) may come only last (channel={channel!r})")
    surfaces = tuple(by_word[c] for c in channel if c != _CHANNEL_PAID)
    return Placement(surfaces), Spend(
        allow_paid=_CHANNEL_PAID in channel, ceiling_usd=ceiling_usd
    )
