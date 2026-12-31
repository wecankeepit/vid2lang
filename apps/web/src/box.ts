/**
 * The prompt box at the foot of every page but a shared report's: that page's address opens the report, so nothing there may take note of it.
 * The page's words go to a model with each question, so only parts marked `data-public` go along. Reports, videos, searches and keys never do.
 */
import { BLOOMWINNOW } from './wikiware/account.js';
import { startSite } from './wikiware/site.js';

export function startBox(): void {
  if (location.pathname.startsWith('/shared')) return;
  startSite({
    name: 'vid2lang',
    server: import.meta.env.VITE_BOX_SERVER || `https://us-central1-${import.meta.env.VITE_FIREBASE_PROJECT_ID}.cloudfunctions.net/wikiware`,
    gateway: BLOOMWINNOW,
    tab: BLOOMWINNOW.tab,
    story: '/story.json',
    words: 'public',
    watch: { words: 'public' },
    protect: ['.panel button', '.who'],
    suggestions: ['What does a report hold?', 'How does it know what can be seen in a video?', 'Give it a warm paper look'],
  });
}
