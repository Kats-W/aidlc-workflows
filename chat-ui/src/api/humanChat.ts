// Human-agent chat client for the escalation path (Phase 4, Q9).
//
// Flow (API shapes confirmed against the AWS API references):
//   1. POST {chat-api}/escalate            -> StartChatContact behind the scenes;
//      returns { participantToken, region }.
//   2. POST participant.connect.{region}.amazonaws.com/participant/connection
//      with X-Amz-Bearer: participantToken and Type [WEBSOCKET,
//      CONNECTION_CREDENTIALS] (the ConnectParticipant API is unsigned) ->
//      { Websocket.Url, ConnectionCredentials.ConnectionToken }.
//   3. Open the websocket and publish {"topic":"aws/subscribe",
//      "content":{"topics":["aws/chat"]}}; incoming frames are
//      {"topic":"aws/chat","content":"<json>"} where content carries
//      Type MESSAGE/EVENT, ContentType, Content, ParticipantRole, DisplayName.
//   4. Send with POST /participant/message using X-Amz-Bearer: ConnectionToken.
//
// Recovery:
//   - /escalate carries a per-hand-off requestId (the StartChatContact
//     ClientToken), so retrying a lost response returns the same contact
//     instead of queueing a second one.
//   - Setting up the participant connection is tried twice; a dropped
//     websocket is reconnected with backoff, at most MAX_RECONNECTS times
//     until the socket has stayed up for STABLE_MS.
//   - Giving up leaves as a participant; if Connect does not confirm that, the
//     contact is stopped through POST {chat-api}/escalate/cancel (which only
//     accepts the requestId the contact was started with), so no
//     customer-less chat is left in the queue.

export interface HumanMessage {
  role: 'agent' | 'system';
  text: string;
  displayName?: string;
}

export interface HumanChatCallbacks {
  onMessage?: (msg: HumanMessage) => void;
  onAgentJoined?: (displayName: string) => void;
  /** The chat is over; `reason` is set when it ended because of a failure. */
  onEnded?: (reason?: string) => void;
  onError?: (message: string) => void;
  /** Nothing is left to send for this chat (leave/cancel settled, Connect
   *  ended it, or no contact was ever started): the caller can drop it. */
  onSettled?: () => void;
}

const ENDPOINT = (import.meta.env.VITE_CHAT_ENDPOINT ?? '').replace(/\/$/, '');
const DEMO_KEY = import.meta.env.VITE_DEMO_KEY ?? '';

const EVENT_PREFIX = 'application/vnd.amazonaws.connect.event.';

/** Bound on each Connect request and on opening the websocket. */
const CONNECT_TIMEOUT_MS = 10_000;
/** Bound on /escalate: the server spends up to 4 s on the summary first. */
const ESCALATE_TIMEOUT_MS = 15_000;
/** Bound on each leave/cancel request, so giving up never hangs the UI. */
const CLEANUP_TIMEOUT_MS = 5_000;
/** Reconnects allowed before the socket has stayed up for STABLE_MS. */
const MAX_RECONNECTS = 2;
const STABLE_MS = 30_000;

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function demoHeaders(): Record<string, string> {
  return {
    'content-type': 'application/json',
    ...(DEMO_KEY ? { 'x-demo-key': DEMO_KEY } : {}),
  };
}

interface ChatItem {
  Id?: string;
  Type?: string;
  ContentType?: string;
  Content?: string;
  ParticipantRole?: string;
  DisplayName?: string;
}

export class HumanChatSession {
  private ws: WebSocket | null = null;
  private participantToken = '';
  private contactId = '';
  /** Per-hand-off id: ClientToken for /escalate, ownership proof for cancel. */
  private readonly requestId = crypto.randomUUID();
  private reconnecting = false;
  private reconnects = 0;
  private openedAt = 0;
  /** Bumped per websocket, so a transcript fetched for an old one is dropped. */
  private generation = 0;
  /** Ids of chat items already handled, so a post-reconnect transcript sync
   *  does not show a message twice. */
  private seen = new Set<string>();
  private connectionToken = '';
  private participantEndpoint = '';
  private cb: HumanChatCallbacks;
  private closed = false;
  /** Set synchronously when we start leaving, before cleanup requests finish:
   *  a socket closed by our own DisconnectParticipant must not trigger a
   *  reconnect, nor a "connection lost" notice. */
  private closing = false;
  /** Leave/cancel requests are settled (or the chat ended on Connect's side):
   *  leaveNow() has nothing left to send. */
  private cleanedUp = false;
  /** True once the websocket reached `open`; gates onEnded/onError so a
   *  connection that never established doesn't fire "chat ended". */
  private connected = false;

  constructor(cb: HumanChatCallbacks) {
    this.cb = cb;
  }

  /** Escalate via the chat API, then open the participant websocket. */
  async start(sessionId: string): Promise<void> {
    let escalated: { participantToken: string; contactId: string; region: string };
    try {
      if (!ENDPOINT) throw new Error('VITE_CHAT_ENDPOINT が設定されていません');
      escalated = await this.escalate(sessionId);
      if (!escalated.participantToken) throw new Error('接続情報を取得できませんでした');
    } catch (e) {
      // No contact id reached us, so there is nothing we could stop.
      this.settle();
      throw e;
    }
    const { participantToken, contactId, region } = escalated;
    this.participantToken = participantToken;
    this.contactId = contactId ?? '';
    this.participantEndpoint = `https://participant.connect.${region}.amazonaws.com`;

    try {
      if (this.leaving) throw new Error('chat already closed');
      try {
        await this.connect();
      } catch (e) {
        if (this.leaving) throw e;
        await sleep(1_000);
        await this.connect();
      }
    } catch (e) {
      // The contact was already started: stop it so the agent isn't handed a
      // ghost chat the customer can never see. If leaveNow() already ran it
      // had no contact id yet, so stop the contact now that we have one.
      if (this.closing) {
        await this.cancelContact();
        this.settle();
      } else {
        await this.abandon();
      }
      throw e;
    }
  }

  /** POST /escalate, retried once with the same requestId (idempotent). */
  private async escalate(
    sessionId: string,
  ): Promise<{ participantToken: string; contactId: string; region: string }> {
    const attempt = async () => {
      const res = await fetch(`${ENDPOINT}/escalate`, {
        method: 'POST',
        headers: demoHeaders(),
        body: JSON.stringify({ sessionId, requestId: this.requestId }),
        signal: AbortSignal.timeout(ESCALATE_TIMEOUT_MS),
      });
      if (!res.ok) {
        const err = new Error(`接続に失敗しました (HTTP ${res.status})`);
        // 4xx will not change on retry; 5xx / network errors might.
        (err as Error & { retry?: boolean }).retry = res.status >= 500;
        throw err;
      }
      return (await res.json()) as { participantToken: string; contactId: string; region: string };
    };
    try {
      return await attempt();
    } catch (e) {
      const retry = (e as Error & { retry?: boolean }).retry ?? true;
      if (!retry || this.leaving) throw e;
      return attempt();
    }
  }

  /** Create a participant connection and open its websocket (also used to reconnect). */
  private async connect(): Promise<void> {
    const connRes = await fetch(`${this.participantEndpoint}/participant/connection`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-amz-bearer': this.participantToken,
      },
      body: JSON.stringify({ Type: ['WEBSOCKET', 'CONNECTION_CREDENTIALS'] }),
      signal: AbortSignal.timeout(CONNECT_TIMEOUT_MS),
    });
    if (!connRes.ok) throw new Error(`接続の確立に失敗しました (HTTP ${connRes.status})`);
    const conn = (await connRes.json()) as {
      Websocket?: { Url?: string };
      ConnectionCredentials?: { ConnectionToken?: string };
    };
    const wsUrl = conn.Websocket?.Url;
    const token = conn.ConnectionCredentials?.ConnectionToken ?? '';
    if (!wsUrl || !token) throw new Error('接続情報が不完全です');
    // disconnect() may have run while we were waiting: don't revive the chat.
    if (this.leaving) throw new Error('chat already closed');
    this.connectionToken = token;
    await this.openWebsocket(wsUrl);
  }

  /** The websocket dropped unexpectedly: reconnect with backoff, else give up. */
  private async recover(): Promise<void> {
    if (this.reconnecting || this.leaving) return;
    // A socket that stayed up long enough earns a fresh reconnect budget.
    if (Date.now() - this.openedAt >= STABLE_MS) this.reconnects = 0;
    this.reconnecting = true;
    let ok = false;
    try {
      while (!ok && this.reconnects < MAX_RECONNECTS) {
        this.reconnects += 1;
        await sleep(1_000 * 2 ** (this.reconnects - 1));
        if (this.leaving) return;
        try {
          await this.connect();
          ok = true;
        } catch {
          // try again while the budget lasts
        }
      }
    } finally {
      this.reconnecting = false;
    }
    if (!ok) {
      if (!this.leaving) await this.abandon('オペレーターとの接続が切れました');
      return;
    }
    await this.syncTranscript();
  }

  /** After a reconnect, show what arrived while the socket was down. */
  private async syncTranscript(): Promise<void> {
    const generation = this.generation;
    try {
      const res = await fetch(`${this.participantEndpoint}/participant/transcript`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-amz-bearer': this.connectionToken,
        },
        // Newest 100 items, oldest first; older ones were shown before the drop.
        body: JSON.stringify({ MaxResults: 100, ScanDirection: 'BACKWARD', SortOrder: 'ASCENDING' }),
        signal: AbortSignal.timeout(CONNECT_TIMEOUT_MS),
      });
      if (!res.ok) return;
      const body = (await res.json()) as { Transcript?: ChatItem[] };
      // Ended or replaced while fetching: these items belong to no live chat.
      if (this.closed || generation !== this.generation) return;
      // Only the newest 100 items are fetched; a longer outage can miss older ones.
      for (const item of body.Transcript ?? []) this.handle(item);
    } catch {
      // Best-effort: live messages keep arriving on the new socket.
    }
  }

  /** Give up on the chat: leave as a participant and stop the contact server-side. */
  private async abandon(reason?: string): Promise<void> {
    if (this.leaving) return;
    this.closing = true;
    // End the chat for the user now; the leave/cancel requests that follow
    // can take seconds and must not leave the UI looking connected.
    this.end(reason);
    const left = await this.disconnectParticipant();
    if (!left) await this.cancelContact();
    this.settle();
  }

  private openWebsocket(url: string): Promise<void> {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(url);
      this.ws = ws;
      this.generation += 1;
      const timer = setTimeout(() => {
        ws.close();
        reject(new Error('websocket open timed out'));
      }, CONNECT_TIMEOUT_MS);
      ws.onopen = () => {
        clearTimeout(timer);
        if (this.leaving) {
          // disconnect() ran while this socket was opening.
          ws.close();
          reject(new Error('chat already closed'));
          return;
        }
        this.connected = true;
        this.openedAt = Date.now();
        // Required subscription frame; chat traffic arrives on aws/chat.
        ws.send(JSON.stringify({ topic: 'aws/subscribe', content: { topics: ['aws/chat'] } }));
        resolve();
      };
      ws.onerror = () => {
        // An error is followed by close: recover() reports the outcome once,
        // so the user does not see "error", "dropped" and "ended" in a row.
        clearTimeout(timer);
        reject(new Error('websocket error'));
      };
      ws.onclose = () => {
        // Ignore a socket we already replaced (reconnect) or closed ourselves.
        if (this.ws !== ws || this.leaving) return;
        if (this.connected) void this.recover();
      };
      ws.onmessage = (ev) => this.dispatch(ev.data as string);
    });
  }

  private dispatch(raw: string): void {
    let frame: { topic?: string; content?: string };
    try {
      frame = JSON.parse(raw);
    } catch {
      return;
    }
    if (frame.topic !== 'aws/chat' || !frame.content) return;

    let item: ChatItem;
    try {
      item = JSON.parse(frame.content);
    } catch {
      return;
    }
    this.handle(item);
  }

  /** Surface one chat item (live or from the transcript) at most once. */
  private handle(item: ChatItem): void {
    // A queued frame or later transcript item must not follow "chat ended".
    if (this.closed) return;
    if (item.Id) {
      if (this.seen.has(item.Id)) return;
      this.seen.add(item.Id);
    }

    if (item.Type === 'MESSAGE') {
      // Our own sends echo back with ParticipantRole CUSTOMER — the UI already
      // rendered those locally, so only surface agent/system messages.
      const role = item.ParticipantRole;
      if (role === 'AGENT') {
        this.cb.onMessage?.({
          role: 'agent',
          text: item.Content ?? '',
          displayName: item.DisplayName,
        });
      } else if (role === 'SYSTEM') {
        this.cb.onMessage?.({ role: 'system', text: item.Content ?? '' });
      }
      return;
    }

    if (item.Type === 'EVENT' && item.ContentType?.startsWith(EVENT_PREFIX)) {
      const event = item.ContentType.slice(EVENT_PREFIX.length);
      if (event === 'participant.joined' && item.ParticipantRole === 'AGENT') {
        this.cb.onAgentJoined?.(item.DisplayName ?? 'オペレーター');
      } else if (event === 'chat.ended') {
        // Connect ended it: no leave/cancel is needed.
        this.end();
        this.settle();
      }
    }
  }

  /** Send a customer message over the ConnectParticipant REST API. */
  async sendMessage(text: string): Promise<void> {
    if (this.leaving) throw new Error('オペレーターとのチャットは終了しました');
    const res = await fetch(`${this.participantEndpoint}/participant/message`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-amz-bearer': this.connectionToken,
      },
      body: JSON.stringify({ ContentType: 'text/plain', Content: text }),
      signal: AbortSignal.timeout(CONNECT_TIMEOUT_MS),
    });
    if (!res.ok) throw new Error(`送信に失敗しました (HTTP ${res.status})`);
  }

  /** Leave the chat: notify Connect, then close the websocket. */
  async disconnect(): Promise<void> {
    await this.abandon();
  }

  /** Tab is closing: fire leave and cancel together, without waiting on either
   *  (the page may be gone before a sequential fallback could run). */
  leaveNow(): void {
    // Also while an ordinary disconnect is still in flight: its sequential
    // cancel fallback would not survive the page going away. Both requests
    // are idempotent, so sending them again is harmless.
    if (this.cleanedUp) return;
    this.closing = true;
    void this.disconnectParticipant();
    void this.cancelContact(false);
    this.end();
    this.settle(); // fire-and-forget: nothing more this page can do
  }

  /** DisconnectParticipant; true when Connect confirmed it. */
  private async disconnectParticipant(): Promise<boolean> {
    const token = this.connectionToken;
    if (!token) return false;
    try {
      // keepalive lets the request survive a closing tab.
      const res = await fetch(`${this.participantEndpoint}/participant/disconnect`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-amz-bearer': token,
        },
        body: JSON.stringify({}),
        keepalive: true,
        signal: AbortSignal.timeout(CLEANUP_TIMEOUT_MS),
      });
      return res.ok;
    } catch {
      return false;
    }
  }

  /** Stop the contact through the chat API (fallback when we cannot leave as a
   *  participant); retried once unless `retry` is false. */
  private async cancelContact(retry = true): Promise<void> {
    if (!this.contactId) return;
    for (let attempt = 0; attempt < (retry ? 2 : 1); attempt++) {
      try {
        const res = await fetch(`${ENDPOINT}/escalate/cancel`, {
          method: 'POST',
          headers: demoHeaders(),
          body: JSON.stringify({ contactId: this.contactId, requestId: this.requestId }),
          keepalive: true,
          signal: AbortSignal.timeout(CLEANUP_TIMEOUT_MS),
        });
        if (res.ok) return;
        // 4xx (bad key, malformed request) will not succeed on retry.
        if (res.status < 500) return;
      } catch {
        // network error / timeout: retry below
      }
    }
    // Still unconfirmed: the agent ends a chat whose customer never answers
    // (operator rule in aidlc-docs/operations/connect-setup-guide.md).
  }

  private settle(): void {
    if (this.cleanedUp) return;
    this.cleanedUp = true;
    this.cb.onSettled?.();
  }

  private get leaving(): boolean {
    return this.closing || this.closed;
  }

  private end(reason?: string): void {
    const notify = this.connected && !this.closed;
    this.closed = true;
    this.ws?.close();
    this.ws = null;
    if (notify) this.cb.onEnded?.(reason);
  }
}
