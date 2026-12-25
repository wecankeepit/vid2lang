from __future__ import annotations

from pathlib import Path

import pytest

from vid2lang_worker import render


def test_schema_dir_points_at_the_emitted_schemas() -> None:
    # The Python side validates against the same definitions the TypeScript side emits;
    # if this path drifts, the two renderers silently stop agreeing.
    assert render.SCHEMA_DIR.is_dir(), f"{render.SCHEMA_DIR} is missing"
    assert (render.SCHEMA_DIR / "analysis.schema.json").is_file()


def test_load_schema_reads_the_analysis_contract() -> None:
    schema = render.load_schema("analysis")
    assert schema["type"] == "object"
    for section in ("summary", "topics", "visual_description", "style_production", "chapters"):
        assert section in schema["properties"], section


def test_load_schema_says_how_to_fix_a_missing_file() -> None:
    with pytest.raises(FileNotFoundError, match="pnpm --filter @vid2lang/shared schema"):
        render.load_schema("not-a-real-schema")


def test_mirror_path_keeps_channel_names_filesystem_safe() -> None:
    path = render.mirror_path(
        Path("/tmp/reports"), "Kurzgesagt – In a Nutshell", "abc123", "gemini"
    )
    assert path.name == "abc123.gemini.md"
    assert path.parent.name == "Kurzgesagt _ In a Nutshell"


def test_mirror_path_handles_a_channel_with_no_usable_name() -> None:
    path = render.mirror_path(Path("/tmp/reports"), "///", "abc123", "twelvelabs")
    assert path.parent.name == "unknown"


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ("///", "unknown"),
        ("..", "unknown"),
        ("   ", "unknown"),
        ("", "unknown"),
        ("CON", "unknown"),
        ("nul", "unknown"),
        ("Veritasium", "Veritasium"),
        ("3Blue1Brown ", "3Blue1Brown"),
        ("a/b\\c", "a_b_c"),
    ],
)
def test_safe_dir_name(channel: str, expected: str) -> None:
    assert render.safe_dir_name(channel) == expected


class TestMirrorLayout:
    """`{channel}/{title}.{engine}.md`, matching the zip the Reports page produces.

    One convention rather than two: a person who downloads a channel from the browser and a
    person who greps the local mirror should be looking at the same shape.
    """

    def test_the_layout_matches_the_zip_download(self) -> None:
        from vid2lang_worker.mirror import relative_path

        assert (
            relative_path("valgrAI", "Day 1 of Capstone Week in Valencia! 🚀", "123", "gemini")
            # The emoji and trailing "!" are substituted then trimmed, on both sides.
            == "valgrAI/Day 1 of Capstone Week in Valencia.gemini.md"
        )

    def test_a_title_that_would_escape_the_mirror_cannot(self) -> None:
        from vid2lang_worker.mirror import relative_path

        # A channel or title made of separators must not collapse to `..` and walk out of the
        # mirror root — the same hazard safe_dir_name was written for.
        path = relative_path("../..", "../../etc/passwd", "vid1", "gemini")
        assert ".." not in path
        assert path.startswith("unknown/")

    def test_an_empty_title_falls_back_to_the_video_id(self) -> None:
        from vid2lang_worker.mirror import relative_path

        assert relative_path("Chan", "", "abc123", "gemini") == "Chan/abc123.gemini.md"

    def test_an_empty_channel_falls_back_to_unknown(self) -> None:
        from vid2lang_worker.mirror import relative_path

        assert relative_path("", "Title", "abc123", "gemini") == "unknown/Title.gemini.md"
