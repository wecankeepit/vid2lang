import type { Request, Response } from 'express';
import { logger } from 'firebase-functions';
import { API_BASE_PATH } from '@vid2lang/shared';
import { verifyApiKey, type VerifiedCaller } from '../lib/apiKeys.js';
import { allowsScope, type ApiScope } from '@vid2lang/shared';
import { enforceRateLimit } from './rateLimit.js';
import { ApiError, fromCallable, notFound } from './errors.js';

/**
 * A very small router.
 *
 * Express is already in the runtime and a framework would be more to learn than to write.
 * Routes are matched against a pattern with `{name}` segments, in the order they are
 * registered, and the first match wins.
 */

export interface ApiContext {
  caller: VerifiedCaller;
  params: Record<string, string>;
  query: Record<string, string>;
  body: unknown;
  /** Lower-cased names, as Node delivers them. `if-none-match` is the one in use. */
  headers: Record<string, string>;
}

/**
 * A response that needs more than a body: a status other than the default, or headers.
 *
 * Returned by a handler rather than written by one. The alternative was handing every
 * handler the Express `response` so it could write its own, which makes each one responsible
 * for remembering the error shape and the status convention — and the comment below already
 * claimed a handler could do that when nothing in `ApiContext` let it.
 *
 * `body: undefined` sends no body at all, which is what a `304` must do: a conditional
 * request answered with content is not a conditional request.
 */
export class ApiResult {
  constructor(
    readonly body: unknown,
    readonly status: number,
    readonly headers: Record<string, string> = {},
  ) {}
}

type Handler = (context: ApiContext) => Promise<unknown>;

interface Route {
  method: 'GET' | 'POST' | 'DELETE';
  pattern: string;
  handler: Handler;
  /** Open routes need no key. Only the OpenAPI document is one. */
  anonymous?: boolean;
  /**
   * What a key must hold to use this route.
   *
   * **Required on every route that is not anonymous**, and a test enforces that rather than
   * trusting it. An undeclared scope would mean "any authenticated key", so a route added
   * next month would be reachable by a key scoped to captions — the failure would be a new
   * route silently widening every existing key, which is exactly the kind of thing nobody
   * notices until it is the incident.
   */
  scope?: ApiScope | readonly ApiScope[];
}

/**
 * The scopes a route accepts, as a list, whichever way it declared them.
 *
 * **An array means any one of them opens the route**, never all. Used where two scopes are
 * both honest reasons to reach something that spends nothing by itself: `POST /uploads/init`
 * serves a key that makes jobs and a key that makes eyes requests. Money is still guarded
 * where it is spent, by the route that spends it.
 */
export function scopesFor(scope: Route['scope']): readonly ApiScope[] {
  if (!scope) return [];
  return typeof scope === 'string' ? [scope] : scope;
}

/** Every route, for the fence in `scopes.test.ts`. */
export function registeredRoutes(): readonly Readonly<Route>[] {
  return routes;
}

const routes: Route[] = [];

export function route(
  method: Route['method'],
  pattern: string,
  handler: Handler,
  options: { anonymous?: boolean; scope?: ApiScope | readonly ApiScope[] } = {},
): void {
  routes.push({ method, pattern, handler, anonymous: options.anonymous, scope: options.scope });
}

function match(pattern: string, path: string): Record<string, string> | null {
  const wanted = pattern.split('/').filter(Boolean);
  const actual = path.split('/').filter(Boolean);
  if (wanted.length !== actual.length) return null;

  const params: Record<string, string> = {};
  for (const [i, segment] of wanted.entries()) {
    const value = actual[i]!;
    if (segment.startsWith('{') && segment.endsWith('}')) {
      params[segment.slice(1, -1)] = decodeURIComponent(value);
      continue;
    }
    if (segment !== value) return null;
  }
  return params;
}

/**
 * The bearer token, from the header a person would expect it in.
 *
 * `Authorization: Bearer …` is the one to reach for first. `X-API-Key` is accepted too
 * because half the tools in the world send that instead, and refusing it teaches nobody
 * anything.
 */
function tokenFrom(request: Request): string | null {
  const header = request.get('authorization') ?? '';
  const bearer = /^Bearer\s+(.+)$/i.exec(header);
  if (bearer) return bearer[1]!.trim();
  const direct = request.get('x-api-key');
  return direct ? direct.trim() : null;
}

export async function handle(request: Request, response: Response): Promise<void> {
  // Trailing slashes and the mount prefix off, so `/api/v1/jobs/` and `/jobs` are one route.
  const path = (request.path || '/').replace(API_BASE_PATH, '').replace(/\/+$/, '') || '/';
  const method = request.method.toUpperCase() as Route['method'];

  try {
    const found = routes
      .map((r) => ({ r, params: r.method === method ? match(r.pattern, path) : null }))
      .find((candidate) => candidate.params !== null);

    if (!found) {
      // A path that exists under another method is a different mistake from one that does
      // not exist, and saying so saves someone a debugging session.
      const otherMethod = routes.some((r) => match(r.pattern, path));
      throw otherMethod
        ? new ApiError('invalid_request', `${method} is not allowed on ${path}.`)
        : notFound(`${method} ${path}`);
    }

    let caller: VerifiedCaller = { uid: '', keyId: '', scopes: [] };
    if (!found.r.anonymous) {
      const verified = await verifyApiKey(tokenFrom(request));
      if (!verified) {
        // One answer for malformed, unknown, revoked and wrong. A caller who learns that a
        // key id exists but its secret is wrong has learned something.
        throw new ApiError(
          'unauthenticated',
          'A valid API key is required. Send it as `Authorization: Bearer v2l_…`.',
        );
      }

      // A route with no declared scope is a programming error, not a public route. Refusing
      // is the safe direction: an undeclared route that let every key through would widen
      // keys silently, and this way the mistake shows up the first time it is called.
      const accepted = scopesFor(found.r.scope);
      if (!accepted.length) {
        logger.error('route has no scope', { path, method });
        throw new ApiError('internal', 'This route is misconfigured.');
      }

      // **Scope is checked before the rate limit is spent.** A refused call should not cost
      // the caller part of their quota for something they were never allowed to do.
      if (!accepted.some((needed) => allowsScope(verified.scopes, needed))) {
        // Named, unlike the authentication failure above. The key is known-good here, so
        // there is nothing to leak by saying what it lacks — and the caller cannot fix a
        // scope problem they are not told about.
        throw new ApiError(
          'forbidden',
          accepted.length === 1
            ? `This key is not allowed to do that. It needs the \`${accepted[0]}\` scope.`
            : `This key is not allowed to do that. It needs one of the scopes ${accepted
                .map((scope) => `\`${scope}\``)
                .join(' or ')}.`,
        );
      }

      await enforceRateLimit(verified.keyId);
      caller = verified;
    }

    const result = await found.r.handler({
      caller,
      params: found.params!,
      query: Object.fromEntries(
        Object.entries(request.query).map(([k, v]) => [k, String(Array.isArray(v) ? v[0] : v)]),
      ),
      body: request.body,
      headers: Object.fromEntries(
        Object.entries(request.headers).map(([k, v]) => [
          k.toLowerCase(),
          String(Array.isArray(v) ? v[0] : (v ?? '')),
        ]),
      ),
    });

    if (result instanceof ApiResult) {
      for (const [name, value] of Object.entries(result.headers)) response.setHeader(name, value);
      if (result.body === undefined) {
        response.status(result.status).end();
      } else {
        response.status(result.status).json(result.body);
      }
    } else if (result !== undefined && !response.headersSent) {
      // The default: 201 for a POST that created something, 200 otherwise. A route that
      // needs anything else says so with `ApiResult` rather than by writing the response.
      response.status(method === 'POST' ? 201 : 200).json(result);
    }
  } catch (error) {
    if (error instanceof ApiError) {
      if (error.code === 'internal') {
        logger.error('api error', { path, message: error.message });
      }
      response.status(error.status).json(error.toJSON());
      return;
    }
    // A callable's own error, translated rather than reported as a fault on our side. The
    // routes reuse the callables on purpose, so their `HttpsError`s are part of this
    // surface's behaviour and not an internal detail that leaked.
    const translated = fromCallable(error);
    if (translated) {
      response.status(translated.status).json(translated.toJSON());
      return;
    }

    // Anything unhandled is ours, and the caller gets a code rather than a stack trace.
    logger.error('unhandled api error', { path, message: String(error).slice(0, 500) });
    response
      .status(500)
      .json(new ApiError('internal', 'Something went wrong on our side.').toJSON());
  }
}
