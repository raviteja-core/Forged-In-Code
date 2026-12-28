use std::env;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SchedulerConfig {
    /// Kafka partition assigned to this scheduler instance
    pub partition: u32,
    /// Maximum priority boost accumulated via wait-time aging
    pub max_aging_bonus: u32,
    /// Seconds a submission must wait to earn an aging step
    pub aging_interval_secs: u64,
    /// Priority boost increment added per aging interval
    pub aging_step: u32,
    /// Maximum concurrent executing jobs allowed per user
    pub per_user_max_concurrency: usize,
    /// Maximum concurrent executing jobs allowed globally on this partition/cluster
    pub global_max_concurrency: usize,
    /// Maximum pending (queued) tasks allowed per user before rejection
    pub per_user_pending_limit: usize,
    /// Maximum number of attempt IDs retained in the bounded deduplication cache
    pub max_dedup_entries: usize,
    /// Comma-separated Kafka broker addresses
    pub kafka_brokers: String,
    /// Kafka consumer group ID
    pub group_id: String,
    /// Input topic for newly created submissions
    pub topic_submission_created: String,
    /// Input topic for completed execution attempts
    pub topic_execution_completed: String,
    /// Output topic for scheduled execution attempts
    pub topic_execution_scheduled: String,
    /// Dead-letter topic for unparseable/poison messages
    pub topic_deadletter: String,
    /// Optional Redis connection URL for hot quota/queue-depth sync
    pub redis_url: Option<String>,
    /// Bind address for Prometheus `/metrics` and `/healthz` HTTP server
    pub metrics_addr: String,
}

impl Default for SchedulerConfig {
    fn default() -> Self {
        Self {
            partition: 0,
            max_aging_bonus: 50,
            aging_interval_secs: 5,
            aging_step: 5,
            per_user_max_concurrency: 2,
            global_max_concurrency: 50,
            per_user_pending_limit: 100,
            max_dedup_entries: 100_000,
            kafka_brokers: "localhost:9092".to_string(),
            group_id: "forgerun-scheduler".to_string(),
            topic_submission_created: "forge.submission.created.v1".to_string(),
            topic_execution_completed: "forge.execution.completed.v1".to_string(),
            topic_execution_scheduled: "forge.execution.scheduled.v1".to_string(),
            topic_deadletter: "forge.deadletter.v1".to_string(),
            redis_url: None,
            metrics_addr: "0.0.0.0:9100".to_string(),
        }
    }
}

fn parse_env<T>(key: &str, default: T) -> Result<T, String>
where
    T: std::str::FromStr,
    T::Err: std::fmt::Display,
{
    match env::var(key) {
        Ok(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                Ok(default)
            } else {
                trimmed
                    .parse::<T>()
                    .map_err(|err| format!("Invalid value for {key}={trimmed:?}: {err}"))
            }
        }
        Err(_) => Ok(default),
    }
}

fn env_or(key: &str, default: &str) -> String {
    env::var(key)
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| default.to_string())
}

impl SchedulerConfig {
    pub fn from_env() -> Result<Self, String> {
        let d = Self::default();
        let cfg = Self {
            partition: parse_env("SCHEDULER_PARTITION", d.partition)?,
            max_aging_bonus: parse_env("SCHEDULER_AGING_MAX_BONUS", d.max_aging_bonus)?,
            aging_interval_secs: parse_env("SCHEDULER_AGING_INTERVAL_SECS", d.aging_interval_secs)?,
            aging_step: parse_env("SCHEDULER_AGING_STEP", d.aging_step)?,
            per_user_max_concurrency: parse_env(
                "SCHEDULER_PER_USER_MAX_CONCURRENCY",
                d.per_user_max_concurrency,
            )?,
            global_max_concurrency: parse_env(
                "SCHEDULER_GLOBAL_MAX_CONCURRENCY",
                d.global_max_concurrency,
            )?,
            per_user_pending_limit: parse_env(
                "SCHEDULER_PER_USER_PENDING_LIMIT",
                d.per_user_pending_limit,
            )?,
            max_dedup_entries: parse_env("SCHEDULER_MAX_DEDUP_ENTRIES", d.max_dedup_entries)?,
            kafka_brokers: env_or("KAFKA_BROKERS", &d.kafka_brokers),
            group_id: env_or("SCHEDULER_GROUP_ID", &d.group_id),
            topic_submission_created: env_or(
                "KAFKA_TOPIC_SUBMISSION_CREATED",
                &d.topic_submission_created,
            ),
            topic_execution_completed: env_or(
                "KAFKA_TOPIC_EXECUTION_COMPLETED",
                &d.topic_execution_completed,
            ),
            topic_execution_scheduled: env_or(
                "KAFKA_TOPIC_EXECUTION_SCHEDULED",
                &d.topic_execution_scheduled,
            ),
            topic_deadletter: env_or("KAFKA_TOPIC_DEADLETTER", &d.topic_deadletter),
            redis_url: env::var("REDIS_URL")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty()),
            metrics_addr: env_or("SCHEDULER_METRICS_ADDR", &d.metrics_addr),
        };
        cfg.validate()?;
        Ok(cfg)
    }

    pub fn validate(&self) -> Result<(), String> {
        if self.aging_interval_secs == 0 {
            return Err("SCHEDULER_AGING_INTERVAL_SECS must be >= 1".to_string());
        }
        if self.per_user_max_concurrency == 0 {
            return Err("SCHEDULER_PER_USER_MAX_CONCURRENCY must be >= 1".to_string());
        }
        if self.global_max_concurrency == 0 {
            return Err("SCHEDULER_GLOBAL_MAX_CONCURRENCY must be >= 1".to_string());
        }
        if self.per_user_pending_limit == 0 {
            return Err("SCHEDULER_PER_USER_PENDING_LIMIT must be >= 1".to_string());
        }
        if self.max_dedup_entries == 0 {
            return Err("SCHEDULER_MAX_DEDUP_ENTRIES must be >= 1".to_string());
        }
        Ok(())
    }
}
