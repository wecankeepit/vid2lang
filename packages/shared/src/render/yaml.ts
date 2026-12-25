/**
 * A deliberately tiny YAML emitter for report front matter. Front matter is a flat map of
 * scalars and short string arrays, so a full YAML dependency would buy nothing; anything
 * richer than that belongs in the body, not the front matter.
 */
export type FrontMatterValue = string | number | boolean | null | undefined | string[];

// A colon is allowed (URLs, timestamps) but never followed by a space, and never trailing:
// both forms make YAML read the value as a nested mapping. ` #` would start a comment.
const PLAIN = /^[A-Za-z0-9][A-Za-z0-9 ._\-/:+]*$/;
const AMBIGUOUS = /(:\s)|(:$)|(\s#)/;

function scalar(value: string | number | boolean): string {
  if (typeof value !== 'string') return String(value);
  // A plain scalar that could be read back as a number, bool, or date needs quoting.
  const looksTyped =
    /^(true|false|null|yes|no|on|off|~)$/i.test(value) ||
    /^[-+]?[0-9.]+([eE][-+]?\d+)?$/.test(value) ||
    /^\d{4}-\d{2}-\d{2}/.test(value);
  if (value !== '' && PLAIN.test(value) && !AMBIGUOUS.test(value) && !looksTyped) return value;
  return JSON.stringify(value);
}

export function emitFrontMatter(fields: Record<string, FrontMatterValue>): string {
  const lines: string[] = ['---'];
  for (const [key, value] of Object.entries(fields)) {
    if (value === undefined) continue;
    if (value === null) {
      lines.push(`${key}: null`);
    } else if (Array.isArray(value)) {
      if (value.length === 0) lines.push(`${key}: []`);
      else lines.push(`${key}: [${value.map((v) => scalar(v)).join(', ')}]`);
    } else {
      lines.push(`${key}: ${scalar(value)}`);
    }
  }
  lines.push('---');
  return lines.join('\n');
}
