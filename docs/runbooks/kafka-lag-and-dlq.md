# Kafka (Redpanda) Lag, Outbox Backlog & DLQ

## Alerts Covered
- `ForgeRunRedpandaDown` (`critical` — `up{job="redpanda"} == 0` for 1m)
- `ForgeRunRedpandaUnavailablePartitions` (`critical` — `redpanda_cluster_unavailable_partitions > 0` for 1m)
- `ForgeRunRedpandaUnderReplicatedReplicas` (`warning` — `redpanda_kafka_under_replicated_replicas > 0` for 5m)
- `ForgeRunRedpandaDiskSpaceAlert` (`critical` — `redpanda_storage_disk_free_space_alert > 0` for 2m)
- `ForgeRunRedpandaDiskFreeLow` (`warning` — free disk ratio `< 15%` for 5m)
- `ForgeRunRedpandaProduceLatencyP99High` (`warning` — produce p99 > 250ms for 5m)
- `ForgeRunOutboxPendingBacklog` (`warning` — `forgerun_outbox_pending_rows > 100` for 5m)
- `ForgeRunOutboxPublishErrors` (`critical` — `rate(forgerun_outbox_publish_errors_total[5m]) > 0` for 2m)

## Impact
Event propagation stalls between PostgreSQL (`outbox_events`), the Rust scheduler (`forge.submission.created.v1`), the execution controller (`forge.execution.scheduled.v1`), and completion feedback (`forge.execution.completed.v1`). Disk exhaustion halts all broker writes.

## Triage Commands
```bash
# 1. Redpanda cluster health and public metrics
docker exec forgerun-redpanda rpk cluster health
curl -s http://localhost:9644/public_metrics | grep -E '^redpanda_(cluster_(brokers|topics|partitions|unavailable_partitions)|kafka_under_replicated_replicas|storage_disk_free_space_alert|storage_disk_free_bytes|storage_disk_total_bytes)'

# 2. Check consumer group lag for both core groups
docker exec forgerun-redpanda rpk group describe forgerun-scheduler
docker exec forgerun-redpanda rpk group describe forgerun-execution-controller

# 3. Inspect topics and dead-letter queue volume
docker exec forgerun-redpanda rpk topic list
docker exec forgerun-redpanda rpk topic describe forge.deadletter.v1 -p
docker exec forgerun-redpanda rpk topic consume forge.deadletter.v1 --num 20 --offset start

# 4. Inspect PostgreSQL outbox backlog age
psql "$DATABASE_URL" -c "
  SELECT
    count(*) AS pending_rows,
    min(created_at) AS oldest_event,
    now() - min(created_at) AS max_age
  FROM outbox_events
  WHERE published_at IS NULL;
"

# 5. Check outbox publisher metrics
curl -s http://localhost:9101/metrics | grep '^forgerun_outbox_'
```

## Root-Cause Checklist
- [ ] **Broker down or network split:** `up{job="redpanda"} == 0` or `redpanda_cluster_unavailable_partitions > 0`.
- [ ] **Broker disk pressure:** `redpanda_storage_disk_free_space_alert` is `1` (Low Space) or `2` (Degraded).
- [ ] **Outbox publisher stopped or throttled:** Pending rows growing while Redpanda itself is healthy and accepting produces.
- [ ] **Consumer stalled or crash-looping:** High lag on `forgerun-scheduler` or `forgerun-execution-controller` while high watermarks (`redpanda_kafka_max_offset`) advance.
- [ ] **Schema/poison messages reaching DLQ:** Unparseable envelopes or contract mismatches sent to `forge.deadletter.v1`.
- [ ] **Produce latency spike:** High CPU busy ratio (`redpanda_cpu_busy_seconds_total`), memory pressure (`redpanda_memory_free_memory`), or Raft recovery (`redpanda_raft_recovery_offsets_pending`).

## Mitigation
1. **Low disk space on Redpanda:**
   - Expand persistent volume capacity immediately.
   - Temporarily lower topic retention on high-volume non-DLQ topics if disk is critical (coordinate with lead before shortening retention below replay SLA):
     ```bash
     docker exec forgerun-redpanda rpk topic alter-config forge.execution.scheduled.v1 --set retention.ms=86400000
     ```
2. **Unavailable or under-replicated partitions:**
   - Inspect unhealthy broker pods/containers (`kubectl -n forge-data get pods -l app=redpanda`), restore broker node, and confirm `rpk cluster health` reports `Healthy: true`.
3. **Outbox backlog growing while Redpanda is healthy:**
   - Verify outbox publisher logs and DB lock wait contention (`pg_stat_activity`).
   - Outbox publisher uses `FOR UPDATE SKIP LOCKED`, so scaling replicas horizontally is safe:
     ```bash
     kubectl -n forge-control scale deployment/forgerun-outbox-publisher --replicas=2
     ```
4. **Handling `forge.deadletter.v1` messages:**
   - Never blindly replay DLQ payloads. First inspect JSON envelope, `event_type`, `schema_version`, and error reason.
   - Fix producer bug or schema mismatch before selectively re-publishing valid payloads to their original topic (downstream consumers are idempotent).

## Verification
- `redpanda_cluster_unavailable_partitions == 0` and `redpanda_kafka_under_replicated_replicas == 0`.
- `redpanda_storage_disk_free_space_alert == 0` and free ratio `> 20%`.
- `forgerun_outbox_pending_rows` drains below `100` (near `0` at steady state).
- `rpk group describe` lag stabilizes near `0` for `forgerun-scheduler` and `forgerun-execution-controller`.

## Escalation Criteria
- Unavailable partitions persist for > 5 minutes.
- Disk free ratio drops below `5%` or broker enters read-only/degraded mode (`alert == 2`).
- Sustained DLQ growth (`forge.deadletter.v1` offset advancing continuously).

## Post-Incident Actions
- Archive and triage inspected DLQ payloads with root-cause owner.
- Review retention sizing and disk alert thresholds against peak daily event bytes (`redpanda_kafka_request_bytes_total`).
- Confirm Grafana dashboard `ForgeRun Kafka (Redpanda) & Outbox` shows clean throughput/latency recovery.
