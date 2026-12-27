import { defineSecret } from 'firebase-functions/params';

/**
 * Secrets live in Secret Manager, never in the repo and never in the client bundle.
 *
 * Every name here must exist in Secret Manager before a function binding it can deploy: a
 * non-interactive deploy fails outright with "have no value for the secret X". So this list
 * carries exactly what is used and nothing speculative.
 *
 * `TWELVELABS_API_KEY` is deliberately absent. Arm B runs on the local worker, which reads
 * it from ~/.config/vid2lang/secrets.env; it is never a Function secret.
 */
export const FILMOT_RAPIDAPI_KEY = defineSecret('FILMOT_RAPIDAPI_KEY');
/**
 * bloomwinnow's key. Secret Manager must hold a value under this name before a deploy, or every
 * function fails with "have no value for the secret BLOOMWINNOW_KEY". Without a key of your own,
 * store the word `none`: nothing is asked while the switches in `config/bloomwinnow` are off.
 *
 * Bind it on a function whose *execution* can reach `textAsksEnabled()` or the video client,
 * not merely on one that imports a module that can. A missing binding does not raise
 * anything: the key is absent, `enabled()` returns false before it reads the switch, and the
 * call site quietly stays on Gemini — which reads exactly like the feature working with the
 * switch off. `test/bloomwinnowBinding.test.ts` is what makes that silence impossible.
 */
export const BLOOMWINNOW_KEY = defineSecret('BLOOMWINNOW_KEY');
export const GEMINI_API_KEY = defineSecret('GEMINI_API_KEY');
export const YOUTUBE_API_KEY = defineSecret('YOUTUBE_API_KEY');
