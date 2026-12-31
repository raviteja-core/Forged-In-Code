# ForgeRun Chaos & Reliability Test Suite (`tests/chaos/`)

This directory verifies ForgeRun's reliability invariants from
`ForgeRun_AI_Reference_Architecture.md` §§4.1, 4.2, and 18.1–18.3:

- Accepted submissions are never silently lost.
- Duplicate Kafka events and retried HTTP submissions do not create duplicate logical executions.
- Terminal attempt verdicts never revert to non-terminal states.
- Only infrastructure failures are retried (never user-code verdicts).
- Retries preserve immutable attempt history (`attempt_no + 1`, `retry_count + 1`) and never mutate
  `submissions.source_code`.
- No execution remains indefinitely in `QUEUED`/`SCHEDULED`/`STARTING`/`RUNNING`.
- Concurrency slots leaked across the DB-commit-to-Kafka-publish crash window are repaired
  idempotently via `execution.completed` re-emission.

## Why Retries Create a New `submission_attempt` Row

When `services/execution-controller/reconciler.py` reaps a stale attempt eligible for retry:

1. It atomically finalizes the lost attempt as `status='FAILED'`, `verdict='INFRASTRUCTURE_FAILURE'`,
   `finished_at=now` using `WHERE status NOT IN terminal AND verdict IS NULL`.
2. In the **same ACID transaction**, it inserts a **new** `submission_attempts` row with
   `attempt_no + 1` and `retry_count = prev.retry_count + 1`, plus an `outbox_events` row
   (`submission.created`).

Creating a fresh attempt row instead of mutating the old row in place guarantees:
- **Immutable attempt audit trail** (§4.2).
- **Zero Kubernetes naming collisions** with deterministic `runner-attempt-{attempt_id}` Job and
  `runner-payload-{attempt_id}` ConfigMap names.
- **Zero scheduler dedup suppression** in the Rust scheduler's `scheduled_attempts` set (keyed by
  `attempt_id`).
- **Zero mutation** of `submissions.source_code`.

## Executed Live Tests vs. Cluster-Only Scenarios

| Ref §18.1 Case | Scenario | Status on Local Host | Coverage / Reason |
|---|---|---|---|
| #1 | API Pod killed / HTTP retry | Executed live (HTTP retry) | `test_api_http_submission_retry_idempotency` (real PostgreSQL + Redis rate limit) |
| #2 | Scheduler Pod killed (`SIGKILL`) & restarted | Executed live | `test_scheduler_sigkill_restart_recovers_without_losing_submissions` (real `target/debug/forgerun-scheduler` binary + real Redpanda/Kafka) |
| #3 | Execution Controller killed / duplicate dispatch | Executed live (duplicate/crash replay) | `test_duplicate_execution_scheduled_delivery_executes_only_once` |
| #4 | Result Collector killed / DB-to-Kafka gap | Executed live | `test_repair_unreleased_completions_emits_idempotent_event`, `test_duplicate_result_finalization_never_reverts_terminal_verdict` |
| #5 | Kafka consumer restarted / duplicate delivery | Executed live | `test_outbox_duplicate_kafka_delivery_deduplicates_in_controller`, `test_scheduler_sigkill_restart_recovers_without_losing_submissions` |
| #6 | PostgreSQL concurrency race (two reconcilers) | Executed live | `test_concurrent_two_reconcilers_create_only_one_retry_attempt` (real PostgreSQL row-level locking) |
| #8 | Sandbox Pod killed mid-execution / stale `RUNNING` | Executed live (simulated via reconciler + real DB) | `test_reaper_retries_stale_running_attempt_preserving_immutable_submission`, `test_reaper_exhausted_retries_creates_no_new_attempt_or_outbox` |
| #9 | Runner node drained / pod eviction | Executed live (reaper + retry recovery); physical node drain **Cluster-only** | `test_node_drain_pod_eviction_recovery_preserves_submission_and_retries` |
| #15 | Duplicate Kafka event delivered | Executed live | `test_outbox_duplicate_kafka_delivery_deduplicates_in_controller`, `test_duplicate_execution_scheduled_delivery_executes_only_once` |
| #16 | HTTP submission request retried | Executed live | `test_api_http_submission_retry_idempotency` |
| Job GC | Finished/expired & terminal K8s Job cleanup | Executed live (mocked K8s REST API) | `test_cleanup_finished_jobs_deletes_expired_and_terminal_spares_active` (`httpx.MockTransport`) |
| Policy | Infra-only retry & exponential backoff | Executed live | `test_retry_policy_rejects_every_user_code_verdict`, `test_retry_policy_infra_only_and_backoff`, `test_reaper_defers_retry_during_exponential_backoff_window` |
| #7 | Redis unavailable failover | Unit/cluster-only | Not injected in `tests/chaos/` (requires stopping shared `forgerun-redis` container) |
| #8/#9 | Physical EKS runner node drain / AZ failure | **Cluster-only** | Requires multi-node EKS cluster with `dedicated=runner:NoSchedule` nodes |
| #8 | Real gVisor (`runsc`) sandbox Pod kill | **Cluster-only** | Host has no gVisor/Kubernetes cluster provisioned |

## Running Locally

Requires `forgerun-postgres`, `forgerun-redis`, and `forgerun-redpanda` running, plus the compiled
`target/debug/forgerun-scheduler` binary:

```bash
source /opt/miniconda3/etc/profile.d/conda.sh && conda activate forgerun
pytest tests/chaos/ -v
```

Lint and format check:

```bash
ruff check services/execution-controller/reconciler.py tests/chaos/
ruff format --check services/execution-controller/reconciler.py tests/chaos/
```

### Tuning `RECONCILER_STALE_QUEUED_SEC`

The reconciler defaults to `RECONCILER_STALE_QUEUED_SEC=300.0` (5 minutes). Set it higher than
expected peak queue wait time (for example during large contest bursts or runner autoscaling
scale-from-zero) so healthy `QUEUED` attempts waiting for capacity are not prematurely reaped as
`INFRASTRUCTURE_FAILURE`. Retry attempts created by the reaper anchor their `QUEUED` age to the
prior attempt's `finished_at` (falling back to `submissions.created_at` for `attempt_no = 1`).

## Cluster-Only Fault-Injection Commands (EKS / kind with gVisor)

Run these manually in a staging cluster (`forge-control` / `forge-runner` namespaces) and never
against production traffic:

### 1. Physical Runner Node Drain (Ref §18.1 #9)

```bash
NODE=$(kubectl get nodes -l dedicated=runner -o jsonpath='{.items[0].metadata.name}')
kubectl cordon "$NODE"
kubectl drain "$NODE" --ignore-daemonsets --delete-emptydir-data --grace-period=30
# Observe reconciler retrying evicted attempts as attempt_no + 1 with INFRASTRUCTURE_FAILURE on the lost attempt:
kubectl -n forge-control logs -l app.kubernetes.io/name=execution-controller -f | grep stale_attempt_retried
kubectl uncordon "$NODE"
```

### 2. Real gVisor Sandbox Pod Kill Mid-Execution (Ref §18.1 #8)

```bash
POD=$(kubectl -n forge-runner get pods -l app.kubernetes.io/component=sandbox-runner --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')
kubectl -n forge-runner delete pod "$POD" --force --grace-period=0
# Verify Job fails or is reaped past stale_running_sec and submission succeeds on retry attempt:
kubectl -n forge-runner get jobs -l app.kubernetes.io/component=sandbox-runner -w
```

### 3. Control-Plane Pod Kill (Ref §18.1 #1–#4)

```bash
kubectl -n forge-control delete pod -l app.kubernetes.io/name=scheduler --grace-period=0 --force
kubectl -n forge-control delete pod -l app.kubernetes.io/name=execution-controller --grace-period=0 --force
kubectl -n forge-control rollout status deploy/scheduler deploy/execution-controller
```

### 4. Availability Zone Failure Simulation (Staging EKS Only)

Use AWS Fault Injection Service (FIS) (`aws:eks:terminate-nodegroup-instances` or subnet blackhole
NACL on one AZ) while running `tests/load/` k6 smoke traffic, then confirm:
- PostgreSQL primary/readiness remains healthy via multi-AZ RDS failover.
- Zero accepted submissions are lost.
- Reconciler clears all stale `RUNNING` attempts within `stale_running_sec + backoff`.

## Known Design Note on Scheduler Process-Local Dedup

The Rust scheduler tracks `scheduled_attempts` in memory per process. After an abrupt `SIGKILL`
before a Kafka offset watermark commits, the restarted scheduler can re-emit `execution.scheduled`
for that uncommitted `attempt_id`. ForgeRun intentionally uses **at-least-once delivery +
idempotent downstream processing** (never claiming end-to-end exactly-once):
`ExecutionController`'s atomic PostgreSQL `UPDATE ... WHERE status NOT IN terminal AND verdict IS
NULL`, `ResultCollector`'s idempotent finalization, and deterministic Kubernetes Job names ensure
at most one logical execution and verdict.
