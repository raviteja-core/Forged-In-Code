# Scheduler Crash Recovery

## Alerts Covered
- `ForgeRunSchedulerDown` (`critical` — `up{job="forgerun-scheduler"} == 0` for 1m)
- `ForgeRunSchedulerPublishErrors` (`critical` — `rate(forgerun_scheduler_publish_errors_total[5m]) > 0` for 2m)
- `ForgeRunSchedulerDedupEvictions` (`warning` — `rate(forgerun_scheduler_dedup_evictions_total[5m]) > 1` for 5m)

## Impact
New submissions written to PostgreSQL and published by the outbox publisher accumulate in `forge.submission.created.v1` and are not dispatched to `forge.execution.scheduled.v1`. Existing in-flight runner jobs continue and emit `forge.execution.completed.v1` safely.

## Architecture Safety Note
ForgeRun uses **at-least-once delivery with idempotent downstream handling**. When the scheduler restarts:
- It resumes from committed offsets in consumer group `forgerun-scheduler`.
- Duplicate `execution.scheduled` events re-emitted after an unclean crash are safely skipped by the execution controller terminal-state guard and result collector uniqueness constraint (`uq_test_result_attempt_index`).
- Redis hot-state sync errors degrade safely to local scheduler state (`forgerun_scheduler_redis_errors_total`).

## Triage Commands
```bash
# 1. Check scheduler health endpoint and metrics
curl -i http://localhost:9100/healthz
curl -s http://localhost:9100/metrics | grep '^forgerun_scheduler_'

# 2. Check Kubernetes pod status, restarts, and crash reason
kubectl -n forge-control get pods -l app=forgerun-scheduler -o wide
kubectl -n forge-control describe pods -l app=forgerun-scheduler | tail -n 50
kubectl -n forge-control logs -l app=forgerun-scheduler --previous --tail=200
kubectl -n forge-control logs -l app=forgerun-scheduler --tail=100

# 3. Check Redpanda consumer group lag for scheduler
docker exec forgerun-redpanda rpk group describe forgerun-scheduler
# Or in Kubernetes:
# kubectl -n forge-data exec -it redpanda-0 -- rpk group describe forgerun-scheduler

# 4. Inspect dead-letter topic for poison messages
docker exec forgerun-redpanda rpk topic consume forge.deadletter.v1 --num 10 --offset end
```

## Root-Cause Checklist
- [ ] **OOMKilled / crash loop:** Inspect exit code `137` in pod status; verify `SCHEDULER_MAX_DEDUP_ENTRIES` (default `100000`) fits container memory limit.
- [ ] **Kafka broker unreachable or auth failure:** `forgerun_scheduler_publish_errors_total` rising; verify `KAFKA_BROKERS` connectivity and `redpanda_cluster_unavailable_partitions`.
- [ ] **Invalid environment configuration:** Startup fails fast on invalid `SCHEDULER_*` values (e.g., `0` for concurrency, pending limit, aging interval, or dedup entries).
- [ ] **Metrics port conflict / bind failure:** Check logs for `metrics_server_bind_failed` on `SCHEDULER_METRICS_ADDR` (default `0.0.0.0:9100`).
- [ ] **Dedup cache thrashing:** Sustained `forgerun_scheduler_dedup_evictions_total` increases mean the bounded cache is smaller than active replay window.

## Mitigation & Recovery
1. **If scheduler is crash-looping after a deploy:**
   - Roll back immediately per [deployment-rollback.md](deployment-rollback.md).
2. **If Kafka publish errors are active:**
   - Stabilize Redpanda first via [kafka-lag-and-dlq.md](kafka-lag-and-dlq.md).
   - Confirm `redpanda_cluster_unavailable_partitions == 0` before restarting scheduler pods.
3. **If dedup cache evictions are elevated:**
   - Increase `SCHEDULER_MAX_DEDUP_ENTRIES` alongside container memory limits (never lower below expected burst volume).
4. **Controlled restart:**
   ```bash
   kubectl -n forge-control rollout restart deployment/forgerun-scheduler
   kubectl -n forge-control rollout status deployment/forgerun-scheduler --timeout=120s
   ```
5. **Reconcile any attempts left behind during extended downtime:**
   - Follow [stale-attempts-reconciliation.md](stale-attempts-reconciliation.md).

## Verification
- `up{job="forgerun-scheduler"} == 1` and `/healthz` returns `{"status":"ok","service":"forgerun-scheduler"}`.
- `forgerun_scheduler_publish_errors_total` rate returns to `0`.
- `rpk group describe forgerun-scheduler` shows lag shrinking to `0`.
- `forgerun_scheduler_duplicates_suppressed_total` may briefly bump during replay — confirm execution controller skips already-terminal attempts cleanly.

## Escalation Criteria
- Scheduler fails to stay healthy for > 5 minutes after restart or rollback.
- Consumer group offsets fail to advance or corrupted state prevents startup across partitions.

## Post-Incident Actions
- Verify whether partition reassignment or resource limit adjustments are needed.
- Add regression test coverage in `services/scheduler/` if a panic/edge case caused the crash.
- Audit `forge.deadletter.v1` messages emitted during the outage window.
