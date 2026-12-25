from __future__ import annotations

from pathlib import Path

import pytest

from vid2lang_worker import config


def test_env_file_parsing(tmp_path: Path) -> None:
    path = tmp_path / "secrets.env"
    path.write_text(
        "\n".join(
            [
                "# a comment",
                "",
                "PLAIN=value",
                '  QUOTED = "with spaces"  ',
                "SINGLE='single'",
                "EMPTY=",
                "NO_EQUALS_SIGN",
                "URLISH=https://example.com/a=b",
            ]
        ),
        encoding="utf-8",
    )
    values = config.load_env_file(path)
    assert values == {
        "PLAIN": "value",
        "QUOTED": "with spaces",
        "SINGLE": "single",
        "EMPTY": "",
        "URLISH": "https://example.com/a=b",
    }


def test_env_file_missing_is_empty(tmp_path: Path) -> None:
    assert config.load_env_file(tmp_path / "nope.env") == {}


def test_environment_beats_the_file_for_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # True for every value except the API keys; see the secrets tests at the bottom for why
    # those go the other way.
    secrets = tmp_path / "secrets.env"
    secrets.write_text("VID2LANG_WORKER_ID=from-file\n", encoding="utf-8")
    monkeypatch.setenv("VID2LANG_SECRETS", str(secrets))
    monkeypatch.setenv("VID2LANG_WORKER_ID", "from-env")

    assert config.load(tmp_path).worker_id == "from-env"


def test_problems_name_what_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "secrets.env"))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("VID2LANG_SERVICE_ACCOUNT", raising=False)
    monkeypatch.delenv("TWELVELABS_API_KEY", raising=False)

    loaded = config.load(tmp_path)
    assert not loaded.can_claim_tasks
    problems = "\n".join(loaded.problems)
    # The path it actually searched, not the default, or the message sends you to the
    # wrong file.
    assert str(tmp_path / "service-account.json") in problems
    assert "TWELVELABS_API_KEY" in problems


def test_service_account_is_found_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "service-account.json"
    key.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "secrets.env"))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("VID2LANG_SERVICE_ACCOUNT", raising=False)

    loaded = config.load(tmp_path)
    assert loaded.service_account == key
    assert loaded.can_claim_tasks


def test_api_key_is_not_in_the_repr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The config object lands in log lines and tracebacks; the key must not ride along.
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "secrets.env"))
    monkeypatch.setenv("TWELVELABS_API_KEY", "tlk-secret-value")
    assert "tlk-secret-value" not in repr(config.load(tmp_path))


def test_an_ambient_api_key_does_not_override_the_projects_own(tmp_path, monkeypatch) -> None:
    """The shell wins for configuration and loses for secrets, on purpose.

    This machine exports a personal GEMINI_API_KEY belonging to a different billing account.
    Under the ordinary precedence every Arm A-prime run would quietly spend that account's
    money, and the only symptom would be a bill in the wrong place.
    """
    secrets = tmp_path / "secrets.env"
    secrets.write_text("GEMINI_API_KEY=project-key\nTWELVELABS_API_KEY=project-tl\n")
    monkeypatch.setenv("VID2LANG_SECRETS", str(secrets))
    monkeypatch.setenv("GEMINI_API_KEY", "somebody-elses-key")

    assert config.load(tmp_path).gemini_api_key == "project-key"


def test_an_explicit_override_still_wins(tmp_path, monkeypatch) -> None:
    # A launchd plist that genuinely means to override a key can still say so; it just has
    # to be explicit about which project it is talking about.
    secrets = tmp_path / "secrets.env"
    secrets.write_text("GEMINI_API_KEY=project-key\n")
    monkeypatch.setenv("VID2LANG_SECRETS", str(secrets))
    monkeypatch.setenv("VID2LANG_GEMINI_API_KEY", "deliberate")

    assert config.load(tmp_path).gemini_api_key == "deliberate"


def test_a_key_only_in_the_environment_is_still_found(tmp_path, monkeypatch) -> None:
    # No secrets file is the normal state on a fresh machine, and the env is all there is.
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GEMINI_API_KEY", "from-the-shell")

    assert config.load(tmp_path).gemini_api_key == "from-the-shell"


def test_no_machine_id_means_the_original_mini(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "missing.env"))
    monkeypatch.delenv("VID2LANG_MACHINE_ID", raising=False)
    loaded = config.load(tmp_path)
    assert loaded.machine_id is None and loaded.runner is None


def test_a_machine_id_names_the_runner(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "missing.env"))
    monkeypatch.setenv("VID2LANG_MACHINE_ID", " laptop ")
    loaded = config.load(tmp_path)
    assert (loaded.machine_id, loaded.runner) == ("laptop", "local:laptop")


def test_a_blank_machine_id_is_no_machine_id(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "missing.env"))
    monkeypatch.setenv("VID2LANG_MACHINE_ID", "   ")
    assert config.load(tmp_path).runner is None
