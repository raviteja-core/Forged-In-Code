use std::collections::{BTreeMap, HashMap, HashSet};

use uuid::Uuid;

/// Default maximum tracked offsets per partition before backpressure engages.
/// Prevents unbounded heap growth during prolonged downstream/DLQ outages.
pub const DEFAULT_MAX_PENDING_OFFSETS_PER_PARTITION: usize = 10_000;

#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct TopicPartition {
    pub topic: String,
    pub partition: i32,
}

impl TopicPartition {
    pub fn new(topic: impl Into<String>, partition: i32) -> Self {
        Self {
            topic: topic.into(),
            partition,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OffsetState {
    Pending,
    ReadyToCommit,
}

/// Tracks per-(topic, partition) Kafka offsets and advances commit watermarks ONLY across
/// contiguous `ReadyToCommit` prefixes, preventing offset skipping over pending/unscheduled work.
#[derive(Debug)]
pub struct OffsetWatermarkTracker {
    partitions: HashMap<TopicPartition, BTreeMap<i64, OffsetState>>,
    attempt_origins: HashMap<Uuid, (TopicPartition, i64)>,
    max_pending_per_partition: usize,
}

impl Default for OffsetWatermarkTracker {
    fn default() -> Self {
        Self {
            partitions: HashMap::new(),
            attempt_origins: HashMap::new(),
            max_pending_per_partition: DEFAULT_MAX_PENDING_OFFSETS_PER_PARTITION,
        }
    }
}

impl OffsetWatermarkTracker {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn with_max_pending_per_partition(max_pending_per_partition: usize) -> Self {
        Self {
            partitions: HashMap::new(),
            attempt_origins: HashMap::new(),
            max_pending_per_partition: max_pending_per_partition.max(1),
        }
    }

    pub fn max_pending_per_partition(&self) -> usize {
        self.max_pending_per_partition
    }

    pub fn record_pending(&mut self, tp: TopicPartition, offset: i64) {
        self.partitions
            .entry(tp)
            .or_default()
            .entry(offset)
            .or_insert(OffsetState::Pending);
    }

    pub fn record_attempt_pending(&mut self, attempt_id: Uuid, tp: TopicPartition, offset: i64) {
        self.record_pending(tp.clone(), offset);
        self.attempt_origins.insert(attempt_id, (tp, offset));
    }

    /// Marks an offset ready and returns the highest contiguous ready offset if the watermark advanced.
    pub fn mark_ready(&mut self, tp: &TopicPartition, offset: i64) -> Option<i64> {
        let map = self.partitions.entry(tp.clone()).or_default();
        map.insert(offset, OffsetState::ReadyToCommit);
        let highest = Self::drain_contiguous_prefix(map);
        if map.is_empty() {
            self.partitions.remove(tp);
        }
        highest
    }

    /// Marks the Kafka origin offset for `attempt_id` ready after durable downstream publish.
    pub fn mark_attempt_ready(&mut self, attempt_id: &Uuid) -> Option<(TopicPartition, i64)> {
        let (tp, offset) = self.attempt_origins.remove(attempt_id)?;
        let committed = self.mark_ready(&tp, offset)?;
        Some((tp, committed))
    }

    /// Drains all contiguous ready watermarks across all partitions (used on graceful shutdown).
    pub fn drain_all_ready(&mut self) -> Vec<(TopicPartition, i64)> {
        let mut ready = Vec::new();
        for (tp, map) in &mut self.partitions {
            if let Some(offset) = Self::drain_contiguous_prefix(map) {
                ready.push((tp.clone(), offset));
            }
        }
        self.partitions.retain(|_, map| !map.is_empty());
        ready
    }

    pub fn has_pending(&self, tp: &TopicPartition) -> bool {
        self.partitions
            .get(tp)
            .is_some_and(|m| m.values().any(|s| *s == OffsetState::Pending))
    }

    pub fn pending_attempts_count(&self) -> usize {
        self.attempt_origins.len()
    }

    /// Total number of tracked offsets (both pending and blocked behind an earlier pending offset)
    /// across all partitions. Exposed as `forgerun_scheduler_pending_offsets`.
    pub fn pending_offsets_count(&self) -> usize {
        self.partitions.values().map(BTreeMap::len).sum()
    }

    pub fn partition_pending_offsets_count(&self, tp: &TopicPartition) -> usize {
        self.partitions.get(tp).map_or(0, BTreeMap::len)
    }

    /// Returns true if any partition has reached `max_pending_per_partition`, signaling the
    /// consumer loop to pause polling and apply backpressure instead of growing unboundedly.
    pub fn is_backpressured(&self) -> bool {
        self.partitions
            .values()
            .any(|m| m.len() >= self.max_pending_per_partition)
    }

    pub fn is_partition_backpressured(&self, tp: &TopicPartition) -> bool {
        self.partitions
            .get(tp)
            .is_some_and(|m| m.len() >= self.max_pending_per_partition)
    }

    /// Computes which partitions on `submission_topic` should be paused or resumed.
    ///
    /// Strictly scopes backpressure pauses to `submission_topic` so control/completion topics
    /// (such as `forge.execution.completed.v1`) continue draining and releasing quota slots,
    /// preventing deadlock during prolonged backpressure.
    pub fn partitions_to_pause_and_resume(
        &self,
        submission_topic: &str,
        currently_paused: &HashSet<TopicPartition>,
    ) -> (Vec<TopicPartition>, Vec<TopicPartition>) {
        let mut to_pause: Vec<TopicPartition> = self
            .partitions
            .iter()
            .filter(|(tp, map)| {
                tp.topic == submission_topic
                    && map.len() >= self.max_pending_per_partition
                    && !currently_paused.contains(*tp)
            })
            .map(|(tp, _)| tp.clone())
            .collect();
        to_pause.sort();

        let mut to_resume: Vec<TopicPartition> = currently_paused
            .iter()
            .filter(|tp| self.partition_pending_offsets_count(tp) < self.max_pending_per_partition)
            .cloned()
            .collect();
        to_resume.sort();

        (to_pause, to_resume)
    }

    fn drain_contiguous_prefix(map: &mut BTreeMap<i64, OffsetState>) -> Option<i64> {
        let mut highest: Option<i64> = None;
        while let Some((&offset, &state)) = map.first_key_value() {
            if state != OffsetState::ReadyToCommit {
                break;
            }
            map.pop_first();
            highest = Some(offset);
        }
        highest
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_out_of_order_completion_holds_watermark_until_gap_filled() {
        let mut tracker = OffsetWatermarkTracker::new();
        let tp = TopicPartition::new("forge.submission.created.v1", 0);

        tracker.record_pending(tp.clone(), 10);
        tracker.record_pending(tp.clone(), 11);
        tracker.record_pending(tp.clone(), 12);

        // 11 and 12 finish first; watermark MUST NOT advance past pending 10.
        assert_eq!(tracker.mark_ready(&tp, 11), None);
        assert_eq!(tracker.mark_ready(&tp, 12), None);
        assert!(tracker.has_pending(&tp));

        // Once 10 finishes, contiguous prefix 10..=12 commits at 12.
        assert_eq!(tracker.mark_ready(&tp, 10), Some(12));
        assert!(!tracker.has_pending(&tp));
    }

    #[test]
    fn test_failed_earlier_offset_blocks_empty_payload_and_duplicate_behind_it() {
        let mut tracker = OffsetWatermarkTracker::new();
        let tp = TopicPartition::new("forge.submission.created.v1", 1);

        // Offset 5 failed to publish (remains Pending).
        tracker.record_pending(tp.clone(), 5);
        // Offset 6 is empty payload (ReadyToCommit).
        tracker.record_pending(tp.clone(), 6);
        assert_eq!(tracker.mark_ready(&tp, 6), None);
        // Offset 7 is duplicate suppressed (ReadyToCommit).
        tracker.record_pending(tp.clone(), 7);
        assert_eq!(tracker.mark_ready(&tp, 7), None);

        // Offset 5 finally recovers -> commits 7.
        assert_eq!(tracker.mark_ready(&tp, 5), Some(7));
    }

    #[test]
    fn test_quota_parked_attempt_keeps_offset_uncommitted_until_scheduled() {
        let mut tracker = OffsetWatermarkTracker::new();
        let tp_sub = TopicPartition::new("forge.submission.created.v1", 0);
        let tp_done = TopicPartition::new("forge.execution.completed.v1", 0);
        let a_parked = Uuid::new_v4();
        let a_later = Uuid::new_v4();

        tracker.record_attempt_pending(a_parked, tp_sub.clone(), 20);
        tracker.record_attempt_pending(a_later, tp_sub.clone(), 21);

        // Even if a_later publishes first, offset 20 stays uncommitted.
        assert_eq!(tracker.mark_attempt_ready(&a_later), None);

        // Completed topic has an independent watermark and advances without deadlock.
        tracker.record_pending(tp_done.clone(), 99);
        assert_eq!(tracker.mark_ready(&tp_done, 99), Some(99));

        // Parked attempt is durably sent -> commits both 20 and 21 at watermark 21.
        assert_eq!(tracker.mark_attempt_ready(&a_parked), Some((tp_sub, 21)));
        assert_eq!(tracker.pending_attempts_count(), 0);
        assert_eq!(tracker.pending_offsets_count(), 0);
        assert!(!tracker.is_backpressured());
    }

    #[test]
    fn test_bounded_growth_guard_reports_backpressure_and_recovers() {
        let mut tracker = OffsetWatermarkTracker::with_max_pending_per_partition(3);
        let tp0 = TopicPartition::new("forge.submission.created.v1", 0);
        let tp1 = TopicPartition::new("forge.submission.created.v1", 1);

        assert_eq!(tracker.max_pending_per_partition(), 3);
        assert_eq!(tracker.pending_offsets_count(), 0);
        assert!(!tracker.is_backpressured());

        // Prolonged DLQ failure holds offset 10 pending while 11 and 12 complete behind it.
        tracker.record_pending(tp0.clone(), 10);
        tracker.record_pending(tp0.clone(), 11);
        assert_eq!(tracker.mark_ready(&tp0, 11), None);
        assert_eq!(tracker.pending_offsets_count(), 2);
        assert!(!tracker.is_backpressured());

        tracker.record_pending(tp0.clone(), 12);
        assert_eq!(tracker.mark_ready(&tp0, 12), None);
        assert_eq!(tracker.partition_pending_offsets_count(&tp0), 3);
        assert_eq!(tracker.pending_offsets_count(), 3);
        assert!(tracker.is_partition_backpressured(&tp0));
        assert!(!tracker.is_partition_backpressured(&tp1));
        assert!(tracker.is_backpressured());

        // Other partition tracking still works and contributes to global gauge.
        tracker.record_pending(tp1.clone(), 0);
        assert_eq!(tracker.pending_offsets_count(), 4);

        // Once the blocked offset succeeds, the contiguous prefix drains and backpressure clears.
        assert_eq!(tracker.mark_ready(&tp0, 10), Some(12));
        assert!(!tracker.is_partition_backpressured(&tp0));
        assert!(!tracker.is_backpressured());
        assert_eq!(tracker.pending_offsets_count(), 1);

        assert_eq!(tracker.mark_ready(&tp1, 0), Some(0));
        assert_eq!(tracker.pending_offsets_count(), 0);
    }

    #[test]
    fn test_zero_max_pending_clamps_to_one() {
        let mut tracker = OffsetWatermarkTracker::with_max_pending_per_partition(0);
        assert_eq!(tracker.max_pending_per_partition(), 1);
        let tp = TopicPartition::new("forge.submission.created.v1", 0);
        tracker.record_pending(tp, 1);
        assert!(tracker.is_backpressured());
    }

    #[test]
    fn test_backpressure_pauses_only_submission_topic_never_completed_topic() {
        let sub_topic = "forge.submission.created.v1";
        let done_topic = "forge.execution.completed.v1";
        let tp_sub0 = TopicPartition::new(sub_topic, 0);
        let tp_sub1 = TopicPartition::new(sub_topic, 1);
        let tp_done0 = TopicPartition::new(done_topic, 0);

        let mut tracker = OffsetWatermarkTracker::with_max_pending_per_partition(2);
        let mut paused = HashSet::new();

        // Fill both sub0 and done0 beyond threshold; leave sub1 below threshold.
        tracker.record_pending(tp_sub0.clone(), 0);
        tracker.record_pending(tp_sub0.clone(), 1);
        tracker.record_pending(tp_sub1.clone(), 0);
        tracker.record_pending(tp_done0.clone(), 10);
        tracker.record_pending(tp_done0.clone(), 11);

        let (to_pause, to_resume) = tracker.partitions_to_pause_and_resume(sub_topic, &paused);
        assert_eq!(to_pause, vec![tp_sub0.clone()]);
        assert!(to_resume.is_empty());
        assert!(
            !to_pause.contains(&tp_done0),
            "execution.completed topic must never be paused by backpressure"
        );

        paused.extend(to_pause);

        // Calling again produces no redundant pause.
        let (to_pause_2, to_resume_2) = tracker.partitions_to_pause_and_resume(sub_topic, &paused);
        assert!(to_pause_2.is_empty());
        assert!(to_resume_2.is_empty());

        // Draining sub0 triggers resume of sub0 only.
        assert_eq!(tracker.mark_ready(&tp_sub0, 0), Some(0));
        let (to_pause_3, to_resume_3) = tracker.partitions_to_pause_and_resume(sub_topic, &paused);
        assert!(to_pause_3.is_empty());
        assert_eq!(to_resume_3, vec![tp_sub0.clone()]);
        for tp in to_resume_3 {
            paused.remove(&tp);
        }
        assert!(paused.is_empty());
    }
}
