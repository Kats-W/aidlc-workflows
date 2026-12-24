import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Vite config for the au Jibun Bank customer chat SPA.
//
// - `npm run dev` / `npm run build`: local development. The chat endpoint and
//   demo key come from VITE_* variables (see .env.example).
// - `npm run build:hosted` (mode "hosted"): the page CloudFront serves. It
//   reads the API and sign-in settings from /config.json at run time, so the
//   build must hold no key: env files are read from an empty directory, which
//   keeps .env.local (and its demo key) out of the bundle.
export default defineConfig(({ mode }) => {
  const hosted = mode === 'hosted';
  return {
    plugins: [react()],
    server: { port: 5174 },
    envDir: hosted ? fileURLToPath(new URL('./hosted-env', import.meta.url)) : undefined,
    build: { outDir: hosted ? 'dist-hosted' : 'dist', sourcemap: false },
  };
});
