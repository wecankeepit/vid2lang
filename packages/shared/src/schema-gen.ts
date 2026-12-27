/**
 * Emit JSON Schema into `packages/shared/schema/` so the Python worker validates against the
 * same definitions the TypeScript side uses. The zod schemas in `src/types` are the single
 * source of truth; this file is the only place they cross the language boundary.
 *
 * Run with `pnpm --filter @vid2lang/shared schema`.
 */
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { z } from 'zod';
import {
  GEMINI_MEDIA_RESOLUTION,
  GEMINI_AUDIO_ONLY_INSTRUCTION,
  GEMINI_DISTINCTIVENESS_INSTRUCTION,
  GEMINI_OUTPUT_LANGUAGE_TEMPLATE,
  GEMINI_SYSTEM_INSTRUCTION,
  GEMINI_USER_PROMPT,
  TRANSLATION_SYSTEM_TEMPLATE,
  EYES_OUTPUT_LANGUAGE_TEMPLATE,
  EYES_SYSTEM_INSTRUCTION,
  EYES_USER_TEMPLATE,
  EYES_V1_BEAT_GRAIN,
  EYES_V1_KNOWN_MOVERS,
  EYES_V1_NO_TRANSCRIPT,
  EYES_V1_OVERVIEW_USER_TEMPLATE,
  EYES_V1_SOUND_USER_TEMPLATE,
  EYES_V1_SYSTEM_INSTRUCTION,
  EYES_V1_USER_TEMPLATE,
} from './prompt.js';
import { EYES_V1, EYES_V1_OVERVIEW, GCS, GEMINI } from './pricing.js';

import { AnalysisResult, AnalysisChunk, Chapter } from './types/analysis.js';
import { EyesResult } from './types/eyes.js';
import { EyesV1Overview, EyesV1Result, EyesV1Sound } from './types/eyesV1.js';
import { Report, ReportFrontMatter } from './types/report.js';
import { Transcript } from './types/transcript.js';
import { CaptionHit, ChannelHit } from './providers/filmot.js';

const here = dirname(fileURLToPath(import.meta.url));
const outDir = join(here, '..', 'schema');

const targets: [string, z.ZodType, string][] = [
  ['analysis', AnalysisResult, 'What both arms return; the prompt contract for every engine'],
  ['analysis-chunk', AnalysisChunk, 'One chunk of a video too long to analyze in a single pass'],
  ['chapter', Chapter, 'A single chapter entry'],
  ['report', Report, 'Everything the renderer needs to write one Markdown report'],
  ['report-front-matter', ReportFrontMatter, 'YAML front matter of a rendered report'],
  ['transcript', Transcript, 'The primary transcript: captions or the audio route, never the engine'],
  ['eyes', EyesResult, 'The eyes transcript: a continuous record of what the camera saw'],
  ['eyes-v1', EyesV1Result, 'eyes.v1: one range window, picture only (step D). The model\'s answer, not the API\'s document'],
  ['eyes-v1-overview', EyesV1Overview, 'eyes.v1 overview: one ask over a whole video, picture only'],
  ['eyes-v1-sound', EyesV1Sound, 'eyes.v1 sound: asked on its own, only of a route measured to hear'],
  ['caption-hit', CaptionHit, 'One normalized caption search result'],
  ['channel-hit', ChannelHit, 'One normalized channel search result'],
];

mkdirSync(outDir, { recursive: true });

/**
 * The prompt travels with the schemas, for the same reason they do: the Python worker runs
 * Arm A-prime against the same model as Arm A, and a prompt retyped on the other side of a
 * language boundary is a prompt that drifts.
 */
{
  const path = join(outDir, 'pricing.json');
  writeFileSync(
    path,
    JSON.stringify(
      {
        $id: 'https://vid2lang.local/schema/pricing.json',
        title: 'pricing',
        description: "Gemini's cost model, shared by Arm A and Arm A-prime",
        gemini: {
          model: GEMINI.model,
          videoTokensPerSecond: GEMINI.videoTokensPerSecond,
          audioTokensPerSecond: GEMINI.audioTokensPerSecond,
          promptTokens: GEMINI.promptTokens,
          usdPerMillionInput: GEMINI.usdPerMillionInput.current,
          usdPerMillionOutput: GEMINI.usdPerMillionOutput.current,
          assumedOutputTokens: GEMINI.assumedOutputTokens,
        },
        //: Not Gemini's, but priced in the same decision: the worker weighs a seat's saving
        //: against what it costs to let the gateway read the file out of our bucket.
        gcs: {
          usdPerGigabyteEgress: GCS.usdPerGigabyteEgress,
        },
        //: The paid eyes.v1 range, priced by the piece (see `EYES_V1` in pricing.ts).
        eyesV1: {
          paidPieceSeconds: EYES_V1.paidPieceSeconds,
          fixedUsd: EYES_V1.fixedUsd,
          usdPerSecond: EYES_V1.usdPerSecond,
          pieceCapUsd: EYES_V1.pieceCapUsd,
          fps: EYES_V1.fps,
          overview: {
            fixedUsd: EYES_V1_OVERVIEW.fixedUsd,
            outputUsd: EYES_V1_OVERVIEW.outputUsd,
            usdPerSecond: EYES_V1_OVERVIEW.usdPerSecond,
            capFactor: EYES_V1_OVERVIEW.capFactor,
          },
        },
      },
      null,
      2,
    ) + '\n',
  );
  console.log(`wrote ${path}`);
}

{
  const path = join(outDir, 'prompt.json');
  writeFileSync(
    path,
    JSON.stringify(
      {
        $id: 'https://vid2lang.local/schema/prompt.json',
        title: 'prompt',
        description:
          'Every prompt this project sends to a model. Read by the worker and by the New ' +
          'job page, so neither holds a copy that can fall behind.',
        system: GEMINI_SYSTEM_INSTRUCTION,
        user: GEMINI_USER_PROMPT,
        // A template, not a finished string: the language is a per-user setting, so both
        // arms substitute into this rather than each composing their own wording.
        outputLanguage: GEMINI_OUTPUT_LANGUAGE_TEMPLATE,
        audioOnly: GEMINI_AUDIO_ONLY_INSTRUCTION,
        // Appended only on the single retry after a recitation block. Emitted because
        // this file claims to hold every prompt sent to a model, and a prompt that
        // only some runs receive is still one this project sends.
        distinctiveness: GEMINI_DISTINCTIVENESS_INSTRUCTION,
        mediaResolution: GEMINI_MEDIA_RESOLUTION,
        // The translator, which used to live only in Python. Emitted here for the same reason
        // the Gemini prompt is: a prompt retyped on the other side of a language boundary is
        // a prompt that drifts.
        //
        // Arm B's prompt stood beside it until 2026-12-17. It is emitted no longer: the
        // worker was the file's only reader and its Twelve Labs code is gone, so the entry
        // was text nothing could send. `TWELVELABS_PROMPT` itself stays — the disclosure
        // panel still shows it for a report that engine wrote, and that is a different
        // question from what the worker can run.
        translationSystem: TRANSLATION_SYSTEM_TEMPLATE,
        // The eyes transcript's wording, with its window as a template rather than a finished
        // string: the same reason the language paragraph is one, and the reason the worker can
        // run this prompt without holding a copy of it.
        eyesSystem: EYES_SYSTEM_INSTRUCTION,
        eyesUser: EYES_USER_TEMPLATE,
        eyesOutputLanguage: EYES_OUTPUT_LANGUAGE_TEMPLATE,
        // `eyes.v1` (step D): a new set of keys, never an edit of the three above, which every
        // stored report was made with and the report path still reads.
        eyesV1System: EYES_V1_SYSTEM_INSTRUCTION,
        eyesV1User: EYES_V1_USER_TEMPLATE,
        eyesV1NoTranscript: EYES_V1_NO_TRANSCRIPT,
        eyesV1KnownMovers: EYES_V1_KNOWN_MOVERS,
        eyesV1BeatGrain: EYES_V1_BEAT_GRAIN,
        eyesV1OverviewUser: EYES_V1_OVERVIEW_USER_TEMPLATE,
        eyesV1SoundUser: EYES_V1_SOUND_USER_TEMPLATE,
      },
      null,
      2,
    ) + '\n',
  );
  console.log(`wrote ${path}`);
}

for (const [name, schema, description] of targets) {
  const json = z.toJSONSchema(schema, { target: 'draft-2020-12', io: 'output' }) as Record<
    string,
    unknown
  >;
  json.$id = `https://vid2lang.local/schema/${name}.schema.json`;
  json.title = name;
  json.description = description;
  const path = join(outDir, `${name}.schema.json`);
  writeFileSync(path, JSON.stringify(json, null, 2) + '\n');
  console.log(`wrote ${path}`);
}
