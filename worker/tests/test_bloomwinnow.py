"""The worker's half of the bloomwinnow client, and the translation path that takes it.

Two things are worth pinning here rather than discovering in production. The first is that
the ask carries only the fields the contract names: §15.18 refuses anything else *by name*,
so a stray field is a 400 for every call, not a degraded answer. The second is that a held
ask stops the translation instead of shredding it — a transcript with sixty gaps and a note
is worse than no translation and a retry.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest

from vid2lang_worker import bloomwinnow as bw
from vid2lang_worker.translate import MODEL, Translation, Translator


class FakeGateway:
    """Records the asks made and answers from a script."""

    def __init__(self, answers: list[bw.TextAnswer]) -> None:
        self.answers = answers
        self.asks: list[dict[str, Any]] = []

    def ask_and_wait(self, prompt: str, request_id_value: str, **kw: Any) -> bw.TextAnswer:
        self.asks.append({"prompt": prompt, "requestId": request_id_value, **kw})
        return self.answers[min(len(self.asks) - 1, len(self.answers) - 1)]


def client(replies: list[tuple[int, dict[str, Any]]]) -> tuple[bw.BloomwinnowText, list[dict]]:
    sent: list[dict[str, Any]] = []
    text = bw.BloomwinnowText("bw_test")
    index = {"i": 0}

    def fake_call(method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        sent.append({"method": method, "path": path, "body": body})
        reply = replies[min(index["i"], len(replies) - 1)]
        index["i"] += 1
        return reply

    text._call = fake_call  # type: ignore[method-assign]
    return text, sent


class TestTheSwitch:
    def test_no_key_is_off_and_reads_nothing(self) -> None:
        reads = {"n": 0}

        class Db:
            def document(self, _path: str) -> Any:
                reads["n"] += 1
                raise AssertionError("the key check must come first")

        @dataclass
        class Cfg:
            bloomwinnow_key: str | None = None

        assert bw.client_for(Cfg(), Db()) is None
        assert reads["n"] == 0

    def test_a_key_without_the_switch_is_still_off(self) -> None:
        class Snap:
            exists = True

            def to_dict(self) -> dict[str, Any]:
                return {"text": False}

        class Db:
            def document(self, _path: str) -> Any:
                return type("R", (), {"get": lambda _s: Snap()})()

        @dataclass
        class Cfg:
            bloomwinnow_key: str | None = "bw_x"

        assert bw.client_for(Cfg(), Db()) is None

    def test_an_unreadable_switch_is_off(self) -> None:
        class Db:
            def document(self, _path: str) -> Any:
                raise RuntimeError("firestore is having a day")

        assert bw.enabled(Db()) is False

    def test_a_missing_document_is_off(self) -> None:
        class Db:
            def document(self, _path: str) -> Any:
                return type("R", (), {"get": lambda _s: type("S", (), {"exists": False})()})()

        assert bw.enabled(Db()) is False


class TestTheAsk:
    def test_only_the_fields_the_contract_names_are_sent(self) -> None:
        text, sent = client([(200, {"finished": True, "answer": "hi"})])
        text.ask("p", "id-1")
        assert sorted(sent[0]["body"]) == ["kind", "prompt", "requestId", "urgency", "wait"]
        assert sent[0]["body"]["kind"] == "text"
        assert sent[0]["path"] == "/ask"

    def test_wait_never_exceeds_the_forty_five_seconds_hosting_allows(self) -> None:
        text, sent = client([(200, {"finished": True, "answer": "hi"})])
        text.ask("p", "id", wait_seconds=600)
        assert sent[0]["body"]["wait"] == 45

    def test_a_schema_is_sent_only_when_given(self) -> None:
        text, sent = client([(200, {"finished": True, "answer": "{}"})])
        text.ask("p", "id", output_schema={"type": "object"})
        assert sent[0]["body"]["outputSchema"] == {"type": "object"}

    def test_a_finished_answer_names_who_wrote_it(self) -> None:
        text, _ = client(
            [
                (
                    200,
                    {
                        "finished": True,
                        "answer": "bonjour",
                        "writer": "s2",
                        "seats": [
                            {"seat": "s1", "harness": "Codex"},
                            {"seat": "s2", "harness": "Claude Code", "model": "claude-opus-5.5"},
                        ],
                    },
                )
            ]
        )
        answer = text.ask("p", "id")
        assert answer.answer == "bonjour"
        assert answer.model == "Claude Code (claude-opus-5.5)"

    def test_a_503_is_unavailable_with_its_reset(self) -> None:
        text, _ = client(
            [(503, {"error": {"reason": "allowance", "until": "2026-12-16T05:00:00Z"}})]
        )
        answer = text.ask("p", "id")
        assert answer.unavailable_reason == "allowance"
        assert answer.until == "2026-12-16T05:00:00Z"
        assert answer.answer is None

    def test_a_held_batch_ask_comes_back_with_its_id(self) -> None:
        text, _ = client([(202, {"held": True, "ask_id": "a1", "until": "2026-12-16T05:00:00Z"})])
        answer = text.ask("p", "id", urgency="batch")
        assert answer.held_id == "a1"
        assert answer.until == "2026-12-16T05:00:00Z"

    def test_a_400_names_the_offending_field(self) -> None:
        text, _ = client([(400, {"error": {"message": "takes prompt; not priority"}})])
        with pytest.raises(bw.BloomwinnowError, match="not priority"):
            text.ask("p", "id")

    def test_a_failed_create_is_never_sent_twice(self) -> None:
        text, sent = client([(500, {"error": {"message": "boom"}})])
        with pytest.raises(bw.BloomwinnowError):
            text.ask("p", "id")
        assert len(sent) == 1, "a create is never repeated; only reads retry"

    def test_an_unfinished_ask_gives_back_the_run_to_read(self) -> None:
        text, _ = client([(202, {"run_id": "c/t", "finished": False})])
        assert text.ask("p", "id").pending_run_id == "c/t"


class TestTheRunCeiling:
    """A 429 is held work with a known reset, and which ceiling it was matters."""

    def test_a_key_ceiling_is_held_work_not_a_failure(self) -> None:
        text, _ = client([(429, {"error": {"message": "over your 40 runs today"}})])
        answer = text.ask("p", "id")
        assert answer.ceiling_kind == "key"
        assert answer.until is not None and answer.until.endswith("Z")
        assert answer.answer is None

    def test_the_account_wide_allowance_is_told_apart_by_its_words(self) -> None:
        text, _ = client([(429, {"error": {"message": "you have used today's 40 free runs"}})])
        answer = text.ask("p", "id")
        assert answer.ceiling_kind == "account"
        assert "raising the key's ceiling will not move it" in bw.ceiling_words(answer)

    def test_an_unrecognised_429_reads_as_the_key_ceiling(self) -> None:
        text, _ = client([(429, {})])
        assert text.ask("p", "id").ceiling_kind == "key"
        assert "keys screen" in bw.ceiling_words(text.ask("p", "id"))

    def test_the_reset_is_the_next_utc_midnight(self) -> None:
        from datetime import UTC, datetime

        at = datetime(2026, 12, 15, 23, 59, 0, tzinfo=UTC)
        assert bw.next_utc_midnight(at).startswith("2026-12-16T00:00:00")
        at = datetime(2026, 12, 15, 0, 1, 0, tzinfo=UTC)
        assert bw.next_utc_midnight(at).startswith("2026-12-16T00:00:00")

    def test_a_ceiling_defers_the_translation_with_its_reset(self) -> None:
        gateway = FakeGateway(
            [
                bw.TextAnswer(
                    ceiling_kind="key", ceiling_message="over", until="2026-12-16T00:00:00Z"
                )
            ]
        )
        translator = Translator("", target="en", gateway=gateway)  # type: ignore[arg-type]
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None and result.deferred is True
        assert "2026-12-16T00:00:00Z" in (result.note or "")


class TestTheAskCounter:
    """Counted in its own place, and only when a run actually started."""

    class Db:
        def __init__(self) -> None:
            self.writes: list[tuple[str, dict]] = []

        def collection(self, name: str) -> Any:
            outer = self

            class Col:
                def document(self, day: str) -> Any:
                    class Doc:
                        def set(self, data: dict, merge: bool = False) -> None:
                            outer.writes.append((f"{name}/{day}", data))

                    return Doc()

            return Col()

    def test_a_started_run_is_counted(self) -> None:
        db = self.Db()
        text, _ = client([(200, {"finished": True, "answer": "hi"})])
        text._db = db
        text.ask("p", "id")
        assert len(db.writes) == 1
        assert db.writes[0][0].startswith("bloomwinnowAsks/")

    def test_a_refusal_is_not_counted_because_the_run_is_given_back(self) -> None:
        for status, payload in [
            (429, {"error": {"message": "over"}}),
            (503, {"error": {"reason": "allowance"}}),
            (202, {"held": True, "ask_id": "a1"}),
        ]:
            db = self.Db()
            text, _ = client([(status, payload)])
            text._db = db
            text.ask("p", "id", urgency="batch")
            assert db.writes == [], f"{status} starts nothing and must not be counted"

    def test_a_counter_that_cannot_be_written_does_not_fail_the_ask(self) -> None:
        class Broken:
            def collection(self, _name: str) -> Any:
                raise RuntimeError("firestore is having a day")

        text, _ = client([(200, {"finished": True, "answer": "hi"})])
        text._db = Broken()
        assert text.ask("p", "id").answer == "hi"


class TestRequestId:
    def test_the_same_work_asks_the_same_question(self) -> None:
        assert bw.request_id("tr", "en", 0, 60) == bw.request_id("tr", "en", 0, 60)
        assert bw.request_id("tr", "en", 0, 60) != bw.request_id("tr", "fr", 0, 60)

    def test_only_legal_characters_survive(self) -> None:
        assert bw.request_id("a b/c", "d+e") == "a-b-c:d-e"

    def test_a_long_id_is_cut_to_the_contract_limit(self) -> None:
        assert len(bw.request_id("x" * 400)) == 128


@dataclass
class Seg:
    text: str
    start: float = 0.0
    end: float = 1.0


class TestTranslationOnTheGateway:
    def _translator(self, answers: list[bw.TextAnswer]) -> tuple[Translator, FakeGateway]:
        gateway = FakeGateway(answers)
        return Translator("", target="en", gateway=gateway), gateway  # type: ignore[arg-type]

    def test_a_held_ask_defers_instead_of_shredding_the_transcript(self) -> None:
        translator, _ = self._translator(
            [bw.TextAnswer(held_id="a1", until="2026-12-16T05:00:00Z")]
        )
        result = translator.translate([Seg("γεια")], "el")
        assert isinstance(result, Translation)
        assert result.deferred is True
        assert result.segments == [], "a deferred translation carries no half-done lines"
        assert "capacity is out" in (result.note or "")
        assert "2026-12-16T05:00:00Z" in (result.note or "")

    def test_an_unavailable_ask_defers_the_same_way(self) -> None:
        translator, _ = self._translator([bw.TextAnswer(unavailable_reason="allowance")])
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None and result.deferred is True

    def test_a_good_answer_is_validated_by_the_same_code_as_before(self) -> None:
        # Index 1 was never asked for: `_accept` must drop it, loose gateway check or not.
        payload = json.dumps({"lines": [{"i": 0, "text": "hello"}, {"i": 1, "text": "ghost"}]})
        translator, _ = self._translator([bw.TextAnswer(answer=payload, schema_ok=True)])
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None
        assert [s["text"] for s in result.segments] == ["hello"]

    def test_a_fenced_answer_is_still_read(self) -> None:
        payload = "```json\n" + json.dumps({"lines": [{"i": 0, "text": "hello"}]}) + "\n```"
        translator, _ = self._translator([bw.TextAnswer(answer=payload)])
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None and [s["text"] for s in result.segments] == ["hello"]

    def test_bad_json_is_re_asked_once_and_no_more(self) -> None:
        translator, gateway = self._translator([bw.TextAnswer(answer="not json at all")])
        result = translator.translate([Seg("γεια")], "el")
        assert len(gateway.asks) == 2, "one re-ask, then the chunk is a gap"
        assert result is not None
        assert result.segments == []
        assert "failed" in (result.note or "")

    def test_the_re_ask_carries_a_different_request_id(self) -> None:
        translator, gateway = self._translator([bw.TextAnswer(answer="nope")])
        translator.translate([Seg("γεια")], "el")
        ids = [a["requestId"] for a in gateway.asks]
        assert ids[0] != ids[1], "a re-ask with the first id would be given the first answer"

    def test_the_ask_is_batch_and_carries_the_schema(self) -> None:
        payload = json.dumps({"lines": [{"i": 0, "text": "hello"}]})
        translator, gateway = self._translator([bw.TextAnswer(answer=payload)])
        translator.translate([Seg("γεια")], "el")
        assert gateway.asks[0]["urgency"] == "batch"
        assert gateway.asks[0]["output_schema"] is not None

    def test_the_instruction_is_folded_into_the_prompt(self) -> None:
        payload = json.dumps({"lines": [{"i": 0, "text": "hello"}]})
        translator, gateway = self._translator([bw.TextAnswer(answer=payload)])
        translator.translate([Seg("γεια")], "el")
        prompt = gateway.asks[0]["prompt"]
        assert "JSON only" in prompt
        assert len(prompt) > 200, "a bare chunk without its instruction would be the bug"

    def test_a_subscription_ask_adds_no_cost(self) -> None:
        payload = json.dumps({"lines": [{"i": 0, "text": "hello"}]})
        translator, _ = self._translator([bw.TextAnswer(answer=payload, usage={"tokens": 99})])
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None
        assert result.input_tokens == 0 and result.output_tokens == 0
        assert result.cost_usd == 0.0, "a subscription ask carries no cost line"

    def test_the_gemini_client_is_never_built_on_the_gateway_path(self) -> None:
        payload = json.dumps({"lines": [{"i": 0, "text": "hello"}]})
        translator, _ = self._translator([bw.TextAnswer(answer=payload)])
        translator.translate([Seg("γεια")], "el")
        assert translator._client is None, "no Gemini key is needed once the gateway is on"

    def test_a_run_still_going_at_the_deadline_is_a_failure_not_a_gap_in_silence(self) -> None:
        translator, _ = self._translator([bw.TextAnswer(pending_run_id="r1")])
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None and "failed" in (result.note or "")


class TestADoubledVersionPrefix:
    """`BASE_URL` already ends in `/v1`, and a caller that repeats it gets `/v1/v1/ask`.

    That happened: a probe script called the private `_call("POST", "/v1/ask")` and read the
    404 as the gateway being down. The guard costs one comparison and turns a plausible-looking
    outage into a sentence naming the mistake.
    """

    def test_a_repeated_prefix_is_refused_before_any_request(self) -> None:
        text = bw.BloomwinnowText("bw_test")
        with pytest.raises(bw.BloomwinnowError, match="repeats the /v1"):
            text._call("POST", "/v1/ask", {"prompt": "p"})

    def test_the_bare_prefix_is_refused_too(self) -> None:
        text = bw.BloomwinnowText("bw_test")
        with pytest.raises(bw.BloomwinnowError, match="repeats the /v1"):
            text._call("GET", "/v1")

    def test_the_message_names_the_base_so_the_mistake_is_obvious(self) -> None:
        text = bw.BloomwinnowText("bw_test")
        with pytest.raises(bw.BloomwinnowError) as caught:
            text._call("POST", "/v1/ask")
        assert "bloomwinnow.web.app/v1" in str(caught.value)

    def test_the_real_paths_still_pass(self) -> None:
        """The control. Every path the client itself sends must survive the guard, or this
        would be a check that refuses the thing it is protecting."""
        text, sent = client([(200, {"finished": True, "answer": "hi"})] * 4)
        text.ask("p", "id-1")
        text.read("run-1")
        assert [call["path"] for call in sent] == ["/ask", "/ask/run-1?wait=45"]

    def test_a_path_merely_containing_v1_is_not_refused(self) -> None:
        """`/ask/v1-something` is a run id, not a repeated prefix. The guard anchors at the
        start for that reason."""
        text, sent = client([(200, {"finished": True, "answer": "hi"})])
        text.read("v1-run")
        assert sent[0]["path"] == "/ask/v1-run?wait=45"


class TestWhatTheTranslationSaysProducedIt:
    """A translation records what actually answered, qualified so it cannot be misread.

    Two defects, both found while trying to *watch* the first live text traffic rather than
    while writing the path. First, ``Translation.model`` was set from the Gemini model
    constant before any ask happened and never revised, so a translation produced entirely by
    bloomwinnow was recorded — in the report and in the run document — as Gemini's work.
    Second, a seat label is not a model id and can read exactly like one: bloomwinnow's own
    check ask came back seated on Antigravity labelled "Gemini 4 Neon". Unqualified, that is
    the same string a real Gemini run writes.

    The run document still carries ``engine: "gemini"`` on this path. That is deliberately
    left alone here: ``engine`` is a shared enum the cap readers sum over, so changing it is a
    contract change and not this test's business.
    """

    def _answers(self, seat: str | None) -> list[bw.TextAnswer]:
        return [
            bw.TextAnswer(answer=json.dumps({"lines": [{"i": 0, "text": "hello"}]}), model=seat)
        ]

    def test_a_gateway_translation_is_not_recorded_as_gemini(self) -> None:
        translator = Translator("", target="en", gateway=FakeGateway(self._answers("Codex")))  # type: ignore[arg-type]
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None
        assert result.model == "bloomwinnow:Codex"
        assert MODEL not in result.model

    def test_a_seat_that_looks_like_a_gemini_model_is_still_distinguishable(self) -> None:
        """The case that makes the prefix necessary rather than tidy."""
        translator = Translator(
            "",
            target="en",
            gateway=FakeGateway(self._answers("Gemini 4 Neon")),  # type: ignore[arg-type]
        )
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None
        assert result.model == "bloomwinnow:Gemini 4 Neon"
        assert result.model != "Gemini 4 Neon"

    def test_a_gateway_that_names_no_seat_still_says_bloomwinnow(self) -> None:
        translator = Translator("", target="en", gateway=FakeGateway(self._answers(None)))  # type: ignore[arg-type]
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None and result.model == "bloomwinnow"

    def test_a_deferred_translation_is_not_labelled_gemini_either(self) -> None:
        """Nothing was produced, so the label describes no work — but it is read as if it
        did, and the deferred path is the one that runs when the plans are out."""
        translator = Translator(
            "",
            target="en",
            gateway=FakeGateway([bw.TextAnswer(held_id="a1")]),  # type: ignore[arg-type]
        )
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None and result.deferred is True
        assert result.model == "bloomwinnow"

    def test_without_a_gateway_it_is_the_gemini_model(self) -> None:
        """The control. Without it, a label that always said bloomwinnow would pass."""
        translator = Translator("key", target="en")
        assert translator._model_label() == MODEL
        assert "bloomwinnow" not in translator._model_label()

    def test_the_seat_is_taken_only_from_an_answer_that_was_accepted(self) -> None:
        """An answer whose JSON does not parse produced no translation, so its seat has not
        produced one either. The re-ask that follows is what names the seat."""
        gateway = FakeGateway(
            [
                bw.TextAnswer(answer="not json", model="BadSeat"),
                bw.TextAnswer(
                    answer=json.dumps({"lines": [{"i": 0, "text": "hello"}]}), model="GoodSeat"
                ),
            ]
        )
        translator = Translator("", target="en", gateway=gateway)  # type: ignore[arg-type]
        result = translator.translate([Seg("γεια")], "el")
        assert result is not None
        assert result.model == "bloomwinnow:GoodSeat"

    def test_the_label_helper_handles_blanks(self) -> None:
        from vid2lang_worker.translate import gateway_model_label

        assert gateway_model_label(None) == "bloomwinnow"
        assert gateway_model_label("   ") == "bloomwinnow"
        assert gateway_model_label("Codex") == "bloomwinnow:Codex"
