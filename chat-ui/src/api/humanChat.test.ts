// State-machine tests for HumanChatSession (escalation, reconnect, leave/cancel).
// fetch, WebSocket and timers are fakes: each test drives the network by hand.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { HumanChatSession, type HumanChatCallbacks } from './humanChat';
import { initRuntime } from './runtime';

// Local-development mode: endpoint and demo key from the VITE_* test env.
beforeAll(async () => {
  await initRuntime();
});

// --- fake WebSocket -----------------------------------------------------------

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  sent: string[] = [];
  closed = false;

  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    if (this.closed) return;
    this.closed = true;
    this.onclose?.();
  }

  open(): void {
    this.onopen?.();
  }

  /** The server side dropped the connection. */
  drop(): void {
    this.onerror?.();
    this.close();
  }

  push(item: Record<string, unknown>): void {
    this.onmessage?.({ data: JSON.stringify({ topic: 'aws/chat', content: JSON.stringify(item) }) });
  }
}

const lastSocket = () => FakeWebSocket.instances[FakeWebSocket.instances.length - 1];

// --- fake fetch -----------------------------------------------------------------

interface Call {
  url: string;
  body: Record<string, unknown>;
  signal?: AbortSignal;
}

type Reply = { status: number; body?: unknown } | 'hang' | 'network-error';

let calls: Call[];
let replies: Map<string, Reply[]>;

/** Queue replies for a path (`/escalate`, `/participant/connection`, ...). */
function reply(path: string, ...rs: Reply[]): void {
  replies.set(path, [...(replies.get(path) ?? []), ...rs]);
}

function callsTo(path: string): Call[] {
  return calls.filter((c) => new URL(c.url).pathname === path);
}

const DEFAULTS: Record<string, Reply> = {
  '/escalate': {
    status: 200,
    body: { participantToken: 'pt', contactId: 'contact-1', region: 'ap-northeast-1' },
  },
  '/participant/connection': {
    status: 200,
    body: { Websocket: { Url: 'wss://ws.example' }, ConnectionCredentials: { ConnectionToken: 'ct' } },
  },
  '/participant/transcript': { status: 200, body: { Transcript: [] } },
  '/participant/disconnect': { status: 200, body: {} },
  '/participant/message': { status: 200, body: {} },
  '/escalate/cancel': { status: 200, body: { stopped: true } },
};

/** Which credential each route takes (ConnectParticipant API contract):
 *  the participant token only opens a connection; everything else uses the
 *  connection token; the chat API uses the demo key. */
const AUTH: Record<string, [header: string, value: string]> = {
  '/escalate': ['x-demo-key', 'demo-key'],
  '/escalate/cancel': ['x-demo-key', 'demo-key'],
  '/participant/connection': ['x-amz-bearer', 'pt'],
  '/participant/transcript': ['x-amz-bearer', 'ct'],
  '/participant/disconnect': ['x-amz-bearer', 'ct'],
  '/participant/message': ['x-amz-bearer', 'ct'],
};

function fakeFetch(url: string, init: RequestInit): Promise<Response> {
  const path = new URL(url).pathname;
  // Reject a request the real service would: wrong method or credential.
  const [header, value] = AUTH[path] ?? ['', ''];
  const headers = new Headers(init.headers);
  if (init.method !== 'POST' || !header || headers.get(header) !== value) {
    throw new Error(`unexpected request: ${init.method} ${path} ${header}=${headers.get(header)}`);
  }
  if (headers.get('content-type') !== 'application/json') {
    throw new Error(`unexpected content-type on ${path}`);
  }
  // Cleanup must survive a closing tab.
  if ((path === '/participant/disconnect' || path === '/escalate/cancel') && init.keepalive !== true) {
    throw new Error(`${path} without keepalive`);
  }
  const sent = JSON.parse(String(init.body ?? 'null'));
  const shapeOk: Record<string, (b: Record<string, unknown>) => boolean> = {
    '/escalate': (b) => typeof b.sessionId === 'string' && typeof b.requestId === 'string',
    '/escalate/cancel': (b) => typeof b.contactId === 'string' && typeof b.requestId === 'string',
    '/participant/connection': (b) =>
      JSON.stringify(b.Type) === JSON.stringify(['WEBSOCKET', 'CONNECTION_CREDENTIALS']),
    '/participant/transcript': (b) =>
      JSON.stringify(b) ===
      JSON.stringify({ MaxResults: 100, ScanDirection: 'BACKWARD', SortOrder: 'ASCENDING' }),
    '/participant/disconnect': (b) => JSON.stringify(b) === '{}',
    '/participant/message': (b) => b.ContentType === 'text/plain' && typeof b.Content === 'string',
  };
  if (!sent || !shapeOk[path](sent)) throw new Error(`unexpected body on ${path}: ${init.body}`);
  calls.push({ url, body: JSON.parse(String(init.body ?? '{}')), signal: init.signal ?? undefined });
  const queued = replies.get(path);
  const r = queued && queued.length ? queued.shift()! : DEFAULTS[path];
  if (r === 'network-error') return Promise.reject(new TypeError('Failed to fetch'));
  if (r === 'hang') {
    return new Promise((_, reject) => {
      init.signal?.addEventListener('abort', () => reject(new DOMException('timeout', 'TimeoutError')));
    });
  }
  return Promise.resolve(
    new Response(JSON.stringify(r.body ?? {}), {
      status: r.status,
      headers: { 'content-type': 'application/json' },
    }),
  );
}

/** AbortSignal.timeout on the (faked) timer queue, so tests control it. */
function fakeTimeout(ms: number): AbortSignal {
  const c = new AbortController();
  setTimeout(() => c.abort(new DOMException('timeout', 'TimeoutError')), ms);
  return c.signal;
}

// --- harness --------------------------------------------------------------------

function newSession() {
  const events: string[] = [];
  const messages: string[] = [];
  const cb: HumanChatCallbacks = {
    onMessage: (m) => messages.push(m.text),
    onAgentJoined: (n) => events.push(`joined:${n}`),
    onEnded: (reason) => events.push(`ended:${reason ?? ''}`),
    onError: (m) => events.push(`error:${m}`),
    onSettled: () => events.push('settled'),
  };
  return { session: new HumanChatSession(cb), events, messages };
}

/** Let pending promise callbacks run without moving the clock much. */
const flush = () => vi.advanceTimersByTimeAsync(0);

/** Start a session and open its websocket; resolves once connected. */
async function connected() {
  const h = newSession();
  const started = h.session.start('session-1');
  await flush();
  lastSocket().open();
  await started;
  return h;
}

beforeEach(() => {
  vi.useFakeTimers();
  calls = [];
  replies = new Map();
  FakeWebSocket.instances = [];
  vi.stubGlobal('fetch', vi.fn(fakeFetch));
  vi.stubGlobal('WebSocket', FakeWebSocket);
  vi.spyOn(AbortSignal, 'timeout').mockImplementation(fakeTimeout);
});

afterEach(() => {
  vi.useRealTimers();
});

// --- tests ----------------------------------------------------------------------

describe('start', () => {
  it('escalates with a requestId, connects and subscribes', async () => {
    const { events } = await connected();

    const [esc] = callsTo('/escalate');
    expect(esc.body.sessionId).toBe('session-1');
    expect(String(esc.body.requestId)).toMatch(/^[0-9a-f-]{36}$/);
    expect(callsTo('/participant/connection')).toHaveLength(1);
    expect(JSON.parse(lastSocket().sent[0])).toEqual({
      topic: 'aws/subscribe',
      content: { topics: ['aws/chat'] },
    });
    expect(events).toEqual([]);
  });

  it('retries /escalate once with the same requestId after a 5xx', async () => {
    reply('/escalate', { status: 502 });
    await connected();

    const [first, second] = callsTo('/escalate');
    expect(second.body.requestId).toBe(first.body.requestId);
  });

  it('retries /escalate once with the same requestId after a timeout', async () => {
    reply('/escalate', 'hang');
    const { session } = newSession();
    const started = session.start('session-1');
    await vi.advanceTimersByTimeAsync(15_000);
    lastSocket().open();
    await started;

    const [first, second] = callsTo('/escalate');
    expect(second.body.requestId).toBe(first.body.requestId);
  });

  it('does not retry /escalate on a 4xx', async () => {
    reply('/escalate', { status: 401 });
    const { session } = newSession();

    await expect(session.start('session-1')).rejects.toThrow('HTTP 401');
    expect(callsTo('/escalate')).toHaveLength(1);
  });

  it('tries the participant connection twice before giving up', async () => {
    reply('/participant/connection', { status: 500 });
    const { session } = newSession();
    const started = session.start('session-1');
    await vi.advanceTimersByTimeAsync(1_000);
    lastSocket().open();
    await started;

    expect(callsTo('/participant/connection')).toHaveLength(2);
  });

  it('stops the contact when the connection cannot be set up, without an ended notice', async () => {
    reply('/participant/connection', { status: 500 }, { status: 500 });
    const { session, events } = newSession();
    const started = session.start('session-1').catch((e: Error) => e);
    await vi.advanceTimersByTimeAsync(1_000);
    const err = await started;

    expect(err).toBeInstanceOf(Error);
    const [cancel] = callsTo('/escalate/cancel');
    expect(cancel.body).toEqual({
      contactId: 'contact-1',
      requestId: callsTo('/escalate')[0].body.requestId,
    });
    // The caller reports the failure from start(): no "ended" notice.
    expect(events).toEqual(['settled']);
  });

  it('stops the contact if the tab closed while /escalate was in flight', async () => {
    reply('/escalate', 'hang');
    const { session } = newSession();
    const started = session.start('session-1').catch(() => undefined);
    await flush();

    session.leaveNow(); // no contact id yet: nothing to cancel
    expect(callsTo('/escalate/cancel')).toHaveLength(0);

    // The retry is skipped while leaving, so the first response is awaited:
    // here it times out and nothing is ever created on our side.
    await vi.advanceTimersByTimeAsync(15_000);
    await started;
    expect(callsTo('/escalate')).toHaveLength(1);
  });

  it('cancels once the /escalate response arrives after leaveNow', async () => {
    let release: (r: Response) => void = () => undefined;
    vi.mocked(fetch).mockImplementationOnce((url, init) => {
      calls.push({ url: String(url), body: JSON.parse(String(init?.body)) });
      return new Promise((res) => (release = res));
    });
    const { session } = newSession();
    const started = session.start('session-1').catch(() => undefined);
    await flush();

    session.leaveNow();
    release(
      new Response(
        JSON.stringify({ participantToken: 'pt', contactId: 'contact-9', region: 'ap-northeast-1' }),
        { status: 200 },
      ),
    );
    await vi.advanceTimersByTimeAsync(0);
    await started;

    expect(callsTo('/participant/connection')).toHaveLength(0);
    expect(callsTo('/escalate/cancel')[0].body.contactId).toBe('contact-9');
  });
});

describe('messages', () => {
  it('surfaces agent messages and joins, not our own echoes, each once', async () => {
    const { events, messages } = await connected();
    const ws = lastSocket();

    ws.push({
      Id: 'j1',
      Type: 'EVENT',
      ContentType: 'application/vnd.amazonaws.connect.event.participant.joined',
      ParticipantRole: 'AGENT',
      DisplayName: '佐藤',
    });
    ws.push({ Id: 'm1', Type: 'MESSAGE', ParticipantRole: 'AGENT', Content: 'こんにちは' });
    ws.push({ Id: 'm1', Type: 'MESSAGE', ParticipantRole: 'AGENT', Content: 'こんにちは' });
    ws.push({ Id: 'm2', Type: 'MESSAGE', ParticipantRole: 'CUSTOMER', Content: '自分の発言' });

    expect(events).toEqual(['joined:佐藤']);
    expect(messages).toEqual(['こんにちは']);
  });

  it('ignores anything after chat.ended', async () => {
    const { events, messages } = await connected();
    const ws = lastSocket();

    ws.push({
      Id: 'e1',
      Type: 'EVENT',
      ContentType: 'application/vnd.amazonaws.connect.event.chat.ended',
    });
    ws.push({ Id: 'm1', Type: 'MESSAGE', ParticipantRole: 'AGENT', Content: '遅れて届いた' });

    expect(events).toEqual(['ended:', 'settled']);
    expect(messages).toEqual([]);
  });
});

describe('reconnect', () => {
  it('reconnects after a drop and shows what was missed, without duplicates', async () => {
    const { events, messages } = await connected();
    lastSocket().push({ Id: 'm1', Type: 'MESSAGE', ParticipantRole: 'AGENT', Content: '前' });
    reply('/participant/transcript', {
      status: 200,
      body: {
        Transcript: [
          { Id: 'm1', Type: 'MESSAGE', ParticipantRole: 'AGENT', Content: '前' },
          { Id: 'm2', Type: 'MESSAGE', ParticipantRole: 'AGENT', Content: '切断中' },
        ],
      },
    });

    lastSocket().drop();
    await vi.advanceTimersByTimeAsync(1_000);
    lastSocket().open();
    await flush();

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(messages).toEqual(['前', '切断中']);
    expect(events).toEqual([]);
  });

  it('uses the whole budget, then ends once with a reason', async () => {
    const { events } = await connected();
    reply('/participant/connection', { status: 500 }, { status: 500 });
    reply('/participant/disconnect', { status: 403 });

    lastSocket().drop();
    await vi.advanceTimersByTimeAsync(1_000 + 2_000);

    expect(callsTo('/participant/connection')).toHaveLength(1 + 2);
    expect(events).toEqual(['ended:オペレーターとの接続が切れました', 'settled']);
    expect(callsTo('/escalate/cancel')).toHaveLength(1); // disconnect was refused
  });

  it('gives a socket that stayed up 30 s a fresh budget', async () => {
    const { events } = await connected();
    for (let i = 0; i < 3; i++) {
      await vi.advanceTimersByTimeAsync(30_000);
      lastSocket().drop();
      await vi.advanceTimersByTimeAsync(1_000);
      lastSocket().open();
      await flush();
    }

    expect(FakeWebSocket.instances).toHaveLength(4);
    expect(events).toEqual([]);
  });

  it('drops a transcript that arrives after the chat ended', async () => {
    const { session, messages } = await connected();
    reply('/participant/transcript', 'hang');

    lastSocket().drop();
    await vi.advanceTimersByTimeAsync(1_000);
    lastSocket().open();
    await flush();
    await session.disconnect();
    await vi.advanceTimersByTimeAsync(10_000);

    expect(messages).toEqual([]);
  });
});

describe('leaving', () => {
  it('ends the chat for the user before the leave request finishes', async () => {
    const { session, events } = await connected();
    reply('/participant/disconnect', 'hang');

    const leaving = session.disconnect();
    expect(events).toEqual(['ended:']);
    await expect(session.sendMessage('まだ？')).rejects.toThrow();
    expect(callsTo('/participant/message')).toHaveLength(0);

    await vi.advanceTimersByTimeAsync(5_000); // leave request times out
    await leaving;
    expect(callsTo('/escalate/cancel')).toHaveLength(1);
  });

  it('does not reconnect when our own leave closes the socket', async () => {
    const { session } = await connected();
    reply('/participant/disconnect', 'hang');

    const leaving = session.disconnect();
    lastSocket().drop();
    await vi.advanceTimersByTimeAsync(10_000);
    await leaving;

    expect(callsTo('/participant/connection')).toHaveLength(1);
  });

  it('leaveNow still sends leave and cancel while a disconnect is in flight', async () => {
    const { session } = await connected();
    reply('/participant/disconnect', 'hang');

    void session.disconnect();
    session.leaveNow();

    expect(callsTo('/participant/disconnect')).toHaveLength(2);
    expect(callsTo('/escalate/cancel')).toHaveLength(1);
  });

  it('sends nothing more once Connect ended the chat', async () => {
    const { session } = await connected();
    lastSocket().push({
      Id: 'e1',
      Type: 'EVENT',
      ContentType: 'application/vnd.amazonaws.connect.event.chat.ended',
    });

    session.leaveNow();
    await session.disconnect();

    expect(callsTo('/participant/disconnect')).toHaveLength(0);
    expect(callsTo('/escalate/cancel')).toHaveLength(0);
  });

  it('retries cancel once on a 5xx, not on a 4xx', async () => {
    const a = await connected();
    reply('/participant/disconnect', { status: 500 }, { status: 500 });
    reply('/escalate/cancel', { status: 502 });
    await a.session.disconnect();
    expect(callsTo('/escalate/cancel')).toHaveLength(2);

    calls = [];
    const b = await connected();
    reply('/participant/disconnect', { status: 500 });
    reply('/escalate/cancel', { status: 401 });
    await b.session.disconnect();
    expect(callsTo('/escalate/cancel')).toHaveLength(1);
  });
});

describe('settled', () => {
  it('settles only after the leave/cancel requests finish', async () => {
    const { session, events } = await connected();
    reply('/participant/disconnect', 'hang');

    const leaving = session.disconnect();
    expect(events).toEqual(['ended:']);
    await vi.advanceTimersByTimeAsync(5_000);
    await leaving;
    expect(events).toEqual(['ended:', 'settled']);
  });

  it('settles at once when /escalate fails (no contact to stop)', async () => {
    reply('/escalate', { status: 401 });
    const { session, events } = newSession();

    await expect(session.start('session-1')).rejects.toThrow();
    expect(events).toEqual(['settled']);
  });

  it('settles when Connect ends the chat, and once only', async () => {
    const { session, events } = await connected();
    lastSocket().push({
      Id: 'e1',
      Type: 'EVENT',
      ContentType: 'application/vnd.amazonaws.connect.event.chat.ended',
    });
    session.leaveNow();

    expect(events).toEqual(['ended:', 'settled']);
  });

  it('settles after the connection-setup cleanup', async () => {
    reply('/participant/connection', { status: 500 }, { status: 500 });
    const { session, events } = newSession();
    const started = session.start('session-1').catch(() => undefined);
    await vi.advanceTimersByTimeAsync(1_000);
    await started;

    expect(events).toEqual(['settled']);
  });
});
