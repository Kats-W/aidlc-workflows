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
// Recovery: if the connection cannot be set up after the contact was started,
// or the websocket drops and one reconnect (step 2 again with the same
// participant token) fails, the contact is stopped through POST
// {chat-api}/escalate/cancel so no customer-less chat is left in the queue.

export interface HumanMessage {
  role: 'agent' | 'system';
  text: string;
  displayName?: string;
}

export interface HumanChatCallbacks {
  onMessage?: (msg: HumanMessage) => void;
  onAgentJoined?: (displayName: string) => void;
  onEnded?: () => void;
  onError?: (message: string) => void;
}

const ENDPOINT = (import.meta.env.VITE_CHAT_ENDPOINT ?? '').replace(/\/$/, '');
const DEMO_KEY = import.meta.env.VITE_DEMO_KEY ?? '';

const EVENT_PREFIX = 'application/vnd.amazonaws.connect.event.';

/** Bound on each Connect request and on opening the websocket. */
const CONNECT_TIMEOUT_MS = 10_000;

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
  private reconnecting = false;
  /** Ids of chat items already handled, so a post-reconnect transcript sync
   *  does not show a message twice. */
  private seen = new Set<string>();
  private connectionToken = '';
  private participantEndpoint = '';
  private cb: HumanChatCallbacks;
  private closed = false;
  /** True once the websocket reached `open`; gates onEnded/onError so a
   *  connection that never established doesn't fire "chat ended". */
  private connected = false;

  constructor(cb: HumanChatCallbacks) {
    this.cb = cb;
  }

  /** Escalate via the chat API, then open the participant websocket. */
  async start(sessionId: string): Promise<void> {
    if (!ENDPOINT) throw new Error('VITE_CHAT_ENDPOINT が設定されていません');

    const escalateRes = await fetch(`${ENDPOINT}/escalate`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        ...(DEMO_KEY ? { 'x-demo-key': DEMO_KEY } : {}),
      },
      body: JSON.stringify({ sessionId }),
      signal: AbortSignal.timeout(CONNECT_TIMEOUT_MS),
    });
    if (!escalateRes.ok) throw new Error(`接続に失敗しました (HTTP ${escalateRes.status})`);
    const { participantToken, contactId, region } = (await escalateRes.json()) as {
      participantToken: string;
      contactId: string;
      region: string;
    };
    if (!participantToken) throw new Error('接続情報を取得できませんでした');
    this.participantToken = participantToken;
    this.contactId = contactId ?? '';
    this.participantEndpoint = `https://participant.connect.${region}.amazonaws.com`;

    try {
      await this.connect();
    } catch (e) {
      // The contact was already started: stop it so the agent isn't handed a
      // ghost chat the customer can never see.
      await this.abandon();
      throw e;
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
    if (this.closed) throw new Error('chat already closed');
    this.connectionToken = token;
    await this.openWebsocket(wsUrl);
  }

  /** The websocket dropped unexpectedly: reconnect once, else stop the contact. */
  private async recover(): Promise<void> {
    if (this.reconnecting || this.closed) return;
    this.reconnecting = true;
    try {
      await this.connect();
    } catch {
      if (!this.closed) {
        this.cb.onError?.('オペレーターとの接続が切れました');
        await this.abandon();
      }
      return;
    } finally {
      this.reconnecting = false;
    }
    await this.syncTranscript();
  }

  /** After a reconnect, show what arrived while the socket was down. */
  private async syncTranscript(): Promise<void> {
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
      for (const item of body.Transcript ?? []) this.handle(item);
    } catch {
      // Best-effort: live messages keep arriving on the new socket.
    }
  }

  /** Give up on the chat: leave as a participant and stop the contact server-side. */
  private async abandon(): Promise<void> {
    const left = await this.disconnectParticipant();
    if (!left) await this.cancelContact();
    this.end();
  }

  private openWebsocket(url: string): Promise<void> {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(url);
      this.ws = ws;
      const timer = setTimeout(() => {
        ws.close();
        reject(new Error('websocket open timed out'));
      }, CONNECT_TIMEOUT_MS);
      ws.onopen = () => {
        clearTimeout(timer);
        if (this.closed) {
          // disconnect() ran while this socket was opening.
          ws.close();
          reject(new Error('chat already closed'));
          return;
        }
        this.connected = true;
        // Required subscription frame; chat traffic arrives on aws/chat.
        ws.send(JSON.stringify({ topic: 'aws/subscribe', content: { topics: ['aws/chat'] } }));
        resolve();
      };
      ws.onerror = () => {
        // Before `open` the caller's await rejects — surfacing the error there
        // is enough; onError/onEnded only fire for an established chat.
        // During a reconnect, recover() reports the outcome itself.
        clearTimeout(timer);
        if (this.connected && !this.closed && !this.reconnecting) {
          this.cb.onError?.('チャット接続でエラーが発生しました');
        }
        reject(new Error('websocket error'));
      };
      ws.onclose = () => {
        // Ignore a socket we already replaced (reconnect) or closed ourselves.
        if (this.ws !== ws || this.closed) return;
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
        this.end();
      }
    }
  }

  /** Send a customer message over the ConnectParticipant REST API. */
  async sendMessage(text: string): Promise<void> {
    const res = await fetch(`${this.participantEndpoint}/participant/message`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-amz-bearer': this.connectionToken,
      },
      body: JSON.stringify({ ContentType: 'text/plain', Content: text }),
    });
    if (!res.ok) throw new Error(`送信に失敗しました (HTTP ${res.status})`);
  }

  /** Leave the chat: notify Connect, then close the websocket. */
  async disconnect(): Promise<void> {
    const left = await this.disconnectParticipant();
    if (!left) await this.cancelContact();
    this.end();
  }

  /** DisconnectParticipant; true when Connect confirmed it. */
  private async disconnectParticipant(): Promise<boolean> {
    const token = this.connectionToken;
    if (!token) return false;
    try {
      // keepalive lets the request survive a closing tab (beforeunload path).
      const res = await fetch(`${this.participantEndpoint}/participant/disconnect`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-amz-bearer': token,
        },
        body: JSON.stringify({}),
        keepalive: true,
      });
      return res.ok;
    } catch {
      return false;
    }
  }

  /** Stop the contact through the chat API (fallback when we cannot leave as a participant). */
  private async cancelContact(): Promise<void> {
    if (!this.contactId) return;
    try {
      await fetch(`${ENDPOINT}/escalate/cancel`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          ...(DEMO_KEY ? { 'x-demo-key': DEMO_KEY } : {}),
        },
        body: JSON.stringify({ contactId: this.contactId }),
        keepalive: true,
      });
    } catch {
      // Best-effort: an unattended chat also times out server-side.
    }
  }

  private end(): void {
    const notify = this.connected && !this.closed;
    this.closed = true;
    this.ws?.close();
    this.ws = null;
    if (notify) this.cb.onEnded?.();
  }
}
