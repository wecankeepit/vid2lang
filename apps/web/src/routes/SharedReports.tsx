import { useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';
import { getSharedReports, getSharedReportPdf, type SharedReport } from '../lib/sharing.js';
import { transcriptSourceLabel } from '@vid2lang/shared';
import { save } from '../lib/download.js';
import { ReportFrontMatter } from '../components/ReportFrontMatter.js';
import { renderMarkdown, splitFrontMatter } from '../lib/markdown.js';

export default function SharedReports() {
  const { token = '' } = useParams();
  const [reports, setReports] = useState<SharedReport[]>([]);
  const [selected, setSelected] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [downloadError, setDownloadError] = useState('');
  const [downloading, setDownloading] = useState(false);
  useEffect(() => {
    let cancelled = false;
    setLoading(true); setError(''); setReports([]); setSelected(0);
    getSharedReports(token).then((result) => {
      if (!cancelled) setReports(result.reports);
    }).catch(() => {
      if (!cancelled) setError('This share link is unavailable. It may have been disabled.');
    }).finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [token]);
  const report = reports[selected];
  const { frontMatter, body } = splitFrontMatter(report?.markdown ?? '');
  const filename = report ? `${report.title.replace(/[^\p{L}\p{N} ._-]/gu, '_')}.${report.engine}` : 'report';
  const watchUrl = /^https?:\/\//i.test(frontMatter.url ?? '') ? frontMatter.url : null;
  return <div className="shell">
    <header><span className="brand">vid2lang</span><span className="muted">Shared reports · Read only</span></header>
    <main><section className="page wide">
      {loading ? <p role="status">Loading reports…</p> : error ? <p role="alert">{error}</p> : !report ?
        <p>No reports are available for this shared video.</p> : <>
          <div className="report-header">
            {report.thumbnailUrl ? <a href={watchUrl ?? undefined} target="_blank" rel="noreferrer noopener">
              <img key={report.videoId} className="thumb" src={report.thumbnailUrl}
                width={240} height={135} alt={`Thumbnail for ${report.title}`} />
            </a> : <div className="thumb thumb-empty" style={{ width: 240, height: 135 }} aria-hidden="true">▶</div>}
            <h1>{report.title}</h1>
            {report.originalTitle !== report.title ? <div className="muted small">{report.originalTitle}</div> : null}
          </div>
          <div className="summary">
            {reports.map((item, index) => <button type="button" key={item.engine}
              aria-pressed={index === selected} onClick={() => { setSelected(index); setDownloadError(''); }}>{item.engine}</button>)}
            <span className="muted">{report.model}</span><span className="muted">{report.channel}</span>
            <span className="muted">transcript: {transcriptSourceLabel(report.transcriptSource)}</span>
            {watchUrl ? <a href={watchUrl} target="_blank" rel="noreferrer noopener">watch</a> : null}
            <span className="spacer" />
            <button type="button" onClick={() => save(`${filename}.md`, report.markdown, 'text/markdown;charset=utf-8')}>Download .md</button>
            {report.pdfAvailable ? <button type="button" disabled={downloading} onClick={async () => {
              setDownloading(true); setDownloadError('');
              try { save(`${filename}.pdf`, await getSharedReportPdf(token, report.engine), 'application/pdf'); }
              catch { setDownloadError('The PDF could not be downloaded. Try again or reload the shared page.'); }
              finally { setDownloading(false); }
            }}>{downloading ? 'Downloading…' : 'Download .pdf'}</button> : <button type="button" onClick={() => window.print()}>Save as PDF</button>}
          </div>
          {downloadError ? <p role="alert" className="error">{downloadError}</p> : null}
          <ReportFrontMatter values={frontMatter} />
          <article className="report" dangerouslySetInnerHTML={{ __html: renderMarkdown(body) }} />
        </>}
    </section></main>
  </div>;
}
