import { useEffect, useRef, useState } from "react";
import type { AgentAskResult, LiveECNState } from "./types";

interface Props {
  enabled: boolean;
  onStateUpdate: (state: LiveECNState) => void;
  onSelectCamera: (cameraId: string) => void;
  onSelectAircraft: (hex: string) => void;
}

const STARTER_PROMPTS = [
  "Check traffic conditions on I-105 & I-405 near El Segundo",
  "Any helicopters operating near LAX or El Segundo right now?",
  "Give me a quick sitrep of LA cameras and airspace",
];

function renderInlineBold(text: string) {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**")) {
      return <strong key={i}>{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith("`") && part.endsWith("`")) {
      return (
        <code key={i} className="cmd-inline-code">
          {part.slice(1, -1)}
        </code>
      );
    }
    return <span key={i}>{part}</span>;
  });
}

function FormattedAnswer({ text }: { text: string }) {
  const lines = text
    .split("\n")
    .map((ln) => ln.trim())
    .filter(Boolean);

  return (
    <div className="cmd-answer">
      {lines.map((line, idx) => {
        const isBullet = /^[-*•]\s+/.test(line);
        const content = isBullet ? line.replace(/^[-*•]\s+/, "") : line;
        return (
          <div key={idx} className={isBullet ? "cmd-bullet-line" : "cmd-para-line"}>
            {isBullet && <span className="cmd-bullet-dot" />}
            <div>{renderInlineBold(content)}</div>
          </div>
        );
      })}
    </div>
  );
}

export default function CommandBar({
  enabled,
  onStateUpdate,
  onSelectCamera,
  onSelectAircraft,
}: Props) {
  const [input, setInput] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastQuestion, setLastQuestion] = useState<string | null>(null);
  const [result, setResult] = useState<AgentAskResult | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    function onKey(ev: KeyboardEvent) {
      if (ev.key === "Escape") {
        setExpanded(false);
        inputRef.current?.blur();
      }
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        setExpanded(true);
        inputRef.current?.focus();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  async function runAsk(q: string) {
    const trimmed = q.trim();
    if (!trimmed || busy) return;
    setBusy(true);
    setError(null);
    setExpanded(true);
    setLastQuestion(trimmed);
    setResult(null);
    setInput("");
    try {
      const resp = await fetch("/api/agent/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: trimmed }),
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body.detail || `Request failed (${resp.status})`);
      }
      const data = await resp.json();
      setResult(data.result as AgentAskResult);
      if (data.state) onStateUpdate(data.state as LiveECNState);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Query failed");
    } finally {
      setBusy(false);
    }
  }

  function handleSubmit(ev: React.FormEvent) {
    ev.preventDefault();
    if (!enabled) return;
    void runAsk(input);
  }

  return (
    <div className="cmd-dock">
      {expanded && (
        <div className="cmd-drawer glass">
          <div className="cmd-drawer-head">
            <span className="cmd-drawer-title">
              {busy
                ? "Inspecting live Picogrid ECN feeds…"
                : result
                  ? lastQuestion || "Summary"
                  : "Suggested"}
            </span>
            <div className="cmd-drawer-meta">
              {result && (
                <button
                  className="cmd-clear-btn"
                  onClick={() => {
                    setResult(null);
                    setLastQuestion(null);
                    setError(null);
                  }}
                >
                  Clear
                </button>
              )}
              <button
                className="icon-close"
                onClick={() => setExpanded(false)}
                title="Collapse"
              >
                ×
              </button>
            </div>
          </div>

          <div className="cmd-drawer-body">
            {error && <div className="cmd-error">{error}</div>}

            {busy ? (
              <div className="cmd-loading">
                <span className="cmd-spinner" />
                <div>
                  <div className="cmd-loading-q">{lastQuestion}</div>
                  <div className="cmd-loading-sub">
                    Querying ECN state & dispatching live camera tasks…
                  </div>
                </div>
              </div>
            ) : result ? (
              <div className="cmd-result">
                {result.tool_calls.length > 0 && (
                  <div className="cmd-tools-row">
                    {result.tool_calls.map((tc, i) => (
                      <span key={i} className={`tool-step-pill ${tc.kind}`}>
                        <span className="tool-step-dot" />
                        <span>{tc.summary}</span>
                      </span>
                    ))}
                  </div>
                )}

                <FormattedAnswer text={result.answer} />

                {(result.cited_cameras.length > 0 || result.cited_aircraft.length > 0) && (
                  <div className="cmd-citations">
                    {result.cited_cameras.map((c) => (
                      <button
                        key={c.camera_id}
                        className="cite-chip"
                        onClick={() => onSelectCamera(c.camera_id)}
                      >
                        <img src={c.image_url} alt="" />
                        <span>{c.name}</span>
                      </button>
                    ))}
                    {result.cited_aircraft.map((a) => (
                      <button
                        key={a.hex}
                        className={`cite-chip ac ${a.is_helicopter ? "heli" : ""}`}
                        onClick={() => onSelectAircraft(a.hex)}
                      >
                        <span>{a.callsign}</span>
                      </button>
                    ))}
                  </div>
                )}
              </div>
            ) : (
              <div className="cmd-suggestions">
                {STARTER_PROMPTS.map((prompt) => (
                  <button
                    key={prompt}
                    className="cmd-suggestion"
                    disabled={!enabled || busy}
                    onClick={() => void runAsk(prompt)}
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      <form className="cmd-pill glass" onSubmit={handleSubmit}>
        <span className="cmd-icon" aria-hidden="true">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <circle cx="11" cy="11" r="7" />
            <path d="M20 20l-3.5-3.5" strokeLinecap="round" />
          </svg>
        </span>

        <input
          ref={inputRef}
          className="cmd-input"
          value={input}
          disabled={!enabled || busy}
          onFocus={() => setExpanded(true)}
          onChange={(ev) => setInput(ev.target.value)}
          placeholder={
            enabled
              ? "Ask about live cameras or flights…"
              : "Set GEMINI_API_KEY to enable operator queries"
          }
        />

        {!input && !expanded && <span className="cmd-kbd">⌘K</span>}

        <button
          type="submit"
          className="cmd-send"
          disabled={!enabled || busy || !input.trim()}
          title="Ask"
        >
          {busy ? "…" : "↑"}
        </button>
      </form>
    </div>
  );
}
