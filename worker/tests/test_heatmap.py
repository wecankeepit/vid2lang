"""Reading YouTube's most-replayed graph out of yt-dlp.

An undocumented field on a third party's output, which is the whole reason there is a parser
here rather than a pass-through. Its shape was measured, not assumed: a 19-second video and
an 1,120-second one both came back with exactly 100 buckets of
`{start_time, end_time, value}` and values from 0 to 1. That is what it does today, and a
malformed row reaching the renderer would be a `NaN%` in somebody's report.
"""

from __future__ import annotations

from vid2lang_worker.transcript import normalise_heatmap


def row(start: float, end: float, value: float) -> dict:
    return {"start_time": start, "end_time": end, "value": value}


class TestTheShapeItActuallyReturns:
    def test_the_measured_shape_is_renamed_and_kept(self):
        # Renamed because every other duration in this system is `...Seconds`, and one field
        # called `start_time` among a document of `startSeconds` gets misread once and then
        # copied.
        assert normalise_heatmap([row(0.0, 11.2, 0.35)]) == [
            {"startSeconds": 0.0, "endSeconds": 11.2, "value": 0.35}
        ]

    def test_integers_and_strings_that_are_numbers_are_accepted(self):
        # yt-dlp is not a schema. Refusing an int where a float was measured would drop a
        # perfectly good bucket over a detail of how JSON happened to be written.
        assert normalise_heatmap([{"start_time": 0, "end_time": 1, "value": "0.5"}]) == [
            {"startSeconds": 0.0, "endSeconds": 1.0, "value": 0.5}
        ]


class TestWhatItRefuses:
    def test_a_row_missing_a_field_is_dropped_rather_than_defaulted(self):
        # A default here would be an invented data point in a graph of somebody's attention.
        assert normalise_heatmap([{"start_time": 0, "end_time": 1}]) is None

    def test_a_value_outside_zero_to_one_is_dropped(self):
        # The field is normalised by YouTube; a value of 3 means we are not reading what we
        # think we are reading, and scaling it would hide that.
        assert normalise_heatmap([row(0, 1, 3.0)]) is None
        assert normalise_heatmap([row(0, 1, -1.0)]) is None

    def test_an_end_before_its_start_is_dropped(self):
        assert normalise_heatmap([row(10, 5, 0.5)]) is None

    def test_unparseable_values_are_dropped_rather_than_raising(self):
        # This runs inside the transcript path. A crash here would cost a video its
        # transcript over a decorative graph.
        assert normalise_heatmap([{"start_time": "x", "end_time": 1, "value": 0.5}]) is None
        assert normalise_heatmap([None, "not a row", 7]) is None

    def test_good_rows_survive_a_bad_neighbour(self):
        assert normalise_heatmap([row(0, 1, 0.5), {"bad": True}]) == [
            {"startSeconds": 0.0, "endSeconds": 1.0, "value": 0.5}
        ]


class TestAbsence:
    def test_nothing_is_none_rather_than_an_empty_list(self):
        # `None` and `[]` would both render as no section, but they are different facts and
        # the document should say which: nothing was found, versus nothing was there.
        assert normalise_heatmap(None) is None
        assert normalise_heatmap([]) is None
        assert normalise_heatmap("not a list") is None

    def test_a_list_of_only_bad_rows_is_none_not_empty(self):
        assert normalise_heatmap([{"bad": True}, None]) is None
