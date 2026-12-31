use std::collections::HashSet;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use chrono::Utc;
use forgerun_contracts::{EventEnvelope, ExecutionCompletedPayload, SubmissionCreatedEvent};
use forgerun_scheduler::metrics::{serve_metrics, EngineSnapshot};
use forgerun_scheduler::{
    EnqueueResult, OffsetWatermarkTracker, RedisQuotaSync, SchedulerConfig, SchedulerEngine,
    SchedulerError, SchedulerMetrics, TopicPartition,
};
use rdkafka::config::ClientConfig;
use rdkafka::consumer::{CommitMode, Consumer, StreamConsumer};
use rdkafka::message::Message;
use rdkafka::producer::{FutureProducer, FutureRecord, Producer};
use rdkafka::{Offset, TopicPartitionList};
use serde_json::json;
use tokio::signal;
use tracing::{error, info, warn};
use uuid::Uuid;

const SERVICE_NAME: &str = "forgerun-scheduler";

fn commit_watermark(
    consumer: &StreamConsumer,
    tp: &TopicPartition,
    highest_ready_offset: i64,
    mode: CommitMode,
) {
    let mut tpl = TopicPartitionList::new();
    // Kafka stores the next offset to fetch (highest processed offset + 1).
    if let Err(err) = tpl.add_partition_offset(
        &tp.topic,
        tp.partition,
        Offset::Offset(highest_ready_offset + 1),
    ) {
        warn!(
            service = SERVICE_NAME,
            event = "kafka_tpl_build_failed",
            topic = %tp.topic,
            partition = tp.partition,
            error = %err,
            "Failed to construct TopicPartitionList for watermark commit"
        );
        return;
    }
    if let Err(err) = consumer.commit(&tpl, mode) {
        warn!(
            service = SERVICE_NAME,
            event = "kafka_commit_failed",
            topic = %tp.topic,
            partition = tp.partition,
            offset = highest_ready_offset + 1,
            error = %err,
            "Failed to commit contiguous Kafka watermark"
        );
    }
}

async fn send_to_deadletter(
    producer: &FutureProducer,
    dlq_topic: &str,
    source_topic: &str,
    reason: &str,
    details: serde_json::Value,
) -> bool {
    let dlq_event = json!({
        "event_id": Uuid::new_v4(),
        "event_type": "deadletter.recorded",
        "schema_version": 1,
        "occurred_at": Utc::now(),
        "producer": SERVICE_NAME,
        "source_topic": source_topic,
        "reason": reason,
        "details": details,
    });
    let body = dlq_event.to_string();
    let key = Uuid::new_v4().to_string();
    let record = FutureRecord::to(dlq_topic).key(&key).payload(&body);
    match producer.send(record, Duration::from_secs(5)).await {
        Ok(_) => true,
        Err((err, _)) => {
            error!(
                service = SERVICE_NAME,
                event = "deadletter_publish_failed",
                source_topic = %source_topic,
                reason = %reason,
                error = %err,
                "Failed to publish message to dead-letter topic"
            );
            false
        }
    }
}

fn sync_backpressure_pause(
    consumer: &StreamConsumer,
    offsets: &OffsetWatermarkTracker,
    submission_topic: &str,
    paused: &mut HashSet<TopicPartition>,
) {
    let (to_pause, to_resume) = offsets.partitions_to_pause_and_resume(submission_topic, paused);

    if !to_pause.is_empty() {
        let mut tpl = TopicPartitionList::new();
        for tp in &to_pause {
            tpl.add_partition(&tp.topic, tp.partition);
        }
        match consumer.pause(&tpl) {
            Ok(()) => {
                for tp in to_pause {
                    warn!(
                        service = SERVICE_NAME,
                        event = "submission_partition_paused",
                        topic = %tp.topic,
                        partition = tp.partition,
                        pending_offsets = offsets.partition_pending_offsets_count(&tp),
                        max_pending_per_partition = offsets.max_pending_per_partition(),
                        "Paused backpressured submission.created partition while keeping execution.completed active"
                    );
                    paused.insert(tp);
                }
            }
            Err(err) => {
                warn!(
                    service = SERVICE_NAME,
                    event = "submission_partition_pause_failed",
                    error = %err,
                    "Failed to pause backpressured submission.created partitions"
                );
            }
        }
    }

    if !to_resume.is_empty() {
        let mut tpl = TopicPartitionList::new();
        for tp in &to_resume {
            tpl.add_partition(&tp.topic, tp.partition);
        }
        match consumer.resume(&tpl) {
            Ok(()) => {
                for tp in to_resume {
                    info!(
                        service = SERVICE_NAME,
                        event = "submission_partition_resumed",
                        topic = %tp.topic,
                        partition = tp.partition,
                        pending_offsets = offsets.partition_pending_offsets_count(&tp),
                        "Resumed submission.created partition after pending offsets drained"
                    );
                    paused.remove(&tp);
                }
            }
            Err(err) => {
                warn!(
                    service = SERVICE_NAME,
                    event = "submission_partition_resume_failed",
                    error = %err,
                    "Failed to resume submission.created partitions"
                );
            }
        }
    }
}

fn sync_metrics(
    engine: &SchedulerEngine,
    offsets: &OffsetWatermarkTracker,
    metrics: &SchedulerMetrics,
) {
    metrics.sync_engine_snapshot(EngineSnapshot {
        total_enqueued: engine.total_enqueued,
        total_scheduled: engine.total_scheduled,
        duplicates_suppressed: engine.duplicates_suppressed,
        queue_full_rejections: engine.queue_full_rejections,
        dedup_evictions: engine.dedup_evictions,
        queue_depth: engine.pending_tasks_count(),
        active_tenants: engine.active_tenants_count(),
        global_running: engine.global_running_count(),
    });
    metrics.set_pending_offsets(offsets.pending_offsets_count());
}

async fn flush_ready(
    engine: &mut SchedulerEngine,
    offsets: &mut OffsetWatermarkTracker,
    consumer: &StreamConsumer,
    producer: &FutureProducer,
    metrics: &SchedulerMetrics,
    output_topic: &str,
    now: chrono::DateTime<Utc>,
) -> (bool, Option<Uuid>) {
    let mut all_ok = true;
    let mut touched_user: Option<Uuid> = None;

    while let Some((scheduled_event, task)) = engine.try_schedule_next_with_task(now) {
        let attempt_id = scheduled_event.payload.attempt_id;
        let submission_id = scheduled_event.payload.submission_id;
        let correlation_id = scheduled_event.correlation_id;
        let user_id = scheduled_event.payload.user_id;
        let key = attempt_id.to_string();
        let payload_json = match serde_json::to_string(&scheduled_event) {
            Ok(s) => s,
            Err(err) => {
                error!(
                    service = SERVICE_NAME,
                    event = "schedule_serialization_failed",
                    correlation_id = %correlation_id,
                    submission_id = %submission_id,
                    attempt_id = %attempt_id,
                    error = %err,
                    "Failed to serialize ExecutionScheduledEvent; restoring task"
                );
                engine.restore_on_publish_failure(task, now);
                all_ok = false;
                break;
            }
        };

        let record = FutureRecord::to(output_topic)
            .key(&key)
            .payload(&payload_json);

        match producer.send(record, Duration::from_secs(5)).await {
            Ok(_) => {
                let wait_secs = (now - task.enqueued_at)
                    .to_std()
                    .map(|d| d.as_secs_f64())
                    .unwrap_or(0.0);
                metrics.observe_scheduling_latency_secs(wait_secs);
                touched_user = Some(user_id);

                // Only advance the submission.created watermark once execution.scheduled is durable.
                if let Some((tp, watermark)) = offsets.mark_attempt_ready(&attempt_id) {
                    commit_watermark(consumer, &tp, watermark, CommitMode::Async);
                }

                info!(
                    service = SERVICE_NAME,
                    event = "execution_scheduled",
                    correlation_id = %correlation_id,
                    submission_id = %submission_id,
                    attempt_id = %attempt_id,
                    priority = scheduled_event.payload.priority,
                    "Successfully scheduled execution attempt"
                );
            }
            Err((err, _)) => {
                metrics.publish_errors_total.fetch_add(1, Ordering::Relaxed);
                error!(
                    service = SERVICE_NAME,
                    event = "schedule_publish_failed",
                    correlation_id = %correlation_id,
                    submission_id = %submission_id,
                    attempt_id = %attempt_id,
                    error = %err,
                    "Failed to publish ExecutionScheduledEvent; restoring task and keeping offset pending"
                );
                engine.restore_on_publish_failure(task, now);
                all_ok = false;
                break;
            }
        }
    }

    (all_ok, touched_user)
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .json()
        .with_current_span(false)
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let config = SchedulerConfig::from_env().map_err(|msg| {
        error!(service = SERVICE_NAME, event = "config_invalid", error = %msg, "Invalid scheduler configuration");
        msg
    })?;

    info!(
        service = SERVICE_NAME,
        event = "scheduler_starting",
        brokers = %config.kafka_brokers,
        group_id = %config.group_id,
        input_topic = %config.topic_submission_created,
        completed_topic = %config.topic_execution_completed,
        output_topic = %config.topic_execution_scheduled,
        dlq_topic = %config.topic_deadletter,
        metrics_addr = %config.metrics_addr,
        per_user_max_concurrency = config.per_user_max_concurrency,
        global_max_concurrency = config.global_max_concurrency,
        per_user_pending_limit = config.per_user_pending_limit,
        max_dedup_entries = config.max_dedup_entries,
        "Starting ForgeRun Scheduler service"
    );

    let metrics = Arc::new(SchedulerMetrics::new());
    let metrics_task = tokio::spawn(serve_metrics(
        config.metrics_addr.clone(),
        Arc::clone(&metrics),
    ));

    let redis_sync = RedisQuotaSync::start(config.redis_url.clone(), Arc::clone(&metrics));

    let consumer: StreamConsumer = ClientConfig::new()
        .set("bootstrap.servers", &config.kafka_brokers)
        .set("group.id", &config.group_id)
        .set("enable.auto.commit", "false")
        .set("auto.offset.reset", "earliest")
        .create()?;

    consumer.subscribe(&[
        &config.topic_submission_created,
        &config.topic_execution_completed,
    ])?;

    let producer: FutureProducer = ClientConfig::new()
        .set("bootstrap.servers", &config.kafka_brokers)
        .set("message.timeout.ms", "5000")
        .set("enable.idempotence", "true")
        .create()?;

    let mut engine = SchedulerEngine::new(config.clone());
    let mut offsets = OffsetWatermarkTracker::new();
    let mut paused_partitions: HashSet<TopicPartition> = HashSet::new();
    let mut retry_tick = tokio::time::interval(Duration::from_secs(1));
    retry_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    info!(
        service = SERVICE_NAME,
        event = "scheduler_ready",
        "Scheduler subscribed and waiting for events"
    );

    let shutdown = async {
        let ctrl_c = async {
            let _ = signal::ctrl_c().await;
        };
        #[cfg(unix)]
        let terminate = async {
            match signal::unix::signal(signal::unix::SignalKind::terminate()) {
                Ok(mut sig) => {
                    sig.recv().await;
                }
                Err(_) => std::future::pending::<()>().await,
            }
        };
        #[cfg(not(unix))]
        let terminate = std::future::pending::<()>();

        tokio::select! {
            _ = ctrl_c => {},
            _ = terminate => {},
        }
    };
    tokio::pin!(shutdown);

    loop {
        tokio::select! {
            _ = &mut shutdown => {
                info!(service = SERVICE_NAME, event = "scheduler_shutdown_signal", "Received shutdown signal, flushing producer and committing ready watermarks");
                break;
            }
            _ = retry_tick.tick(), if engine.pending_tasks_count() > 0 || !paused_partitions.is_empty() || offsets.is_backpressured() => {
                if engine.pending_tasks_count() > 0 {
                    let (_, touched_user) = flush_ready(
                        &mut engine,
                        &mut offsets,
                        &consumer,
                        &producer,
                        &metrics,
                        &config.topic_execution_scheduled,
                        Utc::now(),
                    )
                    .await;
                    if let Some(uid) = touched_user {
                        redis_sync.sync_user_state(
                            uid,
                            config.per_user_max_concurrency,
                            engine.user_running_count(&uid),
                            engine.pending_tasks_count(),
                        );
                    }
                }
                sync_backpressure_pause(
                    &consumer,
                    &offsets,
                    &config.topic_submission_created,
                    &mut paused_partitions,
                );
                sync_metrics(&engine, &offsets, &metrics);
            }
            recv_res = consumer.recv() => {
                let msg = match recv_res {
                    Ok(m) => m,
                    Err(err) => {
                        error!(service = SERVICE_NAME, event = "kafka_recv_error", error = %err, "Kafka consumer receive error");
                        tokio::time::sleep(Duration::from_millis(500)).await;
                        continue;
                    }
                };

                let tp = TopicPartition::new(msg.topic(), msg.partition());
                let offset = msg.offset();
                offsets.record_pending(tp.clone(), offset);

                let payload = match msg.payload() {
                    Some(bytes) => bytes,
                    None => {
                        warn!(service = SERVICE_NAME, event = "kafka_empty_payload", topic = %tp.topic, partition = tp.partition, offset = offset, "Marking empty Kafka payload ready behind partition watermark");
                        if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                            commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                        }
                        continue;
                    }
                };

                let now = Utc::now();
                let mut touched_user: Option<Uuid> = None;

                if tp.topic == config.topic_submission_created {
                    match serde_json::from_slice::<SubmissionCreatedEvent>(payload) {
                        Ok(event) => {
                            let attempt_id = event.payload.attempt_id;
                            let submission_id = event.payload.submission_id;
                            let correlation_id = event.correlation_id;
                            let user_id = event.payload.user_id;
                            match engine.enqueue(&event, now) {
                                Ok(EnqueueResult::Enqueued) => {
                                    // Keep this offset Pending until execution.scheduled is acknowledged by Kafka.
                                    offsets.record_attempt_pending(attempt_id, tp.clone(), offset);
                                    touched_user = Some(user_id);
                                    info!(
                                        service = SERVICE_NAME,
                                        event = "submission_enqueued",
                                        correlation_id = %correlation_id,
                                        submission_id = %submission_id,
                                        attempt_id = %attempt_id,
                                        "Enqueued submission attempt"
                                    );
                                }
                                Ok(EnqueueResult::DuplicateSuppressed) => {
                                    if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                                        commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                                    }
                                    info!(
                                        service = SERVICE_NAME,
                                        event = "duplicate_suppressed",
                                        correlation_id = %correlation_id,
                                        submission_id = %submission_id,
                                        attempt_id = %attempt_id,
                                        "Suppressed duplicate scheduling attempt"
                                    );
                                }
                                Err(err) => {
                                    let reason = match err {
                                        SchedulerError::UserQueueFull => "USER_QUEUE_FULL",
                                        SchedulerError::GlobalQueueFull => "GLOBAL_QUEUE_FULL",
                                    };
                                    warn!(
                                        service = SERVICE_NAME,
                                        event = "enqueue_rejected",
                                        reason = reason,
                                        correlation_id = %correlation_id,
                                        submission_id = %submission_id,
                                        attempt_id = %attempt_id,
                                        error = %err,
                                        "Publishing rejected submission to dead-letter topic"
                                    );
                                    let dlq_ok = send_to_deadletter(
                                        &producer,
                                        &config.topic_deadletter,
                                        &tp.topic,
                                        reason,
                                        json!({
                                            "rejection_type": "submission.rejected",
                                            "correlation_id": correlation_id,
                                            "submission_id": submission_id,
                                            "attempt_id": attempt_id,
                                            "user_id": user_id,
                                            "error": err.to_string(),
                                        }),
                                    )
                                    .await;
                                    if dlq_ok {
                                        if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                                            commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                                        }
                                    }
                                }
                            }
                        }
                        Err(err) => {
                            error!(
                                service = SERVICE_NAME,
                                event = "submission_deserialization_failed",
                                error = %err,
                                "Routing malformed SubmissionCreatedEvent to dead-letter topic"
                            );
                            let dlq_ok = send_to_deadletter(
                                &producer,
                                &config.topic_deadletter,
                                &tp.topic,
                                "DESERIALIZATION_FAILED",
                                json!({
                                    "error": err.to_string(),
                                    "raw_payload_utf8": String::from_utf8_lossy(payload),
                                }),
                            )
                            .await;
                            if dlq_ok {
                                if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                                    commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                                }
                            }
                        }
                    }
                } else if tp.topic == config.topic_execution_completed {
                    match serde_json::from_slice::<EventEnvelope<ExecutionCompletedPayload>>(payload) {
                        Ok(event) => {
                            let attempt_id = event.payload.attempt_id;
                            let submission_id = event.payload.submission_id;
                            let correlation_id = event.correlation_id;
                            touched_user = engine.on_attempt_completed(&attempt_id, now);
                            if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                                commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                            }
                            info!(
                                service = SERVICE_NAME,
                                event = "execution_slot_released",
                                correlation_id = %correlation_id,
                                submission_id = %submission_id,
                                attempt_id = %attempt_id,
                                "Freed concurrency slot on execution completion"
                            );
                        }
                        Err(err) => {
                            error!(
                                service = SERVICE_NAME,
                                event = "completion_deserialization_failed",
                                error = %err,
                                "Routing malformed ExecutionCompletedEvent to dead-letter topic"
                            );
                            let dlq_ok = send_to_deadletter(
                                &producer,
                                &config.topic_deadletter,
                                &tp.topic,
                                "DESERIALIZATION_FAILED",
                                json!({
                                    "error": err.to_string(),
                                    "raw_payload_utf8": String::from_utf8_lossy(payload),
                                }),
                            )
                            .await;
                            if dlq_ok {
                                if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                                    commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                                }
                            }
                        }
                    }
                } else if let Some(watermark) = offsets.mark_ready(&tp, offset) {
                    commit_watermark(&consumer, &tp, watermark, CommitMode::Async);
                }

                let (flush_ok, flush_user) = flush_ready(
                    &mut engine,
                    &mut offsets,
                    &consumer,
                    &producer,
                    &metrics,
                    &config.topic_execution_scheduled,
                    now,
                )
                .await;
                if flush_user.is_some() {
                    touched_user = flush_user;
                }

                sync_backpressure_pause(
                    &consumer,
                    &offsets,
                    &config.topic_submission_created,
                    &mut paused_partitions,
                );
                sync_metrics(&engine, &offsets, &metrics);

                if let Some(uid) = touched_user {
                    redis_sync.sync_user_state(
                        uid,
                        config.per_user_max_concurrency,
                        engine.user_running_count(&uid),
                        engine.pending_tasks_count(),
                    );
                } else {
                    redis_sync.sync_queue_depth(engine.pending_tasks_count());
                }

                if !flush_ok {
                    tokio::time::sleep(Duration::from_millis(500)).await;
                }
            }
        }
    }

    if let Err(err) = producer.flush(Duration::from_secs(5)) {
        warn!(
            service = SERVICE_NAME,
            event = "kafka_producer_flush_failed",
            error = %err,
            "Kafka producer flush did not complete cleanly on shutdown"
        );
    }
    for (tp, watermark) in offsets.drain_all_ready() {
        commit_watermark(&consumer, &tp, watermark, CommitMode::Sync);
    }

    redis_sync.shutdown();
    metrics_task.abort();
    info!(
        service = SERVICE_NAME,
        event = "scheduler_stopped",
        "ForgeRun Scheduler shutdown complete"
    );
    Ok(())
}
