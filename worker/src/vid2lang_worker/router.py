"""The inference router: every AI ask the daemon makes goes through here.

**The ask** says what is needed, not where to get it:

* `need`: a level (`fast` | `standard` | `best`), the modalities going in and wanted back, how
  precise any time it gives must be, and whether a crowd of models should answer (`off` |
  `synthesize`; there is no `judge`, which the owner left out on 2026-12-19);
* `spend`: whether money may be spent, and the most one ask may cost;
* `media`: the file or link the ask is about, and how to read it;
* the prompt, the schema the answer must fit, and the request id.

* `status` is `done`, `refused` or `failed` (or `running` while it is not finished). **`refused`
  means a content refusal and nothing else**: it is final and is never taken to a paid tier.
  Everything else that ended without an answer, a spend ceiling or "nothing could serve" or a
  bad input, is `failed` with a `reason` code;
* `answered_by`: one record of who answered, how and at what cost, the same shape for text,
  video and audio;
* `cost_usd`, `cost_complete` and `over_cap` on every outcome, a paid step that ran before the
  ask stopped included.
"""

from __future__ import annotations

import json
import re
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

#: Which tier answered.
TIER_PAID = "paid"

STATUS_DONE, STATUS_REFUSED, STATUS_FAILED, STATUS_RUNNING = "done", "refused", "failed", "running"

KIND_TEXT, KIND_VIDEO, KIND_AUDIO = "text", "video", "audio"

#: In `Answer.notes` when a transcript's times are whole seconds (OpenRouter's whisper-1), so a
#: caller that did not ask for a tight time can still say what the times are.
NOTE_TIMES_COARSE = "times are whole seconds"
#: The route a job is given: who answers the AI.
ROUTE_OPENROUTER = "openrouter"

#: Refusal kinds that are about the content. The only ones `status: "refused"` is made of.
REFUSAL_CONTENT = "content"
CONTENT_REFUSALS = ("prohibited", "recitation", REFUSAL_CONTENT)

#: Reasons that are a ceiling that moves: nothing was spent and the work is held, not failed.
#: A run that treated `bad_file` as held would retry it on a clock forever.
HELD_REASONS = ("over_cap", "month_cap")

POLL_DEADLINE_SECONDS = 50 * 60

#: The most one paid ask may ever be allowed to cost.
MAX_CAP_USD = 15.0

#: What a request id may hold: anything else becomes a dash, and it is cut to this length.
_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._:-]")
REQUEST_ID_MAX = 128

#: Our transcripts routinely pass this on a long video, so the trim is a normal path, not an
#: error case.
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


def request_id(*parts: Any) -> str:
    """One id for one ask, from the parts that make it that ask and no other."""
    return _ID_UNSAFE.sub("-", ":".join(str(part) for part in parts))[:REQUEST_ID_MAX]


def is_held_reason(reason: str | None) -> bool:
    """Whether a refusal is a ceiling that moves, in one place rather than three."""
    return reason in HELD_REASONS


def transcript_lines(
    transcript: dict[str, Any] | None,
    start: float | None = None,
    end: float | None = None,
    max_bytes: int = TRANSCRIPT_MAX_BYTES,
) -> list[dict[str, Any]]:
    """`[{start, end, text}]` in **seconds of the original video**, not of the clip: every consumer
    is told "every time in the answer is in the original video's timeline", so clip-relative
    times would be silently wrong in a way no schema catches.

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
    """Whether money may be spent, and the most one ask may cost."""

    allow_paid: bool = False
    ceiling_usd: float | None = None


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
    max_output_tokens: int | None = None
    urgency: str | None = None
    #: How long to hold a text ask open waiting for its answer, in seconds.
    deadline_s: float | None = None


# ----------------------------------------------------------------------------- the answer


@dataclass
class AnsweredBy:
    """Who answered, how, and at what cost: one shape for text, video and audio."""

    tier: str | None = None
    surface: str | None = None
    #: The backend's own channel word for it (`cli`, `web`, `api`). Informational.
    channel: str | None = None
    model: str | None = None
    way: str | None = None
    fps: float | None = None
    cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    cost_complete: bool = True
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
    passed_over: list[dict[str, Any]] = field(default_factory=list)
    placed_passed_over: list[dict[str, Any]] = field(default_factory=list)
    fell_over: bool = False

    #: The route it came by, from what answered and never from what was asked for.
    route: str | None = None
    #: Whether a `schemaOk: false` must stop here rather than be retried on a paid tier.
    schema_failure_final: bool = False
    #: Billed input tokens over measured input tokens, where both exist.
    input_token_ratio: float | None = None

    way: str | None = None
    fps: float | None = None
    frames: int | None = None
    sheets: int | None = None
    saw: str | None = None
    heard: bool | None = None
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
    #: Set by the router, so a read goes back to the backend that holds the job.
    backend: str | None = None
    #: Whether the time the ask needed (`Need.time`) was met by the way and rate that answered.
    #: `None` is "no time was asked, or the backend does not say": never read as `False`.
    meets_time: bool | None = None
    #: What the backend changed or ignored in the ask, in its own words.
    notes: list[str] = field(default_factory=list)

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


# ----------------------------------------------------------------------------- the router


class Backend(Protocol):

    name: str

    def ask(self, ask: Ask) -> Answer: ...

    def read(self, answer: Answer, wait_s: int) -> Answer: ...

    def measure(self, ask: Ask) -> Estimate: ...


class Router:
    """Takes an ask in generic terms and hands it to its backend."""

    def __init__(self, backend: Backend, name: str = ROUTE_OPENROUTER) -> None:
        self.route = name
        self._backend = backend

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
        """Make one ask. **The create is never retried**: only reads repeat."""
        self._check(ask)
        answer = self._backend.ask(ask)
        answer.backend = self.route
        return answer

    def read(self, answer: Answer, wait_s: int = 45) -> Answer:
        """Read a running ask again. A read, so it may repeat."""
        read = self._backend.read(answer, wait_s)
        read.backend = self.route
        return read

    def measure(self, ask: Ask) -> Estimate:
        """What the ask would cost. Free: nothing runs and nothing is counted."""
        self._check(ask)
        return self._backend.measure(ask)
