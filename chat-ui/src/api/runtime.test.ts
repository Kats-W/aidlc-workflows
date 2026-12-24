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
let tokenNetworkError: boolean;
let revoked: URLSearchParams[];
let tokenError: string;
let revokeStatus: number;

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
  tokenNetworkError = false;
  revoked = [];
  tokenError = 'invalid_grant';
  revokeStatus = 200;
  vi.stubEnv('VITE_CHAT_ENDPOINT', '');
  vi.stubEnv('VITE_DEMO_KEY', '');
  vi.stubGlobal('localStorage', new MemoryStorage());
  vi.stubGlobal('sessionStorage', new MemoryStorage());
  setUrl('https://chat.example/');
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/config.json') return new Response(JSON.stringify(CONFIG));
      if (url === 'https://auth.example/oauth2/revoke') {
        revoked.push(new URLSearchParams(String(init?.body)));
        return new Response('', { status: revokeStatus });
      }
      if (url === 'https://auth.example/oauth2/token') {
        if (tokenNetworkError) throw new TypeError('Failed to fetch');
        tokenBodies.push(new URLSearchParams(String(init?.body)));
        if (tokenStatus !== 200) {
          return new Response(JSON.stringify({ error: tokenError }), { status: tokenStatus });
        }
        return new Response(
          JSON.stringify({ access_token: 'access-1', refresh_token: 'refresh-1', expires_in: 3600 }),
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

  it('keeps the tokens when a refresh fails on the network', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({
        accessToken: 'still-valid',
        refreshToken: 'refresh-0',
        expiresAt: Date.now() + 60_000,
      }),
    );
    tokenNetworkError = true;
    const rt = await load();
    expect(await rt.initRuntime()).toBe(true);
    expect(rt.apiHeaders().authorization).toBe('Bearer still-valid');
    expect(localStorage.getItem('chat.tokens')).not.toBeNull();
    expect(assigned).toEqual([]);
  });

  it('ignores an error redirect that is not the answer to our sign-in', async () => {
    let rt = await load();
    await rt.initRuntime();
    const state = sessionStorage.getItem('chat.pkce.state');
    assigned = [];

    setUrl('https://chat.example/?error=access_denied&state=forged');
    rt = await load();
    expect(await rt.initRuntime()).toBe(false); // starts a fresh sign-in
    expect(replaced).toEqual(['/']);
    expect(state).not.toBeNull();
  });

  it('revokes the refresh token on sign-out', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({ accessToken: 'a', refreshToken: 'refresh-9', expiresAt: Date.now() + 3600_000 }),
    );
    const rt = await load();
    await rt.initRuntime();
    await rt.signOut();
    expect(revoked[0].get('token')).toBe('refresh-9');
    expect(revoked[0].get('client_id')).toBe('client-1');
    expect(localStorage.getItem('chat.tokens')).toBeNull();
    expect(assigned[0]).toContain('https://auth.example/logout?');
  });

  it('keeps the tokens when the refresh is throttled', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({ accessToken: 'a', refreshToken: 'r', expiresAt: Date.now() + 60_000 }),
    );
    tokenStatus = 429;
    tokenError = 'TooManyRequests';
    const rt = await load();
    expect(await rt.initRuntime()).toBe(true);
    expect(localStorage.getItem('chat.tokens')).not.toBeNull();
  });

  it('reports an expired token that cannot be renewed instead of using it', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({ accessToken: 'old', refreshToken: 'r', expiresAt: Date.now() - 1 }),
    );
    tokenNetworkError = true;
    const rt = await load();
    await expect(rt.initRuntime()).rejects.toThrow('ログイン状態を更新できませんでした');
    expect(assigned).toEqual([]);
  });

  it('keeps the tokens when revocation fails, so sign-out can be retried', async () => {
    localStorage.setItem(
      'chat.tokens',
      JSON.stringify({ accessToken: 'a', refreshToken: 'r', expiresAt: Date.now() + 3600_000 }),
    );
    revokeStatus = 500;
    const rt = await load();
    await rt.initRuntime();
    expect(await rt.signOut()).toBe(false);
    expect(localStorage.getItem('chat.tokens')).not.toBeNull();
    expect(assigned).toEqual([]);
  });
});
