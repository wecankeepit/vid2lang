"""The PDF twin of a report, made from the report's own Markdown.

An identical twin, not a reading version: every section the ``.md`` has, including the full
transcript, its translation, and the engine's own transcription that the web page keeps
collapsed. A hundred pages for a two-hour talk is the expected outcome, not a bug.

Two decisions worth stating, because both were arrived at the other way round first.

**Why the worker and not a Cloud Function.** Not because the worker owns rendering — it does
not. ``renderReport`` in ``packages/shared`` is the renderer of record and a Cloud Function
writes the ``.md`` straight to the bucket; ``render.render_report`` here raises
NotImplementedError and says so. The reason is fonts. This corpus is Mandarin, Japanese,
Korean, Arabic and Spanish as well as English, and a Cloud Functions container ships none of
those faces. A PDF made there would be a page of tofu boxes, and it would pass every
structural check we have — same byte count, same section headings, same everything except
being readable. macOS has the faces and fontconfig finds them, so the Mac makes the PDF.

**Why from the Markdown and not from the report object.** The ``.md`` is the artefact of
record. Deriving the PDF from it is what makes "twin" true by construction rather than by
two code paths agreeing to stay in step — the same reasoning the API's ``format=json`` uses
when it parses the stored file rather than rebuilding from the analysis.
"""

from __future__ import annotations

import base64
import hashlib
import html
import logging
import re
from dataclasses import dataclass

from .log import get

log = get("pdf")

#: WeasyPrint narrates every render at INFO — three "Fetching and parsing CSS" lines per
#: document, and more for anything it has to resolve. Over a backfill of the whole archive
#: that is several hundred lines saying nothing, and in the daemon it buries the transcript
#: progress a person is actually watching. Its warnings and errors still come through, which
#: is the half worth having: that is where a missing glyph or a broken style would be named.
logging.getLogger("weasyprint").setLevel(logging.WARNING)
logging.getLogger("fontTools").setLevel(logging.WARNING)

#: The stylesheet. Print, not screen: this document is paginated, it has no dark mode, and
#: nobody is going to resize the window.
#:
#: The font stack names no CJK or Arabic face on purpose. Naming one would pick a winner for
#: every script at once — "PingFang SC" set on the body makes a Japanese report render in a
#: Simplified Chinese face, which is wrong in a way that looks fine to anyone who does not
#: read it. Left unnamed, fontconfig picks per run of text, which is what it is for.
STYLESHEET = """
@page {
  size: Letter;
  margin: 20mm 18mm 18mm 18mm;
  @bottom-center {
    content: counter(page) " / " counter(pages);
    font-family: -apple-system, "Helvetica Neue", sans-serif;
    font-size: 8pt;
    color: #777;
  }
}

body {
  font-family: -apple-system, "Helvetica Neue", Helvetica, sans-serif;
  font-size: 10pt;
  line-height: 1.5;
  color: #111;
  hyphens: none;
}

.report-header { display: flex; gap: 12pt; margin-bottom: 8pt; align-items: flex-start; }
.report-header img { width: 180pt; height: 101.25pt; object-fit: contain; flex-shrink: 0; }
.report-meta { color: #666; font-size: 9pt; margin-bottom: 12pt; }
img { max-width: 100%; }
h1 { font-size: 18pt; line-height: 1.25; margin: 0 0 4pt; }
h2 {
  font-size: 13pt;
  margin: 16pt 0 6pt;
  padding-bottom: 3pt;
  border-bottom: 0.5pt solid #ccc;
  /* A heading alone at the foot of a page is the one layout fault a hundred-page
     transcript will produce over and over, so it is forbidden rather than discouraged. */
  break-after: avoid;
  break-inside: avoid;
}
h3 { font-size: 11pt; margin: 12pt 0 4pt; break-after: avoid; }

p { margin: 0 0 6pt; orphans: 2; widows: 2; }
ul { margin: 0 0 6pt; padding-left: 16pt; }
li { margin: 0 0 2pt; }

a { color: #14509b; text-decoration: none; }

blockquote {
  margin: 0 0 8pt;
  padding: 2pt 0 2pt 10pt;
  border-left: 2pt solid #ddd;
  color: #444;
}
blockquote p { margin: 0 0 4pt; }

em { color: #555; }

code, pre {
  font-family: Menlo, Monaco, monospace;
  font-size: 9pt;
}

/* The front matter, printed as the table it already is rather than as a fenced block: it is
   the provenance of the document and the first thing anyone checking a report will read. */
table.front-matter {
  width: 100%;
  border-collapse: collapse;
  margin: 10pt 0 14pt;
  font-size: 8.5pt;
}
table.front-matter td {
  border-top: 0.5pt solid #eee;
  padding: 2pt 6pt 2pt 0;
  vertical-align: top;
}
table.front-matter td.key {
  color: #666;
  white-space: nowrap;
  width: 28%;
}
/* `overflow-wrap`, not `word-break: break-word` — WeasyPrint rejects that spelling and says
   so once per render, which is how it was caught. Without it a long unbroken value (a URL,
   a run id) sets the column width and pushes the table off the page. */
table.front-matter td.value { overflow-wrap: break-word; }

/* `<details>` is an interaction, and a PDF has none. Left alone, WeasyPrint prints the
   summary and hides the body — so the engine transcript, which the twin is required to
   carry in full, would be a one-line heading in every report. */
details { display: block; }
details > summary {
  display: block;
  font-weight: 600;
  margin: 0 0 6pt;
  list-style: none;
}
"""


@dataclass
class Rendered:
    """A finished PDF and the two numbers worth logging about it."""

    data: bytes
    pages: int

    def __str__(self) -> str:
        return f"{self.pages} pages, {len(self.data) / 1024:.0f} KB"


def unavailable() -> str | None:
    """Why this machine cannot make a PDF, or None when it can.

    A string rather than a bool because the failure is almost always a missing Homebrew
    library, and WeasyPrint's own ImportError names a dylib. Somebody reading `doctor` output
    needs the `brew install`, not the filename.
    """
    try:
        import weasyprint  # noqa: F401
        from markdown_it import MarkdownIt  # noqa: F401
    except ImportError as error:
        return (
            f"{error}. PDF twins need `uv pip install -e '.[pdf]'` in worker/, and "
            f"WeasyPrint needs `brew install pango cairo harfbuzz`."
        )
    return None


def split_front_matter(markdown: str) -> tuple[list[tuple[str, str]], str]:
    """The report's front matter as ordered pairs, and the body after it.

    Order is preserved rather than collected into a dict: the renderer emits these fields in
    a deliberate order and a reader comparing a PDF against its `.md` should find the same
    lines in the same places. The parse matches `splitFrontMatter` in the web app — deliberately
    shallow, because this is our own emitted YAML subset and not arbitrary YAML.
    """
    if not markdown.startswith("---\n"):
        return [], markdown
    end = markdown.find("\n---\n", 4)
    if end == -1:
        return [], markdown

    pairs: list[tuple[str, str]] = []
    for line in markdown[4:end].split("\n"):
        separator = line.find(": ")
        if separator == -1:
            continue
        key = line[:separator].strip()
        value = line[separator + 2 :].strip()
        # The emitter quotes any value that could be mistaken for YAML syntax; a reader
        # wants the string, not the quoting.
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            import contextlib
            import json

            # A value that will not parse stays as it was written. Losing a title because its
            # quoting surprised us would be a worse outcome than printing the quotes.
            with contextlib.suppress(ValueError):
                value = json.loads(value)
        if key:
            pairs.append((key, value))
    return pairs, markdown[end + 5 :]


def _front_matter_table(pairs: list[tuple[str, str]]) -> str:
    if not pairs:
        return ""
    rows = "".join(
        f'<tr><td class="key">{html.escape(key)}</td>'
        f'<td class="value">{html.escape(value)}</td></tr>'
        for key, value in pairs
    )
    return f'<table class="front-matter">{rows}</table>'


def markdown_to_html(markdown: str, title: str = "report", thumbnail: str | None = None) -> str:
    """The report's Markdown as a complete HTML document, ready for WeasyPrint.

    CommonMark with HTML passed through, because the renderer emits a real `<details>` block
    for the engine transcript and stripping it would lose that section's framing.

    Markdown's emphasis rules will read a transcript line containing a stray underscore as the
    start of an italic run. The web viewer does the same thing, because it parses the same
    file — so that is fidelity to what a reader sees on the page, not a defect here.
    """
    from markdown_it import MarkdownIt

    pairs, body = split_front_matter(markdown)
    parser = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False})
    rendered = parser.render(body)
    fields = dict(pairs)
    heading = (
        title
        if title != "report"
        else fields.get("title_translated") or fields.get("title") or title
    )
    # The screen displays the title above the metadata; suppress its Markdown duplicate.
    rendered = re.sub(r"^<h1>.*?</h1>\s*", "", rendered, count=1, flags=re.DOTALL)
    image = (
        f'<img src="{html.escape(thumbnail, quote=True)}" alt="Video thumbnail">'
        if thumbnail
        else ""
    )
    source = fields.get("transcript_source", "")
    transcript_label = (
        "Whisper"
        if source.startswith("whisper")
        else {
            "youtube_manual": "captions (manual)",
            "youtube_auto": "captions (automatic)",
            "none_no_speech": "no speech",
            "gemini_nonverbatim": "engine's own words",
            # Mirrors `transcriptSourceLabel` in packages/shared.
            "bloomwinnow_audio": "Subscription transcription",
            "gemini_transcribed": "written down by Gemini",
        }.get(source, source)
    )
    metadata = " · ".join(
        html.escape(fields[key]) for key in ("engine", "model", "channel") if fields.get(key)
    )
    if transcript_label:
        metadata += f" · transcript: {html.escape(transcript_label)}"
    url = fields.get("url", "")
    if url.startswith(("https://", "http://")):
        metadata += f' · <a href="{html.escape(url, quote=True)}">watch</a>'
    header = (
        f'<div class="report-header">{image}<h1>{html.escape(heading)}</h1></div>'
        f'<div class="report-meta">{metadata}</div>'
    )

    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        f"<style>{STYLESHEET}</style></head><body>"
        f"{header}<h2>Front matter</h2>{_front_matter_table(pairs)}{rendered}"
        "</body></html>"
    )


def render_pdf(
    markdown: str, title: str = "report", base_url: str | None = None, thumbnail: str | None = None
) -> Rendered:
    """One report's Markdown as PDF bytes.

    `base_url` is left None so that WeasyPrint has no document root to resolve relative
    references against. Report content is ultimately attacker-influenced — on-screen text and
    transcript lines come from a model reading an arbitrary video — and a renderer that will
    fetch whatever a document points at is a renderer that can be asked to read a local file.
    """
    from weasyprint import HTML

    document = HTML(
        string=markdown_to_html(markdown, title=title, thumbnail=thumbnail), base_url=base_url
    ).render()
    return Rendered(data=document.write_pdf(), pages=len(document.pages))


#: A filename a person would recognise in their Downloads folder, matching the `.md` the zip
#: and the mirror already produce. Imported from `mirror` rather than reimplemented, because
#: three conventions for naming the same report is two too many.
def pdf_file_name(title: str, video_id: str, engine: str) -> str:
    from .mirror import safe_file_name

    stem = safe_file_name(title or "") or video_id
    return f"{stem}.{engine}.pdf"


def looks_like_tofu(text: str) -> bool:
    """Whether extracted PDF text has lost its non-Latin content.

    The check exists because the failure it looks for is invisible to every other check: a
    PDF whose Mandarin came out as replacement boxes has the right sections, the right byte
    order and the wrong glyphs. This is used by the tests, not by the render path — it reads
    text, and text extraction is not what tells you a glyph was missing — so it is a coarse
    smoke test for the one case where the box character reaches the text layer.
    """
    return bool(re.search(r"[�□]{3,}", text))


def report_thumbnail(report: dict, store) -> str | None:
    """Load only the thumbnail selected for this report, and embed it in the PDF."""
    thumbnail = report.get("thumbnail") or {}
    video_id = str(report.get("videoId") or "")
    data = None
    try:
        if (
            thumbnail.get("kind") == "stored"
            and thumbnail.get("url") == f"thumbnails/{video_id}.jpg"
        ):
            data = store.read_bytes(thumbnail["url"])
        elif thumbnail.get("kind") == "youtube-cdn" and re.fullmatch(r"[\w-]{11}", video_id):
            import urllib.request

            with urllib.request.urlopen(
                f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg", timeout=15
            ) as response:
                data = response.read(2 * 1024 * 1024)
    except Exception:
        log.warning("Thumbnail unavailable for %s", video_id)
    return f"data:image/jpeg;base64,{base64.b64encode(data).decode()}" if data else None


def content_hash(data: bytes) -> str:
    """Let mirrors detect a new PDF even when its report run is unchanged."""
    return hashlib.sha256(data).hexdigest()
