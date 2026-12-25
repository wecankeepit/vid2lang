import { onRequest } from 'firebase-functions/v2/https';
import { REGION } from '../lib/options.js';
import { FILMOT_RAPIDAPI_KEY, GEMINI_API_KEY, YOUTUBE_API_KEY } from '../lib/secrets.js';
import { ApiResult, handle, route } from './router.js';
import { createHash } from 'node:crypto';
import { OPENAPI_DOCUMENT } from './openapi.js';
import { conditionalMatches, etagFor } from '../lib/captions.js';
import './routes.js';
import './eyesRoutes.js';

/**
 * The programmatic surface.
 *
 * `onRequest` rather than `onCall` because this is for programs, and a callable is a
 * Firebase-shaped envelope that anything not using the Firebase SDK has to reverse-engineer.
 * A plain HTTPS function with bearer auth is what a script, a CLI or an MCP server already
 * knows how to talk to.
 *
 * **App Check is deliberately not enforced here, and that is the one thing worth being
 * explicit about.** It attests that a request came from the real app in a real browser, which
 * is exactly what makes it useless for server-to-server calls and exactly why the callables
 * keep it. What replaces it is a per-key credential that can be revoked, that names a user so
 * every existing limit applies unchanged, and that is rate limited per key. A key is a
 * narrower thing to lose than a session, and unlike a session it can be turned off from a
 * page without signing anyone out.
 */

/**
 * The spec, with an entity tag — and the tag is not only good manners.
 *
 * A published document that changes only when the service does is exactly what an `ETag`
 * is for, so this is correct on its own merits. It is also **the one conditional request
 * on this API that can be made without a key**, and that makes it the only way to watch
 * what Firebase Hosting does to an `ETag` on the way through.
 *
 * That matters because the captions endpoints are reached through the same Hosting rewrite,
 * and this route can be exercised with `curl` and no credential at any time.
 *
 * **What it caught.** `If-None-Match: *` — which `etagMatches` accepts unconditionally — is
 * answered `304` on the direct Cloud Run URL and `200` through `your-project-id.web.app`, while
 * Hosting's own static files answer `304` through the same host. Hosting therefore does
 * conditional requests for what it serves itself and **drops the request header on the
 * rewrite hop to a Function**. The `ETag` in the response comes back byte-identical, so the
 * suspicion this route was built on — that the front end would weaken or `-gzip` the tag —
 * was wrong; the damage was in the other direction, and it was total rather than partial.
 *
 * Hence the `ifNoneMatch` query parameter, which travels in the URL and therefore survives.
 * The header is still read, because it is correct HTTP and it works on a direct call.
 *
 * The caption route differs from this one only in that a key is checked first, which happens
 * before any response header is set — so the front end treats it the same. That remains an
 * inference from where the auth sits, not a measurement of the caption route.
 */
route(
  'GET',
  '/openapi.json',
  async ({ headers, query }) => {
    const version = specVersion(OPENAPI_DOCUMENT);
    const caching = { 'Cache-Control': 'public, no-cache' };
    if (conditionalMatches(version, { headers, query })) {
      return new ApiResult(undefined, 304, { ...caching, ETag: etagFor(version) });
    }
    return new ApiResult(OPENAPI_DOCUMENT, 200, { ...caching, ETag: etagFor(version) });
  },
  { anonymous: true },
);

/** A tag for the spec: its own content, so it moves when and only when the document does. */
function specVersion(document: unknown): string {
  return `sha256:${createHash('sha256').update(JSON.stringify(document)).digest('hex').slice(0, 32)}`;
}

export const api = onRequest(
  {
    region: REGION,
    secrets: [YOUTUBE_API_KEY, FILMOT_RAPIDAPI_KEY, GEMINI_API_KEY],
    timeoutSeconds: 120,
    memory: '512MiB',
    // The same ceiling the dispatcher runs under. A key that could fan out further than the
    // browser can would be a way around the concurrency limit rather than a way in.
    maxInstances: 4,
    cors: true,
  },
  async (request, response) => {
    await handle(request, response);
  },
);
