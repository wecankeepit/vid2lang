/**
 * Bundle the functions codebase for deployment.
 *
 * `functions/` depends on `@vid2lang/shared` as `workspace:*`, which pnpm satisfies with a
 * symlink into `packages/`. The Functions deploy pipeline uploads the source directory and
 * runs an install against the package.json it finds there — it does not follow that symlink
 * and cannot resolve `workspace:*`, so deploying the raw directory installs nothing for the
 * shared package and the function fails at cold start.
 *
 * So the deployable artifact is `dist/`, and `firebase.json` points at `functions/dist`:
 *
 *   - workspace packages are bundled into `dist/index.js`, symlinks and all;
 *   - registry packages stay external and are installed at deploy time as usual;
 *   - `dist/package.json` lists those registry packages — including the ones a bundled
 *     workspace package brought with it, which would otherwise go missing — and by
 *     construction contains no `workspace:` specifier.
 */
import { build } from 'esbuild';
import {
  cpSync,
  existsSync,
  readdirSync,
  readFileSync,
  writeFileSync,
  rmSync,
  mkdirSync,
  symlinkSync,
} from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, '..');
const outDir = join(root, 'dist');

const pkg = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));

/**
 * Directory a package lives in, resolved from `base`.
 *
 * `require.resolve('<pkg>/package.json')` is the obvious way and fails on any package whose
 * `exports` map omits it — firebase-admin, for one — so fall back to walking up from the
 * resolved entry point. Resolution is relative to `base` because pnpm does not hoist: zod is
 * a dependency of the shared package and is not visible from `functions/`, so it has to be
 * looked up from wherever it was declared.
 */
function packageDir(name, base) {
  const direct = join(base, 'node_modules', name);
  if (existsSync(join(direct, 'package.json'))) return direct;

  const resolver = createRequire(join(base, 'package.json'));
  let current = dirname(resolver.resolve(name));
  while (current !== dirname(current)) {
    if (existsSync(join(current, 'package.json'))) return current;
    current = dirname(current);
  }
  throw new Error(`cannot locate ${name} from ${base}`);
}

/**
 * Walk the workspace dependencies, collecting what has to be installed at deploy time.
 * A workspace package is bundled, so it contributes its own registry dependencies rather
 * than itself. Each one is remembered with the directory it was declared from, so it can be
 * resolved later despite pnpm's isolated layout.
 */
function collectDeployDependencies() {
  const deploy = new Map(); // name -> { range, base }
  const bundled = new Set();
  const queue = [{ manifest: pkg, dir: root }];

  while (queue.length) {
    const { manifest, dir } = queue.shift();
    for (const [name, range] of Object.entries(manifest.dependencies ?? {})) {
      if (String(range).startsWith('workspace:')) {
        if (bundled.has(name)) continue;
        bundled.add(name);
        const packageRoot = packageDir(name, dir);
        queue.push({
          manifest: JSON.parse(readFileSync(join(packageRoot, 'package.json'), 'utf8')),
          dir: packageRoot,
        });
        continue;
      }
      const existing = deploy.get(name);
      if (existing && existing.range !== range) {
        throw new Error(
          `${name} is required as both "${existing.range}" and "${range}"; pin one before deploying`,
        );
      }
      if (!existing) deploy.set(name, { range, base: dir });
    }
  }
  return { deploy, bundled };
}

const { deploy, bundled } = collectDeployDependencies();
const external = [...deploy.keys()].flatMap((name) => [name, `${name}/*`]);

rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });

const result = await build({
  entryPoints: [join(root, 'src', 'index.ts')],
  outfile: join(outDir, 'index.js'),
  bundle: true,
  platform: 'node',
  target: 'node22',
  format: 'esm',
  sourcemap: true,
  minify: false, // a readable stack trace in Cloud Logging is worth more than the bytes
  external,
  logLevel: 'info',
  metafile: true,
});

const deployPkg = {
  name: pkg.name,
  version: pkg.version,
  private: true,
  type: 'module',
  main: 'index.js',
  engines: pkg.engines,
  dependencies: Object.fromEntries(
    [...deploy]
      .map(([name, { range }]) => [name, range])
      .sort(([a], [b]) => a.localeCompare(b)),
  ),
};

// A workspace specifier in the deployed manifest is the exact failure this script exists to
// prevent, so refuse to emit one rather than find out at deploy time.
for (const [name, range] of Object.entries(deployPkg.dependencies)) {
  if (String(range).startsWith('workspace:')) {
    throw new Error(`${name} would be deployed as "${range}", which an install cannot resolve`);
  }
}

writeFileSync(join(outDir, 'package.json'), JSON.stringify(deployPkg, null, 2) + '\n');

/**
 * Link the external packages into `dist/node_modules` for local tooling.
 *
 * The Functions emulator resolves the Firebase Functions SDK from the codebase's own source
 * directory, and `dist/` is that directory now — without this it reports "Failed to find
 * location of Firebase Functions SDK" and loads nothing. These are symlinks into the pnpm
 * store, and `node_modules` is in `firebase.json`'s deploy ignore list, so nothing here is
 * uploaded: Cloud Build installs the real thing from `dist/package.json`.
 */
const linkRoot = join(outDir, 'node_modules');
for (const [name, { base }] of deploy) {
  const target = packageDir(name, base);
  const link = join(linkRoot, name);
  mkdirSync(dirname(link), { recursive: true });
  symlinkSync(target, link, 'dir');
}
/**
 * The emulator does not resolve the SDK as a module — it looks for the
 * `node_modules/.bin/firebase-functions` shim, checking the source directory first. pnpm
 * puts that shim in `functions/node_modules/.bin`, which `dist/` cannot see, so link it too.
 */
const binDir = join(linkRoot, '.bin');
const shim = join(root, 'node_modules', '.bin', 'firebase-functions');
if (existsSync(shim)) {
  mkdirSync(binDir, { recursive: true });
  symlinkSync(shim, join(binDir, 'firebase-functions'), 'file');
}

/**
 * Carry the dotenv files into the artifact.
 *
 * firebase-functions params are resolved from a dotenv file in the *source* directory, which
 * is `dist`, and the wipe above removes anything put there by hand. A `defineString` default
 * is not a substitute: a non-interactive deploy still stops with "have no value for the
 * following environment variables".
 *
 * `.local` files are skipped — those hold emulator secrets, and `firebase.json` ignores them
 * on deploy for the same reason.
 */
const envFiles = readdirSync(root).filter(
  (name) => name.startsWith('.env') && !name.endsWith('.local'),
);
for (const name of envFiles) {
  cpSync(join(root, name), join(outDir, name));
}
if (envFiles.length) console.log(`copied ${envFiles.join(', ')} into dist`);

console.log(`linked ${deploy.size} external package(s) into dist/node_modules (not deployed)`);

for (const name of bundled) {
  const files = Object.keys(result.metafile.inputs).filter((f) => f.includes(name.split('/').pop()));
  console.log(`bundled ${name} (${files.length} files)`);
}
console.log(`external at deploy: ${[...deploy.keys()].join(', ')}`);
