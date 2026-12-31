/** Settings of the shared prompt box: every key is explained in wikiware/settings.js. What belongs to one host is in the environment (.env.example). */
const address = process.env.BOX_ADDRESS || 'http://localhost:5173';

module.exports = {
  site: { address, label: new URL(address).host, origins: [address], back: '/' },
  marks: { ip: 'vid2lang-ip', work: 'vid2lang', seal: 'vid2lang-seal' },
  secrets: ['OPENROUTER_SEAL'],
  limits: { address: 40, all: 200 },
  ...(process.env.BOX_GATEWAY ? { gateway: JSON.parse(process.env.BOX_GATEWAY) } : {}),
  copilot: { clientId: '' },
  web: { agent: 'vid2lang/1.0 (https://wecankeepit.org)' },
  box: {
    // The sealing words are in box/.env, not in Secret Manager.
    secrets: [],
    ...(process.env.BOX_REPORT ? { report: { project: 'vid2lang', address: process.env.BOX_REPORT } } : {}),
    source: { repo: 'wecankeepit/vid2lang', files: /^(README\.md|docs\/[\w-]+\.md|apps\/web\/src\/(styles\.css|(routes|components|lib)\/\w+\.tsx?)|functions\/src\/[\w/-]+\.ts|packages\/shared\/src\/[\w/-]+\.ts|worker\/src\/vid2lang_worker\/\w+\.py)$/ },
    about: `vid2lang turns video into compact, portable language. Someone gives a YouTube address (a video, a channel or a playlist) or a file of their own, and gets a written report: every \
spoken word with its times, and what can be seen. Reports are plain Markdown, with a version for printing. The code is at github.com/wecankeepit/vid2lang. Contact: ionoff.com@proton.me.

Pages, behind a sign-in: New job, where the address or files go, what to produce is chosen, the cost is estimated and every instruction to a model can be read; Jobs, the runs and their progress; \
Reports, the finished ones, to open, download, share or watch with subtitles; Search, which finds videos by what was said in them; Compare, two engines' reports side by side; Settings, keys \
and connections. Who may sign in, and with whose keys, the sign-in page says. You are told only the page's fixed words, never a visitor's videos, reports, searches or keys, and you can't \
press anything for them; say where they find it.`,
    look: 'Colors are variables on :root, with dark ones in a prefers-color-scheme rule: --bg, --fg, --muted (quiet text), --line, --accent. The bar at the top is header with .brand and nav a, a page is .page, a report article.report.',
  },
};
