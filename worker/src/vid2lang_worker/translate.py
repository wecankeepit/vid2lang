"""The English translation of a transcript that is not in English.

A report about a Mandarin podcast has every analysis section in English and its transcript in
Chinese. Half of it is readable to the person who asked for it, and the missing half is the
one with the actual words in.

This runs in the worker rather than the Cloud Function for two reasons. The transcript is
entirely a worker product, so translating it here means one storage write and one re-render
instead of two. And the re-render guard in `onTranscriptReady` keys on the transcript
*source*: a translation that arrived after the report was written would not change the source
and would never reach a reader. Translating before publish sidesteps a bug rather than
racing it.

It is machine translation and is labelled as such everywhere it appears. The transcript above
it stays the record of what was said.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .bloomwinnow import ceiling_words, request_id
from .gemini_file import MODEL, _pricing, classify
from .log import get
from .render import load_prompts
from .router import MODALITY_TEXT, OUT_JSON, ROUTE_BLOOMWINNOW, Ask, Need, Spend, as_router

log = get("translate")

#: Segments per request. Small enough that the reply fits comfortably inside the output
#: limit, large enough that a 35-minute podcast is a handful of calls rather than hundreds —
#: and each request carries its neighbours, which is most of what makes a line translatable.
CHUNK_SEGMENTS = 60

#: Characters per request, whichever limit is reached first. A transcript of dense speech
#: hits this well before the segment count.
CHUNK_CHARACTERS = 6000

#: Total transcript size worth translating at all. Roughly six hours of speech: past this the
#: cost stops being incidental and the decision should be a person's.
MAX_CHARACTERS = 300_000

#: What the reader asked for, when nobody says otherwise. Mirrors DEFAULT_REPORT_LANGUAGE in
#: packages/shared/src/language.ts.
DEFAULT_TARGET_LANGUAGE = "en"

#: What goes in a translation's ``model`` when bloomwinnow answered.
#:
#: Qualified rather than bare, because a seat label is not a model id and can read exactly
#: like one: bloomwinnow's own check ask came back seated on Antigravity labelled
#: "Gemini 4 Neon". Recorded unqualified, that is indistinguishable in Firestore from a real
#: Gemini run — the same words, against work Google was never paid for. The prefix is the
#: whole point; the seat after it is whatever the gateway reported.
GATEWAY_LABEL = "bloomwinnow"


def gateway_model_label(seat: str | None) -> str:
    """``bloomwinnow:<seat>``, or ``bloomwinnow`` when no seat was reported."""
    seat = (seat or "").strip()
    return f"{GATEWAY_LABEL}:{seat}" if seat else GATEWAY_LABEL


#: How long one chunk may take on the gateway. bloomwinnow's CLI programs answer in minutes,
#: not seconds, and the worker is a daemon with no platform timeout to respect — so this is
#: generous where a Cloud Function could not be. PLAN Phase 16 asks for about ten minutes.
GATEWAY_CHUNK_DEADLINE_SECONDS = 600

#: A fenced block around JSON, which a program-written answer may carry and Gemini's
#: `response_mime_type` never did.
_FENCED = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def system_prompt(language_name: str) -> str:
    """The instruction, with the target language named rather than baked in.

    A template rather than a finished string because the target is a setting: a French reader
    gets the same instruction with one word changed, not a second prompt that can drift from
    this one. Read from the emitted contract for the same reason one step up — this text also
    has to be shown on the New job page, and a panel promising to show what is sent must not
    be showing a copy.
    """
    return load_prompts()["translationSystem"].replace("{language}", language_name)


SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "text": {"type": "string"},
                },
                "required": ["i", "text"],
            },
        }
    },
    "required": ["lines"],
}


#: Codes that name the same language under different spellings. Mirrors ALIASES in
#: packages/shared/src/language.ts.
_ALIASES = {
    "eng": "en",
    "fra": "fr",
    "fre": "fr",
    "spa": "es",
    "deu": "de",
    "ger": "de",
    "zho": "zh",
    "chi": "zh",
    "cmn": "zh",
    "jpn": "ja",
    "por": "pt",
    "rus": "ru",
}


def primary_language(tag: str | None) -> str:
    """The primary subtag, lowercased and de-aliased. Mirrors `primaryLanguage` in shared."""
    primary = (tag or "").strip().lower().replace("_", "-").split("-")[0]
    return _ALIASES.get(primary, primary)


def is_english(language: str | None) -> bool:
    """Kept because callers and tests use it; `en` is no longer the only target."""
    return primary_language(language) == "en"


def needs_translation(source: str | None, target: str = DEFAULT_TARGET_LANGUAGE) -> bool:
    """Whether a transcript in `source` has to be translated for a reader wanting `target`.

    An unknown source language is never translated. Mirrors `needsTranslation` in shared,
    and it is the same refusal to guess the transcript path has always made.
    """
    left = primary_language(source)
    return bool(left) and left != primary_language(target)


@dataclass
class TranslationHeld(RuntimeError):
    """The gateway held or refused the ask: the owner's plans are out for now.

    Distinct from a failed chunk because the right answer is different. A chunk that fails
    on its own leaves a gap the note admits to; plans being out will hold every remaining
    chunk too, so a transcript assembled anyway would be mostly gaps.
    """

    def __init__(self, message: str, until: str | None = None) -> None:
        super().__init__(message)
        self.until = until


@dataclass
class Translation:
    """One transcript's English rendering, and what it cost."""

    model: str
    target: str = DEFAULT_TARGET_LANGUAGE
    segments: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    generated_at: str = ""
    #: True when the gateway held the work rather than refusing it: the owner's plans are
    #: out, so the task should be tried again rather than written as a partial translation.
    deferred: bool = False
    #: What the gateway billed, when it billed anything (an OpenRouter ask: a subscription seat
    #: bills nothing), and how much of that a user's own ledger already holds. **Deliberately not
    #: annotated, so not dataclass fields**: the stage-1 goldens record this object field by
    #: field, and a new field would change what they pin for every owner's translation.
    gateway_cost_usd = 0.0
    ledgered_usd = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "language": self.target,
            "model": self.model,
            "generated_at": self.generated_at or datetime.now(UTC).isoformat(),
            "segments": self.segments,
            "note": self.note,
        }

    @property
    def cost_usd(self) -> float:
        p = _pricing()
        return (
            self.input_tokens * p["usdPerMillionInput"]
            + self.output_tokens * p["usdPerMillionOutput"]
        ) / 1_000_000 + self.gateway_cost_usd


def chunks(texts: list[str]) -> list[list[int]]:
    """Indices grouped into requests, in order.

    A single segment longer than the character budget still gets its own request rather than
    being dropped or split mid-sentence: the budget is a target, not a hard ceiling, and one
    long line is cheaper to send whole than to reassemble.
    """
    grouped: list[list[int]] = []
    current: list[int] = []
    size = 0
    for index, text in enumerate(texts):
        if current and (len(current) >= CHUNK_SEGMENTS or size + len(text) > CHUNK_CHARACTERS):
            grouped.append(current)
            current = []
            size = 0
        current.append(index)
        size += len(text)
    if current:
        grouped.append(current)
    return grouped


def _payload(indices: list[int], texts: list[str]) -> str:
    lines = [{"i": index, "text": texts[index]} for index in indices]
    return json.dumps(lines, ensure_ascii=False)


class Translator:
    """Gemini, text only, over transcript lines."""

    def __init__(
        self,
        api_key: str,
        model: str = MODEL,
        target: str = DEFAULT_TARGET_LANGUAGE,
        gateway: Any = None,
    ) -> None:
        # Built on first use rather than here: with the gateway on there may be no Gemini
        # key at all, and constructing a client for a path that is never taken would make
        # the absence of a key an error instead of a non-event.
        self._api_key = api_key
        self._client: Any = None
        #: A `Router`, or the backend's own client, which is wrapped: the ask goes through the
        #: router either way. `None` is "no gateway": Gemini direct.
        self.gateway = as_router(gateway, "text") if gateway is not None else None
        #: A router with no bloomwinnow in it (the cloud worker, or a user who connected only
        #: OpenRouter) has no seat to try first: its one ask is the paid one, which is the user's
        #: own connection and capped by the user's own monthly cap. With seats the ask stays
        #: seats-only, exactly as it was.
        self._seatless = (
            self.gateway is not None and self.gateway.backend_named(ROUTE_BLOOMWINNOW) is None
        )
        self._gateway_cost = 0.0
        self._gateway_ledgered = 0.0
        #: The seat the gateway last named, for the ``model`` the translation records.
        self._gateway_seat: str | None = None
        self.model = model
        self.target = target
        self.target_name = language_name(target)
        self._input_tokens = 0
        self._output_tokens = 0

    @property
    def client(self) -> Any:
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self._api_key)
        return self._client

    def translate(self, segments: list[Any], language: str | None) -> Translation | None:
        """The English rendering, or None when there is nothing to do. See `_translate`."""
        self._gateway_cost = 0.0
        self._gateway_ledgered = 0.0
        result = self._translate(segments, language)
        if result is not None:
            result.gateway_cost_usd = self._gateway_cost
            result.ledgered_usd = self._gateway_ledgered
        return result

    def _translate(self, segments: list[Any], language: str | None) -> Translation | None:
        """The English rendering, or None when there is nothing to do.

        None means "no section in the report", which is the right answer for an English
        video and for one whose language we could not determine — translating on a guess
        would put a second set of words in the report on no evidence at all.
        """
        result = Translation(
            model=self._model_label(),
            target=self.target,
            generated_at=datetime.now(UTC).isoformat(),
        )
        # Reset per transcript: an instance reused for a second video must not bill the
        # first one's tokens to it.
        self._input_tokens = 0
        self._output_tokens = 0

        if not segments:
            return None
        if language is None or not str(language).strip():
            log.info("no detected language; not translating")
            return None
        if not needs_translation(language, self.target):
            return None

        texts = [str(getattr(s, "text", "") or "").strip() for s in segments]
        total = sum(len(t) for t in texts)
        if total > MAX_CHARACTERS:
            result.note = (
                f"The transcript is {total:,} characters, past the {MAX_CHARACTERS:,}-character "
                "ceiling for automatic translation. Nothing was translated."
            )
            log.warning("transcript too long to translate: %d characters", total)
            return result

        groups = chunks(texts)
        log.info(
            "translating %d segments from %s into %s in %d request(s)",
            len(segments),
            language,
            self.target,
            len(groups),
        )

        failed = 0
        for group in groups:
            try:
                returned = self._request(group, texts)
            except TranslationHeld as held:
                # Not a gap to admit to: every remaining chunk would be held the same way.
                log.warning("translation held by the gateway: %s", held)
                result.deferred = True
                if self._seatless:
                    result.note = (
                        f"The translation was not run: your OpenRouter connection did not take "
                        f"it ({held}). Nothing was translated."
                    )
                else:
                    result.note = (
                        "The translation was not run: the owner's inference capacity is out"
                        + (f" until {held.until}" if held.until else "")
                        + ". Nothing was translated, and this will be tried again."
                    )
                result.segments = []
                return result
            except Exception:  # noqa: BLE001 - one bad chunk must not lose the rest
                log.warning("a translation request failed; its lines are omitted", exc_info=True)
                failed += 1
                continue
            result.segments.extend(returned)

        if failed:
            # Said plainly in the report rather than left for someone to notice: a partial
            # translation that does not admit it is partial is worse than none.
            result.note = (
                f"{failed} of {len(groups)} translation requests failed; the lines they "
                "covered are missing below."
            )
        if not result.segments and not result.note:
            result.note = "The translator returned nothing."

        # Set again now a seat has reported: the label above was written before the first ask.
        result.model = self._model_label()

        # Charged per token, and the tokens are what the API reported rather than an estimate.
        result.input_tokens = self._input_tokens
        result.output_tokens = self._output_tokens
        log.info(
            "translated %d/%d segments for $%.4f",
            len(result.segments),
            len(segments),
            result.cost_usd,
        )
        return result

    def _model_label(self) -> str:
        """What produced this translation, as the report and the run document record it.

        Decided by which client is in hand, not by what happened to succeed: with the gateway
        configured, nothing here went to Google, so the Gemini model id must never appear —
        including on the deferred and nothing-translated paths, where a label describes work
        that was not done but is read as if it were.
        """
        if self.gateway is None:
            return self.model
        return gateway_model_label(self._gateway_seat)

    def _request(self, indices: list[int], texts: list[str]) -> list[dict[str, Any]]:
        if self.gateway is not None:
            return self._request_via_gateway(indices, texts)
        from google.genai import types

        response = self._call(
            lambda: self.client.models.generate_content(
                model=self.model,
                contents=_payload(indices, texts),
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt(self.target_name),
                    response_mime_type="application/json",
                    response_json_schema=SCHEMA,
                    # Deterministic enough to be reproducible. A transcript translated twice
                    # should not read differently the second time for no reason.
                    temperature=0.0,
                ),
            )
        )

        usage = getattr(response, "usage_metadata", None)
        self._input_tokens += getattr(usage, "prompt_token_count", 0) or 0
        self._output_tokens += getattr(usage, "candidates_token_count", 0) or 0

        text = getattr(response, "text", None)
        if not text:
            raise RuntimeError("the model returned no output")
        parsed = json.loads(text)
        return _accept(parsed.get("lines") or [], indices)

    def _request_via_gateway(self, indices: list[int], texts: list[str]) -> list[dict[str, Any]]:
        """One chunk through bloomwinnow (§15.18), with one re-ask and no more.

        The gateway's schema check is looser than Gemini's — a subset of JSON Schema, no
        retry — so the validation that matters is `_accept` below, exactly as before. One
        re-ask, because a chunk is 60 segments and losing it silently is what the note on a
        partial translation exists to prevent, but 63 chunks times unbounded retries would
        multiply the key's daily run ceiling for no gain.

        No usage is added to the token counters: a subscription ask carries no cost line, and
        inventing one would contradict the report's own figures. The usage the program
        reported is logged as reported.
        """
        prompt = (
            f"{system_prompt(self.target_name)}\n\n"
            f"Translate these lines. Reply with JSON only.\n\n{_payload(indices, texts)}"
        )
        rid = request_id("tr", self.target, indices[0] if indices else 0, len(indices))

        last: Exception | None = None
        for attempt in (1, 2):
            answer = self.gateway.ask(  # type: ignore[union-attr]
                Ask(
                    prompt=prompt,
                    need=Need(modalities_in=(MODALITY_TEXT,), modality_out=OUT_JSON),
                    spend=Spend(allow_paid=self._seatless),
                    request_id=rid if attempt == 1 else f"{rid}:r{attempt}",
                    output_schema=SCHEMA,
                    urgency="batch",
                    deadline_s=GATEWAY_CHUNK_DEADLINE_SECONDS,
                )
            )
            if answer.ceiling_kind:
                # Held work, not a failure: the runs come back at 00:00 UTC, so a batch that
                # runs out of them spills into the next day rather than breaking.
                log.info("translation over a run ceiling: %s", ceiling_words(answer))
                raise TranslationHeld(
                    f"over {ceiling_words(answer)}: {answer.ceiling_message}",
                    until=answer.until,
                )
            if answer.declined:
                raise TranslationHeld(answer.reason or "held", until=answer.until)
            if not answer.finished:
                raise RuntimeError(
                    f"the gateway was still running after "
                    f"{GATEWAY_CHUNK_DEADLINE_SECONDS}s (run {answer.handle})"
                )
            # Counted for every answer that came back, a bad one included: it was billed.
            billed = float(answer.cost_usd or 0.0)
            self._gateway_cost += billed
            if answer.ledgered:
                self._gateway_ledgered += billed
            if answer.usage is not None:
                log.info("chunk usage as the program reported it: %s", answer.usage)
            text = (answer.answer or "").strip()
            if not text:
                last = RuntimeError("the gateway returned no output")
                continue
            try:
                parsed = json.loads(_FENCED.sub("", text))
                lines = _accept(parsed.get("lines") or [], indices)
                # Only after the answer is accepted: a seat that produced nothing usable has
                # not produced this translation.
                self._gateway_seat = answer.model or self._gateway_seat
                return lines
            except Exception as error:  # noqa: BLE001 - one re-ask, then the chunk is a gap
                last = error
                if answer.schema_ok is False:
                    log.info("the gateway reported a schema mismatch; re-asking once")
        raise last or RuntimeError("the gateway returned nothing usable")

    def _call(self, fn: Any, attempts: int = 3) -> Any:
        """Retry what recovers, give up on what does not. Same classifier as Arm A-prime."""
        backoff = (10, 30)
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except Exception as error:  # noqa: BLE001 - the SDK raises a family of these
                if classify(error) not in ("quota", "transport") or attempt == attempts:
                    raise
                wait = backoff[min(attempt - 1, len(backoff) - 1)]
                log.warning("translation request failed, retrying in %ds", wait)
                time.sleep(wait)
        raise RuntimeError("unreachable")


def _accept(lines: list[Any], indices: list[int]) -> list[dict[str, Any]]:
    """Keep the lines that answer the question that was asked.

    A line is kept only if its index was in the request and has not already been seen. The
    alternative — trusting position — is what turns a model dropping one line into every
    later line sitting under the wrong timestamp, which reads perfectly well and is wrong.
    An index the model invented would do the same thing from the other direction.
    """
    wanted = set(indices)
    seen: set[int] = set()
    kept: list[dict[str, Any]] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        index = line.get("i")
        text = line.get("text")
        if not isinstance(index, int) or index in seen or index not in wanted:
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        seen.add(index)
        kept.append({"index": index, "text": text.strip()})

    if len(kept) != len(indices):
        log.debug("chunk returned %d of %d requested lines", len(kept), len(indices))
    return kept


def language_name(tag: str) -> str:
    """A language's English name, for the prompt.

    A small table rather than a dependency: this is used in one sentence of one prompt, and
    an unknown tag falls back to the tag itself, which a model reads perfectly well.
    """
    return {
        "en": "English",
        "zh": "Chinese",
        "es": "Spanish",
        "fr": "French",
        "de": "German",
        "ja": "Japanese",
        "ko": "Korean",
        "pt": "Portuguese",
        "ru": "Russian",
        "ar": "Arabic",
        "hi": "Hindi",
        "it": "Italian",
        "nl": "Dutch",
        "pl": "Polish",
        "tr": "Turkish",
        "vi": "Vietnamese",
    }.get(primary_language(tag), tag)
