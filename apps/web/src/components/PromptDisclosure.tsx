import {
  EYES_SYSTEM_INSTRUCTION,
  EYES_USER_TEMPLATE,
  GEMINI_AUDIO_ONLY_INSTRUCTION,
  GEMINI_MEDIA_RESOLUTION,
  GEMINI_SYSTEM_INSTRUCTION,
  GEMINI_USER_PROMPT,
  TRANSCRIBE_SYSTEM_INSTRUCTION,
  TWELVELABS_PROMPT,
  analysisJsonSchema,
  eyesJsonSchema,
  eyesOutputLanguageInstruction,
  isPaidKind,
  languageName,
  metadataInstruction,
  outputLanguageInstruction,
  transcribePrompt,
  transcribeSchema,
  translationSystemInstruction,
  type ReportKind,
} from '@vid2lang/shared';

/**
 * Everything that will be sent to a model when this job runs.
 *
 * The panel is worth having only if it cannot drift from what is actually sent, so every
 * string below is the same constant the caller uses — imported from `@vid2lang/shared`, never
 * retyped here and never mirrored into a JSON file for the UI. The Twelve Labs prompt and the
 * translation instruction lived in Python and were moved into that package to make this true;
 * the worker now reads them from the emitted contract. **A transparency panel a version
 * behind the real prompt is worse than no panel, because it is believed.**
 *
 * Two rules about what appears:
 *
 * **Resolved, not templated.** This answers "what will be sent", so `{language}` is filled in
 * with the actual report language. Where a value cannot be known until the job runs, the
 * condition is stated in words rather than a placeholder being shown.
 *
 * **Everything that could be sent appears, with its condition.** Some prompts depend on facts
 * not known at Run time — whether an upload has a picture, whether the transcript is already
 * in the reader's language. Omitting them for being uncertain would break the one property
 * that makes the panel worth reading: nothing that reaches a model is ever absent from it.
 */

export function PromptDisclosure({
  engines,
  reportLanguage,
  ownLibrary = false,
}: {
  engines: ReportKind[];
  reportLanguage: string;
  /** A visitor's library: everything goes to Gemini on their key, the transcript included. */
  ownLibrary?: boolean;
}) {
  const language = languageName(reportLanguage || 'en');
  const paid = engines.filter(isPaidKind);
  const gemini = engines.includes('gemini');
  const agentic = engines.includes('agentic');
  const twelvelabs = engines.includes('twelvelabs');
  /** An agentic report carries the same analysis the Gemini one does, so it sends that too. */
  const analysis = gemini || agentic;

  if (!engines.length) return null;

  return (
    <section className="prompts" aria-labelledby="prompts-heading">
      <h2 id="prompts-heading" data-public>What is sent to a model</h2>
      <p className="muted small">
        Every instruction this job can send, exactly as the code sends it. Read-only.
      </p>

      {ownLibrary ? (
        <p>All of it goes to Google, on your own Gemini key.</p>
      ) : !paid.length ? (
        /*
         * The honest version of "free costs nothing", and it is not the one that was asked
         * for. A free report is assembled without a model — and every job, free included,
         * queues a transcript task, and that task sends the transcript to Gemini to be
         * translated when it is not already in the reader's language. Saying "no model is
         * called" would have been the panel's first false statement, in the one place the
         * whole feature exists to be true.
         */
        <p>
          <strong>No model writes this report.</strong> A free report is assembled from the
          video&rsquo;s own metadata and its transcript. One thing below can still be sent: if
          the transcript is not already in {language}, it is translated.
        </p>
      ) : null}

      {analysis ? (
        <>
          <Prompt
            title="Gemini — system instruction"
            text={GEMINI_SYSTEM_INSTRUCTION}
            note={
              agentic
                ? 'The analysis half of a Gemini Agentic report: sent to gemini-3.8-flash with static processing.'
                : undefined
            }
          />
          <Prompt title="Gemini — analysis request" text={GEMINI_USER_PROMPT} />
          <Prompt
            title="Gemini — output language"
            text={outputLanguageInstruction(language)}
            note={`Resolved to your report language, ${language}.`}
          />
          {gemini ? (
            <Prompt
              title="Gemini — audio-only videos"
              text={GEMINI_AUDIO_ONLY_INSTRUCTION}
              note="Sent only for an uploaded file with no picture. Not knowable until the worker has the file."
            />
          ) : null}
          <p className="muted small">
            Media resolution: <code>{GEMINI_MEDIA_RESOLUTION}</code> — a parameter rather than
            a prompt, and the one the cost estimate depends on.
          </p>
        </>
      ) : null}

      {twelvelabs ? (
        <Prompt
          title="Twelve Labs — analysis request"
          text={TWELVELABS_PROMPT}
          note="The same request Gemini gets, plus a paragraph about working from a clip rather than the whole video."
        />
      ) : null}

      {agentic ? (
        <>
          <Prompt
            title="Gemini Agentic — eyes system instruction"
            text={`${EYES_SYSTEM_INSTRUCTION}\n\n${eyesOutputLanguageInstruction(language)}`}
            note={`Sent to gemini-4-neon with agentic processing. The output-language paragraph is resolved to ${language}.`}
          />
          <Prompt
            title="Gemini Agentic — eyes request"
            text={EYES_USER_TEMPLATE}
            note="Sent once per five-minute window. {start}, {end} and {duration} are replaced with that window's seconds; entries come back timestamped from the window's start and are offset onto the video's clock."
          />
          <p className="muted small">
            Two models: <code>gemini-3.8-flash</code> static for the analysis,{' '}
            <code>gemini-4-neon</code> agentic for the shot list.
          </p>
        </>
      ) : null}

      {ownLibrary ? (
        <>
          <Prompt
            title="Transcript — system instruction"
            text={TRANSCRIBE_SYSTEM_INSTRUCTION}
            note="Sent for every report: Gemini listens to the video and writes the words down."
          />
          <Prompt
            title="Transcript — request"
            text={transcribePrompt(0, 600, reportLanguage)}
            note="Sent once per ten minutes, with that part's seconds. A part whose answer comes back cut off is asked again in two halves."
          />
          <Prompt
            title="Title and description"
            text={metadataInstruction(reportLanguage)}
            note="Sent with the video's title and description, once per video and language."
          />
        </>
      ) : (
        <Prompt
          title="Transcript translation"
          text={translationSystemInstruction(language)}
          note={`Sent only when the transcript is not already in ${language}. This one runs for every job, including a free one.`}
        />
      )}

      {ownLibrary ? (
        <details className="prompt-schema">
          <summary>Response schema for the transcript</summary>
          <pre>{JSON.stringify(transcribeSchema(), null, 2)}</pre>
        </details>
      ) : null}

      {paid.length ? (
        /*
         * Collapsed, not omitted. It shapes the output more than the prose does, so leaving
         * it out would make the panel a half-truth — and expanding it by default would bury
         * every word above under three hundred lines of JSON.
         */
        <details className="prompt-schema">
          <summary>
            Response schema — the JSON shape the model is required to return
            {twelvelabs ? ' (Twelve Labs is sent this with unsupported keywords removed)' : ''}
            {agentic ? ' (two: the analysis, then the shot list)' : ''}
          </summary>
          <pre>{JSON.stringify(analysisJsonSchema(), null, 2)}</pre>
          {agentic ? (
            <>
              <p className="muted small">Eyes transcript — one entry per shot</p>
              <pre>{JSON.stringify(eyesJsonSchema(), null, 2)}</pre>
            </>
          ) : null}
        </details>
      ) : null}
    </section>
  );
}

function Prompt({ title, text, note }: { title: string; text: string; note?: string }) {
  return (
    <div className="prompt">
      <h3>{title}</h3>
      {note ? <p className="muted small">{note}</p> : null}
      {/* `pre` so the wrapping the model receives is the wrapping shown: these strings carry
          their own line breaks, and reflowing them would be showing a different prompt. */}
      <pre>{text}</pre>
    </div>
  );
}
