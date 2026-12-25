"""The PDF twin: does it carry the whole report, and does it carry it in the right glyphs.

The second question is the one worth a test file. A PDF whose Mandarin came out as tofu
boxes has the right sections, the right page count and the right size, and every structural
assertion about it passes. So these tests do not only check the structure — they check that
the characters that went in are the characters that come back out, and that the sections the
web page keeps collapsed are present in full.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from vid2lang_worker import pdf

pytest.importorskip("weasyprint", reason="PDF twins need the [pdf] extra")
pytest.importorskip("markdown_it", reason="PDF twins need the [pdf] extra")


REPORT = """---
video_id: abc123
title: "对话Macaron AI CEO陈锴杰"
title_translated: "In Conversation with Macaron AI CEO Kaijie Chen"
channel: AI Odyssey
duration_seconds: 2126
url: "https://www.youtube.com/watch?v=abc123"
---
# In Conversation with Macaron AI CEO Kaijie Chen

_Original title: 对话Macaron AI CEO陈锴杰_

## Summary

A podcast about personal AI agents.

## Topics & keywords

- memoria
- Día 4 en València

## Transcript

**[00:00:12](https://www.youtube.com/watch?v=abc123&t=12s)** 我不知道你有没有这种感觉。

**[00:00:42](https://www.youtube.com/watch?v=abc123&t=42s)** هذا نص تجريبي باللغة العربية.

## Engine transcript

<details>
<summary>gemini's own transcription (2 segments)</summary>

**00:00:04** The collapsed section has to be in the PDF.

**00:00:07** 折叠的部分也必须出现在 PDF 里。

</details>
"""


def extracted_text(data: bytes, tmp_path) -> str:
    """The PDF's text layer, via pdftotext.

    Skipped rather than faked when poppler is absent: a test that asserts on text it
    extracted with a hand-rolled parser is testing the parser.
    """
    if not shutil.which("pdftotext"):
        pytest.skip("pdftotext (poppler) is not installed")
    source = tmp_path / "out.pdf"
    source.write_bytes(data)
    subprocess.run(
        ["pdftotext", "-enc", "UTF-8", str(source), str(tmp_path / "out.txt")],
        check=True,
        capture_output=True,
    )
    return (tmp_path / "out.txt").read_text(encoding="utf-8")


def test_front_matter_is_split_in_order():
    pairs, body = pdf.split_front_matter(REPORT)
    assert [key for key, _ in pairs][:3] == ["video_id", "title", "title_translated"]
    # Quoting is the emitter's, not the reader's: a title should come back as its own text.
    assert dict(pairs)["title"] == "对话Macaron AI CEO陈锴杰"
    assert body.startswith("# In Conversation")


def test_a_document_with_no_front_matter_is_left_alone():
    pairs, body = pdf.split_front_matter("# Just a heading\n")
    assert pairs == []
    assert body == "# Just a heading\n"


def test_html_keeps_the_details_block():
    html = pdf.markdown_to_html(REPORT)
    # Passed through rather than escaped: the engine transcript's framing is a real element,
    # and the stylesheet is what opens it for print.
    assert "<details>" in html
    assert "&lt;details&gt;" not in html


def test_cjk_and_rtl_survive_the_round_trip(tmp_path):
    """The trap this feature exists to avoid, tested directly.

    Mandarin, Arabic and Spanish diacritics all go in; all three have to come back. A PDF
    that dropped them would still have the right headings and the right page count.
    """
    rendered = pdf.render_pdf(REPORT, title="twin")
    text = extracted_text(rendered.data, tmp_path)

    assert "对话Macaron AI CEO陈锴杰" in text
    assert "我不知道你有没有这种感觉" in text
    assert "هذا نص تجريبي" in text
    assert "Día 4 en València" in text
    assert not pdf.looks_like_tofu(text)


def test_every_section_including_the_collapsed_one(tmp_path):
    """A twin, not a reading version.

    The engine transcript is the section most likely to be quietly lost, because the web page
    hides it behind a `<details>` and a print stylesheet that did nothing would hide it too.
    """
    rendered = pdf.render_pdf(REPORT, title="twin")
    text = extracted_text(rendered.data, tmp_path)

    for heading in ("Summary", "Topics & keywords", "Transcript", "Engine transcript"):
        assert heading in text, f"the PDF is missing the {heading} section"
    assert "The collapsed section has to be in the PDF." in text
    assert "折叠的部分也必须出现在 PDF 里" in text


def test_front_matter_is_printed_not_dropped(tmp_path):
    rendered = pdf.render_pdf(REPORT, title="twin")
    text = extracted_text(rendered.data, tmp_path)
    assert "video_id" in text and "abc123" in text
    assert "AI Odyssey" in text


def test_the_file_name_matches_the_markdown_beside_it():
    # The zip and the mirror both name the Markdown this way; a twin that sorted elsewhere
    # in a file browser would not read as a pair.
    # Letters and digits in any script survive; punctuation becomes `_` and a trailing run
    # of separators is trimmed — which is why the question marks vanish rather than linger.
    assert (
        pdf.pdf_file_name("Día 4: ¿Qué pasó?", "abc123", "gemini") == "Día 4_ _Qué pasó.gemini.pdf"
    )
    assert pdf.pdf_file_name("", "abc123", "gemini") == "abc123.gemini.pdf"


def test_tofu_detector_reacts_to_boxes_and_not_to_text():
    assert pdf.looks_like_tofu("some ���� text")
    assert not pdf.looks_like_tofu("对话Macaron AI CEO陈锴杰")
    assert not pdf.looks_like_tofu("ordinary english")


def test_the_default_claim_set_covers_every_handler():
    """`TASK_TYPES` and `HANDLERS` have to name the same task types.

    They are two lists in two modules that cannot import each other, and the failure when
    they drift is silent: a queue iterated with the default set skips the type nobody added,
    and the only symptom is work that never runs. Two types were already missing when this
    was written.
    """
    from vid2lang_worker.queue import TASK_TYPES
    from vid2lang_worker.tasks import HANDLERS

    missing = set(HANDLERS) - set(TASK_TYPES)
    assert not missing, f"{sorted(missing)} have handlers but are not in queue.TASK_TYPES"


def test_pdf_header_matches_report_page_and_keeps_front_matter():
    markup = pdf.markdown_to_html(REPORT, thumbnail="data:image/jpeg;base64,fixture")
    assert '<img src="data:image/jpeg;base64,fixture"' in markup
    assert markup.index('class="report-header"') < markup.index('class="front-matter"')
    assert markup.index('class="front-matter"') < markup.index('<h2>Summary</h2>')
    assert markup.count('<h1>') == 1
    assert "Engine transcript" in markup


def test_stored_thumbnail_is_scoped_to_this_video():
    class Store:
        def read_bytes(self, path):
            assert path == "thumbnails/abc.jpg"
            return b"image"

    report = {"videoId": "abc", "thumbnail": {"kind": "stored", "url": "thumbnails/abc.jpg"}}
    assert pdf.report_thumbnail(report, Store()) == "data:image/jpeg;base64,aW1hZ2U="
    report["thumbnail"]["url"] = "thumbnails/someone-else.jpg"
    assert pdf.report_thumbnail(report, Store()) is None


def test_an_audio_transcript_reads_as_what_it_is_in_the_header_never_the_raw_source_name():
    # Mirrors transcriptSourceLabel in packages/shared; a raw enum in a PDF header is how a
    # new source shows up unlabelled.
    markdown = "---\ntitle: T\ntranscript_source: audio_transcript\n---\n\nBody text.\n"
    html = pdf.markdown_to_html(markdown)
    assert "transcript: transcribed from the audio" in html
    assert "transcript: audio_transcript" not in html
