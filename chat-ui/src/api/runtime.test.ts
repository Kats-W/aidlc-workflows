// Hosted-mode sign-in (Cognito managed login, authorization code + PKCE).
// window, storage and fetch are fakes; each test loads a fresh module.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const CONFIG = {
  chatEndpoint: 'https://api.example/',
  authDomain: 'auth.example',
  clientId: 'client-1',
};

class MemoryStorage {
  private items = new Map<string, string>();
  getItem(k: string): string | null {
    return this.items.get(k) ?? null;
  }
  setItem(k: string, v: string): void {
    this.items.set(k, v);
  }
  removeItem(k: string): void {
    this.items.delete(k);
  }
}

let assigned: string[];
let replaced: string[];
let tokenBodies: URLSearchParams[];
let tokenStatus: number;

function setUrl(href: string): void {
  const url = new URL(href);
  vi.stubGlobal('window', {
    location: { href, origin: url.origin, assign: (u: string) => assigned.push(u) },
    history: { replaceState: (_s: unknown, _t: string, u: string) => replaced.push(u) },
  });
}

async function load() {
  vi.resetModules();
  return import('./runtime');
}

beforeEach(() => {
  assigned = [];
  replaced = [];
  tokenBodies = [];
  tokenStatus = 200;
  vi.stubEnv('VITE_CHAT_ENDPOINT', '');
  vi.stubEnv('VITE_DEMO_KEY', '');
  vi.stubGlobal('localStorage', new MemoryStorage());
  vi.stubGlobal('sessionStorage', new MemoryStorage());
  setUrl('https://chat.example/');
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/config.json') return new Response(JSON.stringify(CONFIG));
      if (url === 'https://auth.example/oauth2/token') {
        tokenBodies.push(new URLSearchParams(String(init?.body)));
        return new Response(
          JSON.stringify({ access_token: 'access-1', refresh_token: 'refresh-1', expires_in: 3600 }),
          { status: tokenStatus },
        );
      }
      throw new Error(`unexpected fetch ${url}`);
    }),
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('hosted sign-in', () => {
  it('sends a first visit to the sign-in page with a PKCE challenge', async () => {
    const rt = await load();
    expect(await rt.initRuntime()).toBe(false);
    const url = new URL(assigned[0]);
    expect(url.origin + url.pathname).toBe('https://auth.example/oauth2/authorize');
    expect(url.searchParams.get('client_id')).toBe('client-1');
    expect(url.searchParams.get('redirect_uri')).toBe('https://chat.example/');
    expect(url.searchParams.get('code_challenge_method')).toBe('S256');
    expect(url.searchParams.get('code_challenge')).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(url.searchParams.get('state')).toBe(sessionStorage.getItem('chat.pkce.state'));
  });

  it('exchanges the code and calls the API with the access token', async () => {
    let rt = await load();
    await rt.initRuntime();
    const state = sessionStorage.getItem('chat.pkce.state');
    const verifier = sessionStorage.getItem('chat.pkce.verifier');

    setUrl(`https://chat.example/?code=abc&state=${state}`);
    rt = await load();
    expect(await rt.initRuntime()).toBe(true);
    expect(tokenBodies[0].get('grant_type')).toBe('authorization_code');
    expect(tokenBodies[0].get('code_verifier')).toBe(verifier);
    expect(replaced).toEqual(['/']);
    expect(rt.apiEndpoint()).toBe('https://api.example');
    expect(rt.apiHeaders().authorization).toBe('Bearer access-1');
    expect(rt.apiHeaders()['x-demo-key']).toBeUndefined();
    expect(rt.isHosted()).toBe(true);
  });

  it('reports a failed exchange instead of signing in again', async () => {
    let rt = await load();
    await rt.initRuntime();
    const state = sessionStorage.getItem('chat.pkce.state');
    assigned = [];
    tokenStatus = 400;

    setUrl(`https://chat.example/?code=abc&state=${state}`);
    rt = await load();
    await expect(rt.initRuntime()).rejects.toThrow();
    expect(assigned).toEqual([]);
  });

  it('rejects a redirect whose state does not match', async () => {
    let rt = await load();
    await rt.initRuntime();
    assigned = [];

    setUrl('https://chat.example/?code=abc&state=forged');
    rt = await load();
    await expect(rt.initRuntime()).rejects.toThrow('ログインの確認に失敗しました');
    expect(tokenBodies).toEqual([]);
    expect(assigned).toEqual([]);
  });

  it('reuses stored tokens and refreshes expired ones', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({ accessToken: 'old', refreshToken: 'refresh-0', expiresAt: Date.now() - 1 }),
    );
    const rt = await load();
    expect(await rt.initRuntime()).toBe(true);
    expect(tokenBodies[0].get('grant_type')).toBe('refresh_token');
    expect(tokenBodies[0].get('refresh_token')).toBe('refresh-0');
    expect(rt.apiHeaders().authorization).toBe('Bearer access-1');
    expect(assigned).toEqual([]);
  });

  it('signs in again when the refresh token is no longer accepted', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({ accessToken: 'old', refreshToken: 'revoked', expiresAt: Date.now() - 1 }),
    );
    tokenStatus = 400;
    const rt = await load();
    expect(await rt.initRuntime()).toBe(false);
    expect(assigned[0]).toContain('/oauth2/authorize');
    expect(localStorage.getItem('chat.tokens')).toBeNull();
  });
});
