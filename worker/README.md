# vid2lang worker

The local daemon. A browser cannot run yt-dlp or write to disk, and YouTube blocks media
and caption downloads from datacenter IPs, so everything heavy happens on your own machine:
caption and audio downloads, audio transcription (asked of bloomwinnow), Twelve Labs analysis (Arm B), rendering,
and the local mirror of the report corpus.

The web app never talks to this process directly. Firestore is both the queue and the status
channel, which is what lets the UI work from any device while the Mac does the work.

## Requirements

- Python 3.12 or newer (3.14 is what this was set up against)
- `ffmpeg` on `PATH`, for chunking files past Twelve Labs' 2 h / 2 GB per-file limit
- A service-account key for the `vid2lang` Firebase project

## Install

```bash
cd worker
uv venv --python 3.14 .venv
VIRTUAL_ENV=.venv uv pip install -e ".[dev]"
```

The heavy dependencies are optional extras so the scaffold installs anywhere; add them when
the phase that needs them lands.

| Extra | Brings | Needed from |
|---|---|---|
| `firestore` | `google-cloud-firestore`, `google-auth` | Phase 4 (the queue) |
| `transcript` | `yt-dlp` | Phase 4 (the transcript floor) |
| `twelvelabs` | `twelvelabs` | Phase 5 (Arm B) |
| `pdf` | `weasyprint`, `markdown-it-py` | Phase 10 (the PDF twin) |

Google Drive sync needs no extra: it speaks the REST API over `urllib`, and its credential
comes from the `gog` CLI that already holds one broad token for this account. See
`src/vid2lang_worker/google_auth.py` — the short version is that the stored token carries
Gmail, Contacts and Calendar as well as Drive, and this worker narrows it on every refresh so
the access token it holds is rejected at Gmail rather than merely unused there.

`pdf` also needs three Homebrew libraries that WeasyPrint links against:

```bash
brew install pango cairo harfbuzz
```

The PDF is made here rather than in a Cloud Function because of fonts, not architecture.
This corpus is Mandarin, Japanese, Korean, Arabic and Spanish as well as English; a Cloud
Functions container ships none of those faces, and a PDF made there would be a page of tofu
boxes that passed every structural check. macOS has the faces and fontconfig finds them.
`vid2lang-worker doctor` prints `pdf twins ready` when this is all in place, and the
`brew install` when it is not.

## Configuration

Nothing is read from the repository. Configuration lives in `~/.config/vid2lang/`
(mode 700), and every value can be overridden by an environment variable, so a launchd plist
or a Task Scheduler action can pin something without editing shared config. **Environment
wins over the file.**

The service-account key is expected at `~/.config/vid2lang/service-account.json`
(mode 600). The worker looks for it in this order:

1. `VID2LANG_SERVICE_ACCOUNT`
2. `GOOGLE_APPLICATION_CREDENTIALS`
3. `~/.config/vid2lang/service-account.json`

### `~/.config/vid2lang/secrets.env`

A plain `KEY=value` file. Blank lines and `#` comments are ignored; one layer of surrounding
quotes is stripped. Nothing is shell-expanded, so a value never runs code.

```sh
# Firebase / Google Cloud
VID2LANG_SERVICE_ACCOUNT=/Users/you/.config/vid2lang/service-account.json
VID2LANG_PROJECT_ID=your-project-id

# Arm B
TWELVELABS_API_KEY=                    # required for twelvelabs_analyze tasks
GEMINI_API_KEY=                        # required for gemini_file_analyze (Arm A-prime)
BLOOMWINNOW_KEY=                       # optional; the README at the top of the repo says what it does

# Optional caption search adapter, currently blocked by Filmot's Cloudflare protection.
# Read by scripts/test_parsebot.sh, not by the worker.
PARSEBOT_API_KEY=

# Behaviour
VID2LANG_REPORT_MIRROR=~/vid2lang/reports   # local copy of every report
VID2LANG_WORKER_ID=                          # defaults to <hostname>-<pid>
VID2LANG_POLL_SECONDS=5
VID2LANG_HEARTBEAT_SECONDS=30
VID2LANG_LOG_LEVEL=INFO
VID2LANG_COOKIES_FROM_BROWSER=         # e.g. chrome; only for age-gated videos, off by default
```

The Filmot key is **not** here: caption search runs in a Cloud Function and reads it from
Secret Manager. `GEMINI_API_KEY` *is* here, because the worker runs Arm A-prime — the same
Gemini analysis over a file it downloaded, for videos Gemini will not fetch by URL.

API keys are the one setting where the secrets file beats the environment. This machine
exports a personal `GEMINI_API_KEY` belonging to a different billing account, and the
ordinary precedence would have spent that account's money on this project's runs with a bill
in the wrong place as the only symptom. Resolution order for a key is
`VID2LANG_<NAME>` → the secrets file → plain `<NAME>`.

## A risk worth knowing about

**No model runs on this machine.** Transcription is asked of a subscription seat through
bloomwinnow (`audio_transcript.py`), with a capped paid call last; there is no local
transcriber and no fallback to one. A test fails if any worker module imports a local
inference library (faster-whisper, ctranslate2, torch, onnxruntime, silero).

**A transcript from a video with no caption track is only as trustworthy as the rule-based
filter.** Where the platform serves automatic captions, `audio_agreement` compares the two. Where
it does not — Facebook, and any YouTube video without an ASR track — there is nothing to compare
against, and the protection is the text rules in `transcript.py` (a broken clock, a loop, a run
of three identical segments). Old reports keep their `whisper_*` source names and their stored
`speechCoverage` / `repairedWindows` blocks; nothing writes those any more.

## Running

```bash
.venv/bin/vid2lang-worker doctor   # what is configured, what is missing
.venv/bin/vid2lang-worker run      # poll the queue until stopped
```

On startup `run` prints every task waiting before it claims any of them, and holds two kinds
back: anything queued more than six hours ago, and `twelvelabs_analyze` tasks. Both cost
money and both are more often forgotten than wanted — a stale retry from an old batch was
claimed four seconds after a restart once and had begun a 264 MB download before anyone
noticed. `--drain` takes them deliberately:

```bash
.venv/bin/vid2lang-worker run --drain
```

Neither rule deletes anything: a held-back task stays pending and keeps appearing in the
summary until someone decides.

`doctor` never fails; it reports. `run` with no credentials says what is missing and exits 0,
so a fresh checkout is easy to install before the project has secrets. Both `SIGINT` and
`SIGTERM` stop the loop after the current task rather than abandoning a claim.

### Two at a time

One `run` process now works on two tasks at once. The number is the `whisperConcurrency`
setting (a public name from when transcription ran here; it now bounds any two tasks), read once at startup — changing it takes a restart, so that parallelism cannot drift
while tasks are in flight.

Two is measured, not reasoned. Reasoning from core counts said one: a single Whisper
transcription already showed 508% CPU on this Mac, which looks like saturation. It is not.
Two running together reached 839% total and did 175 minutes of audio in 103 minutes against
164 serially — **1.59×**.

That 1.59× is the best case, not the number to expect. It was measured on two videos of
nearly equal length, both long enough to be CPU-bound throughout, which is the one shape that
keeps both workers busy from start to finish. **1.25–1.57× is the range to plan against** on a
mixed queue: when one video finishes early the pool runs half-idle until the next is claimed,
and a queue of short videos spends more of its time in downloads and API calls, where the
second worker has less to overlap with. That range is a projection carried from the plan, not
a second measurement — see docs/CALIBRATION.md.

This is hardware-specific. On a machine with fewer performance cores, or one where Whisper
runs on CPU rather than Metal, the same setting can make both transcriptions slower than one
alone. `1` restores serial behaviour and is a real choice, not a fallback. Values above 2 are
untested here.

Whisper is the reason for the ceiling, but the pool is not Whisper-only: any two tasks may run
together, so a transcription and a Gemini file upload overlap happily.

### Uploaded files

A video that came off someone's disk arrives as `platform: upload` with its media already in
the bucket, so nothing here calls yt-dlp for it. `media.py` is the seam: the analysis task,
the transcript task and the motion classifier each ask it for a local file and get one, and
everything downstream is unchanged.

What only the file can answer, ffprobe answers — duration, dimensions, whether there is a
picture at all. Duration matters most: the cost estimate, the chunk plan and the budget check
all rest on it, and a run priced from a duration of zero would pass any cap.

An audio-only upload skips motion classification and is treated as a still, because it is
one. It also gets no thumbnail, and that is not a failure worth logging as one.

Uploads are mirrored under `Uploads/` like any other channel. Their reports carry no deep
links: an uploaded file has no page to link into, so timestamps render as plain times rather
than as links to nowhere.

### The English translation

After the final transcript is produced — never the interim one, which the audio transcript is
about to replace — a transcript whose language is not English is translated by Gemini, text only, and
the translation is stored with it. A missing `GEMINI_API_KEY`, a failed call, or a language
the transcriber could not determine all mean no translation section, never a failed
transcript: the transcript is the deliverable and it is already correct.

Lines are sent in numbered batches and come back numbered. Anything that answers with an
index that was not asked for, or with one already seen, is dropped — a model that returns 59
lines for 60 would otherwise put every later line under the wrong timestamp, and the result
would read perfectly well while being wrong about who said what and when.

Transcripts past 300,000 characters (roughly six hours of speech) are not translated
automatically; the report says so rather than the cost quietly happening.

### Measuring whether a video moves

`motion.py` samples twelve three-second windows spread across a video and reports two
numbers: how different consecutive frames are half a second apart, and how different the
first frames of consecutive windows are minutes apart. It classifies `still`, `slides`, or
`video`.

Two numbers rather than one, because one put five conference talks below a podcast that is
genuinely a single JPEG — a slide deck with a webcam inset does not move at any instant and
is a completely different picture a minute later. The thresholds are measured, not chosen;
the gaps they sit in are in docs/CALIBRATION.md and a test fails if a future measurement
narrows either.

Sampling is over range requests against the smallest available stream, so classifying a
two-hour video costs a few megabytes and about twenty seconds rather than a download.

    .venv/bin/python scripts/measure_motion.py targets.json out.json

### `vid2lang api`

A thin wrapper over the HTTPS API, reading `VID2LANG_API_KEY` from `secrets.env`. Thin on
purpose: every subcommand is one request, so the README can show a line and the reader can
see which endpoint it hits.

```bash
.venv/bin/vid2lang-worker api process "https://www.youtube.com/watch?v=VIDEO_ID"
.venv/bin/vid2lang-worker api reports --query evaluation
.venv/bin/vid2lang-worker api report VIDEO_ID --format json
```

`process` is the two-step a person actually wants — create the job, wait for it, print the
report — rather than a new operation. A rate limit is waited out rather than retried
immediately, because a client that ignores `retryAfterSeconds` is a client that gets rate
limited again a second later.

## Task types

The worker claims from `tasks/` in a transaction, so two workers racing for one document
means one retries. A claimed task heartbeats while it runs; a stale heartbeat releases the
task back to `pending`, which is how a crashed worker's work gets picked up.

| Type | Does | Status |
|---|---|---|
| `transcript` | Captions via yt-dlp (manual → auto), the audio route (bloomwinnow) when there are none | done |
| `twelvelabs_analyze` | Download, chunk, upload, Pegasus, publish the analysis | done |
| `filmot_corpus` | Pull a channel's captions into the local search index | not built |

The worker claims only task types it has a handler for. A `filmot_corpus` task would sit in
the queue rather than being claimed and failed.

### Arm B, and what it will not take

`twelvelabs_analyze` downloads the best mp4 at or below 1080p, cuts it with ffmpeg only if the
file is past Twelve Labs' 2 h / 2 GB per-file ceiling, uploads each piece as an asset, and
asks Pegasus for JSON against `analysis.schema.json`. Both copies of the media are deleted
afterwards — the local file and the remote asset — because the analysis is the durable thing.

Two constraints are the service's, not ours, and both come back as `unsupported_media` so the
UI can offer the other arm rather than a retry:

- **Resolution floor.** Below 360×360 is refused. "Me at the zoo" is 320×240 and cannot be
  analysed by this arm at all.
- **Schema subset.** Pegasus rejects `minLength`, `pattern`, `additionalProperties`, and any
  nullable union — `type: ["string", "null"]` or an `anyOf` with a null branch — with
  "requested response schema uses a constraint the model does not support". The schema is
  narrowed on the way out by `sanitize_schema` and the full one is still enforced on the way
  back in by `validate_analysis`, so the constraints keep doing their job where they can.

## Cross-platform

Windows support is a stated nice-to-have, so there are no macOS-only dependencies:
`pathlib` throughout, no shell pipes, and `platform.node()` rather than `os.uname()`. The
launchd plist and the Task Scheduler walkthrough land with Phase 4.

## Rendering

**The worker does not render.** `packages/shared` renders every report, whichever arm
produced the analysis; the worker publishes artifacts — the transcript, and Arm B's analysis
— and a Cloud Function turns them into Markdown.

That is a deliberate departure from PLAN.md §4, which had the worker render. The plan already
worried that two renderers would be "held together by the JSON Schema rather than by
discipline"; not writing the second one removes the problem instead of managing it, and it is
also what makes the compare view a comparison of engines rather than of renderers.

What crosses the language boundary is the schema, so `render.py` validates against it
(`validate_analysis`) before anything is stored. A change to any report section belongs in the
zod schema first, followed by `pnpm --filter @vid2lang/shared schema`.
