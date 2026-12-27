"""Every AI ask the daemon makes goes through the router, and nothing else can.

`tests/test_router_golden.py` proves what the router sends. This proves that nothing sends
around it: a new call site that builds a bloomwinnow client or calls one directly would put an
ask on the wire that no backend mapping sees, and stage 2 (a different bloomwinnow interface)
and stage 3 (OpenRouter) would silently skip it.

The check is static and deliberately blunt, in the way `test_no_local_inference.py` is: it looks
at what each worker module imports and calls. The only modules allowed to know bloomwinnow's
clients are the clients themselves and the one backend that wraps them.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "vid2lang_worker"

#: The clients, and the router backend that maps onto them. Nothing else.
ALLOWED = {
    "bloomwinnow.py",
    "bloomwinnow_video.py",
    "bloomwinnow_audio.py",
    "bloomwinnow_general.py",
    "router_bloomwinnow.py",
}

CLIENT_CLASSES = {"BloomwinnowText", "BloomwinnowVideo", "BloomwinnowAudio", "BloomwinnowGeneral"}
#: Methods only a bloomwinnow client has. `ask`/`read` are too common to name on their own.
CLIENT_ONLY_CALLS = {"ask_audio", "read_audio", "measure_audio", "ask_and_wait"}
#: Keyword arguments only a client's `ask` takes: the router's `ask` takes an `Ask`, positional.
CLIENT_ONLY_KEYWORDS = {"cap_usd", "video", "output_schema"}
CLIENT_MODULES = {
    "bloomwinnow", "bloomwinnow_video", "bloomwinnow_audio", "bloomwinnow_general",
    "bv", "ba", "bw",
}
BLOOMWINNOW_HOST = "bloomwinnow.web.app"


def modules() -> list[Path]:
    files = [p for p in sorted(SRC.rglob("*.py")) if p.name not in ALLOWED]
    assert len(files) > 20, "the scan found almost nothing; the path is wrong"
    return files


def violations(source: str) -> list[tuple[int, str]]:
    """Every way a module reaches a bloomwinnow client, other than through the router."""
    found: list[tuple[int, str]] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in CLIENT_CLASSES:
                    found.append((node.lineno, f"imports {alias.name}"))
        elif isinstance(node, ast.Name) and node.id in CLIENT_CLASSES:
            found.append((node.lineno, f"names {node.id}"))
        elif isinstance(node, ast.Attribute):
            if node.attr in CLIENT_CLASSES:
                found.append((node.lineno, f"names {node.attr}"))
            if (
                node.attr == "client_for"
                and isinstance(node.value, ast.Name)
                and node.value.id in CLIENT_MODULES
            ):
                found.append((node.lineno, f"builds a client with {node.value.id}.client_for"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in CLIENT_ONLY_CALLS:
                found.append((node.lineno, f"calls .{node.func.attr}()"))
            if node.func.attr == "ask" and any(
                k.arg in CLIENT_ONLY_KEYWORDS for k in node.keywords
            ):
                found.append((node.lineno, "calls a client's .ask(...) with its own keywords"))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and BLOOMWINNOW_HOST in node.value
        ):
            found.append((node.lineno, "names bloomwinnow's host"))
    return found


@pytest.mark.parametrize("path", modules(), ids=lambda p: p.name)
def test_no_module_reaches_a_bloomwinnow_client_except_through_the_router(path: Path) -> None:
    found = violations(path.read_text(encoding="utf-8"))
    assert found == [], f"{path.name} goes around the router: {found}"


class TestTheScannerSeesEverySpelling:
    """A guard is only worth having if it catches the ways a client has been reached."""

    @pytest.mark.parametrize(
        "source",
        [
            "from .bloomwinnow import BloomwinnowText",
            "from .bloomwinnow_video import BloomwinnowVideo as V",
            "import x\nclient = x.BloomwinnowAudio('k')",
            "g = bloomwinnow_video.client_for(config, db)",
            "g = bv.client_for(config, db)",
            "job = gateway.ask_audio(url, rid, channel)",
            "ans = client.ask_and_wait(prompt, rid, deadline_seconds=3)",
            "est = gateway.measure_audio(url)",
            "job = gateway.ask(prompt=p, video=v, request_id=r, cap_usd=1.0)",
            "job = gateway.ask(prompt=p, output_schema={})",
            "URL = 'https://bloomwinnow.web.app/v1/ask'",
        ],
    )
    def test_it_flags(self, source: str) -> None:
        assert violations(source), source

    @pytest.mark.parametrize(
        "source",
        [
            "answer = router.ask(Ask(prompt=p, need=n, spend=s, request_id='x'))",
            "answer = router.read(answer, 45)",
            "est = router.measure(ask)",
            "g = router_bloomwinnow.video_router(config, db)",
            "g = aligner_client.client_for(config, storage)",
            "x = motion_module.measure(path)",
            "import json",
        ],
    )
    def test_it_leaves_alone(self, source: str) -> None:
        assert violations(source) == [], source


# === OpenRouter, and the key that pays for it ================================================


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
