use std::collections::{BTreeMap, HashMap};

use uuid::Uuid;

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
#[derive(Debug, Default)]
pub struct OffsetWatermarkTracker {
    partitions: HashMap<TopicPartition, BTreeMap<i64, OffsetState>>,
    attempt_origins: HashMap<Uuid, (TopicPartition, i64)>,
}

impl OffsetWatermarkTracker {
    pub fn new() -> Self {
        Self::default()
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
        Self::drain_contiguous_prefix(map)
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
    }
}
