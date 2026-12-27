import {
  API_BASE_PATH,
  API_RATE_LIMIT_PER_MINUTE,
  ReportKind,
  SELECTABLE_REPORT_KINDS,
} from '@vid2lang/shared';

/**
 * The OpenAPI description of this surface.
 *
 * Written by hand and served from the same module the routes live in, so the two are edited
 * together. Generating it from the handlers was the alternative and would have meant either
 * a decorator framework or a build step; for eight endpoints that is more machinery than
 * document.
 *
 * Served at `/api/v1/openapi.json` and committed under `docs/` so it can be diffed.
 */
export const OPENAPI_DOCUMENT = {
  openapi: '3.1.0',
  info: {
    title: 'vid2lang',
    version: '1.0.0',
    description:
      'Programmatic access to the same operations the web app performs. An API key names a ' +
      'user, so the allowlist, monthly spend caps and batch caps apply exactly as they do in ' +
      'the browser.',
  },
  servers: [
    {
      url: `https://your-project-id.web.app${API_BASE_PATH}`,
      description:
        'The canonical base. Hosting rewrites /api/** to the function, so this URL is stable ' +
        'across redeploys in a way the generated Cloud Run hostname is not.',
    },
    {
      url: `https://us-central1-your-project-id.cloudfunctions.net/api${API_BASE_PATH}`,
      description: 'The function directly, bypassing Hosting.',
    },
  ],
  components: {
    securitySchemes: {
      apiKey: {
        type: 'http',
        scheme: 'bearer',
        description:
          'An API key created on the Settings page. Send it as `Authorization: Bearer ' +
          'v2l_…`, or as `X-API-Key`. Keys bypass App Check by design — App Check attests a ' +
          'browser, which a script is not — and are rate limited to ' +
          `${API_RATE_LIMIT_PER_MINUTE} requests a minute instead.`,
      },
    },
    schemas: {
      Eyes: {
        type: 'object',
        description:
          'A visual description of a video range (or the whole video), in text. The contract ' +
          'is docs/EYES-API.md. Every time is absolute seconds on the video’s own timeline, ' +
          'to 0.1 s; vid2lang stands behind ±1 s at best and prints `precisionSeconds: null` ' +
          'where it cannot say. Sound is present only when the way a window was made can be ' +
          'credited with hearing; its absence means unknown, never silent. There is no `heard` ' +
          'flag. A field that was not delivered is `null` (or absent inside an entry) and named ' +
          'in `partial.missing`; an empty list is a real answer.',
        properties: {
          eyesId: { type: 'string', description: 'Stable for the same account, source, mode, range and grain.' },
          schemaVersion: { type: 'integer', description: 'A caller that sees a higher number than it knows must stop and say so.' },
          videoId: { type: 'string' },
          mode: { type: 'string', enum: ['range', 'overview'] },
          status: { type: 'string', enum: ['queued', 'running', 'done', 'failed'] },
          version: {
            type: 'string',
            description:
              'Cache key over the stored generation; also sent as `ETag`. Never derived from wall-clock time.',
          },
          createdAt: { type: 'string', nullable: true, format: 'date-time' },
          updatedAt: { type: 'string', nullable: true, format: 'date-time' },
          range: {
            type: 'object',
            nullable: true,
            properties: { start: { type: 'number' }, end: { type: 'number' } },
          },
          worker: {
            type: 'object',
            description: '`online` is true when any worker document is fresh. A `queued` request with `online: false` is waiting for the machine, not failed.',
            properties: {
              online: { type: 'boolean' },
              lastSeenAt: { type: 'string', nullable: true, format: 'date-time' },
            },
          },
          failure: {
            type: 'object',
            nullable: true,
            description:
              'Present when `status` is `failed`. `blocked_prohibited` and `blocked_recitation` are never merged. `over_cap_stopped` was started, stopped and billed. A reason this document does not list is a contract break; treat an unknown one as retryable.',
            properties: {
              reason: {
                type: 'string',
                enum: [
                  'video_unavailable',
                  'fetch_failed',
                  'blocked_prohibited',
                  'blocked_recitation',
                  'seats_unavailable',
                  'spend_held',
                  'over_cap_stopped',
                  'invalid_output',
                  'too_long_for_overview',
                  'range_beyond_video',
                  'timed_out',
                ],
              },
              message: { type: 'string' },
              retryable: { type: 'boolean' },
              windows: { type: 'array', items: { type: 'integer' } },
              paidOption: {
                type: 'object',
                description:
                  'On `seats_unavailable` only: what posting the same request with `allowPaid: true` and `maxCostUsd` at least `capUsd` would be admitted at. The real bill can differ from the estimate in either direction.',
                properties: {
                  estimatedCostUsd: { type: 'number' },
                  capUsd: { type: 'number' },
                  month: {
                    type: 'object',
                    properties: { spentUsd: { type: 'number' }, limitUsd: { type: 'number' } },
                  },
                  wouldPass: { type: 'boolean' },
                },
              },
            },
          },
          partial: {
            type: 'object',
            nullable: true,
            description: 'A `done` result missing a field it asked for. A missing field is absent, never an empty list.',
            properties: { missing: { type: 'array', items: { type: 'string' } }, reason: { type: 'string' } },
          },
          warnings: {
            type: 'array',
            description: 'Free to ignore; ignore codes you do not know. `spend_held_partway` and `seats_unavailable_partway` carry `windows`: the indexes of `windows[]` entries never asked.',
            items: {
              type: 'object',
              properties: { code: { type: 'string' }, message: { type: 'string' }, window: { type: 'integer' }, windows: { type: 'array', items: { type: 'integer' } } },
            },
          },
          windows: {
            type: 'array',
            description:
              'One entry per worker window: one for a subscription seat, up to ten (pieces of at most 30 s) for a paid 300 s range. Never assume the length. What answered it and what it cost, from the run’s own record. A `pending` entry on a `done` request is a piece never asked because the month limit stopped the paid route partway, or no seat answered it and paid was not allowed (see the `spend_held_partway` and `seats_unavailable_partway` warnings and `coverage.gaps`). `madeFrom.way` null is never read as `file`; an unsaid `saw` is never shown as visual.',
            items: {
              type: 'object',
              properties: {
                index: { type: 'integer' },
                start: { type: 'number' },
                end: { type: 'number' },
                status: { type: 'string', enum: ['done', 'failed', 'pending'] },
                route: { type: 'string', nullable: true, enum: ['subscription', 'paid'] },
                costUsd: { type: 'number', description: 'A floor when `billUncertain` is true.' },
                billUncertain: { type: 'boolean' },
                madeFrom: {
                  type: 'object',
                  properties: {
                    channel: { type: 'string', nullable: true, description: 'What answered: web, cli or api.' },
                    seat: { type: 'string', nullable: true },
                    way: { type: 'string', nullable: true, description: 'file or frames.' },
                    saw: { type: 'string', nullable: true },
                    fps: { type: 'number', nullable: true },
                    model: { type: 'string', nullable: true, description: 'The model the seat itself reported.' },
                    modelIsDefault: { type: 'boolean', nullable: true },
                    searched: { type: 'boolean', nullable: true, description: 'null is not false.' },
                    transcriptLines: { type: 'integer', nullable: true },
                    clip: {
                      type: 'object',
                      nullable: true,
                      properties: { startSeconds: { type: 'number' }, offsetExact: { type: 'boolean' } },
                    },
                  },
                },
                sound: {
                  type: 'object',
                  description: '`credit: none` means unknown, not silent.',
                  properties: {
                    credit: { type: 'string', enum: ['credited', 'caution', 'none'] },
                    basis: {
                      type: 'string',
                      enum: [
                        'seat_measured_hearing_file',
                        'paid_api_file',
                        'seat_published_unmeasured',
                        'frames',
                        'seat_not_credited',
                      ],
                    },
                  },
                },
              },
            },
          },
          cost: {
            type: 'object',
            description: 'Summed from the windows’ stored figures, never estimated. `usd: 0` means a seat answered and nobody was billed.',
            properties: {
              usd: { type: 'number' },
              paidUsd: { type: 'number' },
              windowsOnSubscription: { type: 'integer' },
              windowsPaid: { type: 'integer' },
            },
          },
          coverage: {
            type: 'object',
            nullable: true,
            description: 'Shot lists are not exhaustive at a window’s tail. A gap is reported, never filled.',
            properties: {
              complete: { type: 'boolean' },
              gaps: { type: 'array', items: { type: 'object', properties: { start: { type: 'number' }, end: { type: 'number' } } } },
              droppedEntries: { type: 'integer' },
            },
          },
          shots: {
            type: 'array',
            nullable: true,
            description:
              'Each shot: `i`, `start`, `end`, `visible`, `camera` ({size, angle, movement, transitionIn}, each a closed vocabulary or null; tolerate other values) and `movers[]` (per mover: `id`, then `doing`, `position`, `attention`, `manner`, `travel`, `speaking`, each a Judged `{text, certainty}`).',
            items: { type: 'object' },
          },
          movers: {
            type: 'array',
            nullable: true,
            description:
              '`id`, `kind` (person, animal, machine, object, group; tolerate others), `groupSize`, `label`, `look`, `firstSeen`, `manner` {energy, tempo, weight, hesitation, comicTiming}, `facing` (camera_relative only), and `identity` ({scope: this_request, acrossRequests: not_offered}): labels are not comparable between requests.',
            items: { type: 'object' },
          },
          events: {
            type: 'array',
            nullable: true,
            description: '`id`, `shot`, `mover`, `what`, `start`, `end`, and a required `time` ({basis, precisionSeconds}).',
            items: { type: 'object' },
          },
          onScreenText: {
            type: 'array',
            nullable: true,
            description: 'Exactly as it appears, original script; `start`, `end`, `time`.',
            items: { type: 'object' },
          },
          sound: {
            type: 'object',
            nullable: true,
            description:
              '`events` and `music`, each entry naming its `window`. Present only for windows whose `sound.credit` is credited or caution. Never counts of repeated sounds, never absence of faint noise. Speech is not here: it is the captions API.',
          },
          overview: {
            type: 'object',
            nullable: true,
            description:
              '`overview` mode only: `arc`, `parts[]`, `turns[]`, `ending`, `cast[]`, `heard` ({speech from vid2lang’s own transcript, music, sounds, credit}) and `time` (`precisionSeconds` is null: part boundaries are orientation).',
          },
        },
      },
      Captions: {
        type: 'object',
        properties: {
          videoId: { type: 'string' },
          lang: { type: 'string' },
          status: { type: 'string', enum: ['queued', 'running', 'done', 'failed'] },
          version: {
            type: 'string',
            nullable: true,
            description:
              'Cache key for a tour package. Covers every cue and the title and ' +
              'description in both languages, so it changes whenever what you receive ' +
              'changes — including a title translation landing later. Also sent as `ETag`. ' +
              'Never derived from wall-clock time.',
          },
          updatedAt: { type: 'string', nullable: true, format: 'date-time' },
          worker: {
            type: 'object',
            description:
              '`online` is true when any worker document is fresh. The documents are keyed ' +
              'by hostname and the hostname comes from DHCP, so one machine can appear ' +
              'under several names; a lookup of one name would report a healthy worker as ' +
              'offline.',
            properties: {
              online: { type: 'boolean' },
              lastSeenAt: { type: 'string', nullable: true, format: 'date-time' },
            },
          },
          failure: {
            type: 'object',
            nullable: true,
            properties: {
              reason: {
                type: 'string',
                enum: [
                  'video_unavailable',
                  'no_speech',
                  'too_long',
                  'transcription_failed',
                  'transcription_refused',
                ],
              },
              message: { type: 'string' },
              retryable: { type: 'boolean' },
            },
          },
          spokenLanguage: { type: 'string', nullable: true },
          needsTranslation: { type: 'boolean' },
          source: {
            type: 'string',
            nullable: true,
            description:
              'A verbatim source only. `bloomwinnow_audio` is a transcript a subscription ' +
              'seat wrote from the audio, with a capped paid Gemini Flash-Lite call only as a ' +
              'last resort. The `whisper_*` values appear only on reports made before ' +
              '2026-12-18, when transcription ran on a local model; treat every `whisper_*` ' +
              'value as the same kind of thing and do not branch on the size.',
            enum: [
              'youtube_manual',
              'youtube_auto',
              'whisper_large_v3',
              'whisper_medium',
              'whisper_small',
              'whisper_base',
              'whisper_tiny',
              'bloomwinnow_audio',
            ],
          },
          translation: {
            type: 'object',
            properties: {
              status: { type: 'string', enum: ['done', 'failed', 'not_needed'] },
              model: { type: 'string', nullable: true },
              machineTranslated: { type: 'boolean' },
            },
          },
          title: { $ref: '#/components/schemas/CaptionsText' },
          description: { $ref: '#/components/schemas/CaptionsText' },
          cues: {
            type: 'array',
            description: 'Present only when `status` is `done`.',
            items: {
              type: 'object',
              properties: {
                i: { type: 'integer', description: 'Segment index. Stable for a given `version`.' },
                start: { type: 'number' },
                end: { type: 'number' },
                original: { type: 'string' },
                translated: {
                  type: 'string',
                  nullable: true,
                  description:
                    'Null rather than the original when there is none, so a caller can tell ' +
                    'a translation apart from the words it was meant to translate.',
                },
              },
            },
          },
        },
      },
      CaptionsText: {
        type: 'object',
        properties: {
          original: { type: 'string', nullable: true },
          translated: { type: 'string', nullable: true },
        },
      },

      Error: {
        type: 'object',
        required: ['error'],
        properties: {
          error: {
            type: 'object',
            required: ['code', 'message'],
            properties: {
              code: {
                type: 'string',
                enum: [
                  'unauthenticated',
                  'forbidden',
                  'not_found',
                  'invalid_request',
                  'rate_limited',
                  'upstream_unavailable',
                  'internal',
                ],
                description:
                  'Branch on this, not on the message. The message is for a person and will ' +
                  'be reworded; the code is the contract. Every value listed here is one the ' +
                  'service can actually return — `over_budget` was listed for months and ' +
                  'nothing raised it, which is a branch a caller would have written and ' +
                  'never reached.',
              },
              message: { type: 'string' },
              retryAfterSeconds: { type: 'integer' },
            },
          },
        },
      },
      Job: {
        type: 'object',
        properties: {
          jobId: { type: 'string' },
          status: { type: 'string' },
          sourceType: { type: 'string' },
          engines: { type: 'array', items: { type: 'string' } },
          videoIds: { type: 'array', items: { type: 'string' } },
          counts: { type: 'object' },
          estimatedCostUsd: { type: 'object' },
          createdAt: { type: 'string', format: 'date-time', nullable: true },
          error: { type: 'string', nullable: true },
        },
      },
      Video: {
        type: 'object',
        properties: {
          videoId: { type: 'string' },
          title: { type: 'string' },
          channel: { type: 'string' },
          platform: { type: 'string', enum: ['youtube', 'facebook', 'upload'] },
          durationSeconds: { type: 'number' },
          url: { type: 'string', nullable: true },
          transcriptStatus: { type: 'string' },
          transcriptSource: { type: 'string', nullable: true },
          motion: { type: 'object', nullable: true },
          uploadMediaDeleted: {
            type: 'boolean',
            description:
              'Uploads only. True once retention has removed the media; the report remains, ' +
              'but the video cannot be re-analysed without uploading it again.',
          },
        },
      },
    },
  },
  security: [{ apiKey: [] }],
  paths: {
    '/jobs': {
      post: {
        summary: 'Create a job',
        description:
          'Each URL is expanded the way the New job page expands it — a channel or playlist ' +
          'becomes its videos — and one job is created for all of them.',
        requestBody: {
          required: true,
          content: {
            'application/json': {
              schema: {
                type: 'object',
                properties: {
                  urls: { type: 'array', items: { type: 'string' } },
                  searchQuery: { type: 'string' },
                  /**
                   * Taken from the type rather than written out, so the document cannot
                   * describe a smaller surface than the service accepts.
                   *
                   * It did, for one deploy: `free` shipped and the spec still said
                   * `['gemini','twelvelabs']`. That is the 402 in reverse — a value the
                   * service takes and the document never names — and it is the worse
                   * direction, because a caller generating a client from this would have
                   * rejected `free` as invalid before the request left their process.
                   *
                   * **`SELECTABLE_REPORT_KINDS`, not `ReportKind.options`.** The error runs the
                   * other way too: once the service began refusing a retired engine, a spec
                   * built from every kind advertised `twelvelabs` as acceptable and a caller
                   * who believed it got a refusal. Reading an old Twelve Labs report still
                   * works and is still documented under the report routes; only asking for a
                   * new one is gone.
                   */
                  engines: {
                    type: 'array',
                    items: { type: 'string', enum: SELECTABLE_REPORT_KINDS },
                  },
                  whisper: {
                    type: 'boolean',
                    description:
                      'Free jobs only: transcribe the audio instead of taking the ' +
                      'captions. The name is historical (it once selected a local Whisper ' +
                      'model); it now means "transcribe the audio". A subscription seat ' +
                      'transcribes it part by part, and a capped paid Gemini Flash-Lite call ' +
                      'is used only if every seat fails. Off by default: captions for a few ' +
                      'hundred videos take minutes, while transcribing the same set takes ' +
                      'hours of seat time. Ignored when anything paid was requested, ' +
                      'because a paid analysis gets the audio transcript regardless.',
                  },
                  uploads: {
                    type: 'array',
                    description: 'Items returned by POST /uploads/init, once the file is uploaded.',
                    items: { type: 'object' },
                  },
                },
              },
            },
          },
        },
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '201': { description: 'Created', content: { 'application/json': { schema: { $ref: '#/components/schemas/Job' } } } },
          '400': { description: 'Invalid request', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          /**
           * There is no 402 here, and there never was one.
           *
           * The document claimed it and nothing in the service raises `over_budget`: the
           * monthly cap is enforced at *dispatch*, where a run pauses with
           * `budget.overcap`, not at job creation. So a caller over their cap gets a 201 and
           * a job whose runs then hold — which is safe, and is not what the spec said.
           *
           * Removed rather than left aspirational. Making it real means checking the budget
           * before the job is written, which changes what both the API and the New job page
           * do with a submission that cannot run, and that is a decision rather than a
           * documentation fix.
           */
        },
      },
    },
    '/jobs/{jobId}': {
      get: {
        summary: 'One job',
        parameters: [{ name: 'jobId', in: 'path', required: true, schema: { type: 'string' } }],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'The job', content: { 'application/json': { schema: { $ref: '#/components/schemas/Job' } } } },
          '404': { description: 'No such job, or not yours', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/videos/{videoId}': {
      get: {
        summary: 'One video',
        parameters: [{ name: 'videoId', in: 'path', required: true, schema: { type: 'string' } }],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'The video', content: { 'application/json': { schema: { $ref: '#/components/schemas/Video' } } } },
          '404': { description: 'No such video', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/eyes': {
      post: {
        summary: 'Describe a video range, or a whole video, in text',
        description:
          'Starts a visual-description request and returns at once; poll `GET /eyes/{eyesId}` ' +
          'until `status` is `done` or `failed`. A window takes minutes. Idempotent: the same ' +
          'account, source, mode, range and grain is the same `eyesId`, and a repeat returns the ' +
          'existing state without starting or billing anything. A request on a subscription seat ' +
          'costs $0; a paid fallback happens only with `allowPaid: true` and counts against the ' +
          'shared monthly cap. Needs the `eyes:write` scope.',
        requestBody: {
          required: true,
          content: {
            'application/json': {
              schema: {
                type: 'object',
                properties: {
                  videoId: {
                    type: 'string',
                    description: 'An 11-character YouTube id, or the id of an uploaded video. Exactly one of `videoId` or `source`. A URL is not accepted.',
                  },
                  source: {
                    type: 'object',
                    description:
                      '`{ "upload": <item> }`, the `jobItem` `POST /uploads/init` returned, after the file is PUT. Described blind: no context is passed in. The file is deleted once the request is finished.',
                  },
                  mode: { type: 'string', enum: ['range', 'overview'], default: 'range' },
                  start: { type: 'number', description: 'Range only. Seconds on the video’s own timeline; rounded to 0.1.' },
                  end: { type: 'number', description: 'Range only. The span must be 2 to 300 seconds.' },
                  grain: {
                    type: 'string',
                    enum: ['shot', 'beat'],
                    default: 'shot',
                    description: 'Range only. At `beat`, entry order is the contract and entry times are not.',
                  },
                  allowPaid: {
                    type: 'boolean',
                    default: false,
                    description: 'When false only subscription seats are asked, and a window no seat can answer fails `seats_unavailable` rather than spending.',
                  },
                  maxCostUsd: {
                    type: 'number',
                    description: 'Only with `allowPaid`. A ceiling for this request, at most its cap (the sum of the caps of its paid pieces; a 400 names it). Each paid ask is admitted at the lesser of the cap of its piece and what this leaves. Not a hard bound on the bill.',
                  },
                  fresh: { type: 'boolean', default: false, description: 'Start a new attempt even over a finished result. It costs again.' },
                },
              },
            },
          },
        },
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'Existing state returned; nothing new started', content: { 'application/json': { schema: { $ref: '#/components/schemas/Eyes' } } } },
          '202': { description: 'Work started', content: { 'application/json': { schema: { $ref: '#/components/schemas/Eyes' } } } },
          '400': { description: 'Invalid request: a bad source, a span outside 2 to 300 seconds, a range past the end of the video', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '401': { description: 'Unauthenticated', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '429': { description: 'Rate limited, or the key already has 4 open requests', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '503': { description: 'YouTube metadata unavailable; retry with backoff', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/eyes/{eyesId}': {
      get: {
        summary: 'A visual-description request and its result',
        description:
          'Poll no faster than once every 10 seconds. A request that cannot be answered is a 200 ' +
          'with `status: "failed"` and a typed `failure`, not an HTTP error. Needs the ' +
          '`eyes:read` scope.',
        parameters: [
          { name: 'eyesId', in: 'path', required: true, schema: { type: 'string' } },
          {
            name: 'ifNoneMatch',
            in: 'query',
            schema: { type: 'string' },
            description:
              'The `version` from a previous response; answered 304 with no body when it is ' +
              'still current. Use this rather than the header through `your-project-id.web.app`: ' +
              'Hosting does not forward `If-None-Match` to a rewritten Function.',
          },
          {
            name: 'If-None-Match',
            in: 'header',
            schema: { type: 'string' },
            description: 'As above. Honoured on a direct call only.',
          },
        ],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'The request, queued, running, done or failed', content: { 'application/json': { schema: { $ref: '#/components/schemas/Eyes' } } } },
          '304': { description: 'Unchanged since the given version; no body' },
          '401': { description: 'Unauthenticated', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '404': { description: 'No such request, or not yours (the two are not distinguished)', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '429': { description: 'Rate limited', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/captions': {
      post: {
        summary: 'Make captions for a video',
        description:
          'Idempotent, with one exception: a video whose only transcript is not a record ' +
          'of the spoken words — today `gemini_nonverbatim` — counts as having none, so ' +
          'this starts real work and returns 202 rather than reporting it already done. ' +
          'The transcript only; there is no video analysis.',
        requestBody: {
          required: true,
          content: {
            'application/json': {
              schema: {
                type: 'object',
                required: ['videoId'],
                properties: {
                  videoId: { type: 'string', description: 'The 11-character YouTube id. A URL is not accepted.' },
                  lang: {
                    type: 'string',
                    description:
                      'Must equal the account\u2019s report language. vid2lang has no ' +
                      'per-request translation target, so this is a check that caller and ' +
                      'account agree rather than an instruction.',
                  },
                },
              },
            },
          },
        },
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'Existing state returned; nothing new started', content: { 'application/json': { schema: { $ref: '#/components/schemas/Captions' } } } },
          '202': { description: 'Work started', content: { 'application/json': { schema: { $ref: '#/components/schemas/Captions' } } } },
          '400': { description: 'Invalid request', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '401': { description: 'Unauthenticated', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '429': { description: 'Rate limited', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/videos/{videoId}/captions': {
      get: {
        summary: 'Captions and their status',
        description:
          'Cues are present only when `status` is `done`. A video whose only transcript is ' +
          'not a record of the spoken words is reported as 404, never as the paraphrase.',
        parameters: [
          { name: 'videoId', in: 'path', required: true, schema: { type: 'string' } },
          { name: 'lang', in: 'query', schema: { type: 'string' }, description: 'Must equal the account\u2019s report language.' },
          { name: 'start', in: 'query', schema: { type: 'number' }, description: 'Seconds on the video\u2019s own timeline. Cues overlapping the range are returned, with absolute times.' },
          { name: 'end', in: 'query', schema: { type: 'number' } },
          {
            name: 'ifNoneMatch',
            in: 'query',
            schema: { type: 'string' },
            description:
              'The `version` from a previous response; answered 304 with no body when it ' +
              'is still current. **Use this rather than the header when calling through ' +
              '`your-project-id.web.app`**: Firebase Hosting does not forward `If-None-Match` to ' +
              'a rewritten Function, so the header form is answered 200 every time. Send ' +
              'the `version` value as-is \u2014 `sha256:` needs no escaping in a query ' +
              'string. Accepts the same forms as the header, including a comma-separated ' +
              'list, a `W/` weak prefix and `*`; quotes are tolerated but must be ' +
              'percent-encoded if sent.',
          },
          {
            name: 'If-None-Match',
            in: 'header',
            schema: { type: 'string' },
            description:
              'The `version` from a previous response. Answered 304 when unchanged. Works ' +
              'on a direct call to the Function; dropped by Firebase Hosting, so prefer ' +
              'the `ifNoneMatch` query parameter.',
          },
        ],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'Captions or their status', content: { 'application/json': { schema: { $ref: '#/components/schemas/Captions' } } } },
          '304': { description: 'Unchanged since the given version; no body' },
          '400': { description: 'Invalid request', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '401': { description: 'Unauthenticated', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '404': { description: 'Never submitted, or holding only a non-verbatim transcript', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '429': { description: 'Rate limited', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/videos/{videoId}/report': {
      get: {
        summary: "A video's report",
        parameters: [
          { name: 'videoId', in: 'path', required: true, schema: { type: 'string' } },
          { name: 'engine', in: 'query', schema: { type: 'string', enum: ReportKind.options, default: 'gemini' } },
          {
            name: 'format',
            in: 'query',
            schema: { type: 'string', enum: ['md', 'json'], default: 'md' },
            description:
              '`md` returns the rendered Markdown, which is the artefact of record. `json` ' +
              'returns its front matter and sections, parsed back out of that same file so ' +
              'the two can never disagree.',
          },
        ],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'The report' },
          '404': { description: 'No report for that engine', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/reports': {
      get: {
        summary: 'Search reports',
        parameters: [
          { name: 'query', in: 'query', schema: { type: 'string' } },
          { name: 'channel', in: 'query', schema: { type: 'string' } },
          { name: 'engine', in: 'query', schema: { type: 'string' } },
          { name: 'page', in: 'query', schema: { type: 'integer', default: 1 } },
        ],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': {
            description:
              'A page of reports. Each carries `hasPdf`: whether a PDF twin of that report ' +
              'exists and is current for its run. The PDF itself is not served over this ' +
              'API — it is downloaded from the web app, or read from Cloud Storage with the ' +
              "project's credentials.",
          },
        },
      },
    },
    '/uploads/init': {
      post: {
        summary: 'Begin an upload',
        description:
          'Returns a resumable upload URL to PUT the file to, and the item to pass to ' +
          'POST /jobs, or as `source.upload` to POST /eyes, afterwards. Starting an upload ' +
          'spends nothing, so the route accepts a key holding `jobs:write` or `eyes:write` ' +
          '(either one; both are not needed).',
        requestBody: {
          required: true,
          content: {
            'application/json': {
              schema: {
                type: 'object',
                required: ['originalName', 'sizeBytes'],
                properties: {
                  originalName: { type: 'string' },
                  sizeBytes: { type: 'integer' },
                },
              },
            },
          },
        },
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '201': { description: 'Where to send the bytes' },
          '400': { description: 'Unsupported format or size', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/search': {
      get: {
        summary: 'Search captions across YouTube (Filmot)',
        description:
          'A passthrough. The response carries the provider quota, which is a thousand ' +
          'requests a month for the whole project.',
        parameters: [
          { name: 'query', in: 'query', required: true, schema: { type: 'string' } },
          { name: 'channelId', in: 'query', schema: { type: 'string' } },
          { name: 'language', in: 'query', schema: { type: 'string' } },
          { name: 'page', in: 'query', schema: { type: 'integer' } },
        ],
        responses: {
          '403': { description: 'The key is valid but lacks the scope this route needs', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
          '200': { description: 'Matches, with the quota' },
          '503': { description: 'The provider is unavailable', content: { 'application/json': { schema: { $ref: '#/components/schemas/Error' } } } },
        },
      },
    },
    '/openapi.json': {
      get: {
        summary: 'This document',
        description:
          'Carries an `ETag` over its own content, and takes the same conditional forms as ' +
          'the captions endpoint. Needs no key, which makes it the one request on this API ' +
          'that can be used to check what sits in front of us.',
        security: [],
        parameters: [
          {
            name: 'ifNoneMatch',
            in: 'query',
            schema: { type: 'string' },
            description:
              'The previous `ETag` value, without its quotes. Answered 304 with no body ' +
              'when the document has not changed. Use this through `your-project-id.web.app`; ' +
              'the `If-None-Match` header is dropped on the rewrite to the Function.',
          },
          {
            name: 'If-None-Match',
            in: 'header',
            schema: { type: 'string' },
            description: 'As above. Honoured on a direct call only.',
          },
        ],
        responses: {
          '200': { description: 'The OpenAPI description' },
          '304': { description: 'Unchanged since the given version; no body' },
        },
      },
    },
  },
} as const;
