import React, { useMemo, useRef } from "react";
import { Loader2, RotateCcw } from "lucide-react";
import { LANGUAGE_LABELS, type Language } from "../types";

interface CodeEditorProps {
  languages: Language[];
  language: Language;
  code: string;
  draftSavedAt: number | null;
  isDirtyFromStarter: boolean;
  isAuthenticated: boolean;
  isSubmitting: boolean;
  isCanceling: boolean;
  hasActiveAttempt: boolean;
  rateLimitRemainingSec: number;
  heightStyle?: React.CSSProperties;
  onChangeLanguage: (lang: Language) => void;
  onChangeCode: (nextCode: string) => void;
  onResetStarter: () => void;
  onSubmit: () => void;
  onCancel: () => void;
  onRequireAuth: () => void;
}

const INDENT = "    ";

export const CodeEditor: React.FC<CodeEditorProps> = ({
  languages,
  language,
  code,
  draftSavedAt,
  isDirtyFromStarter,
  isAuthenticated,
  isSubmitting,
  isCanceling,
  hasActiveAttempt,
  rateLimitRemainingSec,
  heightStyle,
  onChangeLanguage,
  onChangeCode,
  onResetStarter,
  onSubmit,
  onCancel,
  onRequireAuth,
}) => {
  const gutterRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  const lineCount = useMemo(() => {
    const count = code.split("\n").length;
    return Math.max(count, 1);
  }, [code]);

  const byteLength = useMemo(() => new TextEncoder().encode(code).length, [code]);

  const lineNumbers = useMemo(() => {
    const arr: string[] = [];
    for (let i = 1; i <= lineCount; i++) arr.push(String(i));
    return arr.join("\n");
  }, [lineCount]);

  const handleScroll = () => {
    if (gutterRef.current && textareaRef.current) {
      gutterRef.current.scrollTop = textareaRef.current.scrollTop;
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // Cmd/Ctrl + Enter submits
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      if (!isAuthenticated) {
        onRequireAuth();
        return;
      }
      if (!isSubmitting && rateLimitRemainingSec <= 0 && code.trim()) {
        onSubmit();
      }
      return;
    }

    // Tab indentation (supports single cursor and multi-line selection)
    if (e.key === "Tab") {
      e.preventDefault();
      const target = e.currentTarget;
      const start = target.selectionStart;
      const end = target.selectionEnd;

      if (!e.shiftKey && start === end) {
        const next = code.slice(0, start) + INDENT + code.slice(end);
        onChangeCode(next);
        requestAnimationFrame(() => {
          target.selectionStart = target.selectionEnd = start + INDENT.length;
        });
        return;
      }

      const lineStart = code.lastIndexOf("\n", start - 1) + 1;
      const selected = code.slice(lineStart, end);
      const lines = selected.split("\n");

      if (!e.shiftKey) {
        const indented = lines.map((line) => INDENT + line).join("\n");
        const next = code.slice(0, lineStart) + indented + code.slice(end);
        onChangeCode(next);
        requestAnimationFrame(() => {
          target.selectionStart = start + INDENT.length;
          target.selectionEnd = end + INDENT.length * lines.length;
        });
      } else {
        let removedFirst = 0;
        let removedTotal = 0;
        const outdented = lines
          .map((line, idx) => {
            if (line.startsWith(INDENT)) {
              if (idx === 0) removedFirst = INDENT.length;
              removedTotal += INDENT.length;
              return line.slice(INDENT.length);
            }
            const spaces = line.match(/^ +/)?.[0].length ?? 0;
            const strip = Math.min(spaces, INDENT.length);
            if (strip > 0) {
              if (idx === 0) removedFirst = strip;
              removedTotal += strip;
              return line.slice(strip);
            }
            return line;
          })
          .join("\n");
        const next = code.slice(0, lineStart) + outdented + code.slice(end);
        onChangeCode(next);
        requestAnimationFrame(() => {
          target.selectionStart = Math.max(lineStart, start - removedFirst);
          target.selectionEnd = Math.max(lineStart, end - removedTotal);
        });
      }
    }
  };

  const submitDisabled =
    !isAuthenticated || isSubmitting || !code.trim() || rateLimitRemainingSec > 0;

  return (
    <section className="editor-panel" style={heightStyle} aria-label="Code editor">
      <div className="editor-toolbar">
        <div className="editor-lang-tabs" role="tablist" aria-label="Language selector">
          {languages.map((lang) => (
            <button
              key={lang}
              type="button"
              role="tab"
              aria-selected={lang === language}
              className={`lang-tab ${lang === language ? "active" : ""}`}
              onClick={() => onChangeLanguage(lang)}
            >
              {LANGUAGE_LABELS[lang] || lang}
            </button>
          ))}
        </div>

        <div className="editor-actions">
          <button
            type="button"
            className="btn-dark"
            onClick={onResetStarter}
            title="Reset code to problem starter template"
            style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}
          >
            <RotateCcw size={11} />
            Reset
          </button>

          {hasActiveAttempt && (
            <button
              type="button"
              className="btn-dark-danger"
              onClick={onCancel}
              disabled={isCanceling}
            >
              {isCanceling ? "Canceling..." : "Cancel"}
            </button>
          )}

          <button
            type="button"
            className="btn-dark-primary"
            disabled={submitDisabled}
            onClick={onSubmit}
            title={
              !isAuthenticated
                ? "Sign in to submit code"
                : rateLimitRemainingSec > 0
                  ? `Rate limited (${rateLimitRemainingSec}s)`
                  : "Submit code (Ctrl/Cmd+Enter)"
            }
            style={{ display: "inline-flex", alignItems: "center", gap: "5px" }}
          >
            {isSubmitting ? <Loader2 size={12} className="spinner" /> : null}
            {rateLimitRemainingSec > 0 ? `Wait ${rateLimitRemainingSec}s` : "Submit"}
          </button>
        </div>
      </div>

      <div className="editor-body">
        <div ref={gutterRef} className="editor-gutter" aria-hidden="true">
          <pre style={{ margin: 0, fontFamily: "inherit", lineHeight: "inherit" }}>
            {lineNumbers}
          </pre>
        </div>
        <textarea
          ref={textareaRef}
          className="editor-textarea"
          value={code}
          onChange={(e) => onChangeCode(e.target.value)}
          onScroll={handleScroll}
          onKeyDown={handleKeyDown}
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          autoComplete="off"
          aria-label={`${LANGUAGE_LABELS[language] || language} source code editor`}
          placeholder="// Write your solution here..."
        />
      </div>

      <div className="editor-statusbar">
        <span>
          {LANGUAGE_LABELS[language] || language} · {lineCount} ln · {byteLength} B
          {isDirtyFromStarter && draftSavedAt ? " · draft saved locally" : ""}
        </span>
        {isAuthenticated ? (
          <span className="editor-hint">Ctrl+Enter to submit · Tab indents</span>
        ) : (
          <button
            type="button"
            onClick={onRequireAuth}
            style={{
              background: "transparent",
              border: 0,
              color: "#9bc6d1",
              fontSize: "10.5px",
              fontFamily: "var(--font-mono)",
              padding: 0,
              textDecoration: "underline",
            }}
          >
            Sign in required to submit
          </button>
        )}
      </div>
    </section>
  );
};
