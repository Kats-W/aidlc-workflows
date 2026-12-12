import { defineConfig } from 'vitest/config';

// Unit tests for the browser-side chat clients. They run in Node with fetch,
// WebSocket and timers replaced by fakes, so no DOM environment is needed.
export default defineConfig({
  test: {
    include: ['src/**/*.test.ts'],
    env: {
      VITE_CHAT_ENDPOINT: 'https://chat.example',
      VITE_DEMO_KEY: 'demo-key',
    },
    restoreMocks: true,
    unstubGlobals: true,
  },
});
