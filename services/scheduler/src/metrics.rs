use std::sync::atomic::{AtomicI64, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::Semaphore;
use tracing::{error, info, warn};

const LATENCY_BUCKETS_SECONDS: [f64; 10] = [
    0.0001, 0.0005, 0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.5, 1.0,
];
const MAX_CONCURRENT_METRICS_CONNECTIONS: usize = 32;
const METRICS_READ_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Debug, Default)]
struct LatencyHistogram {
    buckets: [u64; 10],
    count: u64,
    sum_micros: u64,
}

/// Point-in-time snapshot of scheduler engine counters and gauges.
#[derive(Debug, Clone, Copy, Default)]
pub struct EngineSnapshot {
    pub total_enqueued: u64,
    pub total_scheduled: u64,
    pub duplicates_suppressed: u64,
    pub queue_full_rejections: u64,
    pub dedup_evictions: u64,
    pub queue_depth: usize,
    pub active_tenants: usize,
    pub global_running: usize,
}

/// Prometheus metrics registry for the scheduler service.
/// Histogram buckets/sum/count are guarded by a Mutex so snapshots are internally consistent.
#[derive(Debug)]
pub struct SchedulerMetrics {
    pub enqueued_total: AtomicU64,
    pub scheduled_total: AtomicU64,
    pub duplicates_suppressed_total: AtomicU64,
    pub queue_full_total: AtomicU64,
    pub dedup_evictions_total: AtomicU64,
    pub publish_errors_total: AtomicU64,
    pub redis_errors_total: AtomicU64,
    pub queue_depth: AtomicI64,
    pub active_tenants: AtomicI64,
    pub global_running: AtomicI64,
    pub pending_offsets: AtomicI64,
    latency: Mutex<LatencyHistogram>,
}

impl Default for SchedulerMetrics {
    fn default() -> Self {
        Self::new()
    }
}

impl SchedulerMetrics {
    pub fn new() -> Self {
        Self {
            enqueued_total: AtomicU64::new(0),
            scheduled_total: AtomicU64::new(0),
            duplicates_suppressed_total: AtomicU64::new(0),
            queue_full_total: AtomicU64::new(0),
            dedup_evictions_total: AtomicU64::new(0),
            publish_errors_total: AtomicU64::new(0),
            redis_errors_total: AtomicU64::new(0),
            queue_depth: AtomicI64::new(0),
            active_tenants: AtomicI64::new(0),
            global_running: AtomicI64::new(0),
            pending_offsets: AtomicI64::new(0),
            latency: Mutex::new(LatencyHistogram::default()),
        }
    }

    pub fn observe_scheduling_latency_secs(&self, secs: f64) {
        let clamped = secs.max(0.0);
        let micros = (clamped * 1_000_000.0).round() as u64;
        if let Ok(mut hist) = self.latency.lock() {
            for (idx, bound) in LATENCY_BUCKETS_SECONDS.iter().enumerate() {
                if clamped <= *bound {
                    hist.buckets[idx] += 1;
                }
            }
            hist.count += 1;
            hist.sum_micros = hist.sum_micros.saturating_add(micros);
        }
    }

    pub fn sync_engine_snapshot(&self, snap: EngineSnapshot) {
        self.enqueued_total
            .store(snap.total_enqueued, Ordering::Relaxed);
        self.scheduled_total
            .store(snap.total_scheduled, Ordering::Relaxed);
        self.duplicates_suppressed_total
            .store(snap.duplicates_suppressed, Ordering::Relaxed);
        self.queue_full_total
            .store(snap.queue_full_rejections, Ordering::Relaxed);
        self.dedup_evictions_total
            .store(snap.dedup_evictions, Ordering::Relaxed);
        self.queue_depth
            .store(snap.queue_depth as i64, Ordering::Relaxed);
        self.active_tenants
            .store(snap.active_tenants as i64, Ordering::Relaxed);
        self.global_running
            .store(snap.global_running as i64, Ordering::Relaxed);
    }

    pub fn set_pending_offsets(&self, count: usize) {
        self.pending_offsets.store(count as i64, Ordering::Relaxed);
    }

    pub fn render_prometheus(&self) -> String {
        let mut out = String::with_capacity(2048);

        let counters = [
            (
                "forgerun_scheduler_enqueued_total",
                "Total submission attempts enqueued by the scheduler",
                self.enqueued_total.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_scheduled_total",
                "Total execution attempts scheduled and published to Kafka",
                self.scheduled_total.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_duplicates_suppressed_total",
                "Total duplicate submission attempts suppressed idempotently",
                self.duplicates_suppressed_total.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_queue_full_total",
                "Total enqueue rejections caused by per-user pending queue limit",
                self.queue_full_total.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_dedup_evictions_total",
                "Total entries evicted from bounded attempt deduplication cache",
                self.dedup_evictions_total.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_publish_errors_total",
                "Total Kafka producer errors publishing execution.scheduled events",
                self.publish_errors_total.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_redis_errors_total",
                "Total Redis hot-state sync errors (degraded safely to local state)",
                self.redis_errors_total.load(Ordering::Relaxed),
            ),
        ];

        for (name, help, val) in counters {
            out.push_str(&format!(
                "# HELP {name} {help}\n# TYPE {name} counter\n{name} {val}\n"
            ));
        }

        let gauges = [
            (
                "forgerun_scheduler_queue_depth",
                "Current pending submission attempts in scheduler queues",
                self.queue_depth.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_active_tenants",
                "Current number of tenants with pending tasks in scheduler",
                self.active_tenants.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_global_running",
                "Current number of globally running attempts tracked by scheduler",
                self.global_running.load(Ordering::Relaxed),
            ),
            (
                "forgerun_scheduler_pending_offsets",
                "Current number of uncommitted Kafka offsets tracked by watermark tracker",
                self.pending_offsets.load(Ordering::Relaxed),
            ),
        ];

        for (name, help, val) in gauges {
            out.push_str(&format!(
                "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {val}\n"
            ));
        }

        let (buckets, count, sum_micros) = self
            .latency
            .lock()
            .map(|h| (h.buckets, h.count, h.sum_micros))
            .unwrap_or(([0; 10], 0, 0));
        let sum_secs = sum_micros as f64 / 1_000_000.0;
        out.push_str(
            "# HELP forgerun_scheduler_scheduling_latency_seconds Time from enqueue to scheduling decision\n\
             # TYPE forgerun_scheduler_scheduling_latency_seconds histogram\n",
        );
        for (idx, bound) in LATENCY_BUCKETS_SECONDS.iter().enumerate() {
            out.push_str(&format!(
                "forgerun_scheduler_scheduling_latency_seconds_bucket{{le=\"{bound}\"}} {}\n",
                buckets[idx]
            ));
        }
        out.push_str(&format!(
            "forgerun_scheduler_scheduling_latency_seconds_bucket{{le=\"+Inf\"}} {count}\n\
             forgerun_scheduler_scheduling_latency_seconds_sum {sum_secs:.6}\n\
             forgerun_scheduler_scheduling_latency_seconds_count {count}\n"
        ));

        out
    }
}

pub async fn serve_metrics(addr: String, metrics: Arc<SchedulerMetrics>) {
    let listener = match TcpListener::bind(&addr).await {
        Ok(l) => {
            info!(event = "metrics_server_started", addr = %addr, "Serving Prometheus /metrics and /healthz");
            l
        }
        Err(err) => {
            error!(event = "metrics_server_bind_failed", addr = %addr, error = %err, "Failed to bind metrics listener");
            return;
        }
    };

    let conn_limit = Arc::new(Semaphore::new(MAX_CONCURRENT_METRICS_CONNECTIONS));

    loop {
        let (mut stream, _) = match listener.accept().await {
            Ok(conn) => conn,
            Err(err) => {
                warn!(event = "metrics_accept_error", error = %err, "Metrics TCP accept failed");
                continue;
            }
        };

        let permit = match Arc::clone(&conn_limit).try_acquire_owned() {
            Ok(p) => p,
            Err(_) => {
                let resp = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                let _ = stream.write_all(resp.as_bytes()).await;
                continue;
            }
        };

        let metrics_ref = Arc::clone(&metrics);
        tokio::spawn(async move {
            let _permit = permit;
            let mut buf = [0u8; 2048];
            let n = match tokio::time::timeout(METRICS_READ_TIMEOUT, stream.read(&mut buf)).await {
                Ok(Ok(n)) if n > 0 => n,
                _ => return,
            };
            let req = String::from_utf8_lossy(&buf[..n]);
            let mut parts = req.lines().next().unwrap_or("").split_whitespace();
            let method = parts.next().unwrap_or("GET");
            let raw_path = parts.next().unwrap_or("/");
            let path = raw_path.split('?').next().unwrap_or("/");

            let (status, content_type, body) = match (method, path) {
                ("GET" | "HEAD", "/metrics") => (
                    "200 OK",
                    "text/plain; version=0.0.4; charset=utf-8",
                    metrics_ref.render_prometheus(),
                ),
                ("GET" | "HEAD", "/healthz" | "/readyz") => (
                    "200 OK",
                    "application/json",
                    "{\"status\":\"ok\",\"service\":\"forgerun-scheduler\"}\n".to_string(),
                ),
                ("GET" | "HEAD", _) => (
                    "404 Not Found",
                    "text/plain; charset=utf-8",
                    "not found\n".to_string(),
                ),
                _ => (
                    "405 Method Not Allowed",
                    "text/plain; charset=utf-8",
                    "method not allowed\n".to_string(),
                ),
            };

            let header = format!(
                "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            );
            let _ = stream.write_all(header.as_bytes()).await;
            if method != "HEAD" {
                let _ = stream.write_all(body.as_bytes()).await;
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_prometheus_render_contains_required_metrics() {
        let m = SchedulerMetrics::new();
        m.sync_engine_snapshot(EngineSnapshot {
            total_enqueued: 10,
            total_scheduled: 8,
            duplicates_suppressed: 2,
            queue_full_rejections: 1,
            dedup_evictions: 3,
            queue_depth: 4,
            active_tenants: 2,
            global_running: 2,
        });
        m.publish_errors_total.fetch_add(1, Ordering::Relaxed);
        m.redis_errors_total.fetch_add(5, Ordering::Relaxed);
        m.set_pending_offsets(7);
        m.observe_scheduling_latency_secs(0.004);

        let body = m.render_prometheus();
        for expected in [
            "forgerun_scheduler_enqueued_total 10",
            "forgerun_scheduler_scheduled_total 8",
            "forgerun_scheduler_duplicates_suppressed_total 2",
            "forgerun_scheduler_queue_full_total 1",
            "forgerun_scheduler_dedup_evictions_total 3",
            "forgerun_scheduler_publish_errors_total 1",
            "forgerun_scheduler_redis_errors_total 5",
            "forgerun_scheduler_queue_depth 4",
            "forgerun_scheduler_active_tenants 2",
            "forgerun_scheduler_global_running 2",
            "forgerun_scheduler_pending_offsets 7",
            "forgerun_scheduler_scheduling_latency_seconds_bucket{le=\"0.005\"} 1",
            "forgerun_scheduler_scheduling_latency_seconds_count 1",
        ] {
            assert!(
                body.contains(expected),
                "Missing metric line `{expected}` in:\n{body}"
            );
        }
    }
}
