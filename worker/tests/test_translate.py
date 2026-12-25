"""What the translator will and will not put in a report.

The failure worth designing against is not a crash. It is a model that returns 59 lines when
it was asked for 60: under positional alignment every later line moves up one timestamp, and
the result reads perfectly well while being wrong about who said what and when. So the lines
carry their own index and anything that does not answer the question asked is dropped.
"""

from __future__ import annotations

from dataclasses import dataclass

from vid2lang_worker.translate import (
    CHUNK_CHARACTERS,
    CHUNK_SEGMENTS,
    MAX_CHARACTERS,
    Translation,
    Translator,
    _accept,
    chunks,
    is_english,
    language_name,
    needs_translation,
)


@dataclass
class Seg:
    text: str
    start_seconds: float = 0.0


class TestIsEnglish:
    def test_every_shape_english_arrives_in(self) -> None:
        # Whisper answers `en`; caption tracks answer `en-US`, `en-GB` and `en-orig`.
        for code in ("en", "EN", "en-US", "en-GB", "en-orig", "eng", " en ", "en_GB"):
            assert is_english(code), code

    def test_other_languages_and_the_absence_of_one(self) -> None:
        for code in ("zh", "zh-Hans", "es", "nn", "", None):
            assert not is_english(code), code

    def test_it_agrees_with_the_typescript_side(self) -> None:
        # Two copies of this rule exist, and a video is translated or not depending on which
        # one runs. `nn` is the interesting case: Norwegian Nynorsk, not "none".
        assert not is_english("nn")
        assert is_english("en-orig")


class TestChunking:
    def test_a_short_transcript_is_one_request(self) -> None:
        assert chunks(["hello", "world"]) == [[0, 1]]

    def test_it_splits_on_the_segment_count(self) -> None:
        grouped = chunks(["x"] * (CHUNK_SEGMENTS * 2 + 5))
        assert [len(g) for g in grouped] == [CHUNK_SEGMENTS, CHUNK_SEGMENTS, 5]

    def test_it_splits_on_characters_before_the_count(self) -> None:
        # Dense speech reaches the character budget long before sixty segments.
        grouped = chunks(["x" * (CHUNK_CHARACTERS // 4)] * 12)
        assert len(grouped) > 1
        assert all(len(g) < CHUNK_SEGMENTS for g in grouped)

    def test_every_index_appears_exactly_once_and_in_order(self) -> None:
        texts = ["x" * (i % 400) for i in range(500)]
        flat = [i for group in chunks(texts) for i in group]
        assert flat == list(range(500))

    def test_one_oversized_segment_still_gets_sent(self) -> None:
        # The budget is a target. Dropping a line for being long, or splitting it mid
        # sentence, would both be worse than one expensive request.
        grouped = chunks(["x" * (CHUNK_CHARACTERS * 3)])
        assert grouped == [[0]]

    def test_nothing_in_makes_nothing_out(self) -> None:
        assert chunks([]) == []


class TestAccept:
    def test_a_complete_reply_is_kept_in_order(self) -> None:
        lines = [{"i": 0, "text": "one"}, {"i": 1, "text": "two"}]
        assert _accept(lines, [0, 1]) == [
            {"index": 0, "text": "one"},
            {"index": 1, "text": "two"},
        ]

    def test_a_dropped_line_leaves_a_gap_rather_than_shifting_the_rest(self) -> None:
        # The whole reason for the index. Positionally, "three" would become line 1.
        kept = _accept([{"i": 0, "text": "one"}, {"i": 2, "text": "three"}], [0, 1, 2])
        assert kept == [{"index": 0, "text": "one"}, {"index": 2, "text": "three"}]

    def test_an_index_that_was_not_asked_for_is_refused(self) -> None:
        # A model that invents an index would otherwise place a line on some other chunk's
        # timestamp, which is the same corruption arriving from the other direction.
        assert _accept([{"i": 99, "text": "elsewhere"}], [0, 1]) == []

    def test_a_repeated_index_is_taken_once(self) -> None:
        kept = _accept([{"i": 0, "text": "first"}, {"i": 0, "text": "second"}], [0])
        assert kept == [{"index": 0, "text": "first"}]

    def test_blank_and_malformed_entries_are_dropped(self) -> None:
        lines = [
            {"i": 0, "text": "   "},
            {"i": 1},
            {"text": "no index"},
            "not an object",
            {"i": 2, "text": 7},
            {"i": 3, "text": " kept "},
        ]
        assert _accept(lines, [0, 1, 2, 3]) == [{"index": 3, "text": "kept"}]

    def test_nothing_usable_is_an_empty_list_not_an_error(self) -> None:
        assert _accept([], [0, 1]) == []


class TestWhenItRuns:
    def build(self, target: str = "en") -> Translator:
        """Built by the constructor, not by hand.

        This used to be ``Translator.__new__`` with the five attributes the tests believed
        ``translate()`` touched, and it drifted the moment ``translate()`` read a sixth: every
        test here failed on ``AttributeError: no attribute 'gateway'`` when the model label
        started being decided up front. A hand-assembled object is a second implementation of
        the constructor that nothing keeps in step. The real one builds no Gemini client until
        first use, so there is no reason not to call it.
        """
        return Translator("", model="gemini-3.8-flash", target=target)

    def test_an_english_transcript_gets_no_section(self) -> None:
        assert self.build().translate([Seg("hello")], "en") is None

    def test_an_unknown_language_is_not_guessed_at(self) -> None:
        # Translating on a guess would put a second set of words in the report on no
        # evidence. No section is the honest answer.
        for language in (None, "", "   "):
            assert self.build().translate([Seg("hello")], language) is None

    def test_an_empty_transcript_gets_no_section(self) -> None:
        assert self.build().translate([], "zh") is None

    def test_a_transcript_past_the_ceiling_says_so_rather_than_spending(self) -> None:
        segments = [Seg("x" * 1000)] * (MAX_CHARACTERS // 1000 + 1)
        result = self.build().translate(segments, "zh")
        assert result is not None
        assert result.segments == []
        assert result.note is not None
        assert "ceiling" in result.note

    def test_a_failing_request_costs_the_lines_it_covered_and_says_so(self) -> None:
        translator = self.build()

        def boom(indices: list[int], texts: list[str]) -> list[dict]:
            raise RuntimeError("the model is unhappy")

        translator._request = boom  # type: ignore[method-assign]
        result = translator.translate([Seg("你好"), Seg("再见")], "zh")
        assert result is not None
        assert result.segments == []
        # A partial translation that does not admit it is partial is worse than none.
        assert result.note is not None
        assert "failed" in result.note

    def test_one_bad_chunk_does_not_lose_the_good_ones(self) -> None:
        translator = self.build()
        calls = {"n": 0}

        def flaky(indices: list[int], texts: list[str]) -> list[dict]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return [{"index": i, "text": f"line {i}"} for i in indices]

        translator._request = flaky  # type: ignore[method-assign]
        segments = [Seg("x" * 200)] * (CHUNK_SEGMENTS * 2)
        result = translator.translate(segments, "zh")
        assert result is not None
        assert result.segments
        assert result.note is not None and "1 of" in result.note


class TestCost:
    def test_it_prices_from_the_shared_contract(self) -> None:
        # Same rates Arm A and Arm A-prime use. Restating them here would mean the same
        # tokens cost two different amounts depending on which code asked.
        t = Translation(model="gemini-3.8-flash", input_tokens=1_000_000, output_tokens=0)
        assert t.cost_usd == 0.75
        t = Translation(model="gemini-3.8-flash", input_tokens=0, output_tokens=1_000_000)
        assert t.cost_usd == 3.75

    def test_a_typical_podcast_is_cents_not_dollars(self) -> None:
        # 35 minutes of Mandarin is roughly 12k tokens in and 12k out.
        t = Translation(model="gemini-3.8-flash", input_tokens=12_000, output_tokens=12_000)
        assert 0.0 < t.cost_usd < 0.10

    def test_the_dict_carries_the_language_and_the_model(self) -> None:
        t = Translation(model="gemini-3.8-flash", segments=[{"index": 0, "text": "hi"}])
        as_dict = t.as_dict()
        assert as_dict["language"] == "en"
        assert as_dict["model"] == "gemini-3.8-flash"
        assert as_dict["generated_at"]
        assert as_dict["segments"] == [{"index": 0, "text": "hi"}]


class TestTargetLanguage:
    """The target is a setting now, not a constant."""

    def test_a_transcript_in_the_target_language_is_not_translated(self) -> None:
        for source, target in (("en", "en"), ("zh", "zh"), ("fr", "fr-CA"), ("cmn", "zh")):
            assert not needs_translation(source, target), (source, target)

    def test_a_transcript_in_another_language_is(self) -> None:
        for source, target in (("zh", "en"), ("en", "fr"), ("es", "en")):
            assert needs_translation(source, target), (source, target)

    def test_an_unknown_source_is_never_translated_whatever_the_target(self) -> None:
        # The refusal to guess is the same one the transcript path has always made:
        # translating on no evidence puts a second set of words in the report for nothing.
        for target in ("en", "fr", "zh"):
            assert not needs_translation(None, target)
            assert not needs_translation("", target)

    def test_an_english_transcript_is_translated_for_a_french_reader(self) -> None:
        # The case that did not exist before: English is not automatically the destination.
        # Built by the constructor for the same reason as `build()` above.
        translator = Translator("", model="m", target="fr")
        translator._request = lambda idx, texts: [  # type: ignore[method-assign]
            {"index": i, "text": "bonjour"} for i in idx
        ]

        @dataclass
        class S:
            text: str
            start_seconds: float = 0.0

        result = translator.translate([S("hello"), S("world")], "en")
        assert result is not None
        assert len(result.segments) == 2
        assert result.as_dict()["language"] == "fr"

    def test_the_prompt_names_the_target(self) -> None:
        from vid2lang_worker.translate import system_prompt

        assert "French" in system_prompt(language_name("fr"))
        assert "English" in system_prompt(language_name("en"))

    def test_language_name_falls_back_to_the_tag(self) -> None:
        assert language_name("en") == "English"
        assert language_name("zh-Hans") == "Chinese"
        assert language_name("xyz") == "xyz"
