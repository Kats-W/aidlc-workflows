#!/usr/bin/env node
// Fail the hosted build if it would publish a key: no VITE_* value may be
// baked into dist-hosted (the hosted page reads /config.json instead).
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

// build:hosted reads env files from hosted-env/: it must hold none.
const envFiles = readdirSync(new URL('../hosted-env/', import.meta.url)).filter(
  (f) => f !== 'README.md',
);
if (envFiles.length > 0) {
  console.error(`hosted-env/ must stay empty, found: ${envFiles.join(', ')}`);
  process.exit(1);
}

const dir = new URL('../dist-hosted/', import.meta.url).pathname;
const files = readdirSync(dir, { recursive: true })
  .map(String)
  .filter((f) => /\.(js|html|css)$/.test(f));
const secrets = [process.env.VITE_DEMO_KEY, process.env.VITE_CHAT_ENDPOINT].filter(Boolean);
for (const name of ['../.env.local', '../.env']) {
  try {
    for (const line of readFileSync(new URL(name, import.meta.url), 'utf8').split('\n')) {
      const m = line.match(/^\s*VITE_[A-Z_]+\s*=\s*(.+?)\s*$/);
      if (m && m[1]) secrets.push(m[1].replace(/^['"]|['"]$/g, ''));
    }
  } catch {
    // no such env file
  }
}
const leaks = files.filter((f) => {
  const text = readFileSync(join(dir, f), 'utf8');
  return secrets.some((s) => s.length >= 8 && text.includes(s));
});
if (leaks.length > 0) {
  console.error(`dist-hosted contains a VITE_* value: ${leaks.join(', ')}`);
  process.exit(1);
}
console.log(`dist-hosted: ${files.length} files, no VITE_* value inside`);
