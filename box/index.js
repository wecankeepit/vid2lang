/**
 * The prompt box at the foot of the page: one function in a codebase of its own, so that it shares neither code nor secrets with the
 * rest. It reads no report, no library and no key; `wikiware/` is shared with other sites and is not edited here.
 */
const { onRequest } = require('firebase-functions/v2/https');
require('firebase-admin').initializeApp();

const site = require('./wikiware/site');
exports.wikiware = onRequest(site.options, site.handler);
