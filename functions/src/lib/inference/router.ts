import {
  bucketOf,
  effectiveConnections,
  inferencePlan,
  mayForwardToOpenRouter,
  type Bucket,
  type Connections,
  type InferenceBackendName,
  type InferenceLevel,
  type InferenceRoute,
  type TimeLike,
} from '@vid2lang/shared';
import type { TextAnswer, TextAsk } from '../bloomwinnow.js';
import type { VideoJob, VideoMeasurement, VideoSpec } from '../bloomwinnowVideo.js';
import { owner } from '../owner.js';
import { bloomwinnowBackend } from './bloomwinnowBackend.js';
import { openrouterBackend } from './openrouterBackend.js';
import { answerFromText, answerFromVideo } from './normalise.js';


export interface InferenceBackend {
  name: InferenceBackendName;
  askTextAndWait(ask: TextAsk, deadlineMs: number, context?: RouterContext): Promise<TextAnswer>;
  askVideo(spec: VideoSpec, waitSeconds?: number, context?: RouterContext): Promise<VideoJob>;
  readVideoJob(videoId: string, waitSeconds?: number, context?: RouterContext): Promise<VideoJob>;
  measureVideo(spec: VideoSpec, context?: RouterContext): Promise<VideoMeasurement>;
}

/** Who is asking. Omitted means the deployment's owner. */
export interface RouterContext {
  /** The account that pays, and whose ledger an OpenRouter ask is written to. */
  uid?: string;
  user?: {
    owner?: boolean;
    connections?: Connections<TimeLike> | null;
    settings?: { inferenceRoute?: unknown } | null;
  } | null;
  /** The level asked for; `standard` when a call site does not say. */
  level?: InferenceLevel;
  /** Whether the user's own machine is up. Only bucket iii's plan reads it. */
  machineOnline?: boolean;
  now?: Date;
}

/** No registered backend can serve this user. `code` is the `InferenceFailureReason`. */
export class NoBackendError extends Error {
  readonly code = 'no_backend';
  readonly bucket: Bucket;
  readonly wanted: InferenceBackendName[];
  constructor(bucket: Bucket, wanted: InferenceBackendName[]) {
    super(
      wanted.length === 0
        ? 'nothing is connected, so there is nowhere to send this ask'
        : `no backend is available for ${wanted.join(', ')} yet`,
    );
    this.name = 'NoBackendError';
    this.bucket = bucket;
    this.wanted = wanted;
  }
}

const OWNER: NonNullable<RouterContext['user']> = { owner: true };

const REAL_BACKENDS = [bloomwinnowBackend, openrouterBackend];
const REGISTRY = new Map<InferenceBackendName, InferenceBackend>(
  REAL_BACKENDS.map((backend) => [backend.name, backend]),
);

/** Replace the registry. Tests only; pass nothing to restore the real one. */
export function setBackendsForTest(backends?: InferenceBackend[]): void {
  REGISTRY.clear();
  for (const backend of backends ?? REAL_BACKENDS) REGISTRY.set(backend.name, backend);
}

/** The stored route, or `auto` for anything that is not one of its two words. */
function routeOf(settings: { inferenceRoute?: unknown } | null | undefined): InferenceRoute {
  return settings?.inferenceRoute === 'openrouter' ? 'openrouter' : 'auto';
}

// ── the owner, when a call site names nobody ────────────────────────────────────────

const OWNER_CACHE_MS = 60_000;
let ownerCache: { at: number; value: ResolvedOwner } | undefined;

interface ResolvedOwner {
  uid?: string;
  user: NonNullable<RouterContext['user']>;
}

/** Forget the cached owner. Tests only. */
export function resetOwnerCache(): void {
  ownerCache = undefined;
}

async function resolveOwner(): Promise<ResolvedOwner> {
  const now = Date.now();
  if (ownerCache && now - ownerCache.at < OWNER_CACHE_MS) return ownerCache.value;
  let value: ResolvedOwner = { user: OWNER };
  try {
    const { uid, user } = await owner();
    value = {
      uid,
      user: {
        owner: true,
        connections: (user.connections ?? null) as Connections<TimeLike> | null,
        settings: user.settings ?? null,
      },
    };
  } catch {
    // No readable owner is the same as an owner who has connected nothing.
  }
  ownerCache = { at: now, value };
  return value;
}

/** The context with its user filled in: as given, or the owner's. */
async function resolve(context: RouterContext = {}): Promise<RouterContext> {
  if (context.user !== undefined) return context;
  const resolved = await resolveOwner();
  return { ...context, user: resolved.user, uid: context.uid ?? resolved.uid };
}

/**
 * Which backends may answer this user, in order, before asking what is registered.
 * Exported for tests and for the callers that want to show the plan.
 */
export function planFor(context: RouterContext = {}): {
  bucket: Bucket;
  inference: InferenceBackendName[];
} {
  // Absent means the deployment's owner. A user that is *present and null* (a document that
  // was not found) is nobody, and must not inherit the owner's bloomwinnow.
  const user = context.user === undefined ? OWNER : context.user;
  const bucket = bucketOf(effectiveConnections(user), context.now ?? new Date());
  // `inferencePlan` honours the route in bucket iii only: elsewhere it is a stored word with
  // no meaning, and keeping that rule in one place is why it is not repeated here.
  const plan = inferencePlan(bucket, routeOf(user?.settings), context.machineOnline ?? true);
  return { bucket, inference: plan.inference };
}

/** The registered backends in the plan, in order, or a refusal that says what was wanted. */
function backendsFor(context: RouterContext): InferenceBackend[] {
  const { bucket, inference } = planFor(context);
  const found = inference.flatMap((name) => REGISTRY.get(name) ?? []);
  if (found.length === 0) throw new NoBackendError(bucket, inference);
  return found;
}

/** The first backend in the plan that is registered. For callers that only need to know who. */
export function backendFor(context: RouterContext = {}): InferenceBackend {
  return backendsFor(context)[0]!;
}

// ── asking ──────────────────────────────────────────────────────────────────────────

export async function askTextAndWait(
  ask: TextAsk,
  deadlineMs: number,
  context?: RouterContext,
): Promise<TextAnswer> {
  const ctx = await resolve(context);
  const backends = backendsFor(ctx);
  let result: TextAnswer | undefined;
  for (const [index, backend] of backends.entries()) {
    result = await backend.askTextAndWait(ask, deadlineMs, ctx);
    const last = index === backends.length - 1;
    if (last || !mayForwardToOpenRouter(answerFromText(result))) return result;
  }
  return result!;
}

export async function askVideo(
  spec: VideoSpec,
  waitSeconds?: number,
  context?: RouterContext,
): Promise<VideoJob> {
  const ctx = await resolve(context);
  const backends = backendsFor(ctx);
  let result: VideoJob | undefined;
  for (const [index, backend] of backends.entries()) {
    result = await backend.askVideo(spec, waitSeconds, ctx);
    const last = index === backends.length - 1;
    // Only a job that has ended is forwarded: one still running is bloomwinnow's to finish.
    const ended = result.finished || result.status === 'refused';
    if (last || !ended || !mayForwardToOpenRouter(answerFromVideo(result))) return result;
  }
  return result!;
}

/**
 * Reading a job belongs to the backend that made it. Only bloomwinnow makes jobs that outlive
 * their call, so a read is bloomwinnow's, whatever the plan.
 */
export async function readVideoJob(
  videoId: string,
  waitSeconds?: number,
  context?: RouterContext,
): Promise<VideoJob> {
  const ctx = await resolve(context);
  const backend = backendsFor(ctx).find((b) => b.name === 'bloomwinnow') ?? backendFor(ctx);
  return backend.readVideoJob(videoId, waitSeconds, ctx);
}

/** A free measurement is bloomwinnow's; OpenRouter prices from its table only when it is first. */
export async function measureVideo(
  spec: VideoSpec,
  context?: RouterContext,
): Promise<VideoMeasurement> {
  const ctx = await resolve(context);
  return backendFor(ctx).measureVideo(spec, ctx);
}
