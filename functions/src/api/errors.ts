/**
 * One error shape for the whole API, with a code a program can branch on.
 *
 * A message is for a person and will be reworded; a code is a contract. Anything consuming
 * this — the CLI, the MCP server, someone's script — needs to tell "your key is wrong" from
 * "that video does not exist" from "you are over your monthly cap", and it should not have
 * to match on prose to do it.
 */

export type ApiErrorCode =
  | 'unauthenticated'
  | 'forbidden'
  | 'not_found'
  | 'invalid_request'
  | 'rate_limited'
  /**
   * Kept in the union and out of the published spec, deliberately.
   *
   * Nothing raises it: the monthly cap is enforced at dispatch, where a run pauses with
   * `budget.overcap`, rather than at job creation. It stayed in `openapi.json` for months
   * describing a 402 no caller could ever receive — a branch somebody would write and never
   * reach. The code stays here because the meaning is right and the day the budget moves
   * forward it is what that refusal should be; the *document* stops promising it until then.
   */
  | 'over_budget'
  | 'upstream_unavailable'
  | 'internal';

const STATUS: Record<ApiErrorCode, number> = {
  unauthenticated: 401,
  forbidden: 403,
  not_found: 404,
  invalid_request: 400,
  rate_limited: 429,
  over_budget: 402,
  upstream_unavailable: 503,
  internal: 500,
};

export class ApiError extends Error {
  constructor(
    readonly code: ApiErrorCode,
    message: string,
    /** Extra fields a caller can act on — a retry delay, the field that was wrong. */
    readonly details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = 'ApiError';
  }

  get status(): number {
    return STATUS[this.code];
  }

  toJSON(): Record<string, unknown> {
    return {
      error: { code: this.code, message: this.message, ...(this.details ?? {}) },
    };
  }
}

/**
 * A callable's `HttpsError`, translated rather than swallowed.
 *
 * The API routes deliberately reuse the callables — `createJobForCaller`, `expandUrlForCaller`
 * — so that a script reaches the same code a browser does rather than a parallel
 * implementation. But those throw `HttpsError`, and the router only understood `ApiError`,
 * so every one of them fell through to the generic handler and came back as **500 "Something
 * went wrong on our side"**.
 *
 * It was not on our side. "Every one of those 17 videos already has a gemini report" is a
 * complete, actionable answer to a request the caller made, and returning it as an internal
 * error tells them to retry something that will never succeed and to report a fault that
 * does not exist. Found by running dedupe through the real front door rather than asserting
 * it from the database — the negative case returned 500 where it should have returned 400,
 * and nothing in the response said which.
 */
const FROM_CALLABLE: Record<string, ApiErrorCode> = {
  'invalid-argument': 'invalid_request',
  // The caller asked for something that cannot be done in the state the system is in — over
  // the batch cap, nothing left to analyse. Their request, their fix.
  'failed-precondition': 'invalid_request',
  'out-of-range': 'invalid_request',
  'permission-denied': 'forbidden',
  unauthenticated: 'unauthenticated',
  'not-found': 'not_found',
  'already-exists': 'invalid_request',
  'resource-exhausted': 'rate_limited',
  unavailable: 'upstream_unavailable',
  'deadline-exceeded': 'upstream_unavailable',
};

export function fromCallable(error: unknown): ApiError | null {
  const candidate = error as { code?: unknown; message?: unknown; httpErrorCode?: unknown };
  if (typeof candidate?.code !== 'string' || typeof candidate?.message !== 'string') return null;
  // `httpErrorCode` is what distinguishes an HttpsError from anything else carrying a
  // string `code` — a Firestore error has one of those too, and mapping those to 400 would
  // claim a caller's request was wrong when the database was.
  if (!candidate.httpErrorCode) return null;
  const mapped = FROM_CALLABLE[candidate.code];
  return mapped ? new ApiError(mapped, candidate.message) : null;
}

export const notFound = (what: string) => new ApiError('not_found', `${what} was not found.`);
export const invalid = (message: string, details?: Record<string, unknown>) =>
  new ApiError('invalid_request', message, details);
