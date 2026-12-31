import React, { useState } from "react";
import { Check, Copy } from "lucide-react";
import {
  VERDICT_LABELS,
  type ProblemDifficulty,
  type SubmissionStatus,
  type Verdict,
} from "../types";
import { copyToClipboard } from "../utils";

export function verdictTone(verdict: Verdict): "ok" | "err" | "warn" | "neutral" {
  switch (verdict) {
    case "ACCEPTED":
      return "ok";
    case "WRONG_ANSWER":
    case "RUNTIME_ERROR":
      return "err";
    case "COMPILE_ERROR":
    case "TIME_LIMIT":
    case "MEMORY_LIMIT":
    case "OUTPUT_LIMIT":
      return "warn";
    default:
      return "neutral";
  }
}

export const VerdictBadge: React.FC<{ verdict: Verdict | null | undefined }> = ({ verdict }) => {
  if (!verdict) return <span className="mono" style={{ color: "var(--ink-muted)" }}>—</span>;
  const tone = verdictTone(verdict);
  return <span className={`badge badge-${tone}`}>{VERDICT_LABELS[verdict] || verdict}</span>;
};

export const StatusBadge: React.FC<{ status: SubmissionStatus | null | undefined }> = ({
  status,
}) => {
  if (!status) return <span className="mono" style={{ color: "var(--ink-muted)" }}>—</span>;
  let tone = "active";
  if (status === "COMPLETED") tone = "ok";
  else if (status === "FAILED") tone = "err";
  return <span className={`badge badge-${tone}`}>{status}</span>;
};

export const DifficultyTag: React.FC<{ difficulty: ProblemDifficulty }> = ({ difficulty }) => {
  const tone = difficulty === "EASY" ? "ok" : difficulty === "MEDIUM" ? "warn" : "err";
  return <span className={`badge badge-${tone}`}>{difficulty}</span>;
};

export const CopyButton: React.FC<{
  value: string;
  label?: string;
  title?: string;
  className?: string;
}> = ({ value, label, title = "Copy to clipboard", className = "" }) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    const ok = await copyToClipboard(value);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    }
  };

  return (
    <button
      type="button"
      className={`copy-btn ${className}`.trim()}
      onClick={handleCopy}
      title={copied ? "Copied" : title}
      aria-label={title}
    >
      {copied ? <Check size={12} /> : <Copy size={12} />}
      {label ? <span>{copied ? "Copied" : label}</span> : null}
    </button>
  );
};
