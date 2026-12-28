import { useEffect, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import { streamChat, type Source } from './api/chatClient';
import { HumanChatSession } from './api/humanChat';
import { isHosted, signOut } from './api/runtime';
import { answerComponents, remarkPlugins } from './markdown';

interface Message {
  role: 'user' | 'assistant' | 'agent' | 'system';
  text: string;
  sources?: Source[];
  streaming?: boolean;
  error?: boolean;
  displayName?: string;
}

type HumanMode = 'none' | 'connecting' | 'connected';

const SUGGESTIONS = [
  '住宅ローンの金利を教えて',
  '外貨預金の手数料は？',
  '口座開設の方法を知りたい',
];

export function App() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [humanMode, setHumanMode] = useState<HumanMode>('none');
  const [signingOut, setSigningOut] = useState(false);
  const sessionId = useRef<string>(crypto.randomUUID());
  const humanSession = useRef<HumanChatSession | null>(null);
  /** Every hand-off whose leave/cancel has not settled yet, including one
   *  still cleaning up after a newer hand-off replaced humanSession. */
  const unsettled = useRef(new Set<HumanChatSession>());
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
  }, [messages]);

  // Leave the human chat if the tab closes mid-conversation (also while it is
  // still connecting). pagehide also fires where beforeunload does not (mobile).
  useEffect(() => {
    const leave = () => unsettled.current.forEach((s) => s.leaveNow());
    window.addEventListener('pagehide', leave);
    window.addEventListener('beforeunload', leave);
    return () => {
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('beforeunload', leave);
    };
  }, []);

  const append = (msg: Message) => setMessages((m) => [...m, msg]);

  async function send(text: string) {
    const message = text.trim();
    if (!message || busy) return;

    if (humanMode === 'connected' && humanSession.current) {
      setInput('');
      append({ role: 'user', text: message });
      try {
        await humanSession.current.sendMessage(message);
      } catch (e) {
        append({ role: 'system', text: (e as Error).message, error: true });
      }
      return;
    }

    setInput('');
    setBusy(true);
    setMessages((m) => [
      ...m,
      { role: 'user', text: message },
      { role: 'assistant', text: '', streaming: true },
    ]);

    const patchLast = (fn: (m: Message) => Message) =>
      setMessages((all) => {
        const next = [...all];
        next[next.length - 1] = fn(next[next.length - 1]);
        return next;
      });

    await streamChat(message, sessionId.current, {
      onSources: (sources) => patchLast((m) => ({ ...m, sources })),
      onToken: (t) => patchLast((m) => ({ ...m, text: m.text + t })),
      onDone: () => patchLast((m) => ({ ...m, streaming: false })),
      onError: (msg) =>
        patchLast((m) => ({ ...m, text: m.text || msg, streaming: false, error: true })),
    });
    setBusy(false);
  }

  async function escalate() {
    if (humanMode !== 'none' || busy) return;
    setHumanMode('connecting');
    append({ role: 'system', text: 'オペレーターにおつなぎしています…' });

    const session: HumanChatSession = new HumanChatSession({
      onMessage: (msg) => append({ role: msg.role, text: msg.text, displayName: msg.displayName }),
      onAgentJoined: (name) =>
        append({ role: 'system', text: `${name} が入室しました。` }),
      onEnded: (reason) => {
        // Its leave/cancel may still be in flight: tab close reaches it via
        // `unsettled`, and onSettled releases it.
        if (humanSession.current === session) humanSession.current = null;
        setHumanMode('none');
        append(
          reason
            ? { role: 'system', text: `${reason}。AI チャットに戻ります。`, error: true }
            : { role: 'system', text: 'オペレーターとのチャットが終了しました。AI チャットに戻ります。' },
        );
      },
      onError: (msg) => append({ role: 'system', text: msg, error: true }),
      onSettled: () => {
        unsettled.current.delete(session);
        if (humanSession.current === session) humanSession.current = null;
      },
    });
    // Tracked before start() so closing the tab while connecting cleans up.
    unsettled.current.add(session);
    humanSession.current = session;
    try {
      await session.start(sessionId.current);
      setHumanMode('connected');
    } catch (e) {
      if (humanSession.current === session) humanSession.current = null;
      setHumanMode('none');
      append({
        role: 'system',
        text: `オペレーターへの接続に失敗しました: ${(e as Error).message}`,
        error: true,
      });
    }
  }

  async function leaveHumanChat() {
    const session = humanSession.current;
    if (!session) return;
    await session.disconnect();
  }

  return (
    <div className="app">
      <header className="header">
        <div className="brand">AI カスタマーサポート</div>
        <div className="subtitle">日本語 RAG 技術デモ</div>
        {humanMode === 'connected' ? (
          <button className="escalate" onClick={leaveHumanChat}>
            AI チャットに戻る
          </button>
        ) : (
          <button
            className="escalate"
            onClick={escalate}
            disabled={humanMode === 'connecting' || busy}
          >
            {humanMode === 'connecting' ? '接続中…' : 'オペレーターに相談'}
          </button>
        )}
        {isHosted() && (
          <button
            className="signout"
            disabled={humanMode !== 'none' || signingOut}
            onClick={async () => {
              setSigningOut(true);
              if (!(await signOut())) {
                setSigningOut(false);
                append({
                  role: 'system',
                  text: 'ログアウトできませんでした。もう一度お試しください',
                  error: true,
                });
              }
            }}
          >
            ログアウト
          </button>
        )}
      </header>

      <div className="notice" role="note">
        ⚠️ 非公式の技術デモです。実在の金融機関とは一切関係がなく、回答は AI 生成のため
        正確性を保証しません。
      </div>

      {humanMode === 'connected' && (
        <div className="human-banner" role="status">
          👤 オペレーターとのチャット中です
        </div>
      )}

      <div className="messages" ref={scrollRef}>
        {messages.length === 0 && (
          <div className="empty">
            <p>ご質問をどうぞ。よくある質問の例：</p>
            <div className="suggestions">
              {SUGGESTIONS.map((s) => (
                <button key={s} className="chip" onClick={() => send(s)} disabled={busy}>
                  {s}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((m, i) =>
          m.role === 'system' ? (
            <div
              key={i}
              className={`system-note ${m.error ? 'error' : ''} ${m.text.includes('\n') ? 'multiline' : ''}`}
            >
              {m.text}
            </div>
          ) : (
            <div key={i} className={`row ${m.role === 'user' ? 'user' : 'other'}`}>
              <div
                className={`bubble ${m.role === 'user' ? 'user' : m.role === 'agent' ? 'agent' : 'assistant'} ${m.error ? 'error' : ''}`}
              >
                {m.role === 'agent' && (
                  <div className="agent-name">{m.displayName || 'オペレーター'}</div>
                )}
                {m.text ? (
                  m.role === 'assistant' && !m.error ? (
                    <div className="markdown">
                      <ReactMarkdown
                        remarkPlugins={remarkPlugins}
                        components={answerComponents((m.sources ?? []).map((s) => s.url))}
                      >
                        {m.text}
                      </ReactMarkdown>
                    </div>
                  ) : (
                    m.text
                  )
                ) : m.streaming ? (
                  <span className="dots">●●●</span>
                ) : (
                  ''
                )}
                {m.role === 'assistant' && m.sources && m.sources.length > 0 && (
                  <div className="sources">
                    <span className="sources-label">参照元</span>
                    <ul>
                      {m.sources.map((s) => (
                        <li key={s.url}>
                          <a href={s.url} target="_blank" rel="noreferrer" title={s.url}>
                            {s.title || s.url}
                          </a>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            </div>
          ),
        )}
      </div>

      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault();
          send(input);
        }}
      >
        <input
          className="text-input"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder={humanMode === 'connected' ? 'オペレーターへのメッセージ…' : 'メッセージを入力…'}
          disabled={busy || humanMode === 'connecting'}
          aria-label="メッセージ"
        />
        <button
          className="send"
          type="submit"
          disabled={busy || humanMode === 'connecting' || !input.trim()}
        >
          送信
        </button>
      </form>
      <footer className="disclaimer">
        非公式の技術デモ｜実在の金融機関とは無関係です。回答は AI 生成のため正確性は保証されません。
      </footer>
    </div>
  );
}
