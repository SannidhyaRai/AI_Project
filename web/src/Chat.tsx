import { type FormEvent, useEffect, useRef, useState } from "react";
import { api, type ChatMessage, type ToolUse } from "./api";

const SUGGESTIONS = [
  "Why was this move good or bad?",
  "Did I have a safe line here?",
  "What was my biggest mistake?",
];

// The server's limits for the history it accepts (ChatRequest in schemas.py).
const MAX_HISTORY = 10;
const MAX_TEXT = 2000;

interface Entry extends ChatMessage {
  tools?: ToolUse[];
}

interface Props {
  gameId: string;
  moveNumber: number; // the player's move shown on the board, starting at 1
}

/** What the coach looked up, in words, so the player can see what an answer is based on. */
function lookedUp(tools: ToolUse[]): string {
  const names = tools.map(({ name, args }) => {
    const move = `move ${args.move_number}`;
    if (name === "review_move") return `review of ${move}`;
    if (name === "try_line") return `another line at ${move}`;
    if (name === "get_safe_lines") return `safe lines at ${move}`;
    return "game summary";
  });
  return [...new Set(names)].join(", ");
}

export function Chat({ gameId, moveNumber }: Props) {
  const [entries, setEntries] = useState<Entry[]>([]);
  const [draft, setDraft] = useState("");
  const [pending, setPending] = useState<string | null>(null); // the question being answered
  const [error, setError] = useState<string | null>(null);
  const log = useRef<HTMLDivElement>(null);

  useEffect(() => {
    log.current?.scrollTo({ top: log.current.scrollHeight });
  }, [entries, pending, error]);

  async function ask(text: string) {
    const question = text.trim();
    if (!question || pending) return;
    setPending(question);
    setError(null);
    setDraft("");
    try {
      const reply = await api.chat(gameId, {
        question,
        selected_move: moveNumber,
        history: entries
          .slice(-MAX_HISTORY)
          .map(({ role, text }) => ({ role, text: text.slice(0, MAX_TEXT) })),
      });
      setEntries((old) => [
        ...old,
        { role: "player", text: question },
        { role: "coach", text: reply.answer, tools: reply.tools_used },
      ]);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setDraft(question); // so it can be sent again
    } finally {
      setPending(null);
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    ask(draft);
  }

  return (
    <section className="panel chat">
      <h3>Ask the coach</h3>
      <div className="chat-log" ref={log} aria-live="polite">
        {entries.length === 0 && !pending && (
          <p className="muted">
            Ask about any move, or what would have happened with a different line. “This move” means
            the one on the board.
          </p>
        )}
        {entries.map((entry, i) => (
          <div key={i} className={`bubble ${entry.role}`}>
            {entry.text}
            {entry.tools && entry.tools.length > 0 && (
              <div className="muted small">Looked up: {lookedUp(entry.tools)}</div>
            )}
          </div>
        ))}
        {pending && (
          <>
            <div className="bubble player">{pending}</div>
            <p className="muted">
              <span className="spinner" /> Checking the game…
            </p>
          </>
        )}
        {error && <p className="error">{error}</p>}
      </div>
      <div className="chat-suggestions">
        {SUGGESTIONS.map((s) => (
          <button key={s} type="button" onClick={() => ask(s)} disabled={pending !== null}>
            {s}
          </button>
        ))}
      </div>
      <form onSubmit={onSubmit}>
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={`Ask about move ${moveNumber}…`}
          aria-label="Question for the coach"
          maxLength={500}
        />
        <button className="primary" disabled={pending !== null || !draft.trim()}>
          Ask
        </button>
      </form>
    </section>
  );
}
