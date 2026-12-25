export function ReportFrontMatter({ values }: { values: Record<string, string> }) {
  return <details className="front-matter">
    <summary>Front matter</summary>
    <dl>{Object.entries(values).map(([key, value]) => <div key={key}>
      <dt>{key}</dt><dd className="mono">{value}</dd>
    </div>)}</dl>
  </details>;
}
