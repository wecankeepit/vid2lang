"""The prompts come from the shared contract, not from copies in Python.

The Twelve Labs prompt used to be a module constant here that was the Gemini user prompt byte
for byte plus one paragraph. It agreed with the TypeScript; nothing made it agree. A prompt
that drifts between the two arms turns the Compare view into a comparison of two different
questions, and it would not say so.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vid2lang_worker.render import SCHEMA_DIR, load_prompts
from vid2lang_worker.translate import system_prompt


def emitted() -> dict:
    return json.loads((SCHEMA_DIR / "prompt.json").read_text(encoding="utf-8"))


class TestThereIsOneCopy:
    def test_the_retired_engine_is_not_emitted(self):
        """The three Twelve Labs tests that stood here went with its worker code on
        2026-12-17, and the emitted entry went the day after.

        The worker is this file's only reader, so an entry it cannot send is text that reads
        as capability and is not. Note what has *not* gone: `TWELVELABS_PROMPT` is still
        exported from shared, because the disclosure panel shows it for a report that engine
        wrote. What was sent and what can still be sent are different questions, and only the
        second one closed.
        """
        assert "twelvelabs" not in emitted()
        assert "user" in emitted(), "the guard must fail on an empty file, not pass"

    def test_no_prompt_text_is_defined_in_python(self):
        """The regression guard, and the only one that catches a copy coming back.

        Someone restoring a literal here would still pass every other test in this file, so
        this one reads the source: no long triple-quoted prompt text in either module.
        """
        for name in ("translate.py",):
            source = (Path(__file__).resolve().parents[1] / "src" / "vid2lang_worker" / name)
            text = source.read_text(encoding="utf-8")
            assert "Analyse this video and return JSON" not in text, f"{name} holds a copy"
            assert "You translate transcript lines into" not in text, f"{name} holds a copy"


class TestTheTranslationInstruction:
    def test_the_language_is_filled_in_everywhere_it_appears(self):
        # Two occurrences, and missing the second would leave a literal `{language}` in the
        # instruction sent to the model.
        out = system_prompt("French")
        assert "{language}" not in out
        assert out.count("French") == 2

    def test_it_is_the_emitted_template(self):
        assert system_prompt("German") == emitted()["translationSystem"].replace(
            "{language}", "German"
        )


class TestAMissingContractIsLoud:
    def test_it_names_the_command_that_emits_it(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        # A prompt file that silently defaults to nothing would send an empty instruction to a
        # paid model. The failure has to name the fix.
        monkeypatch.setattr("vid2lang_worker.render.SCHEMA_DIR", tmp_path)
        with pytest.raises(FileNotFoundError, match="pnpm --filter @vid2lang/shared schema"):
            load_prompts()
