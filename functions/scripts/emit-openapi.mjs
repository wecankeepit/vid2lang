/**
 * Write the OpenAPI document to docs/openapi.json.
 *
 * Committed as well as served so it can be diffed: a change to this surface should show up
 * in a review as a change to the contract, not only as a change to a handler.
 *
 *   node --import tsx functions/scripts/emit-openapi.mjs
 */
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { OPENAPI_DOCUMENT } from '../src/api/openapi.ts';

const out = join(import.meta.dirname, '..', '..', 'docs', 'openapi.json');
writeFileSync(out, `${JSON.stringify(OPENAPI_DOCUMENT, null, 2)}\n`);
console.log(`wrote ${out}`);
console.log('paths:', Object.keys(OPENAPI_DOCUMENT.paths).join(', '));
