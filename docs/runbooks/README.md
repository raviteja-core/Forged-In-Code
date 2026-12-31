# ForgeRun Operational Runbooks

Actionable triage, mitigation, recovery, and post-incident procedures for ForgeRun control-plane, scheduling, event-bus, sandbox execution, storage, and deployment incidents.

All alert rules live in [`observability/alerts/forgerun-alerts.yml`](../../observability/alerts/forgerun-alerts.yml).

## Runbook Index

| Runbook | Primary Scope | Linked Alerts |
| --- | --- | --- |
| [high-queue-depth.md](high-queue-depth.md) | Scheduler backlog, queue-full rejections, API/scheduler latency | `ForgeRunSchedulerHighQueueDepth`, `ForgeRunSchedulerCriticalQueueDepth`, `ForgeRunSchedulerQueueFullRejections`, `ForgeRunSchedulerHighLatencyP95`, `ForgeRunApiHighLatencyP95` |
| [scheduler-crash-recovery.md](scheduler-crash-recovery.md) | Rust scheduler outage, publish failures, dedup cache churn | `ForgeRunSchedulerDown`, `ForgeRunSchedulerPublishErrors`, `ForgeRunSchedulerDedupEvictions` |
| [kafka-lag-and-dlq.md](kafka-lag-and-dlq.md) | Redpanda health, consumer lag, DLQ inspection, outbox backlog | `ForgeRunRedpandaDown`, `ForgeRunRedpandaUnavailablePartitions`, `ForgeRunRedpandaUnderReplicatedReplicas`, `ForgeRunRedpandaDiskSpaceAlert`, `ForgeRunRedpandaDiskFreeLow`, `ForgeRunRedpandaProduceLatencyP99High`, `ForgeRunOutboxPendingBacklog`, `ForgeRunOutboxPublishErrors` |
| [sandbox-security-incident.md](sandbox-security-incident.md) | Auth/rate-limit abuse, `SANDBOX_ERROR` bursts, resource-limit spikes, broker authz/audit | `ForgeRunRateLimitRejectionsSpike`, `ForgeRunAuthFailureSpike`, `ForgeRunSandboxTimeoutOrOomSpike`, `ForgeRunSandboxErrorBurst`, `ForgeRunRedpandaSecurityAuditErrors`, `ForgeRunRedpandaAuthzDenials` |
| [stale-attempts-reconciliation.md](stale-attempts-reconciliation.md) | Stuck attempts, controller/collector errors, retries, infra failures | `ForgeRunExecutionControllerDown`, `ForgeRunResultCollectorDown`, `ForgeRunControllerErrorsHigh`, `ForgeRunControllerRetriesHigh`, `ForgeRunControllerJobDurationP95High`, `ForgeRunCollectorErrorsHigh`, `ForgeRunCollectorInfraFailureRateHigh` |
| [redis-outage.md](redis-outage.md) | Redis unavailability, degraded scheduler hot-state sync, API Redis errors | `ForgeRunApiRedisErrors`, `ForgeRunSchedulerRedisErrors` |
| [postgres-failover.md](postgres-failover.md) | PostgreSQL outage/failover, outbox publisher halt, connection recovery | `ForgeRunOutboxPublisherDown` |
| [deployment-rollback.md](deployment-rollback.md) | Bad release rollback, API outage or elevated 5xx ratio | `ForgeRunApiDown`, `ForgeRunApiHighErrorRate` |

## Key Reference Architecture Facts

- **Kubernetes namespaces:** `forge-control`, `forge-runner`, `forge-data`, `forge-observability`
- **Kafka/Redpanda topics:** `forge.submission.created.v1`, `forge.execution.scheduled.v1`, `forge.execution.started.v1`, `forge.execution.completed.v1`, `forge.execution.failed.v1`, `forge.deadletter.v1`
- **Consumer groups:** `forgerun-scheduler`, `forgerun-execution-controller`
- **Metrics endpoints:**
  - API: `:8000/metrics`
  - Scheduler: `:9100/metrics`
  - Outbox Publisher: `:9101/metrics`
  - Execution Controller: `:9102/metrics`
  - Result Collector: `:9103/metrics`
  - Redpanda: `:9644/public_metrics`
  - Prometheus: `:9090`
- **Delivery semantics:** At-least-once delivery with idempotent PostgreSQL/scheduler processing. Never bypass terminal-state guards or uniqueness constraints during recovery.
- **Validation command after editing alert rules or Prometheus config:**
  ```bash
  docker run --rm --entrypoint promtool \
    -v "$PWD/observability/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
    -v "$PWD/observability/alerts:/etc/prometheus/alerts:ro" \
    prom/prometheus:v2.51.0 check config /etc/prometheus/prometheus.yml
  ```
