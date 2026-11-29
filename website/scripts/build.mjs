import { execFileSync } from 'node:child_process';
import { access, cp, mkdir, rename, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = new URL('../../', import.meta.url);
const output = new URL('website/dist/', root);
const demo = process.env.SHEP_DEMO_DIR ? pathToFileURL(`${resolve(process.env.SHEP_DEMO_DIR)}/`) : new URL('web/dist-preview/', root);

try {
  await access(new URL('preview.html', demo));
} catch {
  console.error(`The browser demo is missing from ${demo.pathname}. Run "npm run build:demo" first.`);
  process.exit(1);
}

await rm(output, { recursive: true, force: true });
await mkdir(new URL('assets/', output), { recursive: true });
await cp(new URL('website/public/', root), output, { recursive: true });
// Type-check src/ and emit its classic scripts beside the public files.
// TypeScript 7 no longer exports bin/tsc, so locate it beside the package manifest.
const tsc = join(dirname(createRequire(import.meta.url).resolve('typescript/package.json')), 'bin/tsc');
execFileSync(process.execPath, [tsc, '-p', fileURLToPath(new URL('website/tsconfig.json', root))], { stdio: 'inherit' });
for (const [source, name] of [
  ['docs/images/mail-light.webp', 'mail-light.webp'],
  ['docs/images/calendar-dark.webp', 'calendar-dark.webp'],
  ['assets/shepherd-light.svg', 'shepherd.svg'],
]) {
  await cp(new URL(source, root), new URL(`assets/${name}`, output));
}
// public/demo/ is the full-screen page that frames the client served from demo/app/.
await cp(demo, new URL('demo/app/', output), { recursive: true });
await rename(new URL('demo/app/preview.html', output), new URL('demo/app/index.html', output));
console.log('Built website/dist with the launcher logo, native screenshots and the browser demo.');
