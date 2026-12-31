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
- **box/**: the prompt box at the foot of the page, a function of its own that binds none of the site's keys. It is optional:
  `box/.env.example` names its settings. It is told only the page's fixed words, never your videos, reports, searches or keys.
- **annotations.json**, **apps/web/story.parts.json**: how the app came to be, shown behind small question marks, and where each mark stands.

Some comments point to planning notes (`docs/PLAN.md` and others) that are not in this
snapshot. Two kinds of tests are left out as well: those that contain real transcripts, and
those that need the Firebase emulators.

## AI access

You choose what does the work. All of it is your own.

- **Gemini**, called directly with the key of whoever runs the site, makes the reports.
- **OpenRouter**, with each user's own key connected on the Settings page, transcribes audio
  and answers the API's requests to describe part of a video. It can translate too, and each
  user sets a monthly limit.
- **[bloomwinnow](https://github.com/wecankeepit/bloomwinnow)** asks the AI plans you already
  pay for (ChatGPT, Gemini, Claude and others), signed in on a computer you own, so an answer
  costs nothing beyond the plan. vid2lang can use it for whole reports, translations and
  transcripts. **It needs one more program on that computer,
  [onebrowser](https://github.com/wecankeepit/onebrowser).** This part is off unless you turn it on.

### Turning bloomwinnow on

1. In [bloomwinnow](https://bloomwinnow.web.app), or your own copy of it, sign in, pair your
   computer (with onebrowser running on it) in the settings and make an API key there. For your own copy, put its address in
   place of `bloomwinnow.web.app` (`grep -rn "bloomwinnow.web.app" .` finds it).
2. Give vid2lang the key twice: as the function secret `BLOOMWINNOW_KEY`, and as a line in the
   worker's `~/.config/vid2lang/secrets.env`.
3. In Firestore, make the document `config/bloomwinnow` with the switches you want, each `true`:
   `text` (translations and other text), `video` and `videoSub` together (watching videos on
   your plans). Transcripts need no switch, only the worker's key. Without `videoSub`, `video` pays for each video with a Google key you keep in
   bloomwinnow.
4. When none of your plans can transcribe a recording, bloomwinnow makes a paid Gemini call
   on that same Google key, if there is one, under a limit. Set `transcriptPaid` to `false` in the same document to rule that out.

## Run your own

You need Node.js 22, pnpm, Python 3.12, ffmpeg, and a Firebase project on the Blaze plan
with Authentication upgraded to Identity Platform.

1. Put your project's name in `.firebaserc`, and replace `your-project-id` across the repo.
2. Copy `apps/web/.env.example` to `apps/web/.env.production` and fill it in, with
   `VITE_USE_EMULATORS=false`.
3. Copy `functions/.env.example` to `functions/.env.<your-project-id>` and list who may sign in.
4. Set the function secrets `GEMINI_API_KEY`, `YOUTUBE_API_KEY`, `FILMOT_RAPIDAPI_KEY` and
   `BLOOMWINNOW_KEY` with `pnpm exec firebase functions:secrets:set`. All four must exist for a
   deploy; without bloomwinnow, store the word `none` as the last one.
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
