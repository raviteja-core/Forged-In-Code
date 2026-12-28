use std::collections::{BTreeMap, BinaryHeap, HashMap, HashSet, VecDeque};

use chrono::{DateTime, Utc};
use thiserror::Error;
use tracing::{debug, info};
use uuid::Uuid;

use forgerun_contracts::{
    ExecutionScheduledEvent, ExecutionScheduledPayload, SubmissionCreatedEvent,
};

use crate::config::SchedulerConfig;
use crate::queue::{HeapCandidate, QueuedTask, TenantQueue};
use crate::quota::QuotaTracker;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum SchedulerError {
    #[error("User pending queue limit exceeded")]
    UserQueueFull,
    #[error("Global queue capacity reached")]
    GlobalQueueFull,
}

#[derive(Debug, PartialEq, Eq)]
pub enum EnqueueResult {
    Enqueued,
    DuplicateSuppressed,
}

/// Partition-aware scheduler engine implementing:
/// - Per-tenant FIFO subqueues (cleaned up when empty)
/// - Incremental max-heap of active tenant heads with generation-based lazy stale skipping
/// - Time-indexed aging wheel (`BTreeMap<(next_aging_at, user_id), generation>`) so aging
///   only re-scores tenants that actually crossed an aging interval (no full-heap rebuilds)
/// - Deferred parking for quota-saturated users, unparked on `on_attempt_completed`
/// - Concurrency quota enforcement (per-user and global)
/// - Deterministic tie-breaking (effective priority desc, enqueued_at asc, sequence asc, user_id)
/// - Bounded FIFO deduplication cache against duplicate Kafka deliveries
///
/// Complexity (M = active tenants, K = tenants crossing an aging interval since last tick):
/// - `enqueue`: O(log M) average (O(1) duplicate lookup via `queued_attempts` & bounded dedup map)
/// - `try_schedule_next`: O(K log M + log M) amortized with lazy stale-entry skipping
/// - `on_attempt_completed`: O(log M) when unparking a quota-blocked tenant, O(1) otherwise
#[derive(Debug)]
pub struct SchedulerEngine {
    pub config: SchedulerConfig,
    tenant_queues: HashMap<Uuid, TenantQueue>,
    tenant_generations: HashMap<Uuid, u64>,
    tenant_next_aging: HashMap<Uuid, DateTime<Utc>>,
    aging_wheel: BTreeMap<(DateTime<Utc>, Uuid), u64>,
    candidate_heap: BinaryHeap<HeapCandidate>,
    deferred_by_user: HashSet<Uuid>,
    queued_attempts: HashSet<Uuid>,
    quota_tracker: QuotaTracker,
    /// Bounded deduplication cache mapping attempt_id -> generation token.
    scheduled_attempts: HashMap<Uuid, u64>,
    scheduled_order: VecDeque<(Uuid, u64)>,
    dedup_gen_counter: u64,
    sequence_counter: u64,
    pub total_enqueued: u64,
    pub total_scheduled: u64,
    pub duplicates_suppressed: u64,
    pub queue_full_rejections: u64,
    pub dedup_evictions: u64,
}

impl Default for SchedulerEngine {
    fn default() -> Self {
        Self::new(SchedulerConfig::default())
    }
}

impl SchedulerEngine {
    pub fn new(config: SchedulerConfig) -> Self {
        Self {
            config,
            tenant_queues: HashMap::new(),
            tenant_generations: HashMap::new(),
            tenant_next_aging: HashMap::new(),
            aging_wheel: BTreeMap::new(),
            candidate_heap: BinaryHeap::new(),
            deferred_by_user: HashSet::new(),
            queued_attempts: HashSet::new(),
            quota_tracker: QuotaTracker::new(),
            scheduled_attempts: HashMap::new(),
            scheduled_order: VecDeque::new(),
            dedup_gen_counter: 0,
            sequence_counter: 0,
            total_enqueued: 0,
            total_scheduled: 0,
            duplicates_suppressed: 0,
            queue_full_rejections: 0,
            dedup_evictions: 0,
        }
    }

    fn next_generation(&mut self, user_id: Uuid) -> u64 {
        let entry = self.tenant_generations.entry(user_id).or_insert(0);
        *entry = entry.wrapping_add(1).max(1);
        *entry
    }

    fn cancel_aging(&mut self, user_id: &Uuid) {
        if let Some(prev_due) = self.tenant_next_aging.remove(user_id) {
            self.aging_wheel.remove(&(prev_due, *user_id));
        }
    }

    fn push_tenant_head(&mut self, user_id: &Uuid, head: &QueuedTask, now: DateTime<Utc>) {
        self.cancel_aging(user_id);
        let generation = self.next_generation(*user_id);
        self.candidate_heap.push(HeapCandidate::from_task(
            head,
            now,
            &self.config,
            generation,
        ));

        if let Some(next_due) = head.next_aging_at(now, &self.config) {
            self.tenant_next_aging.insert(*user_id, next_due);
            self.aging_wheel.insert((next_due, *user_id), generation);
        }

        // Guard against unbounded stale heap entries in pathological aging-only workloads.
        let active = self.tenant_queues.len().max(16);
        if self.candidate_heap.len() > active.saturating_mul(4) {
            self.compact_heap(now);
        }
    }

    fn compact_heap(&mut self, now: DateTime<Utc>) {
        self.candidate_heap.clear();
        let active_users: Vec<Uuid> = self
            .tenant_queues
            .keys()
            .filter(|u| !self.deferred_by_user.contains(*u))
            .copied()
            .collect();
        for user_id in active_users {
            if let Some(head) = self
                .tenant_queues
                .get(&user_id)
                .and_then(|q| q.peek_front())
                .cloned()
            {
                let generation = self.tenant_generations.get(&user_id).copied().unwrap_or(1);
                self.candidate_heap.push(HeapCandidate::from_task(
                    &head,
                    now,
                    &self.config,
                    generation,
                ));
            }
        }
    }

    fn refresh_aging(&mut self, now: DateTime<Utc>) {
        let mut due_users: Vec<(Uuid, u64)> = Vec::new();
        while let Some((&(due_at, user_id), &scheduled_gen)) = self.aging_wheel.first_key_value() {
            if due_at > now {
                break;
            }
            self.aging_wheel.pop_first();
            due_users.push((user_id, scheduled_gen));
        }

        for (user_id, scheduled_gen) in due_users {
            let current_gen = self.tenant_generations.get(&user_id).copied().unwrap_or(0);
            if current_gen != scheduled_gen || self.deferred_by_user.contains(&user_id) {
                continue;
            }
            self.tenant_next_aging.remove(&user_id);
            if let Some(head) = self
                .tenant_queues
                .get(&user_id)
                .and_then(|q| q.peek_front())
                .cloned()
            {
                self.push_tenant_head(&user_id, &head, now);
            }
        }
    }

    fn record_scheduled_dedup(&mut self, attempt_id: Uuid) {
        self.dedup_gen_counter = self.dedup_gen_counter.wrapping_add(1).max(1);
        let gen = self.dedup_gen_counter;
        self.scheduled_attempts.insert(attempt_id, gen);
        self.scheduled_order.push_back((attempt_id, gen));

        let max_entries = self.config.max_dedup_entries.max(1);
        while self.scheduled_attempts.len() > max_entries {
            if let Some((oldest_id, oldest_gen)) = self.scheduled_order.pop_front() {
                if self.scheduled_attempts.get(&oldest_id) == Some(&oldest_gen) {
                    self.scheduled_attempts.remove(&oldest_id);
                    self.dedup_evictions += 1;
                }
            } else {
                break;
            }
        }

        // Prevent stale rolled-back entries from accumulating indefinitely in the ring buffer.
        if self.scheduled_order.len() > max_entries.saturating_mul(2).max(16) {
            self.scheduled_order
                .retain(|(id, g)| self.scheduled_attempts.get(id) == Some(g));
        }
    }

    fn cleanup_if_empty(&mut self, user_id: &Uuid) {
        let is_empty = self
            .tenant_queues
            .get(user_id)
            .is_some_and(TenantQueue::is_empty);
        if is_empty {
            self.tenant_queues.remove(user_id);
            self.tenant_generations.remove(user_id);
            self.deferred_by_user.remove(user_id);
            self.cancel_aging(user_id);
        }
    }

    /// Enqueues a new submission attempt.
    /// Deduplicates duplicate attempts idempotently.
    pub fn enqueue(
        &mut self,
        event: &SubmissionCreatedEvent,
        now: DateTime<Utc>,
    ) -> Result<EnqueueResult, SchedulerError> {
        let attempt_id = event.payload.attempt_id;
        let user_id = event.payload.user_id;

        // Idempotency: if already scheduled, currently running, or queued, suppress duplicate
        if self.scheduled_attempts.contains_key(&attempt_id)
            || self.quota_tracker.is_attempt_running(&attempt_id)
            || self.queued_attempts.contains(&attempt_id)
        {
            self.duplicates_suppressed += 1;
            return Ok(EnqueueResult::DuplicateSuppressed);
        }

        // Check per-user pending queue limit before mutating tenant maps
        if let Some(existing) = self.tenant_queues.get(&user_id) {
            if existing.len() >= self.config.per_user_pending_limit {
                self.queue_full_rejections += 1;
                return Err(SchedulerError::UserQueueFull);
            }
        }

        self.sequence_counter += 1;
        let task = QueuedTask {
            attempt_id,
            submission_id: event.payload.submission_id,
            user_id,
            source_event_id: event.event_id,
            correlation_id: event.correlation_id,
            causation_id: event.causation_id,
            base_priority: event.payload.base_priority,
            enqueued_at: now,
            sequence_number: self.sequence_counter,
        };

        let was_empty = {
            let queue = self
                .tenant_queues
                .entry(user_id)
                .or_insert_with(|| TenantQueue::new(user_id));
            let empty = queue.is_empty();
            queue.push_back(task.clone());
            empty
        };

        self.queued_attempts.insert(attempt_id);
        self.total_enqueued += 1;

        // If the tenant had no pending tasks before, insert its head into the heap unless
        // the user is already at per-user concurrency quota (in which case park immediately).
        if was_empty {
            if self.quota_tracker.get_user_running(&user_id) < self.config.per_user_max_concurrency
            {
                self.deferred_by_user.remove(&user_id);
                self.push_tenant_head(&user_id, &task, now);
            } else {
                self.deferred_by_user.insert(user_id);
            }
        }

        Ok(EnqueueResult::Enqueued)
    }

    /// Attempts to dequeue and schedule the highest priority eligible task.
    /// Returns both the scheduled event and original `QueuedTask` so callers can
    /// roll back cleanly via `restore_on_publish_failure` if Kafka publish fails.
    pub fn try_schedule_next_with_task(
        &mut self,
        now: DateTime<Utc>,
    ) -> Option<(ExecutionScheduledEvent, QueuedTask)> {
        // Global capacity check first so we never pop or lose candidates unnecessarily.
        if self.quota_tracker.get_global_running() >= self.config.global_max_concurrency {
            return None;
        }

        // Only refresh tenants whose aging interval actually elapsed.
        self.refresh_aging(now);

        while let Some(candidate) = self.candidate_heap.pop() {
            // Skip stale heap entries in O(1).
            let current_gen = self
                .tenant_generations
                .get(&candidate.user_id)
                .copied()
                .unwrap_or(0);
            if candidate.generation != current_gen
                || self.deferred_by_user.contains(&candidate.user_id)
            {
                continue;
            }

            if !self.tenant_queues.contains_key(&candidate.user_id) {
                continue;
            }

            // Re-check per-user concurrency quota; park quota-saturated tenants instead of
            // dropping them or repeatedly re-popping them.
            if self.quota_tracker.get_user_running(&candidate.user_id)
                >= self.config.per_user_max_concurrency
            {
                self.deferred_by_user.insert(candidate.user_id);
                self.cancel_aging(&candidate.user_id);
                continue;
            }

            let (task, next_head) = {
                let queue = match self.tenant_queues.get_mut(&candidate.user_id) {
                    Some(q) if !q.is_empty() => q,
                    _ => continue,
                };
                let popped = queue.pop_front().unwrap();
                let next = queue.peek_front().cloned();
                (popped, next)
            };

            let attempt_id = task.attempt_id;
            let user_id = task.user_id;
            self.queued_attempts.remove(&attempt_id);
            self.cancel_aging(&user_id);

            // Acquire quota slot and record bounded dedup entry.
            let acquired = self
                .quota_tracker
                .acquire(attempt_id, user_id, &self.config);
            debug_assert!(acquired, "Quota check passed right before acquire");
            self.record_scheduled_dedup(attempt_id);
            self.total_scheduled += 1;

            // Advance tenant heap head if another task remains, otherwise clean up empty tenant.
            match next_head {
                Some(head) => {
                    if self.quota_tracker.get_user_running(&user_id)
                        < self.config.per_user_max_concurrency
                    {
                        self.push_tenant_head(&user_id, &head, now);
                    } else {
                        self.deferred_by_user.insert(user_id);
                        // Bump generation so any leftover stale entry in heap is ignored.
                        self.next_generation(user_id);
                    }
                }
                None => {
                    self.cleanup_if_empty(&user_id);
                }
            }

            let scheduled_event = ExecutionScheduledEvent {
                event_id: Uuid::new_v4(),
                event_type: "execution.scheduled".to_string(),
                schema_version: 1,
                occurred_at: now,
                correlation_id: task.correlation_id,
                causation_id: Some(task.source_event_id),
                producer: "forgerun-scheduler".to_string(),
                payload: ExecutionScheduledPayload {
                    attempt_id,
                    submission_id: task.submission_id,
                    user_id,
                    priority: candidate.effective_priority,
                    scheduled_at: now,
                    scheduler_partition: self.config.partition,
                },
            };

            return Some((scheduled_event, task));
        }

        None
    }

    /// Attempts to dequeue and schedule the highest priority eligible task.
    /// Respects aging, per-tenant FIFO ordering, and concurrency quotas.
    pub fn try_schedule_next(&mut self, now: DateTime<Utc>) -> Option<ExecutionScheduledEvent> {
        self.try_schedule_next_with_task(now).map(|(ev, _)| ev)
    }

    /// Rolls back a scheduled attempt whose Kafka publish failed, restoring it to the
    /// front of its tenant queue with original timestamp, sequence, and correlation metadata.
    pub fn restore_on_publish_failure(&mut self, task: QueuedTask, now: DateTime<Utc>) {
        let attempt_id = task.attempt_id;
        let user_id = task.user_id;

        self.quota_tracker.release(&attempt_id);
        self.scheduled_attempts.remove(&attempt_id);
        self.total_scheduled = self.total_scheduled.saturating_sub(1);

        let queue = self
            .tenant_queues
            .entry(user_id)
            .or_insert_with(|| TenantQueue::new(user_id));
        queue.push_front(task.clone());
        self.queued_attempts.insert(attempt_id);

        if self.quota_tracker.get_user_running(&user_id) < self.config.per_user_max_concurrency {
            self.deferred_by_user.remove(&user_id);
            self.push_tenant_head(&user_id, &task, now);
        } else {
            self.deferred_by_user.insert(user_id);
            self.cancel_aging(&user_id);
            self.next_generation(user_id);
        }
    }

    /// Releases a concurrency slot when an execution attempt finishes.
    /// Unparks the tenant if it has pending tasks blocked on per-user concurrency quota.
    pub fn on_attempt_completed(&mut self, attempt_id: &Uuid, now: DateTime<Utc>) -> Option<Uuid> {
        let user_id = self.quota_tracker.release(attempt_id)?;
        debug!(attempt_id = %attempt_id, user_id = %user_id, "Released scheduler execution slot");

        if self.deferred_by_user.remove(&user_id) {
            if let Some(head) = self
                .tenant_queues
                .get(&user_id)
                .and_then(|q| q.peek_front())
                .cloned()
            {
                if self.quota_tracker.get_user_running(&user_id)
                    < self.config.per_user_max_concurrency
                {
                    self.push_tenant_head(&user_id, &head, now);
                } else {
                    self.deferred_by_user.insert(user_id);
                }
            }
        }

        Some(user_id)
    }

    /// High-level single event schedule method (compatible with Phase 1 interface).
    /// Enqueues the event and immediately tries to schedule any eligible task.
    pub fn schedule(
        &mut self,
        event: &SubmissionCreatedEvent,
        partition: u32,
    ) -> Option<ExecutionScheduledEvent> {
        self.config.partition = partition;
        let now = Utc::now();
        match self.enqueue(event, now) {
            Ok(EnqueueResult::Enqueued) => self.try_schedule_next(now),
            Ok(EnqueueResult::DuplicateSuppressed) => None,
            Err(err) => {
                info!(error = %err, "Failed to enqueue submission");
                None
            }
        }
    }

    pub fn is_attempt_scheduled(&self, attempt_id: &Uuid) -> bool {
        self.scheduled_attempts.contains_key(attempt_id)
    }

    pub fn pending_tasks_count(&self) -> usize {
        self.queued_attempts.len()
    }

    pub fn active_tenants_count(&self) -> usize {
        self.tenant_queues.len()
    }

    pub fn user_running_count(&self, user_id: &Uuid) -> usize {
        self.quota_tracker.get_user_running(user_id)
    }

    pub fn global_running_count(&self) -> usize {
        self.quota_tracker.get_global_running()
    }

    pub fn dedup_cache_len(&self) -> usize {
        self.scheduled_attempts.len()
    }

    pub fn deferred_tenants_count(&self) -> usize {
        self.deferred_by_user.len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Duration;
    use forgerun_contracts::{Language, SubmissionCreatedPayload};

    fn make_test_event(
        submission_id: Uuid,
        attempt_id: Uuid,
        user_id: Uuid,
        base_priority: u32,
    ) -> SubmissionCreatedEvent {
        SubmissionCreatedEvent {
            event_id: Uuid::new_v4(),
            event_type: "submission.created".to_string(),
            schema_version: 1,
            occurred_at: Utc::now(),
            correlation_id: Uuid::new_v4(),
            causation_id: None,
            producer: "api-service".to_string(),
            payload: SubmissionCreatedPayload {
                submission_id,
                attempt_id,
                user_id,
                problem_version_id: Uuid::new_v4(),
                language: Language::Python,
                base_priority,
            },
        }
    }

    #[test]
    fn test_duplicate_kafka_event_does_not_create_second_logical_attempt() {
        let mut engine = SchedulerEngine::default();
        let attempt_id = Uuid::new_v4();
        let event = make_test_event(Uuid::new_v4(), attempt_id, Uuid::new_v4(), 50);

        let res1 = engine.schedule(&event, 0);
        assert!(res1.is_some());
        assert_eq!(res1.unwrap().payload.attempt_id, attempt_id);

        let res2 = engine.schedule(&event, 0);
        assert!(res2.is_none(), "Duplicate delivery must be suppressed");
        assert_eq!(engine.duplicates_suppressed, 1);
    }

    #[test]
    fn test_priority_ordering() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            per_user_max_concurrency: 10,
            global_max_concurrency: 10,
            ..Default::default()
        });

        let now = Utc::now();
        let u1 = Uuid::new_v4();
        let u2 = Uuid::new_v4();
        let u3 = Uuid::new_v4();

        let e_low = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u1, 10);
        let e_high = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u2, 90);
        let e_mid = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u3, 50);

        engine.enqueue(&e_low, now).unwrap();
        engine.enqueue(&e_high, now).unwrap();
        engine.enqueue(&e_mid, now).unwrap();

        let s1 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s1.payload.attempt_id, e_high.payload.attempt_id);

        let s2 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s2.payload.attempt_id, e_mid.payload.attempt_id);

        let s3 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s3.payload.attempt_id, e_low.payload.attempt_id);
    }

    #[test]
    fn test_aging_prevents_starvation() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            max_aging_bonus: 50,
            aging_interval_secs: 5,
            aging_step: 10,
            per_user_max_concurrency: 10,
            global_max_concurrency: 10,
            ..Default::default()
        });

        let t0 = Utc::now();
        let u_old = Uuid::new_v4();
        let u_new = Uuid::new_v4();

        let e_old = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u_old, 20);
        engine.enqueue(&e_old, t0).unwrap();

        let t1 = t0 + Duration::seconds(20);
        let e_new = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u_new, 40);
        engine.enqueue(&e_new, t1).unwrap();

        // Old task aged 20s -> 4 intervals * 10 = +40 -> effective priority = 60 > 40.
        let scheduled = engine.try_schedule_next(t1).unwrap();
        assert_eq!(
            scheduled.payload.attempt_id, e_old.payload.attempt_id,
            "Older lower-priority task should overtake newer higher-priority task after aging"
        );
        assert_eq!(scheduled.payload.priority, 60);
    }

    #[test]
    fn test_deferred_candidates_not_lost_after_quota_saturated_skip() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            per_user_max_concurrency: 2,
            global_max_concurrency: 10,
            ..Default::default()
        });

        let now = Utc::now();
        let u_spam = Uuid::new_v4();
        let u_normal = Uuid::new_v4();

        let spams: Vec<_> = (0..4)
            .map(|_| make_test_event(Uuid::new_v4(), Uuid::new_v4(), u_spam, 80))
            .collect();
        for s in &spams {
            engine.enqueue(s, now).unwrap();
        }

        let normal = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u_normal, 50);
        engine.enqueue(&normal, now).unwrap();

        let s1 = engine.try_schedule_next(now).unwrap();
        let s2 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s1.payload.user_id, u_spam);
        assert_eq!(s2.payload.user_id, u_spam);
        assert_eq!(engine.user_running_count(&u_spam), 2);
        assert_eq!(engine.deferred_tenants_count(), 1);

        // u_normal must be scheduled while u_spam stays parked (NOT dropped).
        let s3 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s3.payload.user_id, u_normal);
        assert_eq!(engine.pending_tasks_count(), 2);
        assert!(engine.try_schedule_next(now).is_none());

        // Completing both spam tasks must drain BOTH deferred tasks in FIFO order.
        engine.on_attempt_completed(&s1.payload.attempt_id, now);
        let s4 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s4.payload.attempt_id, spams[2].payload.attempt_id);

        engine.on_attempt_completed(&s2.payload.attempt_id, now);
        let s5 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s5.payload.attempt_id, spams[3].payload.attempt_id);
        assert_eq!(engine.pending_tasks_count(), 0);
        assert_eq!(engine.deferred_tenants_count(), 0);
    }

    #[test]
    fn test_correlation_and_causation_id_propagated() {
        let mut engine = SchedulerEngine::default();
        let event = make_test_event(Uuid::new_v4(), Uuid::new_v4(), Uuid::new_v4(), 55);
        let expected_corr = event.correlation_id;
        let expected_cause = event.event_id;

        let scheduled = engine.schedule(&event, 3).unwrap();
        assert_eq!(scheduled.correlation_id, expected_corr);
        assert_eq!(scheduled.causation_id, Some(expected_cause));
        assert_eq!(scheduled.payload.scheduler_partition, 3);
    }

    #[test]
    fn test_bounded_dedup_cache_eviction() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            max_dedup_entries: 3,
            per_user_max_concurrency: 10,
            global_max_concurrency: 10,
            ..Default::default()
        });
        let now = Utc::now();
        let events: Vec<_> = (0..5)
            .map(|_| make_test_event(Uuid::new_v4(), Uuid::new_v4(), Uuid::new_v4(), 50))
            .collect();

        for ev in &events {
            engine.enqueue(ev, now).unwrap();
            let sched = engine.try_schedule_next(now).unwrap();
            engine.on_attempt_completed(&sched.payload.attempt_id, now);
        }

        assert_eq!(engine.dedup_cache_len(), 3);
        assert_eq!(engine.dedup_evictions, 2);
        assert!(!engine.is_attempt_scheduled(&events[0].payload.attempt_id));
        assert!(!engine.is_attempt_scheduled(&events[1].payload.attempt_id));
        assert!(engine.is_attempt_scheduled(&events[2].payload.attempt_id));
        assert!(engine.is_attempt_scheduled(&events[3].payload.attempt_id));
        assert!(engine.is_attempt_scheduled(&events[4].payload.attempt_id));
    }

    #[test]
    fn test_empty_tenant_cleanup() {
        let mut engine = SchedulerEngine::default();
        let now = Utc::now();
        let u1 = Uuid::new_v4();
        let ev = make_test_event(Uuid::new_v4(), Uuid::new_v4(), u1, 50);

        engine.enqueue(&ev, now).unwrap();
        assert_eq!(engine.active_tenants_count(), 1);

        let sched = engine.try_schedule_next(now).unwrap();
        assert_eq!(engine.active_tenants_count(), 0);
        assert_eq!(engine.pending_tasks_count(), 0);
        assert!(engine.aging_wheel.is_empty());

        engine.on_attempt_completed(&sched.payload.attempt_id, now);
        assert_eq!(engine.active_tenants_count(), 0);
    }

    #[test]
    fn test_global_concurrency_cap_blocks_then_unblocks() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            per_user_max_concurrency: 5,
            global_max_concurrency: 2,
            ..Default::default()
        });
        let now = Utc::now();
        let e1 = make_test_event(Uuid::new_v4(), Uuid::new_v4(), Uuid::new_v4(), 50);
        let e2 = make_test_event(Uuid::new_v4(), Uuid::new_v4(), Uuid::new_v4(), 50);
        let e3 = make_test_event(Uuid::new_v4(), Uuid::new_v4(), Uuid::new_v4(), 90);

        engine.enqueue(&e1, now).unwrap();
        engine.enqueue(&e2, now).unwrap();
        let s1 = engine.try_schedule_next(now).unwrap();
        let s2 = engine.try_schedule_next(now).unwrap();
        assert_eq!(engine.global_running_count(), 2);

        engine.enqueue(&e3, now).unwrap();
        assert!(
            engine.try_schedule_next(now).is_none(),
            "Global concurrency cap must block scheduling"
        );
        assert_eq!(engine.pending_tasks_count(), 1);

        engine.on_attempt_completed(&s1.payload.attempt_id, now);
        assert_eq!(engine.global_running_count(), 1);

        let s3 = engine.try_schedule_next(now).unwrap();
        assert_eq!(s3.payload.attempt_id, e3.payload.attempt_id);
        assert_eq!(engine.global_running_count(), 2);

        engine.on_attempt_completed(&s2.payload.attempt_id, now);
        engine.on_attempt_completed(&s3.payload.attempt_id, now);
        assert_eq!(engine.global_running_count(), 0);
    }

    #[test]
    fn test_pending_queue_limit_rejection() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            per_user_pending_limit: 2,
            ..Default::default()
        });
        let now = Utc::now();
        let user = Uuid::new_v4();

        let e1 = make_test_event(Uuid::new_v4(), Uuid::new_v4(), user, 50);
        let e2 = make_test_event(Uuid::new_v4(), Uuid::new_v4(), user, 50);
        let e3 = make_test_event(Uuid::new_v4(), Uuid::new_v4(), user, 50);

        assert_eq!(engine.enqueue(&e1, now), Ok(EnqueueResult::Enqueued));
        assert_eq!(engine.enqueue(&e2, now), Ok(EnqueueResult::Enqueued));
        assert_eq!(engine.enqueue(&e3, now), Err(SchedulerError::UserQueueFull));
        assert_eq!(engine.queue_full_rejections, 1);
        assert_eq!(engine.pending_tasks_count(), 2);
    }

    #[test]
    fn test_restore_on_publish_failure_preserves_task_and_allows_retry() {
        let mut engine = SchedulerEngine::new(SchedulerConfig {
            per_user_max_concurrency: 1,
            global_max_concurrency: 1,
            ..Default::default()
        });
        let now = Utc::now();
        let ev = make_test_event(Uuid::new_v4(), Uuid::new_v4(), Uuid::new_v4(), 70);
        engine.enqueue(&ev, now).unwrap();

        let (sched1, task) = engine.try_schedule_next_with_task(now).unwrap();
        assert_eq!(engine.global_running_count(), 1);
        assert_eq!(engine.total_scheduled, 1);

        engine.restore_on_publish_failure(task, now);
        assert_eq!(engine.global_running_count(), 0);
        assert_eq!(engine.total_scheduled, 0);
        assert_eq!(engine.pending_tasks_count(), 1);
        assert!(!engine.is_attempt_scheduled(&sched1.payload.attempt_id));

        let sched2 = engine.try_schedule_next(now).unwrap();
        assert_eq!(sched2.payload.attempt_id, ev.payload.attempt_id);
        assert_eq!(sched2.correlation_id, ev.correlation_id);
        assert_eq!(sched2.causation_id, Some(ev.event_id));
    }
}
