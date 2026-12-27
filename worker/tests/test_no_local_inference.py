"""No model runs on this machine.

The rule: only deterministic logic runs locally; inference is asked of the owner's
subscriptions through bloomwinnow, a capped paid call last. Whisper (and its VAD) was the one
local model; this test is what keeps it, or any other, from coming back without somebody
deciding to.

Three independent checks, because each alone has a hole:

* a static scan of every worker module for an import of an inference library, including a lazy
  import inside a function (which is how `faster_whisper` was loaded) and an `importlib` /
  `__import__` call with the name as a string;
* the declared dependencies, so a library cannot arrive through `pyproject.toml` first;
* a real import of every module in a subprocess, then a look at `sys.modules`, which catches a
  library arriving transitively.

It tests *use*, not presence: a venv that has not been re-synced may still hold the packages.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "vid2lang_worker"
PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

#: Top-level module names of local inference runtimes and the models that ship in them.
BANNED = frozenset(
    {
        "faster_whisper",
        "whisper",
        "ctranslate2",
        "torch",
        "torchaudio",
        "torchvision",
        "onnxruntime",
        "onnx",
        "silero",
        "silero_vad",
        "transformers",
        "tensorflow",
        "tflite_runtime",
        "openvino",
        "mlx",
        "mlx_whisper",
        "pywhispercpp",
        "whispercpp",
        "vosk",
        "speechbrain",
        "nemo",
        "llama_cpp",
        "sentence_transformers",
    }
)


def root(name: str) -> str:
    return name.split(".")[0].replace("-", "_").lower()


def banned_uses(tree: ast.AST) -> list[tuple[int, str]]:
    """Every place a banned library is imported, however it is spelled."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, a.name) for a in node.names if root(a.name) in BANNED]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and root(node.module) in BANNED:
                found.append((node.lineno, node.module))
        elif isinstance(node, ast.Call):
            fn = node.func
            called = (
                fn.attr
                if isinstance(fn, ast.Attribute)
                else fn.id
                if isinstance(fn, ast.Name)
                else ""
            )
            if called in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                is_name = isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                if is_name and root(arg.value) in BANNED:
                    found.append((node.lineno, arg.value))
    return found


def modules() -> list[Path]:
    files = sorted(SRC.rglob("*.py"))
    assert len(files) > 20, "the scan found almost nothing; the path is wrong"
    return files


def test_no_worker_module_imports_an_inference_library() -> None:
    offenders = {
        f"{path.relative_to(SRC)}:{line}": name
        for path in modules()
        for line, name in banned_uses(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}, f"local inference is not allowed on this machine: {offenders}"


def test_no_declared_dependency_is_an_inference_library() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    declared = [*project.get("dependencies", [])]
    for extra in project.get("optional-dependencies", {}).values():
        declared += extra
    names = {root(re.split(r"[<>=!~\[; ]", spec, maxsplit=1)[0]) for spec in declared}
    assert names & BANNED == set(), f"declared: {sorted(names & BANNED)}"


def test_importing_every_module_loads_no_inference_library() -> None:
    """The transitive hole: a harmless-looking import that pulls a runtime in behind it."""
    names = [
        "vid2lang_worker." + ".".join(p.relative_to(SRC).with_suffix("").parts)
        for p in modules()
        if p.name != "__main__.py"
    ]
    program = (
        "import importlib, json, sys\n"
        f"names = {names!r}\n"
        "failed = {}\n"
        "for n in names:\n"
        "    try:\n"
        "        importlib.import_module(n)\n"
        "    except ModuleNotFoundError as e:\n"
        "        failed[n] = str(e)\n"
        "    except Exception as e:\n"
        "        failed[n] = repr(e)\n"
        f"banned = {sorted(BANNED)!r}\n"
        "loaded = sorted({m.split('.')[0].replace('-', '_').lower() for m in sys.modules} "
        "& set(banned))\n"
        "print(json.dumps({'loaded': loaded, 'failed': failed}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=120,
        env={**__import__("os").environ, "PYTHONPATH": str(SRC.parent)},
    )
    assert done.returncode == 0, done.stderr[-800:]
    report = json.loads(done.stdout.strip().splitlines()[-1])
    assert report["loaded"] == [], f"loaded transitively: {report['loaded']}"
    # An optional extra missing from this venv (weasyprint, twelvelabs) is not this test's
    # business; a module that fails for any OTHER reason is, because the check above would be
    # silently vacuous for it.
    optional = ("weasyprint", "twelvelabs", "PIL", "markdown_it", "google")
    unexpected = {
        n: e for n, e in report["failed"].items() if not any(o in e for o in optional)
    }
    assert unexpected == {}, unexpected


class TestTheScannerSeesEverySpelling:
    """The guard is only worth having if it catches the ways the import has been written."""

    @pytest.mark.parametrize(
        "source",
        [
            "import faster_whisper",
            "from faster_whisper import WhisperModel",
            "from faster_whisper.vad import get_speech_timestamps",
            "import torch as t",
            "def f():\n    from onnxruntime import InferenceSession",
            "import importlib\nimportlib.import_module('ctranslate2')",
            "__import__('silero_vad')",
            "import ctranslate2.models",
        ],
    )
    def test_it_flags(self, source: str) -> None:
        assert banned_uses(ast.parse(source)), source

    @pytest.mark.parametrize(
        "source",
        [
            "import json\nfrom pathlib import Path",
            "from . import transcript",
            "from .torch_helpers import x",
            "import importlib\nimportlib.import_module('json')",
            "name = 'faster_whisper'",
        ],
    )
    def test_it_leaves_alone(self, source: str) -> None:
        assert banned_uses(ast.parse(source)) == [], source
