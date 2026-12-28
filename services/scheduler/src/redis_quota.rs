use std::collections::HashMap;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use redis::aio::ConnectionManager;
use tokio::sync::mpsc;
use tokio::time::Instant;
use tracing::{info, warn};
use uuid::Uuid;

use crate::metrics::SchedulerMetrics;

const REDIS_CONNECT_TIMEOUT: Duration = Duration::from_millis(500);
const REDIS_OP_TIMEOUT: Duration = Duration::from_millis(250);
const REDIS_QUEUE_CAPACITY: usize = 256;
const BACKOFF_INITIAL: Duration = Duration::from_secs(2);
const BACKOFF_MAX: Duration = Duration::from_secs(60);

#[derive(Debug, Clone)]
pub struct ReconnectBackoff {
    current: Duration,
    max: Duration,
    next_allowed: Option<Instant>,
}

impl ReconnectBackoff {
    pub fn new(initial: Duration, max: Duration) -> Self {
        Self {
            current: initial,
            max,
            next_allowed: None,
        }
    }

    pub fn can_attempt(&self, now: Instant) -> bool {
        self.next_allowed.is_none_or(|t| now >= t)
    }

    pub fn record_failure(&mut self, now: Instant) -> Duration {
        let wait = self.current;
        self.next_allowed = Some(now + wait);
        self.current = self.current.saturating_mul(2).min(self.max);
        wait
    }

    pub fn record_success(&mut self, initial: Duration) {
        self.current = initial;
        self.next_allowed = None;
    }
}

#[derive(Debug)]
enum RedisUpdate {
    UserState {
        user_id: Uuid,
        max_concurrency: usize,
        active_count: usize,
        queue_depth: usize,
    },
    QueueDepth(usize),
}

/// Non-blocking, coalescing background Redis hot-state mirror with exponential reconnect backoff.
/// PostgreSQL and Kafka remain authoritative; Kafka message handling never awaits Redis I/O.
pub struct RedisQuotaSync {
    tx: Option<mpsc::Sender<RedisUpdate>>,
    worker: Option<tokio::task::JoinHandle<()>>,
}

impl RedisQuotaSync {
    pub fn start(redis_url: Option<String>, metrics: Arc<SchedulerMetrics>) -> Self {
        let Some(url) = redis_url else {
            return Self {
                tx: None,
                worker: None,
            };
        };

        let (tx, rx) = mpsc::channel(REDIS_QUEUE_CAPACITY);
        let worker = tokio::spawn(run_redis_worker(url, rx, metrics));
        Self {
            tx: Some(tx),
            worker: Some(worker),
        }
    }

    /// Enqueues a best-effort user state sync without blocking the scheduler loop.
    pub fn sync_user_state(
        &self,
        user_id: Uuid,
        max_concurrency: usize,
        active_count: usize,
        queue_depth: usize,
    ) {
        if let Some(tx) = &self.tx {
            let _ = tx.try_send(RedisUpdate::UserState {
                user_id,
                max_concurrency,
                active_count,
                queue_depth,
            });
        }
    }

    /// Enqueues a best-effort queue depth update without blocking the scheduler loop.
    pub fn sync_queue_depth(&self, queue_depth: usize) {
        if let Some(tx) = &self.tx {
            let _ = tx.try_send(RedisUpdate::QueueDepth(queue_depth));
        }
    }

    pub fn shutdown(mut self) {
        self.tx.take();
        if let Some(handle) = self.worker.take() {
            handle.abort();
        }
    }
}

async fn try_connect(
    url: &str,
    backoff: &mut ReconnectBackoff,
    metrics: &SchedulerMetrics,
) -> Option<ConnectionManager> {
    let now = Instant::now();
    if !backoff.can_attempt(now) {
        return None;
    }

    let client = match redis::Client::open(url) {
        Ok(c) => c,
        Err(err) => {
            let wait = backoff.record_failure(now);
            metrics.redis_errors_total.fetch_add(1, Ordering::Relaxed);
            warn!(
                event = "redis_client_open_failed",
                error = %err,
                retry_in_secs = wait.as_secs(),
                "Invalid Redis URL; backing off"
            );
            return None;
        }
    };

    match tokio::time::timeout(REDIS_CONNECT_TIMEOUT, ConnectionManager::new(client)).await {
        Ok(Ok(manager)) => {
            backoff.record_success(BACKOFF_INITIAL);
            info!(
                event = "redis_connected",
                "Connected to Redis hot-state store"
            );
            Some(manager)
        }
        Ok(Err(err)) => {
            let wait = backoff.record_failure(now);
            metrics.redis_errors_total.fetch_add(1, Ordering::Relaxed);
            warn!(
                event = "redis_connect_failed",
                error = %err,
                retry_in_secs = wait.as_secs(),
                "Redis unreachable; degrading to local scheduler state with backoff"
            );
            None
        }
        Err(_) => {
            let wait = backoff.record_failure(now);
            metrics.redis_errors_total.fetch_add(1, Ordering::Relaxed);
            warn!(
                event = "redis_connect_timeout",
                retry_in_secs = wait.as_secs(),
                "Redis connect timed out; degrading to local scheduler state with backoff"
            );
            None
        }
    }
}

async fn run_redis_worker(
    url: String,
    mut rx: mpsc::Receiver<RedisUpdate>,
    metrics: Arc<SchedulerMetrics>,
) {
    let mut backoff = ReconnectBackoff::new(BACKOFF_INITIAL, BACKOFF_MAX);
    let mut conn: Option<ConnectionManager> = try_connect(&url, &mut backoff, &metrics).await;

    while let Some(first) = rx.recv().await {
        // Coalesce burst updates so a single pipeline reflects the latest state.
        let mut users: HashMap<Uuid, (usize, usize)> = HashMap::new();
        let mut latest_depth: Option<usize> = None;

        for update in std::iter::once(first).chain(std::iter::from_fn(|| rx.try_recv().ok())) {
            match update {
                RedisUpdate::UserState {
                    user_id,
                    max_concurrency,
                    active_count,
                    queue_depth,
                } => {
                    users.insert(user_id, (max_concurrency, active_count));
                    latest_depth = Some(queue_depth);
                }
                RedisUpdate::QueueDepth(depth) => {
                    latest_depth = Some(depth);
                }
            }
        }

        if conn.is_none() {
            conn = try_connect(&url, &mut backoff, &metrics).await;
        }
        let Some(active_conn) = conn.as_mut() else {
            continue;
        };

        let mut pipe = redis::pipe();
        for (user_id, (max_concurrency, active_count)) in &users {
            let quota_key = format!("quota:user:{user_id}");
            let active_key = format!("active:user:{user_id}");
            pipe.set(quota_key.as_str(), *max_concurrency as u64)
                .expire(quota_key.as_str(), 300)
                .set(active_key.as_str(), *active_count as u64)
                .expire(active_key.as_str(), 300);
        }
        if let Some(depth) = latest_depth {
            pipe.set("scheduler:queue_depth", depth as u64);
        }

        match tokio::time::timeout(REDIS_OP_TIMEOUT, pipe.query_async::<()>(active_conn)).await {
            Ok(Ok(())) => {
                backoff.record_success(BACKOFF_INITIAL);
            }
            Ok(Err(err)) => {
                let wait = backoff.record_failure(Instant::now());
                metrics.redis_errors_total.fetch_add(1, Ordering::Relaxed);
                conn = None;
                warn!(
                    event = "redis_sync_failed",
                    error = %err,
                    retry_in_secs = wait.as_secs(),
                    "Redis hot-state sync failed; backing off and continuing with local state"
                );
            }
            Err(_) => {
                let wait = backoff.record_failure(Instant::now());
                metrics.redis_errors_total.fetch_add(1, Ordering::Relaxed);
                conn = None;
                warn!(
                    event = "redis_sync_timeout",
                    retry_in_secs = wait.as_secs(),
                    "Redis hot-state sync timed out; backing off and continuing with local state"
                );
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_reconnect_backoff_exponential_cap_and_reset() {
        let mut backoff = ReconnectBackoff::new(Duration::from_secs(2), Duration::from_secs(10));
        let t0 = Instant::now();
        assert!(backoff.can_attempt(t0));

        assert_eq!(backoff.record_failure(t0), Duration::from_secs(2));
        assert!(!backoff.can_attempt(t0 + Duration::from_secs(1)));
        assert!(backoff.can_attempt(t0 + Duration::from_secs(2)));

        assert_eq!(
            backoff.record_failure(t0 + Duration::from_secs(2)),
            Duration::from_secs(4)
        );
        assert_eq!(
            backoff.record_failure(t0 + Duration::from_secs(6)),
            Duration::from_secs(8)
        );
        assert_eq!(
            backoff.record_failure(t0 + Duration::from_secs(14)),
            Duration::from_secs(10)
        );

        backoff.record_success(Duration::from_secs(2));
        assert!(backoff.can_attempt(t0));
        assert_eq!(backoff.record_failure(t0), Duration::from_secs(2));
    }

    #[tokio::test]
    async fn test_sync_calls_are_non_blocking_when_redis_unreachable() {
        let metrics = Arc::new(SchedulerMetrics::new());
        // Closed local port; background worker should handle failure with backoff.
        let sync = RedisQuotaSync::start(Some("redis://127.0.0.1:1".to_string()), metrics);
        let start = Instant::now();
        for _ in 0..50 {
            sync.sync_user_state(Uuid::new_v4(), 2, 1, 5);
            sync.sync_queue_depth(5);
        }
        assert!(start.elapsed() < Duration::from_millis(100));
        sync.shutdown();
    }
}
