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
export const GEMINI_API_KEY = defineSecret('GEMINI_API_KEY');
export const YOUTUBE_API_KEY = defineSecret('YOUTUBE_API_KEY');
