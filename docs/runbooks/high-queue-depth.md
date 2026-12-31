# High Queue Depth & Latency

## Alerts Covered
- `ForgeRunSchedulerHighQueueDepth` (`warning` — `forgerun_scheduler_queue_depth > 500` for 5m)
- `ForgeRunSchedulerCriticalQueueDepth` (`critical` — `forgerun_scheduler_queue_depth > 2000` for 2m)
- `ForgeRunSchedulerQueueFullRejections` (`warning` — `increase(forgerun_scheduler_queue_full_total[5m]) > 0`)
- `ForgeRunSchedulerHighLatencyP95` (`warning` — p95 scheduling latency > 100ms for 5m)
- `ForgeRunApiHighLatencyP95` (`warning` — p95 API HTTP latency > 500ms for 5m)

## Impact
Submissions remain in `QUEUED` or `SCHEDULED` state longer than SLA; individual tenants hitting `SCHEDULER_PER_USER_PENDING_LIMIT` (default `100`) experience enqueue rejections.

## Triage Commands
```bash
# 1. Inspect live scheduler metrics
curl -s http://localhost:9100/metrics | grep -E '^forgerun_scheduler_(queue_depth|active_tenants|global_running|queue_full_total|enqueued_total|scheduled_total|publish_errors_total)'

# 2. Query Prometheus queue depth, throughput, and p95 latencies
curl -sG 'http://localhost:9090/api/v1/query' --data-urlencode 'query=sum(forgerun_scheduler_queue_depth)'
curl -sG 'http://localhost:9090/api/v1/query' --data-urlencode 'query=histogram_quantile(0.95, sum by (le) (rate(forgerun_scheduler_scheduling_latency_seconds_bucket[5m])))'
curl -sG 'http://localhost:9090/api/v1/query' --data-urlencode 'query=histogram_quantile(0.95, sum by (le) (rate(forgerun_http_request_duration_seconds_bucket[5m])))'

# 3. Check runner pods and quota saturation in Kubernetes
kubectl -n forge-runner get pods -l app.kubernetes.io/component=sandbox-runner --no-headers | wc -l
kubectl -n forge-runner describe resourcequota runner-resource-quota
kubectl -n forge-runner get events --sort-by='.lastTimestamp' | tail -n 30

# 4. Check queued/running counts in PostgreSQL
psql "$DATABASE_URL" -c "
  SELECT status, count(*) AS cnt, min(scheduled_at) AS oldest_scheduled
  FROM submission_attempts
  WHERE status IN ('QUEUED', 'SCHEDULED', 'STARTING', 'COMPILING', 'RUNNING', 'JUDGING')
  GROUP BY status
  ORDER BY cnt DESC;
"

# 5. Check top tenants creating backlog
psql "$DATABASE_URL" -c "
  SELECT s.user_id, count(*) AS pending
  FROM submission_attempts sa
  JOIN submissions s ON s.id = sa.submission_id
  WHERE sa.status IN ('QUEUED', 'SCHEDULED')
  GROUP BY s.user_id
  ORDER BY pending DESC
  LIMIT 10;
"
```

## Root-Cause Checklist
- [ ] **Global concurrency cap saturated:** `forgerun_scheduler_global_running` pinned at `SCHEDULER_GLOBAL_MAX_CONCURRENCY` (default `50`).
- [ ] **Execution fleet stalled or throttled:** Runner pods stuck in `Pending` due to `runner-resource-quota` (100 pods / 50 CPU req) or insufficient tainted runner nodes (`dedicated=runner:NoSchedule`).
- [ ] **Single-tenant flood / contest burst:** One or a few `user_id`s generating most pending rows; fairness aging should keep other tenants moving, but total queue depth rises.
- [ ] **Missing `execution.completed` feedback:** If execution controller or result collector fails to emit `forge.execution.completed.v1`, scheduler never frees running concurrency slots.
- [ ] **Kafka publish slowdown:** Check `forgerun_scheduler_publish_errors_total` and Redpanda produce latency (`redpanda_kafka_request_latency_seconds_bucket`).
- [ ] **Database contention causing API latency:** Check `forgerun_http_request_duration_seconds_bucket` by `route` and inspect slow PostgreSQL queries (`pg_stat_activity`).

## Mitigation
1. **Unblock runner capacity (if `Pending` pods exist):**
   - Scale runner node pool with label `dedicated=runner` and taint `dedicated=runner:NoSchedule`.
   - Verify `kubectl -n forge-runner get resourcequota runner-resource-quota` is not rejecting pod creation.
2. **Raise scheduler global concurrency only after runner headroom is confirmed:**
   - Update `SCHEDULER_GLOBAL_MAX_CONCURRENCY` in `forge-control` scheduler config and roll restart.
3. **Contain single-tenant abuse:**
   - Confirm API rate limiting is active (`forgerun_rate_limit_rejected_total`) and `SCHEDULER_PER_USER_PENDING_LIMIT` is protecting global queues.
   - Escalate to [sandbox-security-incident.md](sandbox-security-incident.md) if traffic looks adversarial.
4. **If `global_running` is stuck high with no active runner pods:**
   - Follow [stale-attempts-reconciliation.md](stale-attempts-reconciliation.md) and [scheduler-crash-recovery.md](scheduler-crash-recovery.md).

## Verification
- `forgerun_scheduler_queue_depth` trends monotonically downward below `500`.
- `forgerun_scheduler_queue_full_total` stops incrementing over 5m.
- `ForgeRunSchedulerHighQueueDepth` / `ForgeRunSchedulerCriticalQueueDepth` alerts resolve.
- End-to-end funnel on Grafana dashboard `ForgeRun Load Test & Latency` shows `Scheduled/s` ≈ `Dispatched/s` ≈ `Finalized/s`.

## Escalation Criteria
- Queue depth stays `> 2000` for more than 10 minutes or continues climbing after scaling runner nodes.
- Completion rate (`rate(forgerun_collector_finalized_total[5m])`) drops near zero while queue depth grows.
- Page platform on-call lead immediately if a live contest/assessment event is impacted.

## Post-Incident Actions
- Review peak `forgerun_scheduler_active_tenants`, `forgerun_scheduler_global_running`, and controller job p95 duration in Grafana.
- Calibrate `SCHEDULER_GLOBAL_MAX_CONCURRENCY`, `runner-resource-quota`, and autoscaling warm pool thresholds.
- Record findings and tune alert thresholds only with measured baseline evidence.
