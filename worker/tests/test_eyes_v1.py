"""`eyes.v1`: the model's answer made absolute, and the contract's rules about a judgement.

These tests exist to fail. Each rule below is one a quiet implementation would break while a
well-formed answer still came out the other end: a time that is a second early, a sentence for
something the model said it could not see, an absent field that became an empty list.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from vid2lang_worker import eyes, eyes_v1
from vid2lang_worker.eyes import EyesError
from vid2lang_worker.eyes_v1 import (
    Repairs,
    judged,
    parse_range_answer,
    parse_sound_answer,
    place_span,
    time_block,
)


def J(text: str | None, certainty: str = "clear") -> dict[str, Any]:
    return {"text": "" if text is None else text, "certainty": certainty}


def mover_in_shot(mover_id: str = "m1", **over: Any) -> dict[str, Any]:
    entry = {
        "id": mover_id,
        "doing": J("skates backwards"),
        "position": J("centre, mid-ground"),
        "attention": J("", "cannot_tell"),
        "manner": J("carefree"),
        "travel": J("away from camera", "unsure"),
        "speaking": J("no", "unsure"),
    }
    entry.update(over)
    return entry


def answer(**over: Any) -> dict[str, Any]:
    """A 30 s window's worth of answer: two shots, one mover, one event, one line of text."""
    base: dict[str, Any] = {
        "shots": [
            {
                "start": 0,
                "end": 12,
                "visible": "A man skates.",
                "camera": {"size": "wide", "angle": "high", "movement": "static",
                           "transition_in": "none"},
                "movers": [mover_in_shot()],
            },
            {
                "start": 12,
                "end": 30,
                "visible": "He nears the edge.",
                "camera": {"size": "medium", "angle": "eye_level", "movement": "pan",
                           "transition_in": "cut"},
                "movers": [mover_in_shot(doing=J("leans back"))],
            },
        ],
        "movers": [
            {
                "id": "m1",
                "kind": "person",
                "group_size": None,
                "label": "the skater",
                "look": "bowler hat",
                "first_seen": 0,
                "manner": {k: J("light") for k in ("energy", "tempo", "weight", "hesitation")}
                | {"comic_timing": J("", "cannot_tell")},
                "facing": J("away from camera", "unsure"),
            }
        ],
        "events": [
            {"id": "e1", "shot": 1, "mover": "m1", "what": "leans back", "start": 20, "end": None,
             "time_basis": "clock"}
        ],
        "on_screen_text": [
            {"text": "Mind the step", "start": 2, "end": 5, "time_basis": "clock"}
        ],
    }
    base.update(over)
    return base


def parse(raw: dict[str, Any], **kw: Any) -> eyes_v1.RangeAnswer:
    kw.setdefault("clip_start", 68.0)
    kw.setdefault("way", "file")
    return parse_range_answer(json.dumps(raw), 70.0, 100.0, **kw)


class TestTimesAreMadeAbsoluteOnce:
    def test_the_caller_says_where_zero_is(self):
        """A clip cut by us began at 68 s and was described from its own start, so 0 is 68 s.
        Adding the asked 70 would put every time two seconds late; the window clips the first
        two seconds off instead. It is the caller's statement, never an earlier-of guess."""
        out = parse(answer())
        # shot 0: 68 .. 80, clipped to the asked window from 70.
        assert out.shots[0]["start"] == 70.0
        assert out.shots[0]["end"] == 80.0
        assert out.shots[1]["start"] == 80.0
        assert out.shots[1]["end"] == 98.0
        assert out.movers[0]["firstSeen"] == 70.0  # 68 + 0 held to the window
        assert out.events[0]["start"] == 88.0
        assert out.on_screen_text[0]["start"] == 70.0 and out.on_screen_text[0]["end"] == 73.0

    def test_with_no_clip_the_asked_start_is_the_base(self):
        out = parse(answer(), clip_start=None)
        assert out.shots[0]["start"] == 70.0 and out.shots[0]["end"] == 82.0
        assert out.events[0]["start"] == 90.0

    def test_zero_is_never_pulled_back_to_the_asked_start(self):
        """The report parser takes the EARLIER of the clip start and the asked start for zero,
        which put two seat answers a keyframe early. Here the caller's figure is zero, whichever
        side of the asked start it falls on."""
        out = parse(answer(), clip_start=72.0)
        assert out.shots[0]["start"] == 72.0 and out.shots[0]["end"] == 84.0

    def test_straddling_the_window_edge_is_clipped_and_warned(self):
        out = parse(answer())
        codes = [w["code"] for w in out.warnings]
        assert "clipped_to_window" in codes

    def test_an_absolute_times_answer_is_refused_not_shifted(self):
        raw = answer(
            shots=[
                {"start": 70, "end": 85, "visible": "x"},
                {"start": 85, "end": 100, "visible": "y"},
            ]
        )
        with pytest.raises(EyesError) as caught:
            parse(raw, clip_start=None)
        assert "absolute video times" in str(caught.value)

    def test_every_time_is_to_a_tenth(self):
        raw = answer()
        raw["shots"][0]["end"] = 12.3456
        raw["shots"][1]["start"] = 12.3456
        out = parse(raw, clip_start=None)
        assert out.shots[0]["end"] == 82.3

    def test_place_span_agrees_with_the_report_parser_on_a_grid(self):
        """`place_span` is `_shots_from`'s arithmetic copied out; this is what keeps the copy
        honest. The outcome and the kept span must match for the same input."""
        window = (70.0, 100.0)
        for clip_start in (None, 60.0, 68.0, 70.0):
            for s in (0, 1, 5, 29, 29.9, 30, 31, 40, -3):
                for length in (0, 0.1, 0.2, 1, 12, 40):
                    e = s + length
                    shot = {"start": s, "end": e, "visible": "v"}
                    try:
                        res = eyes._shots_from(  # noqa: SLF001
                            json.dumps({"shots": [shot]}),
                            window[0], window[1], eyes.Usage(),
                            clip_start=clip_start,
                        )
                        kept = (res.shots[0]["start"], res.shots[0]["end"])
                    except EyesError:
                        kept = None
                    a, b, outcome = place_span(s, e, window[0], *window)
                    if outcome in ("ok", "clipped"):
                        assert kept == (round(a, 3), round(b, 3)), (clip_start, s, e)
                    else:
                        assert kept is None, (clip_start, s, e, outcome)


class TestAJudgementIsHeldToItsPairing:
    def test_cannot_tell_loses_any_text(self):
        r = Repairs()
        assert judged({"text": "a plausible sentence", "certainty": "cannot_tell"}, r) == {
            "text": None, "certainty": "cannot_tell"}
        assert r.judged_text_removed == 1

    def test_clear_with_no_text_is_cannot_tell_not_a_claim(self):
        r = Repairs()
        assert judged({"text": "  ", "certainty": "clear"}, r) == {
            "text": None, "certainty": "cannot_tell"}
        assert r.judged_made_cannot_tell == 1

    def test_an_unknown_certainty_keeps_the_text_at_unsure_never_clear(self):
        r = Repairs()
        assert judged({"text": "walks", "certainty": "certain"}, r) == {
            "text": "walks", "certainty": "unsure"}

    def test_a_non_object_is_not_delivered(self):
        assert judged("walks", Repairs()) is None
        assert judged(None, Repairs()) is None

    def test_the_stored_pairing_holds_for_every_field_of_an_answer(self):
        raw = answer()
        raw["shots"][0]["movers"][0]["attention"] = {"text": "the rail", "certainty": "cannot_tell"}
        out = parse(raw)

        def check(value: Any) -> None:
            if isinstance(value, dict):
                if set(value) >= {"text", "certainty"}:
                    assert (value["certainty"] == "cannot_tell") == (value["text"] is None)
                for v in value.values():
                    check(v)
            elif isinstance(value, list):
                for v in value:
                    check(v)

        check(out.shots)
        check(out.movers)
        assert out.shots[0]["movers"][0]["attention"] == {"text": None, "certainty": "cannot_tell"}

    def test_position_and_travel_carry_a_camera_relative_frame_and_the_others_do_not(self):
        mover = parse(answer()).shots[0]["movers"][0]
        assert mover["position"]["frame"] == "camera_relative"
        assert mover["travel"]["frame"] == "camera_relative"
        for name in ("doing", "attention", "manner", "speaking"):
            assert "frame" not in mover[name]


class TestWhatWasNotDeliveredIsAbsent:
    def test_a_missing_per_shot_field_is_absent_and_named(self):
        raw = answer()
        del raw["shots"][0]["movers"][0]["speaking"]
        out = parse(raw)
        assert "speaking" not in out.shots[0]["movers"][0]
        assert "shots.movers" in out.missing

    def test_cannot_tell_is_delivered_not_missing(self):
        out = parse(answer())  # attention is cannot_tell on every shot, and delivered
        assert "attention" in out.shots[0]["movers"][0]
        assert "shots.movers" not in out.missing

    def test_no_movers_key_on_a_shot_is_absent_and_a_real_empty_list_is_not(self):
        raw = answer()
        del raw["shots"][0]["movers"]
        raw["shots"][1]["movers"] = []
        out = parse(raw)
        assert "movers" not in out.shots[0]
        assert out.shots[1]["movers"] == []
        assert "shots.movers" in out.missing

    def test_no_camera_is_absent_and_named(self):
        raw = answer()
        del raw["shots"][1]["camera"]
        out = parse(raw)
        assert "camera" not in out.shots[1]
        assert "camera" in out.missing

    def test_an_events_list_the_model_never_wrote_is_missing_not_empty(self):
        raw = answer()
        del raw["events"]
        out = parse(raw)
        assert "events" in out.missing
        assert "events" not in out.result()

    def test_an_empty_events_list_is_a_delivered_answer(self):
        out = parse(answer(events=[]))
        assert "events" not in out.missing
        assert out.result()["events"] == []

    def test_an_empty_text_list_is_a_delivered_answer(self):
        out = parse(answer(on_screen_text=[]))
        assert out.result()["onScreenText"] == []
        assert "onScreenText" not in out.missing


class TestGuards:
    def test_a_shot_mover_with_an_unknown_id_is_dropped_and_counted(self):
        raw = answer()
        raw["shots"][0]["movers"].append(mover_in_shot("m9"))
        out = parse(raw)
        assert [m["id"] for m in out.shots[0]["movers"]] == ["m1"]
        assert out.repairs.shot_movers_unknown_id == 1

    def test_an_event_outside_its_shot_is_dropped_and_counted(self):
        raw = answer()
        raw["events"][0]["start"] = 3  # inside shot 0, but the event names shot 1 (12-30)
        out = parse(raw, clip_start=None)
        assert out.events == []
        assert out.coverage["droppedEntries"] == 1

    def test_a_ranged_event_wholly_outside_its_shot_is_dropped_too(self):
        raw = answer()
        raw["events"][0].update(start=2, end=5)  # a span in shot 0, naming shot 1
        out = parse(raw, clip_start=None)
        assert out.events == []
        assert out.coverage["droppedEntries"] == 1

    def test_shots_given_out_of_order_are_stored_in_order_and_events_follow_their_shot(self):
        raw = answer()
        raw["shots"].reverse()  # raw index 0 is now the 12-30 shot
        raw["events"][0].update(shot=0, start=20)  # the event belongs to the 12-30 shot
        out = parse(raw, clip_start=None)
        assert [s["visible"] for s in out.shots] == ["A man skates.", "He nears the edge."]
        assert out.events[0]["shot"] == 1  # its position after the sort, not the raw one
        assert out.events[0]["start"] == 90.0

    def test_facing_is_camera_relative_and_says_so(self):
        assert parse(answer()).movers[0]["facing"]["frame"] == "camera_relative"

    def test_an_event_naming_a_shot_that_does_not_exist_is_dropped(self):
        raw = answer()
        raw["events"][0]["shot"] = 7
        assert parse(raw).events == []

    def test_an_event_straddling_its_shot_is_cut_to_it(self):
        raw = answer()
        raw["events"][0].update(start=10, end=20)  # shot 1 is 12-30 relative to the clip
        out = parse(raw, clip_start=None)
        assert out.events[0]["start"] == 82.0  # the shot's start, 70 + 12
        assert out.events[0]["end"] == 90.0

    def test_an_event_naming_an_unknown_mover_keeps_the_event_and_loses_the_mover(self):
        raw = answer()
        raw["events"][0]["mover"] = "m9"
        out = parse(raw)
        assert out.events[0]["mover"] is None

    def test_text_wholly_outside_the_window_is_dropped(self):
        raw = answer()
        raw["on_screen_text"][0].update(start=50, end=55)
        out = parse(raw, clip_start=None)
        assert out.on_screen_text == []
        assert out.coverage["droppedEntries"] == 1

    def test_camera_values_outside_the_vocabulary(self):
        raw = answer()
        raw["shots"][0]["camera"] = {"size": "huge", "angle": "high", "movement": "drone",
                                     "transition_in": "none"}
        camera = parse(raw).shots[0]["camera"]
        assert camera["size"] is None
        assert camera["movement"] == "other"
        assert camera["transitionIn"] == "none"

    def test_a_tail_the_model_did_not_cover_is_a_gap_and_a_warning_not_a_fill(self):
        raw = answer()
        raw["shots"][1]["end"] = 25
        out = parse(raw, clip_start=None)
        assert out.coverage["complete"] is False
        assert out.coverage["gaps"] == [{"start": 95.0, "end": 100.0}]
        assert out.shots[-1]["end"] == 95.0
        assert "tail_uncovered" in [w["code"] for w in out.warnings]

    def test_a_group_mover_keeps_its_size_and_a_person_does_not(self):
        raw = answer()
        raw["movers"][0]["group_size"] = "a dozen"
        assert "groupSize" not in parse(raw).movers[0]
        raw["movers"][0]["kind"] = "group"
        assert parse(raw).movers[0]["groupSize"] == "a dozen"

    def test_not_json_and_no_shots_are_invalid_output(self):
        with pytest.raises(EyesError) as caught:
            parse_range_answer("not json", 70.0, 100.0)
        assert caught.value.kind == "invalid_output"
        with pytest.raises(EyesError):
            parse_range_answer(json.dumps({"movers": []}), 70.0, 100.0)


class TestTimeBasis:
    @pytest.mark.parametrize(
        ("stated", "way", "fps", "exact", "basis", "precision"),
        [
            ("clock", "file", None, True, "seat_read_clock", 1),
            ("clock", None, None, True, "seat_read_clock", 1),  # the paid file read
            ("clock", "frames", 1.0, True, "frame_index", 1),  # a clock claim on stills
            ("clock", "frames", 0.5, True, "frame_index", None),
            ("clock", "frames", None, True, "frame_index", None),
            ("frame_count", "file", None, True, "seat_read_clock", 1),
            ("frame_count", "frames", 1.0, True, "frame_index", 1),
            ("shot_boundary", "file", None, True, "shot_boundary", 1),
            ("transcript_line", "file", None, True, "transcript_line", 1),
            ("order_only", "file", None, True, "order_only", None),
            ("clock", "file", None, False, "seat_read_clock", None),
            ("shot_boundary", "file", None, False, "shot_boundary", None),
            ("wibble", "file", None, True, "order_only", None),
            (None, "file", None, True, "order_only", None),
        ],
    )
    def test_the_table(self, stated, way, fps, exact, basis, precision):
        assert time_block(stated, way=way, fps=fps, offset_exact=exact) == {
            "basis": basis, "precisionSeconds": precision}

    def test_an_inexact_offset_makes_every_precision_in_the_window_null(self):
        out = parse(answer(), offset_exact=False)
        assert out.events[0]["time"]["precisionSeconds"] is None
        assert out.on_screen_text[0]["time"]["precisionSeconds"] is None
        assert "offset_inexact" in [w["code"] for w in out.warnings]

    def test_no_precision_is_ever_better_than_a_second(self):
        out = parse(answer())
        for entry in (*out.events, *out.on_screen_text):
            p = entry["time"]["precisionSeconds"]
            assert p is None or p >= 1

    def test_beat_grain_says_the_order_is_the_claim(self):
        assert "grain_order_only" in [w["code"] for w in parse(answer(), grain="beat").warnings]
        assert "grain_order_only" not in [w["code"] for w in parse(answer()).warnings]


class TestSound:
    def sound(self, **over: Any) -> str:
        raw = {
            "events": [
                {"start": 3, "end": 5, "kind": "instrument", "words": "a steady tone",
                 "time_basis": "clock"},
                {"start": 15, "end": None, "kind": "effect", "words": "a short beep",
                 "time_basis": "order_only"},
            ],
            "music": [{"start": 0, "end": 24, "playing": False, "words": ""}],
        }
        raw.update(over)
        return json.dumps(raw)

    def test_every_entry_names_its_window_and_is_absolute(self):
        out = parse_sound_answer(self.sound(), 70.0, 100.0, window=0, clip_start=None, way="file")
        assert [e["window"] for e in out["events"]] == [0, 0]
        assert out["events"][0]["start"] == 73.0 and out["events"][0]["end"] == 75.0
        assert out["events"][1]["end"] is None
        assert out["events"][1]["time"]["precisionSeconds"] is None
        assert out["music"][0]["words"] is None

    def test_an_event_with_no_words_is_not_an_event(self):
        out = parse_sound_answer(
            self.sound(events=[{"start": 3, "end": 4, "kind": "effect", "words": " "}]),
            70.0, 100.0, clip_start=None)
        assert out["events"] == []

    def test_an_event_outside_the_span_is_dropped(self):
        out = parse_sound_answer(
            self.sound(events=[{"start": 90, "end": 95, "kind": "effect", "words": "x"}]),
            70.0, 100.0, clip_start=None)
        assert out["events"] == []


class TestSubWindows:
    """A request split into sub-windows keeps one identity per mover: a known id may be used in
    shots and events, is never listed again as new, and the merge moves each event's shot index
    by the shots before it."""

    def second_part(self, **over: Any) -> dict[str, Any]:
        raw = answer()
        raw["movers"] = []  # nothing new: the skater is m1 from the first part
        raw.update(over)
        return raw

    def test_a_known_id_is_accepted_in_shots_and_events(self):
        out = parse(self.second_part(), known_movers={"m1"})
        assert out.repairs.shot_movers_unknown_id == 0
        assert out.events[0]["mover"] == "m1"
        assert all(entry["id"] == "m1" for shot in out.shots for entry in shot["movers"])

    def test_an_id_that_is_neither_known_nor_listed_is_still_dropped(self):
        out = parse(self.second_part())
        assert out.repairs.shot_movers_unknown_id == 2
        assert out.events[0]["mover"] is None

    def test_a_known_mover_listed_again_is_not_a_new_mover(self):
        out = parse(answer(), known_movers={"m1"})
        assert out.movers == []
        assert out.repairs.known_mover_relisted == 1
        assert out.coverage["droppedEntries"] == 0

    def test_the_window_index_is_written_on_the_warnings(self):
        out = parse(answer(), window=3, grain="beat")
        assert {w["window"] for w in out.warnings} == {3}

    def test_the_merge_moves_each_events_shot_by_the_shots_before_it(self):
        a = parse(answer(), clip_start=70.0)
        b = parse(self.second_part(), clip_start=70.0, known_movers={"m1"})
        merged = eyes_v1.merge_answers([a, b])
        assert len(merged.shots) == len(a.shots) + len(b.shots)
        assert [e["shot"] for e in merged.events] == [1, 1 + len(a.shots)]
        assert [e["id"] for e in merged.events] == ["e1", "e2"]
        assert len(merged.movers) == 1, "m1 appears once"

    def test_a_field_one_part_did_not_deliver_is_missing_from_the_whole(self):
        raw = self.second_part()
        del raw["events"]
        merged = eyes_v1.merge_answers(
            [parse(answer(), clip_start=70.0), parse(raw, clip_start=70.0, known_movers={"m1"})]
        )
        assert "events" in merged.missing
        assert "events" not in merged.result()

    def test_the_merge_sums_what_was_dropped_and_keeps_every_gap(self):
        a = parse(answer(), clip_start=70.0)
        b = parse(answer(), clip_start=70.0, known_movers={"m1"})
        gap = [{"start": 95.0, "end": 100.0}]
        a.coverage = {"complete": False, "gaps": gap, "droppedEntries": 2}
        b.coverage = {"complete": True, "gaps": [], "droppedEntries": 1}
        merged = eyes_v1.merge_answers([a, b])
        assert merged.coverage == {
            "complete": False,
            "gaps": [{"start": 95.0, "end": 100.0}],
            "droppedEntries": 3,
        }

    def test_a_field_the_first_part_missed_is_missing_even_when_the_last_delivered_it(self):
        raw = answer()
        del raw["events"]
        merged = eyes_v1.merge_answers(
            [parse(raw, clip_start=70.0), parse(self.second_part(), clip_start=70.0,
                                                known_movers={"m1"})]
        )
        assert "events" in merged.missing


class TestOverview:
    def raw(self, **over: Any) -> str:
        base: dict[str, Any] = {
            "arc": "a",
            "parts": [
                {"start": 0, "end": 30, "title": "one", "summary": "s"},
                {"start": 30, "end": 100, "title": "two", "summary": "s"},
            ],
            "turns": [{"at": 30, "what": "turn"}],
            "ending": "e",
            "cast": [{"label": "l", "look": "k", "kind": "person", "role": "r", "first_seen": 5}],
        }
        base.update(over)
        return json.dumps(base)

    def test_precision_is_null_whatever_the_route(self):
        for way in ("file", "frames", None):
            out, _ = eyes_v1.parse_overview_answer(self.raw(), 100.0, way=way, fps=1.0)
            assert out["time"]["precisionSeconds"] is None

    def test_a_gap_between_parts_is_closed_and_the_ends_are_the_videos(self):
        parts = [
            {"start": 5, "end": 30, "title": "one", "summary": "s"},
            {"start": 40, "end": 90, "title": "two", "summary": "s"},
        ]
        out, _ = eyes_v1.parse_overview_answer(self.raw(parts=parts), 100.0)
        assert [(p["start"], p["end"]) for p in out["parts"]] == [(0.0, 30.0), (30.0, 100.0)]

    def test_overlapping_and_unsorted_parts_are_made_contiguous(self):
        parts = [
            {"start": 50, "end": 100, "title": "two", "summary": "s"},
            {"start": 0, "end": 60, "title": "one", "summary": "s"},
        ]
        out, _ = eyes_v1.parse_overview_answer(self.raw(parts=parts), 100.0)
        spans = [(p["start"], p["end"]) for p in out["parts"]]
        assert spans[0][0] == 0.0 and spans[-1][1] == 100.0
        assert all(b[0] == a[1] for a, b in zip(spans, spans[1:], strict=False))

    def test_times_are_held_inside_the_video(self):
        parts = [{"start": -5, "end": 500, "title": "one", "summary": "s"}]
        cast = [{"label": "l", "look": "k", "kind": "robot", "role": "r", "first_seen": 900}]
        out, _ = eyes_v1.parse_overview_answer(
            self.raw(parts=parts, cast=cast, turns=[{"at": 400, "what": "x"}]), 100.0
        )
        assert out["parts"] == [{"start": 0.0, "end": 100.0, "title": "one", "summary": "s"}]
        assert out["cast"][0]["firstSeen"] == 100.0 and out["cast"][0]["kind"] == "object"
        assert out["turns"] == []

    @pytest.mark.parametrize("missing", ["arc", "ending", "parts"])
    def test_an_answer_without_its_spine_is_refused(self, missing):
        raw = json.loads(self.raw())
        raw.pop(missing)
        with pytest.raises(EyesError):
            eyes_v1.parse_overview_answer(json.dumps(raw), 100.0)

    def test_heard_is_text_from_credited_sound_and_absent_when_empty(self):
        sound = {
            "events": [{"start": 65, "words": "a bell"}],
            "music": [
                {"start": 0, "end": 90, "playing": True, "words": "waltz"},
                {"start": 90, "end": 100, "playing": False, "words": "it stops"},
            ],
        }
        assert eyes_v1.heard_from_sound(sound) == {
            "music": {"text": "0:00-1:30 waltz"},
            "sounds": {"text": "1:05 a bell"},
        }
        assert eyes_v1.heard_from_sound({"events": [], "music": []}) is None
        assert eyes_v1.heard_from_sound(None) is None


class TestBeatGrain:
    """Beat grain: entries as short as 0.1 s, and every time is order only."""

    def beats(self) -> dict[str, Any]:
        raw = answer()
        camera = raw["shots"][0]["camera"]
        raw["shots"] = [
            {"start": 0, "end": 0.15, "visible": "a step", "camera": camera,
             "movers": [mover_in_shot()]},
            {"start": 0.15, "end": 0.5, "visible": "a turn", "camera": camera,
             "movers": [mover_in_shot()]},
            {"start": 0.5, "end": 30, "visible": "the rest", "camera": camera,
             "movers": [mover_in_shot()]},
        ]
        raw["events"] = [
            {"id": "e1", "shot": 1, "mover": "m1", "what": "turns", "start": 0.3, "end": None,
             "time_basis": "clock"}
        ]
        return raw

    def test_a_short_entry_is_kept_at_beat_grain_and_dropped_at_shot_grain(self):
        beat = parse(self.beats(), grain="beat", clip_start=70.0)
        shot = parse(self.beats(), grain="shot", clip_start=70.0)
        assert [s["visible"] for s in beat.shots][:2] == ["a step", "a turn"]
        assert beat.shots[0]["end"] - beat.shots[0]["start"] == pytest.approx(0.2, abs=0.11)
        assert "a step" not in [s["visible"] for s in shot.shots], "under 0.2 s is no shot"

    def test_every_time_is_order_only_at_beat_grain_whatever_the_model_said(self):
        beat = parse(self.beats(), grain="beat", clip_start=70.0)
        assert beat.events[0]["time"] == {"basis": "order_only", "precisionSeconds": None}
        assert beat.on_screen_text[0]["time"]["basis"] == "order_only"
        shot = parse(self.beats(), grain="shot", clip_start=70.0)
        assert shot.events[0]["time"]["basis"] == "seat_read_clock"

    def test_the_warning_says_so(self):
        assert "grain_order_only" in [w["code"] for w in parse(answer(), grain="beat").warnings]
