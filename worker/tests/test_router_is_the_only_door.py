"""Only one module talks to OpenRouter, and only one opens the key that pays for it."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "vid2lang_worker"


def all_modules() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


class TestOnlyTheBackendTalksToOpenRouterAndOnlyKmsOpensTheKey:
    def test_only_the_openrouter_backend_names_openrouters_host(self) -> None:
        found = [
            p.name
            for p in all_modules()
            if "openrouter.ai" in p.read_text(encoding="utf-8") and p.name != "router_openrouter.py"
        ]
        # `routing.py` and `spend_ledger.py` talk about OpenRouter in prose and names, not hosts.
        assert found == [], f"{found} reach OpenRouter without going through its backend"

    def test_only_connection_keys_names_cloud_kms(self) -> None:
        found = [
            p.name
            for p in all_modules()
            if "cloudkms.googleapis.com" in p.read_text(encoding="utf-8")
            and p.name != "connection_keys.py"
        ]
        assert found == []

    def test_only_the_backend_reveals_a_secret(self) -> None:
        """`.reveal()` is the one way to the plain key, and one module may call it."""
        found = []
        for path in all_modules():
            if path.name in {"connection_keys.py", "router_openrouter.py"}:
                continue
            if ".reveal(" in path.read_text(encoding="utf-8"):
                found.append(path.name)
        assert found == [], f"{found} read a plain key"

    def test_the_key_is_revealed_in_exactly_two_places_in_the_backend(self) -> None:
        """The `Authorization` header and the scrub that removes it from what comes back."""
        text = (SRC / "router_openrouter.py").read_text(encoding="utf-8")
        assert text.count(".reveal()") == 2

    def test_nothing_logs_a_secret_or_the_envelope(self) -> None:
        """A static check that no log call in the two key-handling modules formats a key."""
        for name in ("connection_keys.py", "router_openrouter.py", "routing.py"):
            tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"debug", "info", "warning", "error", "exception"}
                ):
                    segment = ast.unparse(node)
                    for word in ("secret", "envelope", "ciphertext", "wrapped", "data_key"):
                        assert word not in segment.lower(), f"{name} logs {word}: {segment}"
