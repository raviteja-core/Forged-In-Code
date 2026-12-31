import React, { useCallback, useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import {
  ApiError,
  fetchSubmissionAttempts,
  fetchSubmissionDetail,
  fetchSubmissions,
} from "../api";
import { useAuth } from "../auth";
import {
  ALL_STATUSES,
  ALL_VERDICTS,
  LANGUAGE_LABELS,
  type SubmissionAttempt,
  type SubmissionDetail,
  type SubmissionHistoryItem,
  type SubmissionStatus,
  type Verdict,
} from "../types";
import { formatBytes, formatMs, formatShortTime, formatTimestamp, shortId } from "../utils";
import { CopyButton, StatusBadge, VerdictBadge } from "./Badges";

const PAGE_SIZE = 20;

interface HistoryViewProps {
  onOpenProblem?: (slug: string) => void;
}

export const HistoryView: React.FC<HistoryViewProps> = ({ onOpenProblem }) => {
  const { user, initializing, openAuthModal } = useAuth();

  const [items, setItems] = useState<SubmissionHistoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [statusFilter, setStatusFilter] = useState<SubmissionStatus | "">("");
  const [verdictFilter, setVerdictFilter] = useState<Verdict | "">("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Selected drawer state
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerDetail, setDrawerDetail] = useState<SubmissionDetail | null>(null);
  const [drawerAttempts, setDrawerAttempts] = useState<SubmissionAttempt[]>([]);
  const [drawerLoading, setDrawerLoading] = useState(false);
  const [drawerError, setDrawerError] = useState<string | null>(null);
  const drawerReqSeqRef = useRef(0);

  const loadHistory = useCallback(
    async (signal?: AbortSignal) => {
      if (!user) return;
      setLoading(true);
      setError(null);
      try {
        const res = await fetchSubmissions(
          {
            status: statusFilter || undefined,
            verdict: verdictFilter || undefined,
            limit: PAGE_SIZE,
            offset,
          },
          signal
        );
        setItems(res.items);
        setTotal(res.total);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof ApiError ? err.message : "Failed to load submission history.");
      } finally {
        setLoading(false);
      }
    },
    [user, statusFilter, verdictFilter, offset]
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadHistory(controller.signal);
    return () => controller.abort();
  }, [loadHistory]);

  // Reset selected drawer on escape
  const closeDrawer = useCallback(() => {
    drawerReqSeqRef.current += 1;
    setSelectedId(null);
  }, []);

  useEffect(() => {
    if (!selectedId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeDrawer();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectedId, closeDrawer]);

  const openDrawer = async (submissionId: string) => {
    const seq = drawerReqSeqRef.current + 1;
    drawerReqSeqRef.current = seq;
    setSelectedId(submissionId);
    setDrawerDetail(null);
    setDrawerAttempts([]);
    setDrawerError(null);
    setDrawerLoading(true);
    try {
      const [detailRes, attemptsRes] = await Promise.all([
        fetchSubmissionDetail(submissionId),
        fetchSubmissionAttempts(submissionId),
      ]);
      if (drawerReqSeqRef.current !== seq) return;
      setDrawerDetail(detailRes);
      setDrawerAttempts(attemptsRes);
    } catch (err) {
      if (drawerReqSeqRef.current !== seq) return;
      setDrawerError(
        err instanceof ApiError ? err.message : "Failed to load submission details."
      );
    } finally {
      if (drawerReqSeqRef.current === seq) {
        setDrawerLoading(false);
      }
    }
  };

  if (initializing) {
    return (
      <div className="page-scroll">
        <div className="page-container">
          <div className="empty-state">Restoring session...</div>
        </div>
      </div>
    );
  }

  if (!user) {
    return (
      <div className="page-scroll">
        <div className="page-container">
          <div className="page-header">
            <div>
              <h1 className="page-title">Submission History</h1>
              <p className="page-subtitle">
                Inspect past attempts, compiler output, and per-test execution metrics.
              </p>
            </div>
          </div>
          <div className="table-wrap">
            <div className="empty-state">
              <div className="empty-state-title">Authentication required</div>
              <p style={{ margin: "4px 0 12px" }}>
                Sign in to view your submission history and attempt logs.
              </p>
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => openAuthModal("login")}
              >
                Sign in
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const pageStart = total === 0 ? 0 : offset + 1;
  const pageEnd = Math.min(offset + items.length, total);
  const canPrev = offset > 0;
  const canNext = offset + PAGE_SIZE < total;

  return (
    <div className="page-scroll">
      <div className="page-container">
        <div className="page-header">
          <div>
            <h1 className="page-title">Submission History</h1>
            <p className="page-subtitle">
              Scoped to <span className="mono">{user.email}</span> · {total} total record
              {total === 1 ? "" : "s"}
            </p>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void loadHistory()}
            disabled={loading}
          >
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>

        <div className="filter-bar">
          <select
            className="select"
            aria-label="Filter by status"
            value={statusFilter}
            onChange={(e) => {
              setStatusFilter(e.target.value as SubmissionStatus | "");
              setOffset(0);
            }}
          >
            <option value="">All statuses</option>
            {ALL_STATUSES.map((st) => (
              <option key={st} value={st}>
                {st}
              </option>
            ))}
          </select>

          <select
            className="select"
            aria-label="Filter by verdict"
            value={verdictFilter}
            onChange={(e) => {
              setVerdictFilter(e.target.value as Verdict | "");
              setOffset(0);
            }}
          >
            <option value="">All verdicts</option>
            {ALL_VERDICTS.map((v) => (
              <option key={v} value={v}>
                {v.replace(/_/g, " ")}
              </option>
            ))}
          </select>

          {(statusFilter || verdictFilter) && (
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => {
                setStatusFilter("");
                setVerdictFilter("");
                setOffset(0);
              }}
            >
              Clear filters
            </button>
          )}
        </div>

        {error && (
          <div className="banner banner-err" role="alert">
            <div>{error}</div>
            <button type="button" className="btn btn-sm" onClick={() => void loadHistory()}>
              Retry
            </button>
          </div>
        )}

        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Time</th>
                <th>Problem</th>
                <th>Lang</th>
                <th>Status</th>
                <th>Verdict</th>
                <th style={{ textAlign: "right" }}>Exec</th>
                <th style={{ textAlign: "right" }}>Memory</th>
                <th style={{ textAlign: "right" }}>Attempt</th>
                <th>ID</th>
              </tr>
            </thead>
            <tbody>
              {loading && items.length === 0 ? (
                <tr>
                  <td colSpan={9} className="empty-state">
                    Loading submissions...
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={9} className="empty-state">
                    <div className="empty-state-title">No submissions found</div>
                    <div>
                      {statusFilter || verdictFilter
                        ? "Try clearing the active status/verdict filters."
                        : "Submit a solution from the Problems workbench to populate history."}
                    </div>
                  </td>
                </tr>
              ) : (
                items.map((row) => (
                  <tr
                    key={row.submission_id}
                    className={`clickable ${selectedId === row.submission_id ? "selected" : ""}`}
                    onClick={() => void openDrawer(row.submission_id)}
                  >
                    <td className="mono" title={formatTimestamp(row.created_at)}>
                      {formatShortTime(row.created_at)}
                    </td>
                    <td>
                      <div style={{ fontWeight: 500 }}>{row.problem_title}</div>
                      <div
                        className="mono"
                        style={{ fontSize: "10.5px", color: "var(--ink-muted)" }}
                      >
                        {row.problem_slug}
                      </div>
                    </td>
                    <td className="mono">{LANGUAGE_LABELS[row.language] || row.language}</td>
                    <td>
                      <StatusBadge status={row.status} />
                    </td>
                    <td>
                      <VerdictBadge verdict={row.verdict} />
                    </td>
                    <td className="mono" style={{ textAlign: "right" }}>
                      {formatMs(row.execution_ms)}
                    </td>
                    <td className="mono" style={{ textAlign: "right" }}>
                      {formatBytes(row.peak_memory_bytes)}
                    </td>
                    <td className="mono" style={{ textAlign: "right" }}>
                      #{row.attempt_no}
                    </td>
                    <td className="mono" style={{ whiteSpace: "nowrap" }}>
                      <span style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}>
                        {shortId(row.submission_id)}
                        <CopyButton value={row.submission_id} title="Copy submission ID" />
                      </span>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="pagination-bar">
          <span>
            Showing {pageStart}–{pageEnd} of {total}
          </span>
          <div style={{ display: "flex", gap: "6px" }}>
            <button
              type="button"
              className="btn btn-sm"
              disabled={!canPrev || loading}
              onClick={() => setOffset((prev) => Math.max(0, prev - PAGE_SIZE))}
            >
              Prev
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={!canNext || loading}
              onClick={() => setOffset((prev) => prev + PAGE_SIZE)}
            >
              Next
            </button>
          </div>
        </div>
      </div>

      {/* Detail Drawer */}
      {selectedId && (
        <div
          className="drawer-overlay"
          role="dialog"
          aria-modal="true"
          aria-label="Submission detail"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) closeDrawer();
          }}
        >
          <div className="drawer-panel">
            <div className="drawer-header">
              <div style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 600, fontSize: "13.5px" }}>
                  {drawerDetail?.problem_title || "Submission Detail"}
                </div>
                <div
                  className="mono"
                  style={{
                    fontSize: "11px",
                    color: "var(--ink-muted)",
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "4px",
                  }}
                >
                  {selectedId}
                  <CopyButton value={selectedId} title="Copy submission ID" />
                </div>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                {drawerDetail?.problem_slug && onOpenProblem && (
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => {
                      const slug = drawerDetail.problem_slug!;
                      setSelectedId(null);
                      onOpenProblem(slug);
                    }}
                  >
                    Open problem
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={closeDrawer}
                  aria-label="Close detail drawer"
                >
                  <X size={15} />
                </button>
              </div>
            </div>

            <div className="drawer-body">
              {drawerLoading ? (
                <div className="empty-state">Loading submission details...</div>
              ) : drawerError ? (
                <div className="banner banner-err" role="alert">
                  <div>{drawerError}</div>
                </div>
              ) : drawerDetail ? (
                <>
                  <div className="metrics-strip">
                    <div className="metric-pair">
                      <span className="metric-pair-label">Status</span>
                      <span className="metric-pair-val">
                        <StatusBadge status={drawerDetail.status} />
                      </span>
                    </div>
                    <div className="metric-pair">
                      <span className="metric-pair-label">Verdict</span>
                      <span className="metric-pair-val">
                        <VerdictBadge verdict={drawerDetail.verdict} />
                      </span>
                    </div>
                    <div className="metric-pair">
                      <span className="metric-pair-label">Language</span>
                      <span className="metric-pair-val">
                        {LANGUAGE_LABELS[drawerDetail.language] || drawerDetail.language}
                      </span>
                    </div>
                    <div className="metric-pair">
                      <span className="metric-pair-label">Wall Time</span>
                      <span className="metric-pair-val">{formatMs(drawerDetail.execution_ms)}</span>
                    </div>
                    <div className="metric-pair">
                      <span className="metric-pair-label">CPU</span>
                      <span className="metric-pair-val">{formatMs(drawerDetail.cpu_ms)}</span>
                    </div>
                    <div className="metric-pair">
                      <span className="metric-pair-label">Peak Mem</span>
                      <span className="metric-pair-val">
                        {formatBytes(drawerDetail.peak_memory_bytes)}
                      </span>
                    </div>
                    {drawerDetail.pod_name && (
                      <div className="metric-pair">
                        <span className="metric-pair-label">Worker Pod</span>
                        <span className="metric-pair-val">{drawerDetail.pod_name}</span>
                      </div>
                    )}
                  </div>

                  {drawerDetail.compiler_error && (
                    <div className="compiler-box">
                      <div className="compiler-box-header">Compiler Output</div>
                      <pre className="compiler-box-pre">{drawerDetail.compiler_error}</pre>
                    </div>
                  )}

                  <div style={{ marginBottom: "16px" }}>
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        marginBottom: "6px",
                      }}
                    >
                      <h3 className="spec-section-title" style={{ margin: 0 }}>
                        Source Code
                      </h3>
                      <CopyButton
                        value={drawerDetail.source_code}
                        label="Copy"
                        title="Copy source code"
                      />
                    </div>
                    <pre className="code-readonly">{drawerDetail.source_code}</pre>
                  </div>

                  <div style={{ marginBottom: "16px" }}>
                    <h3 className="spec-section-title">
                      Attempts ({drawerAttempts.length})
                    </h3>
                    <div className="table-wrap">
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th>#</th>
                            <th>Status</th>
                            <th>Verdict</th>
                            <th style={{ textAlign: "right" }}>Exec</th>
                            <th>Finished</th>
                            <th>Attempt ID</th>
                          </tr>
                        </thead>
                        <tbody>
                          {drawerAttempts.map((att) => (
                            <tr key={att.attempt_id}>
                              <td className="mono">#{att.attempt_no}</td>
                              <td>
                                <StatusBadge status={att.status} />
                              </td>
                              <td>
                                <VerdictBadge verdict={att.verdict} />
                              </td>
                              <td className="mono" style={{ textAlign: "right" }}>
                                {formatMs(att.execution_ms)}
                              </td>
                              <td className="mono" title={formatTimestamp(att.finished_at)}>
                                {formatShortTime(att.finished_at)}
                              </td>
                              <td className="mono">{shortId(att.attempt_id)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>

                  {drawerDetail.test_results.length > 0 && (
                    <div>
                      <h3 className="spec-section-title">
                        Test Results ({drawerDetail.test_results.length})
                      </h3>
                      <div className="table-wrap">
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Test</th>
                              <th>Verdict</th>
                              <th style={{ textAlign: "right" }}>Time</th>
                              <th style={{ textAlign: "right" }}>Memory</th>
                            </tr>
                          </thead>
                          <tbody>
                            {drawerDetail.test_results.map((tr) => (
                              <React.Fragment key={tr.test_index}>
                                <tr>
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
                                {(tr.stdout_excerpt || tr.stderr_excerpt) && (
                                  <tr className="test-detail-row">
                                    <td colSpan={4}>
                                      <div className="test-excerpts">
                                        <div className="excerpt-box">
                                          <div className="excerpt-label">stdout</div>
                                          <pre className="excerpt-pre">
                                            {tr.stdout_excerpt || "(empty)"}
                                          </pre>
                                        </div>
                                        <div className="excerpt-box">
                                          <div className="excerpt-label">stderr</div>
                                          <pre className="excerpt-pre">
                                            {tr.stderr_excerpt || "(empty)"}
                                          </pre>
                                        </div>
                                      </div>
                                    </td>
                                  </tr>
                                )}
                              </React.Fragment>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}
                </>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
