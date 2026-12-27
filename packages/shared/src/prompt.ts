/**
 * The Gemini analysis prompt, in one place because two arms send it.
 *
 * Arm A hands Gemini a YouTube URL from a Cloud Function; Arm A-prime hands the same model an
 * uploaded file from the local worker, in Python. The whole point of A-prime is that the
 * report is the same report — a video that could not be fetched by URL should not also get a
 * differently-worded analysis — so the prompt is emitted to `schema/prompt.json` alongside
 * the JSON Schemas and read by the worker rather than retyped there.
 *
 * If you change this, both arms change together and every report written before the change
 * was written against different words. That is the intended coupling.
 */
export const GEMINI_SYSTEM_INSTRUCTION = `You are producing a structured report about a video for a
personal research archive. Describe what is actually there. Do not speculate about what is
off-screen, and do not pad a section to fill it — if a video has no on-screen text, return an
empty list rather than inventing one.

Timestamps must be MM:SS (or HH:MM:SS past an hour) measured from the start of the clip you
were given. Chapters must cover the whole clip in order, with no gaps and no overlaps.`;

/**
 * The output language, stated rather than assumed.
 *
 * Every report so far came back in English because the prompt is written in English, which
 * works until it doesn't: the model is free to answer a Mandarin podcast in Mandarin, and
 * nothing in the prompt said otherwise. Saying it explicitly costs a sentence and removes a
 * behaviour we were relying on without having asked for.
 *
 * On-screen text is the exception, and the reason is that it is *evidence*. A slide saying
 * 「評価プロトコル」 is a fact about the frame; replacing it with "Evaluation protocol" would
 * make the report disagree with the video for anyone who looks. So it stays verbatim, with
 * the translation alongside where the two differ.
 */
export const GEMINI_OUTPUT_LANGUAGE_TEMPLATE = `Write the report in {language}. Every field is
prose for a reader of {language}: summary, topics, visual description, style, and chapter
titles and gists.

Two exceptions, both because the text is evidence rather than description:

- visual_description.on_screen_text: transcribe text exactly as it appears on screen, in its
  original script and wording. Where that is not {language}, follow it with a translation in
  square brackets — for example: 評価プロトコル [Evaluation protocol].
- engine_transcript: transcribe the speech in the language it is spoken in. Do not translate it.

language_spoken remains the BCP-47 code for the language actually spoken in the video, which
is a fact about the video and not affected by the language of this report.`;

/**
 * What to say when the file has no picture at all.
 *
 * Found by reading a report: an audio-only upload came back describing "a static black
 * background with minimal white text", a shot type of `slide_or_graphic`, and a setting of
 * "digital graphics environment". None of it existed — the file has one audio stream and no
 * video stream. Asked to fill a visual description, the model filled it.
 *
 * Saying so is the fix, not post-processing the answer: a model told there is no picture
 * returns empty visual fields, and a report that says "no picture" is true, while one whose
 * visual section was stripped after the fact is silently missing a section.
 */
/**
 * Appended on the one retry after a recitation block, and nowhere else.
 *
 * Google's troubleshooting guidance for recitation, verbatim: "try to make prompt / context
 * as unique as possible and use a higher temperature." **Only the first half of that is
 * implemented**, and the reason is recorded here rather than in a commit message: this
 * project calls `interactions.create`, and that endpoint rejects a temperature outright —
 * `400 Unknown parameter 'temperature'`, measured against the live API on 2026-10-09, with
 * an unknown-field probe returning the same 400 to confirm it validates rather than ignores.
 * Reaching temperature would mean moving the retry to `models.generateContent`, a different
 * request and response shape from the one every report has been produced by. That is a
 * larger change than this fallback, and a retry that succeeds through an untested second
 * code path is a worse outcome than one that stays blocked.
 *
 * It lives in `prompt.ts` with the rest of the contract because the transparency panel reads
 * from here, so a reader can see the exact extra words their retried report was asked for.
 */
export const GEMINI_DISTINCTIVENESS_INSTRUCTION = `Write the analysis in your own words
throughout. Do not quote the narration, lyrics, or any on-screen text at length: summarise
what is said and describe what is shown. Where a specific phrase genuinely matters, quote at
most a few words of it and attribute it.

Describe this video as the particular thing it is, rather than as an instance of its genre,
and prefer concrete detail from the clip over general statements that would be true of any
similar video.`;

export const GEMINI_AUDIO_ONLY_INSTRUCTION = `This file has NO video track. It is audio only.

Do not describe a picture. There is no setting, no shot, no on-screen text and nothing
depicted, because there are no frames. For visual_description: set setting to "No picture:
this is an audio-only recording", set depicted to the same, and return empty lists for
people_objects and on_screen_text. For style_production, describe only what can be heard —
format, pacing, tone and music_sound — and set shot_types to an empty list.

Everything else is unchanged: summarise, list topics, and give chapters from what is said.`;

/**
 * The instruction with the language filled in.
 *
 * A template with one placeholder rather than a function the worker reimplements: the
 * template ships in `schema/prompt.json` and both arms substitute into the same string, so
 * the two cannot drift the way two hand-written prompts would.
 */
export function outputLanguageInstruction(languageName: string): string {
  return GEMINI_OUTPUT_LANGUAGE_TEMPLATE.replaceAll('{language}', languageName);
}

export const GEMINI_USER_PROMPT = `Analyse this video and return JSON matching the schema exactly.

- summary: three to six sentences on what this video is and what it does.
- topics: the topics and keywords someone would search for to find it, most central first.
- visual_description: what is on screen — the setting, what is depicted, the people and
  objects that appear, and any text visible on screen.
- style_production: the format, shot types, pacing, editing, tone, and use of music and sound.
  Describe music and sound only from the audio itself. If you were not given audio, write
  "not heard" for that field rather than inferring anything from the picture.
- chapters: the video's structure, each with a start timestamp, a title, and one line of gist.
- language_spoken: BCP-47 code for the dominant spoken language.
- engine_transcript: your own transcription of the speech, as timestamped segments.`;

/**
 * The eyes transcript's prompt.
 *
 * The same reasoning as the Gemini prompt above applies: one place, emitted to
 * `schema/prompt.json`, read by both arms rather than retyped in Python. The text is the one
 * that produced the measured run in `types/eyes.ts` — 79 entries over five minutes, every
 * claim spot-checked against extracted frames — with the window as the only variable.
 *
 * The three boundary rules are not stylistic. Without the screen-change rule the model
 * merged a stat slide, an audience cutaway and two slide advances into one 76-second entry;
 * without the cap it did so again on any static camera. Without the continuity rule it
 * returned 3.4% more seconds than the window contained.
 *
 * Sound is excluded deliberately. The feature exists to describe the picture, and a model
 * that can hear will describe what is said and call it what is shown — the one failure that
 * looks like success. If sound is ever admitted as an aid, it belongs in a separate,
 * measurable variant, not in the default prompt.
 */
export const EYES_SYSTEM_INSTRUCTION = `You are producing a record of what a video shows, for a reader who cannot hear it.

The record is read straight through, as a substitute for watching. A reader who has not seen the video should be able to follow it from your entries alone: who or what is on screen, what they are doing, and what changes between one entry and the next.

Name things consistently. A person or object that appears in more than one entry is called the same thing every time — "the presenter", "the woman in the red jacket" — so a reader can track them across a cut. Identify people by what is visible and by their role in the frame; never by a name you cannot read on screen, and never by guessing who they are.

A standing fact does not need restating. If the presenter stays on stage across several shots, establish that once and then describe only what changes from one entry to the next — the screen, the framing, what someone does. Repeating "the presenter speaks" in every entry adds length without adding information.

Describe only what is visible in the frames. Do not speculate about what is off-screen, do not infer anything from sound, and do not pad an entry to fill space.`;

export const EYES_OUTPUT_LANGUAGE_TEMPLATE = `Write every description in {language}.

on_screen_text is the exception, and the reason is that it is evidence: transcribe it exactly
as it appears on screen, in its original script and wording, and follow it with a translation
in square brackets where that is not {language}.`;

export const EYES_USER_TEMPLATE = `Describe seconds {start} to {end} of this video as a continuous, shot-by-shot record of what the camera sees. Timestamps are seconds measured from the start of that span, not from the start of the video.

Boundaries — a new entry begins whenever the picture changes materially. That includes:
- a cut, a camera move that reframes, or a new angle;
- the content of the screen changing: a slide advancing, a graphic appearing, a video starting to play, a UI state changing;
- anything entering, leaving, or moving through the frame in a way that changes what a viewer is looking at.
Do not merge distinct events into one entry just because the camera is static.

Length — no entry may be longer than 20 seconds. If a single view genuinely holds longer, split it into consecutive entries at 20-second intervals and describe what changes between them.

Coverage — entries must run in order from 0 to {duration}, each end equal to the next start. No gaps, no overlaps.

Content — describe only what is visible in the frames: who and what is on screen, the setting, the framing, and what they are doing or what is changing. Do not describe what is said and do not infer anything from sound; if a person is speaking you may say so, never the words. Transcribe text legible in the frame exactly, in its original script, in on_screen_text; an empty list when there is none. Do not speculate about anything off-screen.

Return only the JSON object the schema describes, with no prose and no code fences.`;

/**
 * `eyes.v1`: the range window's prompt (step D, `docs/EYES-API.md`), picture only.
 *
 * **The same two rules as the report prompt above, kept on purpose.** Nothing is inferred from
 * sound, because a model that can hear will describe what is said and call it what is shown;
 * and boundaries follow the picture, because a static camera is not evidence that nothing
 * happened. What is new is that the answer is a document a program reads, so every field a
 * judgement goes into is a `Judged` and **"I cannot tell" is a full answer**. A reader who is
 * handed a plausible sentence for a mover whose feet were out of frame cannot tell it from a
 * seen one.
 *
 * Sound has its own prompt below and is asked only of a route measured to hear. It is not a
 * paragraph in this one, because this one must stay true for a seat that was given stills.
 */
export const EYES_V1_SYSTEM_INSTRUCTION = `You are producing a record of what a video shows, for a reader who will never see it and cannot hear it. The reader builds a timeline from your words: they place each thing that moves, in each shot, from your description alone.

Describe only what is visible in the frames. Do not speculate about what is off-screen, do not infer anything from sound, and do not pad.

Say what you cannot see. Wherever a field asks you to judge — what someone is doing, where they are, who they look at — you may answer that you cannot tell, and that is a correct answer whenever it is the true one: a mover who is out of frame, too small, turned away, or hidden. A confident sentence for something you could not see is worse than no sentence, because the reader cannot tell it from one you saw.

Name things consistently. Each thing that moves is called the same thing every time. Identify by what is visible and by role; never by a name you cannot read on screen, and never by guessing who someone is.`;

export const EYES_V1_USER_TEMPLATE = `Describe seconds {start} to {end} of this video, shot by shot. Every time you give is in seconds measured from the start of that span, not from the start of the video.

SHOTS
A new shot begins whenever the picture changes materially: a cut, a camera move that reframes, a new angle, the content of a screen changing, anything entering or leaving the frame in a way that changes what the viewer looks at. Do not merge distinct events because the camera is static. No shot is longer than 20 seconds; split a long hold at 20-second intervals and say what changes. Shots run in order from 0 to {duration}, each end equal to the next start, no gaps, no overlaps.
- visible: what is on screen — who and what, the setting, what changes. One or two sentences. Never what is said.
- camera: size (how much of the scene the frame holds), angle, movement of the camera itself, and transition_in (how this shot begins). Use null for any of them you cannot tell. The first shot's transition_in is "none".

MOVERS
A mover is anything that moves and matters in the picture: a person, an animal, a vehicle, a thrown ball, a crowd. Give every one an entry in movers, ids m1, m2, … in order of first appearance.
- kind: person, animal, machine, object or group. For a group, group_size says roughly how many, in words ("a dozen", "hundreds"); otherwise group_size is null.
- label: how every shot refers to them, such as "the blindfolded skater". look: what lets a reader pick them out. first_seen: when they first appear. Labels mean something only inside this answer; do not try to match anyone to a previous request.
- manner: five judgements over the whole span — energy, tempo, weight (how they carry their weight), hesitation, comic_timing (how the timing of what they do makes it funny or tense; cannot_tell when nothing about it is). In words, not scores.
- facing: where they face, relative to the camera only ("toward the camera", "away", "side-on, left"). Never relative to the room or to stage left and right.

IN EACH SHOT
In shots[].movers list every mover visible in that shot, by id, and say what each does in that shot. Each of these is a judgement with a certainty.
- doing: what they do in this shot, one sentence.
- position: where in the frame (left, centre, right; near, mid, far), and relative to another mover or a named thing when that is clear.
- attention: whom or what they look at or attend to.
- manner: one short phrase for how they do it in this shot.
- travel: the direction they move and roughly how far; "stays in place" is an answer.
- speaking: whether they speak in this shot — judged from the picture (the mouth, the posture, the gesture) and from any transcript you were given. Say only whether, never the words and never who said which words. Use cannot_tell when the mouth is not visible.

EVERY JUDGEMENT has text and a certainty. certainty is "clear" (you saw it), "unsure" (you think so) or "cannot_tell" (you cannot say). When certainty is "cannot_tell" text is the empty string, and only then.

EVENTS
events are the timed happenings a person building a timeline needs to place: a fall, a catch, a turn, a hit, an entrance. Not every movement. shot is the position, counting from 0, in your shots list of the shot that contains it, and the event's time lies inside that shot. mover is the id of who it concerns, or null. end is null for a point in time. time_basis says how you got the time: "clock" for a time you read from the video's own timeline, "shot_boundary" if the event is the cut itself, "transcript_line" if you tied it to a transcript line's time, "order_only" if you are sure of the order but not the time.

ON-SCREEN TEXT
on_screen_text lists text legible in the frame, one entry each, exactly as it appears and in its original script, with the seconds it is legible and a time_basis as above. An empty list when there is none.

Describe only what is visible. If a person is speaking you may say so in speaking; never the words. Fixed words — certainty, kind, the camera values, time_basis — are always the English words above.

Return only the JSON object the schema describes, with no prose and no code fences.`;

/**
 * Appended when the window was given a transcript with **no lines in it**.
 *
 * The worker knows, per window, how many of vid2lang's own transcript lines it sent
 * (`transcriptLines`): none sent, an empty one sent, or some. An empty transcript means "none
 * was made, or there is no speech", and the seat is not told which. **Never "this video is
 * silent"**: a seat that can hear would then be primed against what it hears, and a seat that
 * cannot would be handed a false fact.
 */
export const EYES_V1_NO_TRANSCRIPT = `No transcript is available for this video. Say nothing about whether it has speech.`;

/**
 * Added for `grain: "beat"` (W9): a short follow-up asked beat by beat. The entries are finer
 * than a shot and their ORDER is the claim, so the prompt says the times are not held to a
 * second and an event whose order is certain but whose time is not is `order_only`.
 */
export const EYES_V1_BEAT_GRAIN = `Describe this span at the grain of a beat, not of a shot. Start a new entry in shots whenever what a mover does changes — a step, a turn of the head, a catch, a stumble, a recovery — even inside one continuous camera take. An entry may be as short as a tenth of a second and has no minimum length; it still has no gaps and no overlaps. Say what happens in each in the order it happens: the order is what the reader relies on, and the seconds you give are an estimate, not a measurement. Where you are sure of the order but not the time of an event or a line of text, its time_basis is "order_only".`;

/**
 * The whole-video account (`overview`): one ask over the whole file, picture only. Times are
 * seconds from the start of the video. Part boundaries are orientation, not measurement, and
 * the prompt says so to the model too, so it does not claim a precision it cannot have.
 */
export const EYES_V1_OVERVIEW_USER_TEMPLATE = `Give an account of the whole of this video, {duration} seconds long. Every time you give is in seconds from the start of the video.

- arc: the through-line in a few sentences: what happens, and what it comes to.
- parts: the video divided into parts that run in order from 0 to {duration}, each end equal to the next start, no gaps, no overlaps. Each has a short title and a summary of what happens in it. Three to twelve parts, however long the video. Part boundaries are for orientation: say the second where the change happens as best you can; they are not held to the second.
- turns: the moments the video changes direction, each with the second it happens and what changes. An empty list when it never does.
- ending: how it ends.
- cast: who matters in the story, by what is visible and by role, never by a name you cannot read on screen. Each has a label, a look that lets a reader pick them out, a kind (person, animal, machine, object or group), a role of one sentence on what they do in the story, and first_seen, the second they first appear. Labels mean something only inside this answer.

Describe only what is visible. Do not infer anything from sound, and never say what is said. Fixed words — kind — are always the English words above.

Return only the JSON object the schema describes, with no prose and no code fences.`;

/**
 * Added to the range prompt for every sub-window after the first of a request, so a mover keeps
 * the id it was given for the whole request (the contract's one-identity rule). `{movers}` is a
 * line per mover already described: id, label, look. `{next_id}` is the number the next new id
 * takes, so ids never collide across parts.
 */
export const EYES_V1_KNOWN_MOVERS = `Earlier parts of this same video already described these movers:
{movers}

When you see one of them again, use its id in shots and events and do not list it in movers. A mover that is not one of these gets a new id, numbered from m{next_id}, and is listed in movers. If you are not sure that a mover is one of these, treat it as new.`;

/**
 * Sound, asked on its own and only of a route measured to hear the file (`hearing.ts`).
 *
 * The three prohibitions are the measured limits of what the one credited seat did well: it
 * named the kind, order and pitch of sounds, and said nothing of faint background noise on a
 * clip that had some. So counts of short repeated sounds and the absence of faint noise are
 * claims the table does not support, and the prompt refuses them rather than trusting a
 * guard downstream to repair them.
 */
export const EYES_V1_SOUND_USER_TEMPLATE = `Listen to seconds {start} to {end} of this video and describe its sound, nothing else. Every time you give is in seconds measured from the start of that span, not from the start of the video.

- events: sounds that are not speech, in the order they happen, each with a start, an end (null for a point in time), a kind ("effect", "instrument", "voice_nonspeech" for laughter or a cry, or "other"), and words saying what the sound is. time_basis is "clock" when you read the time from the video's own timeline and "order_only" when you are sure of the order but not the time.
- music: each span where music is playing or has stopped, with playing true or false, and words for the instruments and character when it is playing.

Speech is not described here; do not transcribe or summarise what is said. Never count short repeated sounds: say a run of knocks, not how many. Never say that nothing is audible, or that a sound is absent: an empty events list means you named nothing, not that it is silent. If you were not given the audio, return both lists empty.

Return only the JSON object the schema describes, with no prose and no code fences.`;

/** The v1 prompt with its window filled in, as `eyesUserPrompt` does for the report prompt. */
export function eyesV1UserPrompt(startSeconds: number, endSeconds: number): string {
  return EYES_V1_USER_TEMPLATE.replaceAll('{start}', String(startSeconds))
    .replaceAll('{end}', String(endSeconds))
    .replaceAll('{duration}', String(endSeconds - startSeconds));
}

/** The eyes prompt with its window filled in. */
export function eyesUserPrompt(startSeconds: number, endSeconds: number): string {
  return EYES_USER_TEMPLATE.replaceAll('{start}', String(startSeconds))
    .replaceAll('{end}', String(endSeconds))
    .replaceAll('{duration}', String(endSeconds - startSeconds));
}

/** The eyes output-language paragraph with the language filled in. */
export function eyesOutputLanguageInstruction(languageName: string): string {
  return EYES_OUTPUT_LANGUAGE_TEMPLATE.replaceAll('{language}', languageName);
}

/**
 * Low media resolution, both arms.
 *
 * This is the setting the whole cost model rests on — 71 measured tokens a second of video
 * rather than the documented 100 — so A-prime asking for anything else would produce a
 * report that cost several times what the estimator predicted.
 */
export const GEMINI_MEDIA_RESOLUTION = 'low' as const;

/**
 * What Twelve Labs is told, beyond what Gemini is told.
 *
 * The Twelve Labs prompt was a separate string in `worker/twelvelabs.py`, and it was the
 * Gemini user prompt **byte for byte** plus this paragraph — 711 characters duplicated across
 * a language boundary with nothing keeping them in step. They agreed today; nothing made them
 * agree tomorrow, and a prompt that drifts between two arms makes the comparison the Compare
 * view exists for meaningless without saying so.
 *
 * So the shared part is shared and this is the difference. Pegasus is given a clip rather
 * than the whole video, which is why the timestamp sentence is here and not in the common
 * text: it would be wrong for Gemini, which sees the video whole.
 */
export const TWELVELABS_GROUNDING = `Describe what is actually there. Do not speculate about what is off-screen, and do not pad a
section — if there is no on-screen text, return an empty list. Timestamps are MM:SS from the
start of the clip you were given; chapters must cover it in order with no gaps.`;

/** The whole of what Arm B sends, composed rather than retyped. */
export const TWELVELABS_PROMPT = `${GEMINI_USER_PROMPT}\n\n${TWELVELABS_GROUNDING}`;

/**
 * The transcript translator's system instruction, with the target language named.
 *
 * A template for the same reason the Gemini output-language paragraph is one: the target is a
 * per-user setting, so a French reader gets this instruction with one word changed rather
 * than a second prompt that can drift from it. Both occurrences of `{language}` are filled.
 *
 * It lived in `worker/translate.py`. It is here because the New job page has to be able to
 * show every prompt that could reach a model, and a panel showing a copy of a prompt is worth
 * less than no panel — it would be believed while being a version behind.
 */
export const TRANSLATION_SYSTEM_TEMPLATE = `You translate transcript lines into {language}. You are given numbered lines from one continuous recording, in order. Translate each line on its own terms, using the surrounding lines only for context. Keep the same number of lines and the same numbering. Translate what was said, including false starts and repetition — this is a record of speech, not prose to be tidied. Do not summarise, do not merge lines, do not add commentary, and do not omit a line because it is short or unclear. A line already in {language} is returned unchanged. A line you genuinely cannot make out is returned as the empty string.`;

/** The translation instruction with the language filled in. */
export function translationSystemInstruction(languageName: string): string {
  return TRANSLATION_SYSTEM_TEMPLATE.replaceAll('{language}', languageName);
}
