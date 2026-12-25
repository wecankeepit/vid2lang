"""Schema and prompt loading, worker side. **Not a renderer.**

The docstring here used to say this was a Python port of the TypeScript renderer, held to it
by the emitted schemas. It is not, and `render_report` below raises rather than render: two
renderers for one report format is two renderers that drift, and the choice was to keep one.
What stays here is the schema and prompt loading the worker needs, plus filename hygiene.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

from .log import get

log = get("render")

# packages/shared/schema, from worker/src/vid2lang_worker/render.py.
SCHEMA_DIR = Path(__file__).resolve().parents[3] / "packages" / "shared" / "schema"


@cache
def load_schema(name: str) -> dict:
    """Read one emitted JSON Schema, e.g. ``load_schema("analysis")``."""
    path = SCHEMA_DIR / f"{name}.schema.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} is missing; run `pnpm --filter @vid2lang/shared schema` to emit it"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def load_prompts() -> dict[str, str]:
    """Every prompt this project sends a model, read from the emitted contract.

    One reader for all of them, beside `load_schema`, because a prompt retyped on the other
    side of a language boundary is a prompt that drifts. The Twelve Labs prompt was such a
    copy — the Gemini user prompt byte for byte plus one paragraph, held in Python, agreeing
    with the TypeScript by coincidence rather than by construction.
    """
    path = SCHEMA_DIR / "prompt.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} is missing; run `pnpm --filter @vid2lang/shared schema` to emit it"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def validate_analysis(analysis: dict) -> None:
    """Check an engine's output against the shared schema before storing it.

    This is the boundary the whole two-arm design rests on: the renderer is TypeScript and
    the producer here is Python, and the JSON Schema is the only thing holding them together.
    Storing output that does not validate would move the failure to render time, where it is
    someone else's problem and a worse error message.
    """
    from jsonschema import Draft202012Validator

    errors = sorted(
        Draft202012Validator(load_schema("analysis")).iter_errors(analysis),
        key=lambda e: list(e.path),
    )
    if errors:
        detail = "; ".join(
            f"{'.'.join(str(p) for p in e.path) or '$'}: {e.message}" for e in errors[:5]
        )
        raise ValueError(f"analysis does not match analysis.schema.json: {detail}")


def render_report(report: dict) -> str:
    """Rendering lives in TypeScript.

    `packages/shared` renders every report, whichever arm produced it. The worker publishes
    the analysis and a Cloud Function renders from it, so there is one renderer rather than
    two held together by good intentions.
    """
    raise NotImplementedError("rendering is done by packages/shared, not here")


# Names Windows refuses to create a file or directory with, whatever the extension.
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_dir_name(name: str) -> str:
    """A channel name reduced to something every filesystem will accept.

    Trailing dots and spaces are stripped as well as substituted characters: a name made
    entirely of separators must not collapse into ``_`` or, worse, into ``..`` and walk out
    of the mirror root.
    """
    substituted = "".join(c if c.isalnum() or c in " ._-" else "_" for c in name)
    collapsed = " ".join(substituted.split())
    # Capped before the final trim, so a cut that lands on a separator does not leave one
    # trailing. 80 characters matches the browser's zip download, because a person who
    # downloads a channel and a person who greps the mirror should see the same names.
    trimmed = collapsed[:80].strip(" ._-")
    if not trimmed or trimmed.upper() in _WINDOWS_RESERVED:
        return "unknown"
    return trimmed


def mirror_path(root: Path, channel: str, video_id: str, engine: str) -> Path:
    """Where the local copy lives, so the corpus stays greppable offline."""
    return root / safe_dir_name(channel) / f"{video_id}.{engine}.md"
