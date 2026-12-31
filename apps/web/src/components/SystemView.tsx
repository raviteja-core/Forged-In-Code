import React, { useCallback, useEffect, useState } from "react";
import { ApiError, fetchHealthz, fetchReadyz, fetchSystemOverview } from "../api";
import type { HealthResponse, ReadyzResponse, SystemOverview } from "../types";
import { formatTimestamp } from "../utils";

function barToneForKey(key: string): "ok" | "err" | "warn" | "neutral" | "" {
  if (key === "ACCEPTED" || key === "COMPLETED") return "ok";
  if (key === "WRONG_ANSWER" || key === "RUNTIME_ERROR" || key === "FAILED") return "err";
  if (
    key === "COMPILE_ERROR" ||
    key === "TIME_LIMIT" ||
    key === "MEMORY_LIMIT" ||
    key === "OUTPUT_LIMIT"
  ) {
    return "warn";
  }
  if (key === "CANCELED" || key === "SANDBOX_ERROR" || key === "INFRASTRUCTURE_FAILURE") {
    return "neutral";
  }
  return "";
}

const DistributionCard: React.FC<{
  title: string;
  counts: Record<string, number> | undefined;
  colorize?: boolean;
}> = ({ title, counts, colorize = false }) => {
  const entries = Object.entries(counts || {}).sort((a, b) => b[1] - a[1]);
  const total = entries.reduce((acc, [, v]) => acc + v, 0);

  return (
    <section className="sys-card">
      <div className="sys-card-header">
        {title}
        {total > 0 ? (
          <span className="mono" style={{ float: "right", fontWeight: 500 }}>
            {total}
          </span>
        ) : null}
      </div>
      <div className="sys-card-body">
        {entries.length === 0 ? (
          <div style={{ color: "var(--ink-muted)", fontSize: "12px" }}>No recorded data yet.</div>
        ) : (
          entries.map(([key, value]) => {
            const pct = total > 0 ? Math.max(1, Math.round((value / total) * 100)) : 0;
            const tone = colorize ? barToneForKey(key) : "";
            return (
              <div key={key} className="dist-row">
                <div className="dist-row-head">
                  <span>{key.replace(/_/g, " ")}</span>
                  <span style={{ color: "var(--ink-secondary)" }}>
                    {value} ({total > 0 ? Math.round((value / total) * 100) : 0}%)
                  </span>
                </div>
                <div className="dist-track">
                  <div
                    className={`dist-fill ${tone}`.trim()}
                    style={{ width: `${pct}%` }}
                  />
                </div>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
};

export const SystemView: React.FC = () => {
  const [overview, setOverview] = useState<SystemOverview | null>(null);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [readyz, setReadyz] = useState<{ ok: boolean; data: ReadyzResponse | null; status: number } | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadSnapshot = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);

    const [overviewRes, healthRes, readyRes] = await Promise.allSettled([
      fetchSystemOverview(signal),
      fetchHealthz(signal),
      fetchReadyz(signal),
    ]);

    if (signal?.aborted) return;

    if (overviewRes.status === "fulfilled") {
      setOverview(overviewRes.value);
    } else {
      setOverview(null);
      setError(
        overviewRes.reason instanceof ApiError
          ? overviewRes.reason.message
          : "Unable to reach /api/v1/system/overview."
      );
    }

    if (healthRes.status === "fulfilled") {
      setHealth(healthRes.value);
    } else {
      setHealth(null);
    }

    if (readyRes.status === "fulfilled") {
      setReadyz(readyRes.value);
    } else {
      setReadyz(null);
    }

    setLoading(false);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadSnapshot(controller.signal);
    return () => controller.abort();
  }, [loadSnapshot]);

  const dbCheck = readyz?.data?.checks?.database;
  const redisCheck = readyz?.data?.checks?.redis;

  return (
    <div className="page-scroll">
      <div className="page-container">
        <div className="page-header">
          <div>
            <h1 className="page-title">System Overview</h1>
            <p className="page-subtitle">
              Live snapshot from <span className="mono">/api/v1/system/overview</span>,{" "}
              <span className="mono">/healthz</span>, and <span className="mono">/readyz</span>.
              {overview ? ` Updated ${formatTimestamp(overview.timestamp)}.` : ""}
            </p>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            disabled={loading}
            onClick={() => void loadSnapshot()}
          >
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>

        {error && (
          <div className="banner banner-err" role="alert">
            <div>
              <strong>Backend telemetry unreachable.</strong> {error}
            </div>
            <button type="button" className="btn btn-sm" onClick={() => void loadSnapshot()}>
              Retry
            </button>
          </div>
        )}

        {/* KPI strip — strictly real values or explicit unreachable dash */}
        <div className="kpi-grid">
          <div className="kpi-cell">
            <div className="kpi-label">Total Submissions</div>
            <div className="kpi-value">{overview ? overview.total_submissions : "—"}</div>
            <div className="kpi-sub">persisted in PostgreSQL</div>
          </div>

          <div className="kpi-cell">
            <div className="kpi-label">Active Attempts</div>
            <div className="kpi-value">{overview ? overview.active_attempts : "—"}</div>
            <div className="kpi-sub">non-terminal state</div>
          </div>

          <div className="kpi-cell">
            <div className="kpi-label">Published Problems</div>
            <div className="kpi-value">{overview ? overview.published_problems : "—"}</div>
            <div className="kpi-sub">catalog entries</div>
          </div>

          <div className="kpi-cell">
            <div className="kpi-label">Unpublished Outbox</div>
            <div className="kpi-value">{overview ? overview.unpublished_outbox_events : "—"}</div>
            <div className="kpi-sub">awaiting relay</div>
          </div>

          <div className="kpi-cell">
            <div className="kpi-label">API Health</div>
            <div className="kpi-value" style={{ fontSize: "14px", paddingTop: "4px" }}>
              {health?.status === "ok" ? (
                <span className="badge badge-ok">OK</span>
              ) : loading ? (
                <span className="badge badge-neutral">CHECKING</span>
              ) : (
                <span className="badge badge-err">UNREACHABLE</span>
              )}
            </div>
            <div className="kpi-sub">/healthz</div>
          </div>

          <div className="kpi-cell">
            <div className="kpi-label">Dependencies</div>
            <div
              className="kpi-value"
              style={{
                fontSize: "11px",
                display: "flex",
                flexWrap: "wrap",
                gap: "4px",
                paddingTop: "4px",
              }}
            >
              {readyz?.data ? (
                <>
                  <span
                    className={`badge ${dbCheck === "ok" ? "badge-ok" : "badge-err"}`}
                  >
                    DB: {dbCheck?.toUpperCase() || "UNKNOWN"}
                  </span>
                  <span
                    className={`badge ${
                      redisCheck === "ok"
                        ? "badge-ok"
                        : redisCheck === "degraded"
                          ? "badge-warn"
                          : "badge-err"
                    }`}
                  >
                    REDIS: {redisCheck?.toUpperCase() || "UNKNOWN"}
                  </span>
                </>
              ) : loading ? (
                <span className="badge badge-neutral">CHECKING</span>
              ) : (
                <span className="badge badge-err">UNREACHABLE</span>
              )}
            </div>
            <div className="kpi-sub">/readyz</div>
          </div>
        </div>

        {/* Distribution cards */}
        <div className="sys-grid">
          <DistributionCard
            title="By Verdict"
            counts={overview?.verdict_counts}
            colorize
          />
          <DistributionCard
            title="Attempts by Status"
            counts={overview?.attempts_by_status}
            colorize
          />
          <DistributionCard
            title="Submissions by Language"
            counts={overview?.submissions_by_language}
          />
        </div>

        {/* Honest observability links/notes */}
        <div style={{ marginTop: "8px" }}>
          <h2 className="spec-section-title">External Telemetry &amp; Queues</h2>
          <div className="obs-grid">
            <div className="obs-item">
              <div className="obs-name">Prometheus</div>
              <div className="obs-endpoint">http://localhost:9090</div>
              <div className="obs-desc">
                Scrapes <span className="mono">/metrics</span> for HTTP request histograms, rate-limit
                rejections, duplicate idempotency counters, and active gauges.
              </div>
            </div>

            <div className="obs-item">
              <div className="obs-name">Grafana</div>
              <div className="obs-endpoint">http://localhost:3001</div>
              <div className="obs-desc">
                Time-series dashboards, latency percentiles, and outbox lag alerts live in Grafana
                rather than synthetic charts in this UI.
              </div>
            </div>

            <div className="obs-item">
              <div className="obs-name">Redpanda / Kafka Admin</div>
              <div className="obs-endpoint">broker:9092 · admin:9644</div>
              <div className="obs-desc">
                Topic throughput, consumer-group lag, and DLQ inspection are exposed directly by
                Redpanda / Kafka tooling.
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
