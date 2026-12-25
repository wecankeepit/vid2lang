import { marked } from 'marked';
import DOMPurify from 'dompurify';

/**
 * Render a report to HTML.
 *
 * Sanitized even though this app generated the Markdown: the *content* came from a language
 * model reading an arbitrary YouTube video, which means on-screen text and transcript lines
 * are ultimately attacker-influenced. `<details>` and `<summary>` are allowed through because
 * the renderer emits them for the collapsed engine transcript.
 */
export function renderMarkdown(markdown: string): string {
  const html = marked.parse(markdown, { async: false, gfm: true, breaks: false });
  return DOMPurify.sanitize(html, {
    ADD_TAGS: ['details', 'summary'],
    ADD_ATTR: ['target', 'rel'],
  });
}

/** Split a rendered report into its front matter and body. */
export function splitFrontMatter(markdown: string): {
  frontMatter: Record<string, string>;
  body: string;
} {
  if (!markdown.startsWith('---\n')) return { frontMatter: {}, body: markdown };
  const end = markdown.indexOf('\n---\n', 4);
  if (end === -1) return { frontMatter: {}, body: markdown };

  const frontMatter: Record<string, string> = {};
  for (const line of markdown.slice(4, end).split('\n')) {
    const separator = line.indexOf(': ');
    if (separator === -1) continue;
    const key = line.slice(0, separator).trim();
    let value = line.slice(separator + 2).trim();
    if (value.startsWith('"') && value.endsWith('"')) {
      try {
        value = JSON.parse(value) as string;
      } catch {
        // Leave it quoted rather than lose it.
      }
    }
    frontMatter[key] = value;
  }
  return { frontMatter, body: markdown.slice(end + 5) };
}
