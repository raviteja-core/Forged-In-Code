import React, { useEffect, useState } from "react";
import { ChevronDown, ChevronRight, Loader2 } from "lucide-react";
import {
  isTerminal,
  type SubmissionDetail,
  type SubmissionStatus,
  type Verdict,
} from "../types";
import { formatBytes, formatMs, shortId } from "../utils";
import { CopyButton, VerdictBadge, verdictTone } from "./Badges";

export interface ConsoleErrorState {
  message: string;
  code?: string;
  correlationId?: string;
}

interface ExecutionConsoleProps {
  submissionId: string | null;
  attemptId: string | null;
  status: SubmissionStatus | null;
  verdict: Verdict | null;
  detail: SubmissionDetail | null;
  transportMode: "idle" | "sse" | "polling";
  duplicateNotice: boolean;
  rateLimitRemainingSec: number;
  error: ConsoleErrorState | null;
  onDismissError: () => void;
  onRefresh: () => void;
}

const STAGE_ORDER: Array<{ key: "QUEUED" | "SCHEDULED" | "RUNNING" | "RESULT"; label: string }> = [
  { key: "QUEUED", label: "QUEUED" },
  { key: "SCHEDULED", label: "SCHEDULED" },
  { key: "RUNNING", label: "RUNNING" },
  { key: "RESULT", label: "RESULT" },
];

function computeStageIndex(status: SubmissionStatus | null, verdict: Verdict | null): number {
  if (verdict || status === "COMPLETED" || status === "FAILED") return 3;
  switch (status) {
    case "CREATED":
    case "QUEUED":
      return 0;
    case "SCHEDULED":
    case "STARTING":
      return 1;
    case "COMPILING":
    case "RUNNING":
    case "JUDGING":
      return 2;
    default:
      return -1;
  }
}

export const ExecutionConsole: React.FC<ExecutionConsoleProps> = ({
  submissionId,
  attemptId,
  status,
  verdict,
  detail,
  transportMode,
  duplicateNotice,
  rateLimitRemainingSec,
  error,
  onDismissError,
  onRefresh,
}) => {
  const [expandedTests, setExpandedTests] = useState<Set<number>>(new Set());

  useEffect(() => {
    setExpandedTests(new Set());
  }, [submissionId]);

  const toggleTest = (testIndex: number) => {
    setExpandedTests((prev) => {
      const next = new Set(prev);
      if (next.has(testIndex)) next.delete(testIndex);
      else next.add(testIndex);
      return next;
    });
  };

  const stageIdx = computeStageIndex(status, verdict);
  const terminal = isTerminal(status, verdict);
  const finalTone = verdict ? verdictTone(verdict) : status === "FAILED" ? "err" : "ok";

  return (
    <section className="console-panel" aria-label="Execution and verdict console">
      <div className="pane-subheader">
        <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
          Execution Console
          {transportMode !== "idle" && !terminal && (
            <span className="badge badge-active" style={{ textTransform: "uppercase" }}>
              <Loader2 size={10} className="spinner" />
              {transportMode === "sse" ? "SSE LIVE" : "POLLING"}
            </span>
          )}
        </span>
        {submissionId && (
          <button type="button" className="btn btn-sm" onClick={onRefresh}>
            Refresh
          </button>
        )}
      </div>

      <div className="console-scroll">
        {rateLimitRemainingSec > 0 && (
          <div className="banner banner-warn" role="alert">
            <div>
              <strong>Rate limit exceeded (HTTP 429).</strong> You can submit again in{" "}
              <span className="mono">{rateLimitRemainingSec}s</span>.
            </div>
          </div>
        )}

        {error && (
          <div className="banner banner-err" role="alert">
            <div>
              <div>{error.message}</div>
              {(error.code || error.correlationId) && (
                <div className="banner-meta">
                  {error.code ? error.code : ""}
                  {error.code && error.correlationId ? " · " : ""}
                  {error.correlationId ? `corr: ${error.correlationId}` : ""}
                </div>
              )}
            </div>
            <button type="button" className="btn btn-sm" onClick={onDismissError}>
              Dismiss
            </button>
          </div>
        )}

        {duplicateNotice && (
          <div className="banner banner-info">
            <div>
              Duplicate <span className="mono">client_request_id</span> recognized by the API —
              attached to the existing idempotent submission attempt.
            </div>
          </div>
        )}

        {!submissionId && !error && rateLimitRemainingSec <= 0 ? (
          <div className="empty-state">
            <div className="empty-state-title">No execution recorded</div>
            <div>
              Submit a solution to stream lifecycle transitions and per-test results from the
              execution control plane.
            </div>
          </div>
        ) : null}

        {submissionId && (
          <>
            {/* Lifecycle rail */}
            <div className="lifecycle-rail" aria-label="Execution lifecycle">
              {STAGE_ORDER.map((stage, idx) => {
                let cls = "lifecycle-step";
                let label = stage.label;
                if (idx < stageIdx) {
                  cls += " done";
                } else if (idx === stageIdx) {
                  if (stage.key === "RESULT" && terminal) {
                    cls += ` ${finalTone}`;
                    label = verdict ? verdict.replace(/_/g, " ") : status || "DONE";
                  } else {
                    cls += " active";
                    if (stage.key === "RUNNING" && status === "COMPILING") label = "COMPILING";
                    if (stage.key === "RUNNING" && status === "JUDGING") label = "JUDGING";
                    if (stage.key === "SCHEDULED" && status === "STARTING") label = "STARTING";
                  }
                }
                return (
                  <div key={stage.key} className={cls}>
                    <span className="lifecycle-dot" aria-hidden="true" />
                    <span>{label}</span>
                  </div>
                );
              })}
            </div>

            {/* Key execution telemetry */}
            <div className="metrics-strip">
              <div className="metric-pair">
                <span className="metric-pair-label">Verdict</span>
                <span className="metric-pair-val">
                  {verdict ? (
                    <VerdictBadge verdict={verdict} />
                  ) : (
                    <span className="badge badge-active">{status || "QUEUED"}</span>
                  )}
                </span>
              </div>

              <div className="metric-pair">
                <span className="metric-pair-label">Wall Time</span>
                <span className="metric-pair-val">{formatMs(detail?.execution_ms)}</span>
              </div>

              <div className="metric-pair">
                <span className="metric-pair-label">CPU</span>
                <span className="metric-pair-val">{formatMs(detail?.cpu_ms)}</span>
              </div>

              <div className="metric-pair">
                <span className="metric-pair-label">Peak Mem</span>
                <span className="metric-pair-val">{formatBytes(detail?.peak_memory_bytes)}</span>
              </div>

              <div className="metric-pair">
                <span className="metric-pair-label">Attempt</span>
                <span className="metric-pair-val">
                  #{detail?.attempt_no ?? 1}
                  {detail && detail.retry_count > 0 ? ` (${detail.retry_count} retry)` : ""}
                </span>
              </div>

              <div className="metric-pair">
                <span className="metric-pair-label">Submission ID</span>
                <span className="metric-pair-val">
                  {shortId(submissionId)}
                  <CopyButton value={submissionId} title="Copy submission ID" />
                </span>
              </div>

              {attemptId && (
                <div className="metric-pair">
                  <span className="metric-pair-label">Attempt ID</span>
                  <span className="metric-pair-val">
                    {shortId(attemptId)}
                    <CopyButton value={attemptId} title="Copy attempt ID" />
                  </span>
                </div>
              )}

              {detail?.pod_name && (
                <div className="metric-pair">
                  <span className="metric-pair-label">Worker Pod</span>
                  <span className="metric-pair-val">{detail.pod_name}</span>
                </div>
              )}
            </div>

            {/* Compiler Error panel */}
            {detail?.compiler_error && (
              <div className="compiler-box">
                <div className="compiler-box-header">Compiler Output</div>
                <pre className="compiler-box-pre">{detail.compiler_error}</pre>
              </div>
            )}

            {/* Per-test results table */}
            {detail?.test_results && detail.test_results.length > 0 ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th style={{ width: "30px" }} aria-label="Expand" />
                      <th style={{ width: "54px" }}>Test</th>
                      <th>Verdict</th>
                      <th style={{ textAlign: "right" }}>Time</th>
                      <th style={{ textAlign: "right" }}>Memory</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.test_results.map((tr) => {
                      const hasLogs = Boolean(tr.stdout_excerpt || tr.stderr_excerpt);
                      const isExpanded = expandedTests.has(tr.test_index);
                      return (
                        <React.Fragment key={tr.test_index}>
                          <tr
                            className={hasLogs ? "clickable" : ""}
                            onClick={() => hasLogs && toggleTest(tr.test_index)}
                          >
                            <td style={{ color: "var(--ink-muted)" }}>
                              {hasLogs ? (
                                isExpanded ? (
                                  <ChevronDown size={13} />
                                ) : (
                                  <ChevronRight size={13} />
                                )
                              ) : null}
                            </td>
                            <td className="mono">#{tr.test_index + 1}</td>
                            <td>
                              <VerdictBadge verdict={tr.verdict} />
                            </td>
                            <td className="mono" style={{ textAlign: "right" }}>
                              {formatMs(tr.execution_ms)}
                            </td>
                            <td className="mono" style={{ textAlign: "right" }}>
                              {formatBytes(tr.memory_bytes)}
                            </td>
                          </tr>
                          {hasLogs && isExpanded && (
                            <tr className="test-detail-row">
                              <td colSpan={5}>
                                <div className="test-excerpts">
                                  <div className="excerpt-box">
                                    <div className="excerpt-label">stdout excerpt</div>
                                    <pre className="excerpt-pre">
                                      {tr.stdout_excerpt || "(empty)"}
                                    </pre>
                                  </div>
                                  <div className="excerpt-box">
                                    <div className="excerpt-label">stderr excerpt</div>
                                    <pre className="excerpt-pre">
                                      {tr.stderr_excerpt || "(empty)"}
                                    </pre>
                                  </div>
                                </div>
                              </td>
                            </tr>
                          )}
                        </React.Fragment>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : terminal && !detail?.compiler_error ? (
              <div className="banner banner-neutral" style={{ marginBottom: 0 }}>
                <div>
                  Execution finished with{" "}
                  <span className="mono">{verdict || status || "terminal state"}</span>. No per-test
                  records were returned for this attempt.
                </div>
              </div>
            ) : !terminal ? (
              <div className="banner banner-neutral" style={{ marginBottom: 0 }}>
                <div>
                  Waiting for worker execution results. Live updates stream over SSE with automatic
                  polling fallback if the stream closes early.
                </div>
              </div>
            ) : null}
          </>
        )}
      </div>
    </section>
  );
};
