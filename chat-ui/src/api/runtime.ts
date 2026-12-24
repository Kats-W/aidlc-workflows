// Where the chat API is and how to call it.
//
// Two ways to run the page:
//   - local development: VITE_CHAT_ENDPOINT / VITE_DEMO_KEY from .env.local,
//     calls carry the demo key;
//   - hosted (CloudFront): /config.json, written at deploy time, names the API
//     and the Cognito user pool. The page signs the user in with Cognito's
//     managed login (authorization code + PKCE) and calls carry the access
//     token. The hosted build holds no key.
//
// initRuntime() runs once before the app renders; after it, apiEndpoint() and
// apiHeaders() are synchronous, so a keepalive request on page close can use
// them. The token is refreshed on a timer, before it expires.

export interface HostedConfig {
  chatEndpoint: string;
  authDomain: string;
  clientId: string;
}

interface Tokens {
  accessToken: string;
  refreshToken: string;
  /** Access token expiry, epoch ms. */
  expiresAt: number;
}

const TOKENS_KEY = 'chat.tokens';
const VERIFIER_KEY = 'chat.pkce.verifier';
const STATE_KEY = 'chat.pkce.state';
/** Refresh this long before the access token expires. */
const REFRESH_MARGIN_MS = 5 * 60_000;
/** Wait before trying again after a refresh that failed on the network. */
const REFRESH_RETRY_MS = 60_000;
const SCOPES = 'openid email aws.cognito.signin.user.admin';

let endpoint = '';
let demoKey = '';
let hosted: HostedConfig | null = null;
let tokens: Tokens | null = null;
let refreshTimer: ReturnType<typeof setTimeout> | undefined;

export function apiEndpoint(): string {
  return endpoint;
}

export function apiHeaders(): Record<string, string> {
  return {
    'content-type': 'application/json',
    ...(demoKey ? { 'x-demo-key': demoKey } : {}),
    ...(tokens ? { authorization: `Bearer ${tokens.accessToken}` } : {}),
  };
}

/** Whether the page signs users in (hosted) and can sign them out. */
export function isHosted(): boolean {
  return hosted !== null;
}

function redirectUri(): string {
  return `${window.location.origin}/`;
}

function base64Url(bytes: Uint8Array): string {
  let s = '';
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function randomString(): string {
  return base64Url(crypto.getRandomValues(new Uint8Array(32)));
}

async function challengeFor(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  return base64Url(new Uint8Array(digest));
}

function saveTokens(next: Tokens | null): void {
  tokens = next;
  if (next) localStorage.setItem(TOKENS_KEY, JSON.stringify(next));
  else localStorage.removeItem(TOKENS_KEY);
  clearTimeout(refreshTimer);
  if (next) {
    const wait = Math.max(next.expiresAt - REFRESH_MARGIN_MS - Date.now(), 10_000);
    refreshTimer = setTimeout(() => void refresh(), wait);
  }
}

function loadTokens(): Tokens | null {
  try {
    const raw = localStorage.getItem(TOKENS_KEY);
    if (!raw) return null;
    const t = JSON.parse(raw) as Partial<Tokens>;
    if (typeof t.accessToken !== 'string' || typeof t.refreshToken !== 'string') return null;
    if (typeof t.expiresAt !== 'number') return null;
    return t as Tokens;
  } catch {
    return null;
  }
}

/** The token endpoint turned the request down (as opposed to a network
 *  failure or a server error, which may pass). */
class TokenRejected extends Error {}

async function tokenRequest(body: Record<string, string>): Promise<Record<string, unknown>> {
  if (!hosted) throw new Error('not hosted');
  const res = await fetch(`https://${hosted.authDomain}/oauth2/token`, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ client_id: hosted.clientId, ...body }),
  });
  if (res.status === 400 || res.status === 401) {
    // Only these errors mean the code or refresh token will never work; a
    // throttled (429) or otherwise failed request may pass when tried again.
    const err = await res
      .json()
      .then((j: { error?: unknown }) => j.error)
      .catch(() => undefined);
    if (err === 'invalid_grant' || err === 'invalid_client' || err === 'unauthorized_client') {
      throw new TokenRejected(`token endpoint: ${String(err)}`);
    }
  }
  if (!res.ok) throw new Error(`token endpoint HTTP ${res.status}`);
  return (await res.json()) as Record<string, unknown>;
}

function tokensFrom(json: Record<string, unknown>, refreshToken?: string): Tokens {
  const access = json.access_token;
  const refreshed = typeof json.refresh_token === 'string' ? json.refresh_token : refreshToken;
  const expiresIn = typeof json.expires_in === 'number' ? json.expires_in : 3600;
  if (typeof access !== 'string' || !refreshed) throw new Error('malformed token response');
  return { accessToken: access, refreshToken: refreshed, expiresAt: Date.now() + expiresIn * 1000 };
}

/**
 * Renew the access token. Only a refresh token the server turns down signs the
 * user out; on a network failure or a server error the tokens are kept and
 * the refresh is tried again shortly (a phone briefly offline stays signed in).
 */
async function refresh(): Promise<boolean> {
  if (!tokens) return false;
  try {
    const json = await tokenRequest({
      grant_type: 'refresh_token',
      refresh_token: tokens.refreshToken,
    });
    saveTokens(tokensFrom(json, tokens.refreshToken));
    return true;
  } catch (e) {
    if (e instanceof TokenRejected) {
      saveTokens(null);
      return false;
    }
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => void refresh(), REFRESH_RETRY_MS);
    return tokens.expiresAt > Date.now();
  }
}

/** Send the browser to Cognito's sign-in page. */
export async function signIn(): Promise<void> {
  if (!hosted) return;
  const verifier = randomString();
  const state = randomString();
  sessionStorage.setItem(VERIFIER_KEY, verifier);
  sessionStorage.setItem(STATE_KEY, state);
  const params = new URLSearchParams({
    response_type: 'code',
    client_id: hosted.clientId,
    redirect_uri: redirectUri(),
    scope: SCOPES,
    state,
    code_challenge: await challengeFor(verifier),
    code_challenge_method: 'S256',
  });
  window.location.assign(`https://${hosted.authDomain}/oauth2/authorize?${params}`);
}

/**
 * Revoke the refresh token, then forget the tokens and end the Cognito
 * session (Cognito's /logout does not revoke tokens already issued). Resolves
 * to false, keeping the tokens so the user can try again, if the revocation
 * did not go through.
 */
export async function signOut(): Promise<boolean> {
  if (!hosted) return true;
  const refreshToken = tokens?.refreshToken;
  if (refreshToken) {
    try {
      const res = await fetch(`https://${hosted.authDomain}/oauth2/revoke`, {
        method: 'POST',
        headers: { 'content-type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ token: refreshToken, client_id: hosted.clientId }),
        signal: AbortSignal.timeout(10_000),
      });
      if (!res.ok) return false;
    } catch {
      return false;
    }
  }
  saveTokens(null);
  const params = new URLSearchParams({ client_id: hosted.clientId, logout_uri: redirectUri() });
  window.location.assign(`https://${hosted.authDomain}/logout?${params}`);
  return true;
}

/**
 * Finish a sign-in redirect (?code=...), if this page load is one. Throws if
 * it is one and it failed: the caller must not start another sign-in on its
 * own, or a failure that repeats would bounce between the two pages forever.
 */
async function completeSignIn(): Promise<void> {
  const url = new URL(window.location.href);
  const code = url.searchParams.get('code');
  const state = url.searchParams.get('state');
  const error = url.searchParams.get('error');
  if (!code && !error) return;
  const verifier = sessionStorage.getItem(VERIFIER_KEY);
  const expected = sessionStorage.getItem(STATE_KEY);
  if (error && (!state || state !== expected)) {
    // Not the answer to our sign-in (e.g. a crafted link): ignore it and keep
    // any sign-in in progress.
    window.history.replaceState(null, '', url.pathname);
    return;
  }
  sessionStorage.removeItem(VERIFIER_KEY);
  sessionStorage.removeItem(STATE_KEY);
  window.history.replaceState(null, '', url.pathname);
  if (error) throw new Error(`ログインできませんでした（${error}）`);
  if (!code || !verifier || !state || state !== expected) {
    throw new Error('ログインの確認に失敗しました');
  }
  const json = await tokenRequest({
    grant_type: 'authorization_code',
    code,
    redirect_uri: redirectUri(),
    code_verifier: verifier,
  });
  saveTokens(tokensFrom(json));
}

/**
 * Configure the API client. Resolves to false when the page is about to leave
 * for the sign-in page (render nothing then). Throws when a sign-in redirect
 * failed: show the error and let the user start again with signIn().
 */
export async function initRuntime(): Promise<boolean> {
  const devEndpoint = import.meta.env.VITE_CHAT_ENDPOINT ?? '';
  if (devEndpoint) {
    endpoint = devEndpoint.replace(/\/$/, '');
    demoKey = import.meta.env.VITE_DEMO_KEY ?? '';
    return true;
  }
  const res = await fetch('/config.json', { cache: 'no-store' });
  if (!res.ok) throw new Error(`config.json HTTP ${res.status}`);
  const config = (await res.json()) as Partial<HostedConfig>;
  if (!config.chatEndpoint || !config.authDomain || !config.clientId) {
    throw new Error('config.json is incomplete');
  }
  hosted = config as HostedConfig;
  endpoint = hosted.chatEndpoint.replace(/\/$/, '');

  await completeSignIn();
  if (!tokens) {
    const stored = loadTokens();
    if (stored) {
      tokens = stored;
      if (stored.expiresAt - REFRESH_MARGIN_MS > Date.now()) saveTokens(stored);
      else if (!(await refresh()) && tokens) {
        // Expired, and Cognito could not be reached to renew it.
        throw new Error('ログイン状態を更新できませんでした。通信状況を確かめてください');
      }
    }
  }
  if (!tokens) {
    await signIn();
    return false;
  }
  return true;
}
