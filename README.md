# vid2lang

**Source snapshot**: a point-in-time copy of the working vid2lang codebase with
secrets and project-specific identifiers removed.

vid2lang turns YouTube video into compact, portable language. It **finds** videos by
searching what is said in them, and it **reports** on a video, channel or playlist. A
report is one Markdown file per video: a full transcript with timestamps, plus a
description of what is on screen (setting, shots, pacing, on-screen text, chapters).
The media is thrown away; the reports are what is kept.

This is not a maintained open-source project. There is no issue tracker, no PR
workflow, and no guarantee of updates.

## How it works

- **Gemini watches the video.** It is given the public YouTube address, so nothing is
  downloaded. If it will not take a video, a worker on your own computer downloads the
  file and asks the same model the same question.
- **Transcripts are checked, not trusted.** A manual caption track is used if it holds
  up against several tests; otherwise the audio is transcribed; automatic captions come
  last. The report says which was used and why.
- **Other languages get an English translation** beneath the original, line by line.
- **You can upload your own** video or audio files instead of an address.
- **Spending is capped** by month. A job that would go over the cap waits; it does not
  run and it does not fail.
- **Two reports can be compared** side by side, and shared by a link that you can stop.
- **Other programs can use it** through an HTTP API (`docs/openapi.json`) and an MCP
  server (`tools/mcp/server.py`).

## What is in the repo

- **apps/web/**: the web app (Vite, React, TypeScript).
- **functions/**: Firebase Cloud Functions: jobs, Gemini calls, sharing, limits, the API.
- **packages/shared/**: types, schemas, prices, the prompt, and the report writer.
- **worker/**: the Python program that runs on your own computer: downloads, transcripts, PDFs.
- **aligner/**: an optional Cloud Run job that finds the exact time of each spoken word.

Some comments point to planning notes (`docs/PLAN.md` and others) that are not in this
snapshot. Two kinds of tests are left out as well: those that contain real transcripts, and
those that need the Firebase emulators.

## AI access

Two keys do the work, and both are your own.

- **Gemini**, called directly with the key of whoever runs the site, makes the reports.
- **OpenRouter**, with each user's own key connected on the Settings page, transcribes audio
  and answers the API's requests to describe part of a video. It can translate too, and each
  user sets a monthly limit.

## Run your own

You need Node.js 22, pnpm, Python 3.12, ffmpeg, and a Firebase project on the Blaze plan
with Authentication upgraded to Identity Platform.

1. Put your project's name in `.firebaserc`, and replace `your-project-id` across the repo.
2. Copy `apps/web/.env.example` to `apps/web/.env.production` and fill it in, with
   `VITE_USE_EMULATORS=false`.
3. Copy `functions/.env.example` to `functions/.env.<your-project-id>` and list who may sign in.
4. Set the function secrets `GEMINI_API_KEY`, `YOUTUBE_API_KEY` and `FILMOT_RAPIDAPI_KEY` with
   `pnpm exec firebase functions:secrets:set`. All three must exist for a deploy.
5. `pnpm install`, `pnpm build`, `pnpm exec firebase deploy`.
6. For the worker, follow `worker/README.md`.

To try the web app and functions on your own computer first, run `pnpm emulators` (needs Java 21).

## Tests

    pnpm typecheck
    pnpm test
    cd worker && python -m pytest

## A note on YouTube's terms

Downloading YouTube media, even for personal analysis, sits in a grey area of YouTube's
Terms of Service. This was built for a handful of people, and it deletes media after use.
