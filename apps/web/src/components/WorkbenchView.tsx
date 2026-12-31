import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PanelLeftClose, PanelLeftOpen, Search } from "lucide-react";
import {
  ApiError,
  cancelSubmission,
  createSubmission,
  fetchProblemDetail,
  fetchProblems,
  fetchSubmissionDetail,
  streamSubmissionEvents,
} from "../api";
import { useAuth } from "../auth";
import {
  isTerminal,
  type Language,
  type ProblemDetail,
  type ProblemSummary,
  type SubmissionDetail,
  type SubmissionStatus,
  type Verdict,
} from "../types";
import {
  clearDraft,
  formatLimitBytes,
  generateUuid,
  loadDraft,
  saveDraft,
} from "../utils";
import { CopyButton, DifficultyTag } from "./Badges";
import { CodeEditor } from "./CodeEditor";
import { ExecutionConsole, type ConsoleErrorState } from "./ExecutionConsole";
import { MarkdownView } from "./MarkdownView";

type MobilePane = "problems" | "spec" | "code" | "output";

interface WorkbenchViewProps {
  initialProblemSlug?: string | null;
  onSelectProblemSlug?: (slug: string) => void;
}

const DEFAULT_FALLBACK_LANGUAGES: Language[] = ["python", "cpp", "java", "rust"];

export const WorkbenchView: React.FC<WorkbenchViewProps> = ({
  initialProblemSlug,
  onSelectProblemSlug,
}) => {
  const { user, openAuthModal } = useAuth();

  // Problems catalog state
  const [problems, setProblems] = useState<ProblemSummary[]>([]);
  const [problemsLoading, setProblemsLoading] = useState(true);
  const [problemsError, setProblemsError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [railCollapsed, setRailCollapsed] = useState(false);

  // Selected problem detail
  const [selectedSlug, setSelectedSlug] = useState<string | null>(initialProblemSlug ?? null);
  const [problem, setProblem] = useState<ProblemDetail | null>(null);
  const [problemLoading, setProblemLoading] = useState(false);
  const [problemError, setProblemError] = useState<string | null>(null);

  // Editor state
  const [language, setLanguage] = useState<Language>("python");
  const [code, setCode] = useState("");
  const [draftSavedAt, setDraftSavedAt] = useState<number | null>(null);

  // Execution state
  const [submitting, setSubmitting] = useState(false);
  const [canceling, setCanceling] = useState(false);
  const [submissionId, setSubmissionId] = useState<string | null>(null);
  const [attemptId, setAttemptId] = useState<string | null>(null);
  const [status, setStatus] = useState<SubmissionStatus | null>(null);
  const [verdict, setVerdict] = useState<Verdict | null>(null);
  const [detail, setDetail] = useState<SubmissionDetail | null>(null);
  const [transportMode, setTransportMode] = useState<"idle" | "sse" | "polling">("idle");
  const [duplicateNotice, setDuplicateNotice] = useState(false);
  const [consoleError, setConsoleError] = useState<ConsoleErrorState | null>(null);
  const [rateLimitUntil, setRateLimitUntil] = useState<number>(0);
  const [rateLimitRemainingSec, setRateLimitRemainingSec] = useState<number>(0);

  // Split pane sizing (percentages)
  const [specWidthPct, setSpecWidthPct] = useState<number>(44);
  const [editorHeightPct, setEditorHeightPct] = useState<number>(58);
  const [draggingAxis, setDraggingAxis] = useState<"v" | "h" | null>(null);
  const panesRef = useRef<HTMLDivElement | null>(null);
  const workPaneRef = useRef<HTMLDivElement | null>(null);

  // Mobile active pane
  const [mobilePane, setMobilePane] = useState<MobilePane>("spec");

  // Active stream/poll abort controller
  const streamAbortRef = useRef<AbortController | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  const activeSubIdRef = useRef<string | null>(null);

  const stopLiveUpdates = useCallback(() => {
    if (streamAbortRef.current) {
      streamAbortRef.current.abort();
      streamAbortRef.current = null;
    }
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    setTransportMode("idle");
  }, []);

  useEffect(() => {
    return () => stopLiveUpdates();
  }, [stopLiveUpdates]);

  // Countdown ticker for HTTP 429 Retry-After
  useEffect(() => {
    if (rateLimitUntil <= Date.now()) {
      setRateLimitRemainingSec(0);
      return;
    }
    const tick = () => {
      const rem = Math.max(0, Math.ceil((rateLimitUntil - Date.now()) / 1000));
      setRateLimitRemainingSec(rem);
    };
    tick();
    const id = window.setInterval(tick, 250);
    return () => window.clearInterval(id);
  }, [rateLimitUntil]);

  // Load problem catalog
  const loadCatalog = useCallback(async (signal?: AbortSignal) => {
    setProblemsLoading(true);
    setProblemsError(null);
    try {
      const list = await fetchProblems(signal);
      setProblems(list);
      setSelectedSlug((current) => {
        if (current && list.some((p) => p.slug === current)) return current;
        return list.length > 0 ? list[0].slug : null;
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      setProblemsError(err instanceof ApiError ? err.message : "Failed to load problems catalog.");
    } finally {
      setProblemsLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadCatalog(controller.signal);
    return () => controller.abort();
  }, [loadCatalog]);

  // Load selected problem detail
  useEffect(() => {
    if (!selectedSlug) {
      setProblem(null);
      return;
    }
    const controller = new AbortController();
    setProblemLoading(true);
    setProblemError(null);

    (async () => {
      try {
        const data = await fetchProblemDetail(selectedSlug, controller.signal);
        setProblem(data);
        const supported = data.supported_languages?.length
          ? data.supported_languages
          : DEFAULT_FALLBACK_LANGUAGES;
        const nextLang = supported.includes(language) ? language : supported[0];
        setLanguage(nextLang);
        const saved = loadDraft(data.slug, nextLang);
        setCode(saved !== null ? saved : data.starter_code[nextLang] || "");
        setDraftSavedAt(saved !== null ? Date.now() : null);
        if (onSelectProblemSlug) onSelectProblemSlug(data.slug);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setProblem(null);
        setProblemError(
          err instanceof ApiError ? err.message : `Failed to load problem '${selectedSlug}'.`
        );
      } finally {
        setProblemLoading(false);
      }
    })();

    return () => controller.abort();
    // Intentionally only re-fetch when selectedSlug changes
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedSlug]);

  // Switch language while preserving drafts
  const handleChangeLanguage = (nextLang: Language) => {
    if (!problem || nextLang === language) return;
    saveDraft(problem.slug, language, code);
    setLanguage(nextLang);
    const saved = loadDraft(problem.slug, nextLang);
    setCode(saved !== null ? saved : problem.starter_code[nextLang] || "");
    setDraftSavedAt(saved !== null ? Date.now() : null);
  };

  // Update code + persist draft
  const handleChangeCode = (nextCode: string) => {
    setCode(nextCode);
    if (problem) {
      saveDraft(problem.slug, language, nextCode);
      setDraftSavedAt(Date.now());
    }
  };

  const handleResetStarter = () => {
    if (!problem) return;
    const starter = problem.starter_code[language] || "";
    clearDraft(problem.slug, language);
    setCode(starter);
    setDraftSavedAt(null);
  };

  const availableLanguages = useMemo<Language[]>(() => {
    if (problem?.supported_languages?.length) return problem.supported_languages;
    return DEFAULT_FALLBACK_LANGUAGES;
  }, [problem]);

  const isDirtyFromStarter = useMemo(() => {
    if (!problem) return false;
    return code !== (problem.starter_code[language] || "");
  }, [problem, language, code]);

  const filteredProblems = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return problems;
    return problems.filter(
      (p) =>
        p.title.toLowerCase().includes(q) ||
        p.slug.toLowerCase().includes(q) ||
        p.difficulty.toLowerCase().includes(q)
    );
  }, [problems, searchQuery]);

  // Refresh submission detail once with structured outcome for polling control
  const loadSubmissionDetail = useCallback(
    async (
      id: string,
      options?: { promptAuthOn401?: boolean }
    ): Promise<{
      data: SubmissionDetail | null;
      status: number | null;
      stopPolling: boolean;
    }> => {
      try {
        const data = await fetchSubmissionDetail(id);
        if (activeSubIdRef.current !== id) {
          return { data: null, status: null, stopPolling: true };
        }
        setDetail(data);
        setStatus(data.status);
        setVerdict(data.verdict);
        setAttemptId(data.attempt_id);
        return { data, status: 200, stopPolling: false };
      } catch (err) {
        if (activeSubIdRef.current !== id) {
          return { data: null, status: null, stopPolling: true };
        }
        if (err instanceof ApiError) {
          const fatal = err.status === 401 || err.status === 403 || err.status === 404;
          if (err.status === 401 && (options?.promptAuthOn401 ?? true)) {
            openAuthModal("login");
          }
          setConsoleError({
            message: err.message,
            code: err.code,
            correlationId: err.correlationId,
          });
          return { data: null, status: err.status, stopPolling: fatal };
        }
        return { data: null, status: null, stopPolling: false };
      }
    },
    [openAuthModal]
  );

  // Fallback polling when SSE closes early before terminal status
  // Stops immediately on 401/403/404 and applies bounded exponential backoff on transient errors.
  const startPollingFallback = useCallback(
    (id: string) => {
      if (activeSubIdRef.current !== id) return;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
      setTransportMode("polling");

      const MAX_TRANSIENT_RETRIES = 10;
      const BASE_DELAY_MS = 1200;
      const MAX_DELAY_MS = 10000;
      let consecutiveErrors = 0;

      const pollOnce = async () => {
        pollTimerRef.current = null;
        if (activeSubIdRef.current !== id) return;
        const result = await loadSubmissionDetail(id, { promptAuthOn401: false });
        if (activeSubIdRef.current !== id) return;

        if (result.stopPolling) {
          setTransportMode("idle");
          return;
        }

        if (result.data) {
          consecutiveErrors = 0;
          if (isTerminal(result.data.status, result.data.verdict)) {
            setTransportMode("idle");
            return;
          }
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce();
          }, BASE_DELAY_MS);
          return;
        }

        consecutiveErrors += 1;
        if (consecutiveErrors >= MAX_TRANSIENT_RETRIES) {
          setTransportMode("idle");
          return;
        }
        const delay = Math.min(
          MAX_DELAY_MS,
          BASE_DELAY_MS * Math.pow(1.6, consecutiveErrors - 1)
        );
        pollTimerRef.current = window.setTimeout(() => {
          void pollOnce();
        }, Math.round(delay));
      };

      pollTimerRef.current = window.setTimeout(() => {
        void pollOnce();
      }, 600);
    },
    [loadSubmissionDetail]
  );

  // Start fetch-based SSE stream (with Authorization header) + fallback polling
  const startStreaming = useCallback(
    (id: string) => {
      stopLiveUpdates();
      activeSubIdRef.current = id;
      const controller = new AbortController();
      streamAbortRef.current = controller;
      setTransportMode("sse");

      let sawTerminal = false;
      let fallbackStarted = false;
      let authPrompted = false;

      const triggerFallbackOnce = () => {
        if (fallbackStarted || sawTerminal) return;
        if (controller.signal.aborted || activeSubIdRef.current !== id) return;
        fallbackStarted = true;
        startPollingFallback(id);
      };

      void streamSubmissionEvents(id, controller.signal, {
        onStatus: (ev) => {
          if (activeSubIdRef.current !== id) return;
          setStatus(ev.status);
          setVerdict(ev.verdict);
          setAttemptId(ev.attempt_id);
          if (isTerminal(ev.status, ev.verdict)) {
            sawTerminal = true;
            setTransportMode("idle");
            void loadSubmissionDetail(id);
          } else {
            // Refresh detail opportunistically so pod_name/timings stay current
            void loadSubmissionDetail(id);
          }
        },
        onError: (err) => {
          if (controller.signal.aborted || activeSubIdRef.current !== id) return;
          if (
            err instanceof ApiError &&
            (err.status === 401 || err.status === 403 || err.status === 404)
          ) {
            fallbackStarted = true;
            setTransportMode("idle");
            setConsoleError({
              message: err.message,
              code: err.code,
              correlationId: err.correlationId,
            });
            if (err.status === 401 && !authPrompted) {
              authPrompted = true;
              openAuthModal("login");
            }
            return;
          }
          triggerFallbackOnce();
        },
        onClose: () => {
          triggerFallbackOnce();
        },
      });
    },
    [loadSubmissionDetail, openAuthModal, startPollingFallback, stopLiveUpdates]
  );

  const handleSubmit = async () => {
    if (!problem) return;
    if (!user) {
      openAuthModal("login");
      return;
    }
    if (!code.trim()) {
      setConsoleError({ message: "Source code must not be empty." });
      return;
    }
    if (rateLimitRemainingSec > 0) return;

    stopLiveUpdates();
    setSubmitting(true);
    setConsoleError(null);
    setDuplicateNotice(false);
    setDetail(null);
    setVerdict(null);
    setMobilePane("output");

    try {
      const clientRequestId = generateUuid();
      const res = await createSubmission({
        problem_id: problem.id,
        language,
        source_code: code,
        client_request_id: clientRequestId,
      });

      setSubmissionId(res.submission_id);
      setAttemptId(res.attempt_id);
      setStatus(res.status);
      setDuplicateNotice(Boolean(res.duplicate));
      activeSubIdRef.current = res.submission_id;

      // Immediately fetch initial detail and open SSE stream
      void loadSubmissionDetail(res.submission_id);
      if (!isTerminal(res.status, null)) {
        startStreaming(res.submission_id);
      }
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 429) {
          const waitSec = err.retryAfterSec ?? 5;
          setRateLimitUntil(Date.now() + waitSec * 1000);
          setRateLimitRemainingSec(waitSec);
          setConsoleError(null);
        } else if (err.status === 401) {
          setConsoleError({
            message: "Your session has expired. Please sign in to submit.",
            code: err.code,
            correlationId: err.correlationId,
          });
          openAuthModal("login");
        } else {
          setConsoleError({
            message: err.message,
            code: err.code,
            correlationId: err.correlationId,
          });
        }
      } else {
        setConsoleError({ message: "Failed to submit code. Check API connectivity." });
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleCancel = async () => {
    if (!submissionId || canceling) return;
    setCanceling(true);
    setConsoleError(null);
    try {
      const res = await cancelSubmission(submissionId);
      stopLiveUpdates();
      setStatus(res.status);
      setVerdict(res.verdict);
      void loadSubmissionDetail(submissionId);
    } catch (err) {
      if (err instanceof ApiError) {
        setConsoleError({
          message: err.message,
          code: err.code,
          correlationId: err.correlationId,
        });
        if (err.status === 409) {
          void loadSubmissionDetail(submissionId);
        }
      } else {
        setConsoleError({ message: "Failed to cancel submission." });
      }
    } finally {
      setCanceling(false);
    }
  };

  // Drag resizers
  useEffect(() => {
    if (!draggingAxis) return;
    const onMove = (e: MouseEvent) => {
      if (draggingAxis === "v" && panesRef.current) {
        const rect = panesRef.current.getBoundingClientRect();
        const pct = ((e.clientX - rect.left) / rect.width) * 100;
        setSpecWidthPct(Math.min(68, Math.max(26, pct)));
      } else if (draggingAxis === "h" && workPaneRef.current) {
        const rect = workPaneRef.current.getBoundingClientRect();
        const pct = ((e.clientY - rect.top) / rect.height) * 100;
        setEditorHeightPct(Math.min(78, Math.max(28, pct)));
      }
    };
    const onUp = () => setDraggingAxis(null);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, [draggingAxis]);

  const hasActiveAttempt = Boolean(submissionId && status && !isTerminal(status, verdict));

  return (
    <div className="main-content">
      {/* Mobile pane switcher */}
      <div className="mobile-tabs" role="tablist" aria-label="Workbench panes">
        {(
          [
            ["problems", "Problems"],
            ["spec", "Spec"],
            ["code", "Code"],
            ["output", "Output"],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={mobilePane === key}
            className={`mobile-tab ${mobilePane === key ? "active" : ""}`}
            onClick={() => setMobilePane(key)}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="workbench">
        {/* Left Problem Rail (always rendered on mobile even if collapsed on desktop) */}
        <aside
          className={`problem-rail ${railCollapsed ? "desktop-collapsed" : ""} ${
            mobilePane !== "problems" ? "mobile-hidden" : ""
          }`}
          aria-label="Problem catalog"
        >
          <div className="problem-rail-header">
            <div className="problem-rail-title-row">
              <span className="tabular">Problems ({problems.length})</span>
              <button
                type="button"
                className="btn btn-ghost btn-sm desktop-only"
                style={{ height: "20px", padding: "0 4px" }}
                onClick={() => setRailCollapsed(true)}
                title="Collapse problem rail"
                aria-label="Collapse problem rail"
              >
                <PanelLeftClose size={13} />
              </button>
            </div>
            <div className="problem-search-wrap">
              <Search size={12} className="problem-search-icon" />
              <input
                type="text"
                className="input problem-search-input"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Filter by title or tag..."
                aria-label="Filter problems"
              />
            </div>
          </div>

          <div className="problem-list">
            {problemsLoading ? (
              <div className="empty-state">Loading problem catalog...</div>
            ) : problemsError ? (
              <div style={{ padding: "12px" }}>
                <div className="banner banner-err" role="alert">
                  <div>{problemsError}</div>
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  style={{ width: "100%" }}
                  onClick={() => void loadCatalog()}
                >
                  Retry
                </button>
              </div>
            ) : filteredProblems.length === 0 ? (
              <div className="empty-state">
                <div className="empty-state-title">
                  {problems.length === 0 ? "No published problems" : "No matches"}
                </div>
                <div>
                  {problems.length === 0
                    ? "The API returned an empty problem catalog."
                    : "Adjust your search filter."}
                </div>
              </div>
            ) : (
              filteredProblems.map((item) => {
                const selected = item.slug === selectedSlug;
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`problem-item ${selected ? "selected" : ""}`}
                    onClick={() => {
                      setSelectedSlug(item.slug);
                      setMobilePane("spec");
                    }}
                  >
                    <div className="problem-item-top">
                      <span className="problem-item-title">{item.title}</span>
                      <DifficultyTag difficulty={item.difficulty} />
                    </div>
                    <div className="problem-item-meta">
                      <span>{item.supported_languages.length} langs</span>
                      <span>{item.time_limit_ms}ms</span>
                      <span>{item.memory_limit_mb}MB</span>
                      <span>{item.test_case_count} tests</span>
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </aside>

        {/* Split Spec / Work Area */}
        <div
          ref={panesRef}
          className={`workbench-panes ${mobilePane === "problems" ? "mobile-hidden" : ""}`}
        >
          {/* Left Pane: Problem Specification */}
          <section
            className={`spec-pane ${mobilePane !== "spec" ? "mobile-hidden" : ""}`}
            style={{ width: `${specWidthPct}%` }}
            aria-label="Problem specification"
          >
            <div className="pane-subheader">
              <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                {railCollapsed && (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm desktop-only"
                    style={{ height: "22px", padding: "0 4px" }}
                    onClick={() => setRailCollapsed(false)}
                    title="Expand problem rail"
                    aria-label="Expand problem rail"
                  >
                    <PanelLeftOpen size={13} />
                  </button>
                )}
                Specification
              </span>
              {problem && (
                <span className="mono" style={{ fontSize: "10.5px", color: "var(--ink-muted)" }}>
                  v{problem.version}
                </span>
              )}
            </div>

            <div className="spec-scroll">
              {problemLoading ? (
                <div className="empty-state">Loading specification...</div>
              ) : problemError ? (
                <div className="banner banner-err" role="alert">
                  <div>{problemError}</div>
                </div>
              ) : !problem ? (
                <div className="empty-state">
                  <div className="empty-state-title">Select a problem</div>
                  <div>
                    {problemsError
                      ? "Cannot load specifications while the backend API is unreachable."
                      : "Choose a problem from the rail to inspect its statement and limits."}
                  </div>
                </div>
              ) : (
                <>
                  <header className="spec-header">
                    <div className="spec-title-row">
                      <h1 className="spec-title">{problem.title}</h1>
                      <DifficultyTag difficulty={problem.difficulty} />
                    </div>
                    <div className="spec-slug-row">
                      <span>{problem.slug}</span>
                      <CopyButton value={problem.slug} title="Copy problem slug" />
                    </div>

                    <div className="limits-grid">
                      <div className="limit-cell">
                        <div className="limit-label">Time Limit</div>
                        <div className="limit-value">{problem.time_limit_ms} ms</div>
                      </div>
                      <div className="limit-cell">
                        <div className="limit-label">Memory</div>
                        <div className="limit-value">{problem.memory_limit_mb} MB</div>
                      </div>
                      <div className="limit-cell">
                        <div className="limit-label">Max Output</div>
                        <div className="limit-value">
                          {formatLimitBytes(problem.max_output_bytes)}
                        </div>
                      </div>
                      <div className="limit-cell">
                        <div className="limit-label">Test Cases</div>
                        <div className="limit-value">{problem.test_case_count}</div>
                      </div>
                    </div>
                  </header>

                  <MarkdownView content={problem.statement_md} />

                  {problem.constraints.length > 0 && (
                    <div className="spec-section">
                      <h2 className="spec-section-title">Constraints</h2>
                      <ul className="constraints-list">
                        {problem.constraints.map((c, idx) => (
                          <li key={idx}>{c}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {problem.examples.length > 0 && (
                    <div className="spec-section">
                      <h2 className="spec-section-title">Examples</h2>
                      {problem.examples.map((ex, idx) => (
                        <div key={idx} className="example-card">
                          <div className="example-card-header tabular">Example {idx + 1}</div>
                          <div className="example-io">
                            <div className="example-io-col">
                              <div className="example-io-label">
                                <span>Input</span>
                                <CopyButton value={ex.input} title="Copy example input" />
                              </div>
                              <pre className="example-pre">{ex.input}</pre>
                            </div>
                            <div className="example-io-col">
                              <div className="example-io-label">
                                <span>Output</span>
                                <CopyButton value={ex.output} title="Copy example output" />
                              </div>
                              <pre className="example-pre">{ex.output}</pre>
                            </div>
                          </div>
                          {ex.explanation && (
                            <div className="example-explanation">{ex.explanation}</div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
            </div>
          </section>

          {/* Vertical split handle */}
          <div
            className={`resizer-v ${draggingAxis === "v" ? "dragging" : ""}`}
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize specification and editor panes"
            onMouseDown={(e) => {
              e.preventDefault();
              setDraggingAxis("v");
            }}
          />

          {/* Right Pane: Code Editor (top) + Execution Console (bottom) */}
          <div
            ref={workPaneRef}
            className={`work-pane ${
              mobilePane !== "code" && mobilePane !== "output" ? "mobile-hidden" : ""
            }`}
          >
            <div
              className={mobilePane === "output" ? "mobile-hidden" : ""}
              style={{
                display: "flex",
                flexDirection: "column",
                height: `${editorHeightPct}%`,
                minHeight: "160px",
                overflow: "hidden",
                flex: mobilePane === "code" ? 1 : undefined,
              }}
            >
              <CodeEditor
                languages={availableLanguages}
                language={language}
                code={code}
                draftSavedAt={draftSavedAt}
                isDirtyFromStarter={isDirtyFromStarter}
                isAuthenticated={Boolean(user)}
                isSubmitting={submitting}
                isCanceling={canceling}
                hasActiveAttempt={hasActiveAttempt}
                rateLimitRemainingSec={rateLimitRemainingSec}
                heightStyle={{ height: "100%" }}
                onChangeLanguage={handleChangeLanguage}
                onChangeCode={handleChangeCode}
                onResetStarter={handleResetStarter}
                onSubmit={() => void handleSubmit()}
                onCancel={() => void handleCancel()}
                onRequireAuth={() => openAuthModal("login")}
              />
            </div>

            <div
              className={`resizer-h ${draggingAxis === "h" ? "dragging" : ""}`}
              role="separator"
              aria-orientation="horizontal"
              aria-label="Resize editor and console panes"
              onMouseDown={(e) => {
                e.preventDefault();
                setDraggingAxis("h");
              }}
            />

            <div
              className={mobilePane === "code" ? "mobile-hidden" : ""}
              style={{
                display: "flex",
                flexDirection: "column",
                flex: 1,
                minHeight: "140px",
                overflow: "hidden",
              }}
            >
              <ExecutionConsole
                submissionId={submissionId}
                attemptId={attemptId}
                status={status}
                verdict={verdict}
                detail={detail}
                transportMode={transportMode}
                duplicateNotice={duplicateNotice}
                rateLimitRemainingSec={rateLimitRemainingSec}
                error={consoleError}
                onDismissError={() => setConsoleError(null)}
                onRefresh={() => {
                  if (submissionId) void loadSubmissionDetail(submissionId);
                }}
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
