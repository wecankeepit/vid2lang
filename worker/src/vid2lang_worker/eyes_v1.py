"""`eyes.v1`: turning one range window's model answer into what the API stores (step D).

The model answers in snake_case with times measured from the start of the span it was shown
(`types/eyesV1.ts`). This module is **the one place those become absolute seconds**, and the
one place the contract's rules about a judgement are enforced -- the gateway's own check covers
only `type`, `properties`, `required`, `items` and `enum`, so everything below is the check
that actually stands behind the answer.

What comes out is the shape `EyesStoredResult` in `types/eyesApi.ts` reads (camelCase, absolute
seconds, a `time` block on every timed claim). Nothing downstream re-offsets.

The rules, each of which exists because the opposite would publish a claim nobody made:

- **`cannot_tell` goes with no text, and only with it.** A model that wrote a sentence and said
  it could not tell is held to the second; one that gave `clear` with no sentence has said
  nothing. Both repairs move toward "no claim", never toward a claim.
- **A field the model did not deliver is absent**, not an empty list and not `cannot_tell`.
  `cannot_tell` is an answer; silence is not one.
- **An event or a line of text outside its span is dropped and counted**, never moved.
- **Nothing is repaired toward a better time.** A basis the model stated is mapped by how the
  window was made and never upgraded, and a window whose clip offset is not exact carries no
  precision at all.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .eyes import EyesError, _clean, _number

#: The contract's `time.basis` values, and the one precision the project stands behind. Never
#: better than a second: nothing here has been measured against known cuts (open question 4).
PRECISION_SECONDS = 1

CERTAINTIES = ("clear", "unsure", "cannot_tell")

#: The closed camera vocabularies. A value outside one is `null` ("cannot tell") rather than
#: passed through, except `movement`, whose list has `other` for exactly this.
CAMERA_VOCAB: dict[str, tuple[str, ...]] = {
    "size": ("extreme_wide", "wide", "medium", "close", "extreme_close", "insert"),
    "angle": ("eye_level", "high", "low", "overhead", "dutch"),
    "movement": ("static", "pan", "tilt", "zoom", "track", "handheld", "other"),
    "transition_in": ("cut", "dissolve", "fade", "wipe", "none"),
}

#: Per-shot mover fields in the contract's delivery order, and which of them carry a frame.
SHOT_MOVER_FIELDS = ("doing", "position", "attention", "manner", "travel", "speaking")
FRAMED_FIELDS = ("position", "travel")
MANNER_FIELDS = (("energy", "energy"), ("tempo", "tempo"), ("weight", "weight"),
                 ("hesitation", "hesitation"), ("comic_timing", "comicTiming"))

#: As `normalizeEyesShots`: a boundary within this of its neighbour is not a gap.
GAP_TOLERANCE_SECONDS = 0.75
#: As `_shots_from`: too short to be an entry.
MIN_SPAN_SECONDS = 0.2


@dataclass
class Repairs:
    """What was wrong with the answer and was put right, counted for the log.

    None of these reach the caller as a claim: every repair moves toward saying less.
    """

    judged_text_removed: int = 0
    judged_made_cannot_tell: int = 0
    judged_certainty_defaulted: int = 0
    manner_filled_cannot_tell: int = 0
    camera_value_nulled: int = 0
    shot_movers_unknown_id: int = 0
    events_mover_unknown: int = 0
    known_mover_relisted: int = 0

    def total(self) -> int:
        return sum(vars(self).values())


@dataclass
class RangeAnswer:
    """One window's answer, ready to store. Absolute seconds, camelCase."""

    shots: list[dict[str, Any]]
    movers: list[dict[str, Any]]
    events: list[dict[str, Any]]
    on_screen_text: list[dict[str, Any]]
    coverage: dict[str, Any]
    warnings: list[dict[str, Any]]
    #: Names for `partial.missing`: what was asked for and not delivered.
    missing: list[str]
    repairs: Repairs = field(default_factory=Repairs)

    def result(self) -> dict[str, Any]:
        """The `result` document, with undelivered fields left out (never `[]`)."""
        out: dict[str, Any] = {
            "shots": self.shots,
            "movers": self.movers,
            "events": self.events,
            "onScreenText": self.on_screen_text,
        }
        for name in ("movers", "events", "onScreenText"):
            if name in self.missing:
                out.pop(name, None)
        return out


def r1(value: float) -> float:
    """Seconds to 0.1, the contract's resolution."""
    return round(value + 1e-9, 1)


#: Beat grain: entries may be as short as the contract's 0.1 s resolution. Their order is the
#: claim, not their times.
BEAT_MIN_SPAN_SECONDS = 0.1


def place_span(
    raw_start: float,
    raw_end: float,
    base: float,
    start: float,
    end: float,
    min_span: float = MIN_SPAN_SECONDS,
) -> tuple[float, float, str]:
    """Where an entry the model timed relative to the clip falls on the video's own timeline.

    **The same arithmetic as the loop in `eyes._shots_from`**, kept as a function here because
    events and text are placed with it too; a test holds the two to the same answers over a
    grid of inputs, so one cannot drift from the other.

    Outcome: `short` (under 0.2 s, not an entry at all), `ok`, `clipped` (straddled the asked
    window and was cut to it) or `dropped` (wholly outside, so nothing was left after
    clipping). Clipping rather than a branch for "wholly outside" is deliberate, see there.
    """
    absolute_start = base + raw_start
    absolute_end = base + raw_end
    if absolute_end - absolute_start < min_span:
        return absolute_start, absolute_end, "short"
    if absolute_start < start or absolute_end > end:
        absolute_start = max(absolute_start, start)
        absolute_end = min(absolute_end, end)
        if absolute_end - absolute_start < min_span:
            return absolute_start, absolute_end, "dropped"
        return absolute_start, absolute_end, "clipped"
    return absolute_start, absolute_end, "ok"


#: A point in time may sit this far outside the span it belongs to and still be put on its
#: edge: a model's shot boundary and an event's time are two readings of one clock.
POINT_TOLERANCE_SECONDS = 0.5


def place_point(raw: float, base: float, lo: float, hi: float) -> float | None:
    """A point event's absolute time, held to `[lo, hi]`; `None` when it is clearly outside."""
    absolute = base + raw
    if absolute < lo - POINT_TOLERANCE_SECONDS or absolute > hi + POINT_TOLERANCE_SECONDS:
        return None
    return min(max(absolute, lo), hi)


def time_block(
    basis: Any, *, way: str | None, fps: float | None, offset_exact: bool
) -> dict[str, Any]:
    """The contract's `time`, from the basis the model stated and how the window was made.

    The model says `clock` for any time it read or counted, and **how it got there is decided
    here, from how the window was made**, which only the worker knows: a window the seat
    answered from stills is a frame index whatever the seat believed it read, and one it
    answered from the file is a clock read. The seat's own account of its method is not used
    (it said "frame_count" for every timed claim on a file it was watching). `frame_count` is
    still accepted from a model that writes it, as the same claim. An unknown or missing basis
    is `order_only`: an event with no stated way its time was got is claimed by order alone.

    `precisionSeconds` is `null` whenever the clip offset was not exact (every time in that
    window moved by an unknown amount) and for `order_only`; a still-derived time is held to a
    second only at one frame a second or more.
    """
    stated = str(basis or "").strip().lower()
    if stated in ("clock", "frame_count"):
        derived = "frame_index" if way == "frames" else "seat_read_clock"
    elif stated in ("shot_boundary", "transcript_line", "order_only"):
        derived = stated
    else:
        derived = "order_only"
    precision: int | None = PRECISION_SECONDS
    slow_stills = derived == "frame_index" and not (fps is not None and fps >= 1)
    if derived == "order_only" or not offset_exact or slow_stills:
        precision = None
    return {"basis": derived, "precisionSeconds": precision}


def judged(raw: Any, repairs: Repairs) -> dict[str, Any] | None:
    """One judgement, with the pairing enforced. `None` when the field was not delivered.

    `cannot_tell` <=> `text: null`. Where the model broke it, the repair always says less than
    the model did: text with `cannot_tell` loses the text; `clear` or `unsure` with no text
    becomes `cannot_tell`; a certainty that is not one of the three keeps the text at `unsure`
    rather than at the model's level of confidence, which it did not state.
    """
    if not isinstance(raw, dict):
        return None
    text = raw.get("text")
    text = text.strip() if isinstance(text, str) else None
    certainty = raw.get("certainty")
    if certainty not in CERTAINTIES:
        if text:
            repairs.judged_certainty_defaulted += 1
            return {"text": text, "certainty": "unsure"}
        repairs.judged_made_cannot_tell += 1
        return {"text": None, "certainty": "cannot_tell"}
    if certainty == "cannot_tell":
        if text:
            repairs.judged_text_removed += 1
        return {"text": None, "certainty": "cannot_tell"}
    if not text:
        repairs.judged_made_cannot_tell += 1
        return {"text": None, "certainty": "cannot_tell"}
    return {"text": text, "certainty": certainty}


def _nonempty(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse(text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(_clean(text))
    except json.JSONDecodeError as error:
        raise EyesError(
            f"the model returned text that is not JSON: {_clean(text)[:200]}", "invalid_output"
        ) from error
    if not isinstance(parsed, dict):
        raise EyesError("the model returned something that is not a JSON object", "invalid_output")
    return parsed


def parse_range_answer(
    text: str,
    start: float,
    end: float,
    *,
    clip_start: float | None = None,
    offset_exact: bool = True,
    way: str | None = None,
    fps: float | None = None,
    grain: str = "shot",
    known_movers: Iterable[str] = (),
    window: int = 0,
) -> RangeAnswer:
    """The model's `eyes.v1` answer for the span `[start, end]`, validated and made absolute.

    `clip_start` is the absolute second **the answer's relative 0 means**, and the caller says
    it: for a clip the worker cut itself and described from its own start, that is where the
    clip really began (`clip.startSeconds`). It is **not** derived here as the earlier of the
    clip's start and `start`, as `eyes._shots_from` does for a report: two seat answers on
    2026-12-18 (a 2-22 s window of a clip the gateway began at 0, then Chaplin 70-100 s on a
    clip that began at 68.68) timed everything from the **asked** start, so the earlier-of rule
    put each answer a keyframe early. With none, the asked `start` is zero. `offset_exact`
    False means the figure was not measured and every `precisionSeconds` is null.

    `known_movers` are the ids earlier sub-windows of the same request already described: shots
    and events may refer to them, and a mover listed again under one of those ids is not a new
    mover and is dropped (counted as a repair), so an id means one mover for the whole request.
    `window` is this sub-window's index, written on its warnings.
    """
    parsed = _parse(text)
    raw_shots = parsed.get("shots")
    if not isinstance(raw_shots, list):
        raise EyesError("the model returned no shots list", "invalid_output")

    base = start if clip_start is None else clip_start
    min_span = BEAT_MIN_SPAN_SECONDS if grain == "beat" else MIN_SPAN_SECONDS
    repairs = Repairs()
    warnings: list[dict[str, Any]] = []
    dropped = 0
    clipped = 0

    # ---- movers first: the shots refer to them ----------------------------------------------
    movers: list[dict[str, Any]] = []
    mover_ids: set[str] = set()
    known_ids = set(known_movers)
    raw_movers = parsed.get("movers")
    movers_delivered = isinstance(raw_movers, list)
    for item in raw_movers if movers_delivered else []:
        if not isinstance(item, dict):
            dropped += 1
            continue
        mover_id = _nonempty(item.get("id"))
        label = _nonempty(item.get("label"))
        look = _nonempty(item.get("look"))
        kind = _nonempty(item.get("kind"))
        if mover_id and mover_id in known_ids:
            repairs.known_mover_relisted += 1
            continue
        if not (mover_id and label and look and kind) or mover_id in mover_ids:
            dropped += 1
            continue
        first = _number(item.get("first_seen"))
        first_abs = start if first is None else min(max(base + first, start), end)
        manner_raw = item.get("manner") if isinstance(item.get("manner"), dict) else {}
        manner: dict[str, Any] = {}
        for model_key, stored_key in MANNER_FIELDS:
            value = judged(manner_raw.get(model_key), repairs)
            if value is None:
                #: Required in the stored document, so a missing one cannot stay absent. It is
                #: written as `cannot_tell`, which claims nothing, and counted.
                repairs.manner_filled_cannot_tell += 1
                value = {"text": None, "certainty": "cannot_tell"}
            manner[stored_key] = value
        facing = judged(item.get("facing"), repairs)
        if facing is None:
            repairs.manner_filled_cannot_tell += 1
            facing = {"text": None, "certainty": "cannot_tell"}
        mover: dict[str, Any] = {
            "id": mover_id,
            "kind": kind.lower(),
            "label": label,
            "look": look,
            "firstSeen": r1(first_abs),
            "manner": manner,
            #: v1 emits camera-relative only; the prompt forbids room-relative facing.
            "facing": {"frame": "camera_relative", **facing},
        }
        size = _nonempty(item.get("group_size"))
        if kind.lower() == "group" and size:
            mover["groupSize"] = size
        movers.append(mover)
        mover_ids.add(mover_id)

    # ---- shots ------------------------------------------------------------------------------
    placed: list[tuple[int, float, float, dict[str, Any]]] = []
    raw_spans: list[tuple[float, float]] = []
    for raw_index, item in enumerate(raw_shots):
        if not isinstance(item, dict):
            dropped += 1
            continue
        visible = _nonempty(item.get("visible"))
        shot_start = _number(item.get("start"))
        shot_end = _number(item.get("end"))
        if not visible or shot_start is None or shot_end is None:
            dropped += 1
            continue
        raw_spans.append((shot_start, shot_end))
        a, b, outcome = place_span(shot_start, shot_end, base, start, end, min_span)
        if outcome == "short":
            continue
        if outcome == "dropped":
            dropped += 1
            continue
        if outcome == "clipped":
            clipped += 1
        shot: dict[str, Any] = {"start": r1(a), "end": r1(b), "visible": visible}
        camera = item.get("camera")
        if isinstance(camera, dict):
            cam: dict[str, Any] = {}
            for key, vocab in CAMERA_VOCAB.items():
                value = camera.get(key)
                value = value.strip().lower() if isinstance(value, str) else None
                if value in vocab:
                    cam[key] = value
                elif value and key == "movement":
                    repairs.camera_value_nulled += 1
                    cam[key] = "other"
                else:
                    if value:
                        repairs.camera_value_nulled += 1
                    cam[key] = None
            shot["camera"] = {
                "size": cam["size"],
                "angle": cam["angle"],
                "movement": cam["movement"],
                "transitionIn": cam["transition_in"],
            }
        shot_movers = item.get("movers")
        if isinstance(shot_movers, list):
            kept: list[dict[str, Any]] = []
            for entry in shot_movers:
                entry_id = _nonempty(entry.get("id")) if isinstance(entry, dict) else None
                if not entry_id or (entry_id not in mover_ids and entry_id not in known_ids):
                    repairs.shot_movers_unknown_id += 1
                    continue
                out: dict[str, Any] = {"id": entry_id}
                for name in SHOT_MOVER_FIELDS:
                    value = judged(entry.get(name), repairs)
                    if value is None:
                        continue
                    out[name] = ({"frame": "camera_relative", **value}
                                 if name in FRAMED_FIELDS else value)
                kept.append(out)
            shot["movers"] = kept
        placed.append((raw_index, a, b, shot))

    placed.sort(key=lambda row: row[1])
    if not placed:
        #: An answer that used the video's own times where the prompt asked for the span's
        #: is refused, not shifted: the same arithmetic would equally "fix" an answer that was
        #: wrong about when things happened. See `eyes._shots_from`, which is where this was
        #: worked out and is the reason it reads as it does.
        if raw_spans and all(start <= s and e <= end for s, e in raw_spans):
            raise EyesError(
                f"window {int(start)}-{int(end)}: the answer used absolute video times, not "
                f"times measured from the start of the span as the prompt asks. All "
                f"{len(raw_spans)} entries were dropped rather than shifted.",
                "invalid_output",
            )
        raise EyesError(
            f"window {int(start)}-{int(end)} produced no usable shots", "invalid_output"
        )

    index_of = {raw_index: position for position, (raw_index, *_rest) in enumerate(placed)}
    shots = [shot for *_head, shot in placed]

    # ---- coverage ---------------------------------------------------------------------------
    gaps: list[dict[str, float]] = []
    first_shot, last_shot = shots[0], shots[-1]
    if first_shot["start"] - start > GAP_TOLERANCE_SECONDS:
        gaps.append({"start": r1(start), "end": first_shot["start"]})
    for prev, cur in zip(shots, shots[1:], strict=False):
        if cur["start"] - prev["end"] > GAP_TOLERANCE_SECONDS:
            gaps.append({"start": prev["end"], "end": cur["start"]})
        elif cur["start"] < prev["end"] - GAP_TOLERANCE_SECONDS:
            gaps.append({"start": cur["start"], "end": prev["end"]})
    tail = end - last_shot["end"]
    if tail > GAP_TOLERANCE_SECONDS:
        gaps.append({"start": last_shot["end"], "end": r1(end)})
        warnings.append(
            {
                "code": "tail_uncovered",
                "message": f"No shot covers {last_shot['end']}-{r1(end)} s.",
                "window": window,
            }
        )

    def stamp(basis: Any) -> dict[str, Any]:
        #: Beat grain claims order, not time: every number is an interpolation, so none is
        #: stamped as a read clock whatever the model said.
        if grain == "beat":
            basis = "order_only"
        return time_block(basis, way=way, fps=fps, offset_exact=offset_exact)

    # ---- events -----------------------------------------------------------------------------
    events: list[dict[str, Any]] = []
    raw_events = parsed.get("events")
    events_delivered = isinstance(raw_events, list)
    for item in raw_events if events_delivered else []:
        if not isinstance(item, dict):
            dropped += 1
            continue
        what = _nonempty(item.get("what"))
        shot_raw = _number(item.get("shot"))
        event_start = _number(item.get("start"))
        if not what or shot_raw is None or event_start is None or int(shot_raw) not in index_of:
            dropped += 1
            continue
        shot_pos = index_of[int(shot_raw)]
        shot = shots[shot_pos]
        event_end = _number(item.get("end"))
        point = event_end is None or event_end <= event_start
        if point:
            a_point = place_point(event_start, base, shot["start"], shot["end"])
            if a_point is None:
                dropped += 1
                continue
            a = b = a_point
        else:
            a, b, outcome = place_span(
                event_start, event_end, base, shot["start"], shot["end"], min_span
            )
            if outcome == "dropped":
                dropped += 1
                continue
            if outcome == "short":
                a = b = min(max(base + event_start, shot["start"]), shot["end"])
                point = True
        mover = _nonempty(item.get("mover"))
        if mover is not None and mover not in mover_ids and mover not in known_ids:
            repairs.events_mover_unknown += 1
            mover = None
        events.append(
            {
                "id": _nonempty(item.get("id")) or f"e{len(events) + 1}",
                "shot": shot_pos,
                "mover": mover,
                "what": what,
                "start": r1(a),
                "end": None if point else r1(b),
                "time": stamp(item.get("time_basis")),
            }
        )

    # ---- on-screen text ---------------------------------------------------------------------
    texts: list[dict[str, Any]] = []
    raw_texts = parsed.get("on_screen_text")
    texts_delivered = isinstance(raw_texts, list)
    for item in raw_texts if texts_delivered else []:
        if not isinstance(item, dict):
            dropped += 1
            continue
        shown = _nonempty(item.get("text"))
        text_start = _number(item.get("start"))
        text_end = _number(item.get("end"))
        if not shown or text_start is None or text_end is None:
            dropped += 1
            continue
        a, b, outcome = place_span(text_start, text_end, base, start, end, min_span)
        if outcome in ("dropped", "short"):
            dropped += 1
            continue
        if outcome == "clipped":
            clipped += 1
        texts.append(
            {"text": shown, "start": r1(a), "end": r1(b), "time": stamp(item.get("time_basis"))}
        )

    if clipped:
        warnings.append(
            {
                "code": "clipped_to_window",
                "message": f"{clipped} entries reached past the window and were cut to it.",
                "window": window,
            }
        )
    if not offset_exact:
        warnings.append(
            {
                "code": "offset_inexact",
                "message": "The clip's real start could not be measured; "
                "times are not held to a second.",
                "window": window,
            }
        )
    if grain == "beat":
        warnings.append(
            {
                "code": "grain_order_only",
                "message": "Beat grain: the order is the claim, the times are not.",
                "window": window,
            }
        )

    # ---- what was asked for and not delivered -----------------------------------------------
    missing: list[str] = []
    if not movers_delivered:
        missing.append("movers")
    if not events_delivered:
        missing.append("events")
    if not texts_delivered:
        missing.append("onScreenText")
    if any("camera" not in shot for shot in shots):
        missing.append("camera")
    if any("movers" not in shot for shot in shots) or any(
        len(entry) < 1 + len(SHOT_MOVER_FIELDS)
        for shot in shots
        for entry in shot.get("movers", [])
    ):
        missing.append("shots.movers")

    return RangeAnswer(
        shots=shots,
        movers=movers,
        events=events,
        on_screen_text=texts,
        coverage={"complete": not gaps, "gaps": gaps, "droppedEntries": dropped},
        warnings=warnings,
        missing=missing,
        repairs=repairs,
    )


def _gaps(shots: list[dict[str, Any]], start: float, end: float) -> list[dict[str, float]]:
    """Where `shots` leave `[start, end]` uncovered, by the same tolerance the parser uses."""
    gaps: list[dict[str, float]] = []
    if not shots:
        return [{"start": r1(start), "end": r1(end)}]
    if shots[0]["start"] - start > GAP_TOLERANCE_SECONDS:
        gaps.append({"start": r1(start), "end": shots[0]["start"]})
    for prev, cur in zip(shots, shots[1:], strict=False):
        if cur["start"] - prev["end"] > GAP_TOLERANCE_SECONDS:
            gaps.append({"start": prev["end"], "end": cur["start"]})
        elif cur["start"] < prev["end"] - GAP_TOLERANCE_SECONDS:
            gaps.append({"start": cur["start"], "end": prev["end"]})
    if end - shots[-1]["end"] > GAP_TOLERANCE_SECONDS:
        gaps.append({"start": shots[-1]["end"], "end": r1(end)})
    return gaps


def trim_to_span(
    answer: RangeAnswer,
    start: float,
    end: float,
    *,
    closed_end: bool = False,
    window: int = 0,
) -> RangeAnswer:
    """An answer about a longer span, kept to the part this window owns: `[start, end)`.

    For a window asked with a little **context** past each inner boundary (`eyes_range`'s
    `OVERLAP_SECONDS`): a cut half a second before the end of a clip is the one a model loses,
    and with context on both sides of a boundary it is mid-clip for whichever window owns it.
    The window then keeps only what falls in its own span, so no entry is in two windows and no
    de-duplication is needed. Shots are cut to the span (one wholly outside is dropped, and
    `events[].shot` follows), a point or span event is kept when it starts in `[start, end)`
    (`closed_end` closes the end, for the request's last window), text is cut to the span, a
    mover first seen in the context is first seen at the edge, and coverage is worked out again
    for the span. Nothing here is counted as dropped: it is not a defect, it is the boundary.
    """
    shots: list[dict[str, Any]] = []
    remap: dict[int, int] = {}
    for index, shot in enumerate(answer.shots):
        a, b = max(shot["start"], start), min(shot["end"], end)
        if b - a < MIN_SPAN_SECONDS:
            continue
        remap[index] = len(shots)
        shots.append({**shot, "start": r1(a), "end": r1(b)})
    if not shots:
        raise EyesError(
            f"window {int(start)}-{int(end)} produced no usable shots in its own span",
            "invalid_output",
        )
    events: list[dict[str, Any]] = []
    for event in answer.events:
        if event["shot"] not in remap:
            continue
        if event["start"] < start or (
            event["start"] > end if closed_end else event["start"] >= end
        ):
            continue
        shot = shots[remap[event["shot"]]]
        first = min(max(event["start"], shot["start"]), shot["end"])
        last = event["end"]
        if last is not None:
            last = min(last, shot["end"])
            last = None if last <= first else last
        events.append({**event, "shot": remap[event["shot"]], "start": first, "end": last})
    texts: list[dict[str, Any]] = []
    for text in answer.on_screen_text:
        a, b = max(text["start"], start), min(text["end"], end)
        if b - a >= MIN_SPAN_SECONDS:
            texts.append({**text, "start": r1(a), "end": r1(b)})
    movers = [
        {**mover, "firstSeen": r1(min(max(mover["firstSeen"], start), end))}
        for mover in answer.movers
    ]
    gaps = _gaps(shots, start, end)
    warnings = [w for w in answer.warnings if w.get("code") != "tail_uncovered"]
    if end - shots[-1]["end"] > GAP_TOLERANCE_SECONDS:
        warnings.append(
            {
                "code": "tail_uncovered",
                "message": f"No shot covers {shots[-1]['end']}-{r1(end)} s.",
                "window": window,
            }
        )
    return RangeAnswer(
        shots=shots,
        movers=movers,
        events=events,
        on_screen_text=texts,
        coverage={
            "complete": not gaps,
            "gaps": gaps,
            "droppedEntries": answer.coverage["droppedEntries"],
        },
        warnings=warnings,
        missing=answer.missing,
        repairs=answer.repairs,
    )


def parse_sound_answer(
    text: str,
    start: float,
    end: float,
    *,
    window: int = 0,
    clip_start: float | None = None,
    offset_exact: bool = True,
    way: str | None = None,
    fps: float | None = None,
) -> dict[str, Any]:
    """The sound ask's answer, as `EyesStoredSound` reads it: every entry names its window.

    Entries outside the span are dropped, not moved. A `playing` span with no `words` keeps a
    null `words`; a sound event with no words is not an event.
    """
    parsed = _parse(text)
    base = start if clip_start is None else clip_start
    events: list[dict[str, Any]] = []
    music: list[dict[str, Any]] = []
    for item in parsed.get("events") or []:
        if not isinstance(item, dict):
            continue
        words = _nonempty(item.get("words"))
        s = _number(item.get("start"))
        e = _number(item.get("end"))
        if not words or s is None:
            continue
        point = e is None or e <= s
        if point:
            a_point = place_point(s, base, start, end)
            if a_point is None:
                continue
            a = b = a_point
        else:
            a, b, outcome = place_span(s, e, base, start, end)
            if outcome == "dropped":
                continue
            if outcome == "short":
                a = b = min(max(base + s, start), end)
                point = True
        events.append(
            {
                "window": window,
                "start": r1(a),
                "end": None if point else r1(b),
                "kind": (_nonempty(item.get("kind")) or "other").lower(),
                "words": words,
                "time": time_block(
                    item.get("time_basis"), way=way, fps=fps, offset_exact=offset_exact
                ),
            }
        )
    for item in parsed.get("music") or []:
        if not isinstance(item, dict) or not isinstance(item.get("playing"), bool):
            continue
        s = _number(item.get("start"))
        e = _number(item.get("end"))
        if s is None or e is None:
            continue
        a, b, outcome = place_span(s, e, base, start, end)
        if outcome in ("dropped", "short"):
            continue
        music.append(
            {
                "window": window,
                "start": r1(a),
                "end": r1(b),
                "playing": item["playing"],
                "words": _nonempty(item.get("words")),
            }
        )
    return {"events": events, "music": music}


def merge_answers(answers: list[RangeAnswer]) -> RangeAnswer:
    """The sub-windows of one request, joined into one answer in absolute time.

    Shots are concatenated in order and an event's `shot` index is moved by the shots before
    it, because Functions assigns each shot's `i` from its position in the joined array and
    `events[].shot` indexes that. Event ids are renumbered `e1..eN` (the model numbers each
    sub-window from `e1`, and an id means one event). Movers are concatenated: a sub-window
    never re-lists a known mover (`parse_range_answer` drops it), so an id appears once.

    A field is missing from the whole if any sub-window did not deliver it: a result that says
    `events` were delivered when a third of the video's were not would be a false claim.
    """
    shots: list[dict[str, Any]] = []
    movers: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    missing: list[str] = []
    repairs = Repairs()
    dropped = 0
    for answer in answers:
        offset = len(shots)
        shots.extend(answer.shots)
        movers.extend(answer.movers)
        for event in answer.events:
            events.append({**event, "shot": event["shot"] + offset, "id": f"e{len(events) + 1}"})
        texts.extend(answer.on_screen_text)
        gaps.extend(answer.coverage["gaps"])
        dropped += answer.coverage["droppedEntries"]
        warnings.extend(answer.warnings)
        for name in answer.missing:
            if name not in missing:
                missing.append(name)
        for key, value in vars(answer.repairs).items():
            setattr(repairs, key, getattr(repairs, key) + value)
    return RangeAnswer(
        shots=shots,
        movers=movers,
        events=events,
        on_screen_text=texts,
        coverage={"complete": not gaps, "gaps": gaps, "droppedEntries": dropped},
        warnings=warnings,
        missing=missing,
        repairs=repairs,
    )


MOVER_KINDS = ("person", "animal", "machine", "object", "group")


def parse_overview_answer(
    text: str,
    duration: float,
    *,
    way: str | None = None,
    fps: float | None = None,
) -> tuple[dict[str, Any], Repairs]:
    """The whole-video account as `EyesStoredOverview` reads it, without `heard`.

    The file starts at 0, so a time is already absolute. **Part boundaries are orientation**:
    `precisionSeconds` is always null. What is held is the shape the reader relies on: parts
    sorted, inside the video, and contiguous from 0 to `duration` (a gap or overlap is closed
    by moving the later part's start to the earlier part's end, which moves a boundary by the
    size of the defect and claims nothing new). A part left with no width is dropped. An
    answer with no arc, no parts or no ending is not an answer and is refused.
    """
    parsed = _parse(text)
    repairs = Repairs()
    arc = _nonempty(parsed.get("arc"))
    ending = _nonempty(parsed.get("ending"))
    raw_parts = parsed.get("parts")
    if not arc or not ending or not isinstance(raw_parts, list) or not raw_parts:
        raise EyesError("the model returned no arc, parts or ending", "invalid_output")

    cut: list[tuple[float, float, str, str]] = []
    for item in raw_parts:
        if not isinstance(item, dict):
            continue
        a, b = _number(item.get("start")), _number(item.get("end"))
        title, summary = _nonempty(item.get("title")), _nonempty(item.get("summary"))
        if a is None or b is None or not title or not summary:
            continue
        a, b = min(max(a, 0.0), duration), min(max(b, 0.0), duration)
        if b - a > 0:
            cut.append((a, b, title, summary))
    if not cut:
        raise EyesError("the model's parts are all outside the video", "invalid_output")
    cut.sort(key=lambda row: row[0])
    parts: list[dict[str, Any]] = []
    cursor = 0.0
    for _a, b, title, summary in cut:
        start = cursor
        end = max(b, start)
        if end - start < MIN_SPAN_SECONDS:
            continue
        parts.append({"start": r1(start), "end": r1(end), "title": title, "summary": summary})
        cursor = end
    if not parts:
        raise EyesError("the model's parts have no width", "invalid_output")
    parts[-1]["end"] = r1(duration)

    turns = []
    for item in parsed.get("turns") or []:
        if not isinstance(item, dict):
            continue
        at, what = _number(item.get("at")), _nonempty(item.get("what"))
        if at is not None and what and 0 <= at <= duration:
            turns.append({"at": r1(at), "what": what})
    turns.sort(key=lambda row: row["at"])

    cast = []
    for item in parsed.get("cast") or []:
        if not isinstance(item, dict):
            continue
        label, look = _nonempty(item.get("label")), _nonempty(item.get("look"))
        role, kind = _nonempty(item.get("role")), _nonempty(item.get("kind"))
        first = _number(item.get("first_seen"))
        if not (label and look and role and kind):
            continue
        cast.append(
            {
                "label": label,
                "look": look,
                "kind": kind.lower() if kind.lower() in MOVER_KINDS else "object",
                "role": role,
                "firstSeen": r1(min(max(first if first is not None else 0.0, 0.0), duration)),
            }
        )

    time = time_block("clock", way=way, fps=fps, offset_exact=True)
    time["precisionSeconds"] = None
    return (
        {
            "arc": arc,
            "parts": parts,
            "turns": turns,
            "ending": ending,
            "cast": cast,
            "time": time,
        },
        repairs,
    )


def heard_from_sound(sound: dict[str, Any] | None) -> dict[str, Any] | None:
    """`overview.heard.music` / `.sounds` as text, from a credited route's sound answer.

    One paragraph each, ordered, each span or sound led by its time: orientation for a reader,
    in the answer's own words and never counts or absences. None when there was nothing to say
    (the caller leaves `heard` out rather than writing an empty claim).
    """
    if not sound:
        return None

    def clock(value: Any) -> str:
        seconds = int(value or 0)
        return f"{seconds // 60}:{seconds % 60:02d}"

    music = [
        f"{clock(m['start'])}-{clock(m['end'])} {m['words']}"
        for m in sound.get("music") or []
        if m.get("playing") and m.get("words")
    ]
    sounds = [
        f"{clock(e['start'])} {e['words']}" for e in sound.get("events") or [] if e.get("words")
    ]
    out: dict[str, Any] = {}
    if music:
        out["music"] = {"text": "; ".join(music)}
    if sounds:
        out["sounds"] = {"text": "; ".join(sounds)}
    return out or None
