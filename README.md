# ForgeRun

Event-driven distributed online judge and untrusted code execution platform using FastAPI, PostgreSQL, Redis, Kafka/Redpanda, a custom Rust scheduler, and ephemeral two-container Kubernetes sandboxes isolated with gVisor.

---

## 1. Architecture

```mermaid
flowchart LR
    B["Browser / React Web UI<br/>(vite:3000 / nginx:8080)"]
    A["FastAPI Control Plane<br/>(api:8000)"]
    P[("PostgreSQL 16<br/>(:5432)")]
    R[("Redis 7.2<br/>(:6379)")]
    OP["Outbox Publisher<br/>(:9101)"]
    K[("Kafka / Redpanda v24.1.2<br/>(:9092 / :9644)")]
    S["Rust Scheduler<br/>(:9100)"]
    C["Execution Controller<br/>(:9102)"]
    REC["Reconciler<br/>(execution-controller/reconciler.py, :9104)*"]
    RC["Result Collector<br/>(:9103)"]
    subgraph K8S["Kubernetes Job Pod (forge-runner, gVisor / runsc)"]
        JG["judge container<br/>(/run/forgerun/attempt.json)"]
        SB["sandbox container<br/>(NO ConfigMap)"]
        JG <-->|"Unix socket /ipc/judge.sock<br/>(no expected_output)"| SB
    end
    OT["OTel Collector<br/>(:4317 / :4318 / :8889)"]
    PR["Prometheus<br/>(:9090)"]
    LO["Loki<br/>(:3100)"]
    GF["Grafana<br/>(:3001)"]

    B -->|"HTTP / SSE"| A
    A -->|"ACID tx: submissions + outbox_events"| P
    A -->|"Lua sliding-window 429"| R
    OP -->|"poll unpublished outbox_events"| P
    OP -->|"forge.submission.created.v1"| K
    K -->|"forge.submission.created.v1"| S
    S <-->|"concurrency quotas"| R
    S -->|"forge.execution.scheduled.v1"| K
    K -->|"forge.execution.scheduled.v1"| C
    C -->|"ConfigMap + Job"| K8S
    C -->|"execution.started / completed / failed"| K
    K -->|"execution.completed / failed"| RC
    RC -->|"idempotent finalization"| P
    REC -.->|"stale attempts / slot leaks"| P
    REC -.->|"requeue / repair events"| K
    A -.-> OT
    OP -.-> OT
    S -.-> OT
    C -.-> OT
    RC -.-> OT
    OT --> PR --> GF
    LO --> GF
```

*\* `observability/prometheus/prometheus.yml` scrapes `8000`, `9100`, `9101`, `9102`, `9103`, `8889`, `9090`, and Redpanda `9644`; `:9104` is exposed by `services/execution-controller/reconciler.py` and is not yet configured as a scrape target.*

Full component and topic topology: [`docs/architecture/overview.md`](docs/architecture/overview.md).

## 2. Live Demo

No public hosted demo is deployed. When running locally:

- **Web Workbench (`apps/web`):** `http://localhost:3000` (Vite dev server) or `http://localhost:8080` (Nginx container)
- **FastAPI Control Plane:** `http://localhost:8000`
- **Prometheus:** `http://localhost:9090`
- **Grafana:** `http://localhost:3001` (anonymous Viewer enabled in local `docker-compose.yml`)
- **Loki:** `http://localhost:3100`

## 3. 60-Second Failure-Recovery Demo

A screen-recorded failure-recovery video/GIF has not been captured yet. Reproducible recovery scenarios live in [`tests/chaos/README.md`](tests/chaos/README.md) (`test_restart_and_duplicate_recovery.py`, `test_retry_and_reaper.py`), with operational procedures in [`docs/runbooks/stale-attempts-reconciliation.md`](docs/runbooks/stale-attempts-reconciliation.md) and [`docs/runbooks/scheduler-crash-recovery.md`](docs/runbooks/scheduler-crash-recovery.md).

## 4. Key Engineering Decisions

- **Transactional outbox:** Submission records and `outbox_events` commit in a single PostgreSQL transaction. `services/outbox-publisher` polls and publishes with at-least-once delivery and W3C `traceparent` / `correlation_id` propagation ([ADR-001](docs/adr/ADR-001-event-driven-architecture.md), [ADR-005](docs/adr/ADR-005-postgresql-authoritative-store.md)).
- **Durable Kafka/Redpanda event log:** 6 versioned topics (`forge.submission.created.v1`, `forge.execution.scheduled.v1`, `forge.execution.started.v1`, `forge.execution.completed.v1`, `forge.execution.failed.v1`, `forge.deadletter.v1`) decouple ingestion, scheduling, execution, and result collection ([ADR-002](docs/adr/ADR-002-kafka-primary-event-backbone.md)).
- **At-least-once + idempotent consumers:** End-to-end exactly-once is intentionally not claimed. Deduplication runs at HTTP (`client_request_id`), scheduler (`queued_attempts` + bounded `scheduled_attempts`), execution (`runner-attempt-<attempt_id>`), and DB terminal-state guards ([ADR-006](docs/adr/ADR-006-at-least-once-idempotent-consumers.md)).
- **Immutable attempt audit & reconciliation:** `services/execution-controller/reconciler.py` finalizes lost stale attempts as `FAILED`/`INFRASTRUCTURE_FAILURE` and inserts a new `submission_attempt` row (`attempt_no + 1`) plus outbox event inside one ACID transaction, cleans up finished/orphaned Jobs, and repairs missing `execution.completed` slot leaks.
- **Auth & rate limiting:** Async bcrypt password hashing, JWT access tokens, rotating refresh tokens (`0002_refresh_tokens.py`) with replay-family revocation, and atomic Redis Lua sliding-window rate limiting.
- **Per-attempt ephemeral Kubernetes Jobs:** Isolated execution with clean state per run and straightforward reconciliation ([ADR-003](docs/adr/ADR-003-per-attempt-kubernetes-jobs.md)).

## 5. Security Model

Untrusted submissions are treated as hostile input (threat model: [`docs/threat-model/threat-model.md`](docs/threat-model/threat-model.md)):

- **Two-container `judge` + `sandbox` pod split ([ADR-011](docs/adr/ADR-011-two-container-judge-sandbox-isolation.md)):** Only the `judge` container mounts `/run/forgerun/attempt.json` (hidden test cases). `sandbox` receives source code, limits, and one test `input` at a time over a single-use Unix socket (`/ipc/judge.sock`, `0600`, unlinked immediately after `accept()`) and never receives `expected_output`.
- **Kernel & pod hardening:** `runtimeClassName: gvisor` (`runsc`), `shareProcessNamespace: false`, `automountServiceAccountToken: false`, `runAsNonRoot: true` (`10001:10001`), `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, and deny-all `NetworkPolicy` (`deploy/policies/`).
- **Process hardening inside `sandbox`:** `PR_SET_DUMPABLE=0`, `NO_NEW_PRIVS`, `close_fds=True`, `SAFE_SUBPROCESS_ENV`, `os.setsid()` process-group cleanup, `rlimits`, and bounded streaming output caps (`<= 256 KiB` single-line JSON verdict artifact).
- **Cloud-layer separation:** Dedicated `runner` EKS node group tainted `dedicated=runner:NoSchedule`, zero IAM/Pod Identity roles for `forge-runner`, IMDSv2 `http_put_response_hop_limit = 1`, and isolated RDS/ElastiCache subnets reachable only from `eks_control_nodes`.
- **Local dev isolation:** A local execution adapter exists strictly behind an adapter interface for dev/testing without Kubernetes; production design never executes user code inside the API, scheduler, or controller.

## 6. Scheduler Design

`services/scheduler` (`forgerun-scheduler`, Rust) consumes `forge.submission.created.v1` and emits `forge.execution.scheduled.v1`:

- **Per-tenant FIFO subqueues + head-only max-heap:** Only the head of each active, non-deferred tenant enters `candidate_heap`, paired with a per-tenant `generation` counter for $O(1)$ lazy stale-entry skipping (`src/engine.rs`, `src/queue.rs`).
- **Wait-time aging via time-indexed aging wheel:** `aging_wheel: BTreeMap<(DateTime<Utc>, Uuid), u64>` re-scores only tenants crossing an aging interval (no full-heap rebuilds):
  $$\text{effective\_priority} = \text{base\_priority} + \min\left(\text{MAX\_AGING\_BONUS}, \left\lfloor \frac{\text{wait\_seconds}}{\text{AGING\_INTERVAL}} \right\rfloor \times \text{AGING\_STEP}\right)$$
  Defaults (`src/config.rs`): `max_aging_bonus=50`, `aging_interval_secs=5`, `aging_step=5`, `per_user_max_concurrency=2`, `global_max_concurrency=50`, `per_user_pending_limit=100`, `max_dedup_entries=100_000`.
- **Deferred parking & Redis quotas:** Tenants at `per_user_max_concurrency` are parked in `deferred_by_user` until `on_attempt_completed()` unparks them. Hot quota/queue-depth state syncs with Redis when `REDIS_URL` is configured.
- **Deterministic tie-breaking:** Effective priority desc, `enqueued_at` asc, monotonic `sequence_number` asc, `user_id`.

## 7. Observability

Screenshots have not been captured yet. Provisioned configuration in `observability/` includes:

- **Telemetry pipeline:** OpenTelemetry Collector (`4317` gRPC, `4318` HTTP, `8889` Prometheus exporter), Prometheus (`9090`), Loki (`3100`), and Grafana (`3001`).
- **8 Grafana dashboards** (`observability/dashboards/*.json`): `overview`, `api-control-plane`, `scheduler`, `execution-fleet`, `kafka`, `postgres-redis`, `security-sandbox`, `load-test`.
- **34 Prometheus alert rules** across 5 groups in [`observability/alerts/forgerun-alerts.yml`](observability/alerts/forgerun-alerts.yml), linked to **8 operational runbooks** in [`docs/runbooks/README.md`](docs/runbooks/README.md).
- **Metrics ports:** API `:8000`, Scheduler `:9100`, Outbox Publisher `:9101`, Execution Controller `:9102`, Result Collector `:9103`, Redpanda `:9644` (Reconciler `:9104` not yet in `prometheus.yml`).

## 8. Benchmark Results

All numbers below come directly from executing `cargo bench -p forgerun-scheduler --bench scheduler_bench -- --noplot` on `2026-12-31T01:46:44Z`. Full output, outlier counts, and historical prior-machine numbers are recorded in [`docs/benchmarks/scheduler_benchmarks.md`](docs/benchmarks/scheduler_benchmarks.md).

- **Host:** `Linux omarchy 7.3.10-6-omarchy x86_64`, `11th Gen Intel(R) Core(TM) i3-1115G4 @ 3.00GHz` (2 cores / 4 threads), `11 GiB` RAM
- **Toolchain:** `rustc 1.100.1 (20ddd0171 2026-11-25)`, Criterion.rs `0.5.1` (release bench profile, 100 samples, in-memory `SchedulerEngine` microbenchmarks without Kafka/Redis/K8s I/O)

| Benchmark | Time `[low  estimate  high]` | Effective Throughput (`ops / estimate`) |
| --- | --- | --- |
| `scheduler_enqueue/tenants/10` (1,000 tasks + engine init) | `[238.32 µs  252.96 µs  266.18 µs]` | 3.95 M tasks/s |
| `scheduler_enqueue/tenants/100` (1,000 tasks + engine init) | `[364.06 µs  379.13 µs  395.75 µs]` | 2.64 M tasks/s |
| `scheduler_enqueue/tenants/500` (1,000 tasks + engine init) | `[367.66 µs  408.19 µs  461.14 µs]` | 2.45 M tasks/s |
| `scheduler_dequeue/tasks/100` (50 tenants) | `[143.11 µs  147.00 µs  150.39 µs]` | 680.3 K tasks/s |
| `scheduler_dequeue/tasks/1000` (50 tenants) | `[1.3852 ms  1.4472 ms  1.5251 ms]` | 691.0 K tasks/s |
| `scheduler_dequeue/tasks/5000` (50 tenants) | `[4.3117 ms  4.6063 ms  4.9074 ms]` | 1.09 M tasks/s |
| `scheduler_duplicate_suppression` (1 check) | `[32.456 ns  35.438 ns  38.353 ns]` | 28.22 M checks/s |
| `scheduler_fairness_under_spam` (2 spammer + 10 normal drained, 198 deferred) | `[16.184 µs  17.621 µs  19.156 µs]` | 56.8 K cycles/s |

**Not yet measured:** k6 API load tests (`tests/load/scenarios.js`; `k6` not installed on this host) and full end-to-end Kubernetes/gVisor pipeline latencies. See [`docs/benchmarks/README.md`](docs/benchmarks/README.md).

## 9. Local Setup

### Prerequisites
- Docker & Docker Compose v2+
- Python 3.10+ (conda env `forgerun` or `.venv`)
- Rust toolchain (Cargo)
- Node.js 20+

### Quickstart
```bash
# 1. Install dependencies and build Rust workspace
make bootstrap

# 2. Start local infra (PostgreSQL 16, Redis 7.2, Redpanda v24.1.2, OTel, Prometheus, Loki, Grafana)
make dev

# 3. Run Alembic migrations (0001_initial_schema, 0002_refresh_tokens)
make migrate

# 4. Run benchmarks, integration, or e2e checks
cargo bench -p forgerun-scheduler --bench scheduler_bench -- --noplot
make integration
make e2e

# 5. Tear down local infrastructure and volumes
make down
```

Seeded problem catalog (`problems/catalog/`): `two_sum`, `binary_search`, `longest_substring`, `maximum_subarray`, `merge_intervals`, `valid_parentheses`. Language runner images (`runner/images/`): Python, C++, Java, Rust.

## 10. Cloud Deployment

- **Terraform (`infra/terraform/`):** 7 modules (`network`, `eks`, `rds`, `redis`, `s3`, `ecr`, `iam`) and 3 environments (`dev`, `staging`, `prod`). See [`infra/terraform/README.md`](infra/terraform/README.md) for sizing and remote state bootstrap. Kafka/MSK/Redpanda provisioning is intentionally decoupled from the v1 Terraform baseline.
- **Helm (`deploy/helm/forgerun/`):** Kubernetes chart for the control plane and supporting manifests under `deploy/policies/` and `deploy/runtimeclasses/gvisor.yaml`.
- **CI/CD (`.github/workflows/`):** `ci.yml` and `deploy.yml` (GitHub Actions OIDC, no static AWS keys). Note: `terraform`, `helm`, `kubectl`, `trivy`, `syft`, and `cosign` are not installed on the local development host, so live AWS/EKS applies were not executed locally.

## 11. ADR Index

Full index in [`docs/adr/README.md`](docs/adr/README.md):

| ADR | Decision |
| --- | --- |
| [ADR-001](docs/adr/ADR-001-event-driven-architecture.md) | Event-Driven Architecture with Transactional Outbox |
| [ADR-002](docs/adr/ADR-002-kafka-primary-event-backbone.md) | Apache Kafka / Redpanda as Primary Event Backbone |
| [ADR-003](docs/adr/ADR-003-per-attempt-kubernetes-jobs.md) | Per-Attempt Ephemeral Kubernetes Jobs for Sandbox Execution |
| [ADR-004](docs/adr/ADR-004-gvisor-container-sandbox.md) | gVisor RuntimeClass for Hostile Untrusted Code Execution |
| [ADR-005](docs/adr/ADR-005-postgresql-authoritative-store.md) | PostgreSQL as Authoritative State Store and Outbox Source |
| [ADR-006](docs/adr/ADR-006-at-least-once-idempotent-consumers.md) | At-Least-Once Delivery Semantics with Idempotent Consumers |
| [ADR-007](docs/adr/ADR-007-scheduler-fairness-algorithm.md) | Partition-Aware Priority Queue with Aging and Per-Tenant Fairness |
| [ADR-008](docs/adr/ADR-008-dedicated-runner-node-group.md) | Dedicated Runner Node Group with Taints and Tolerations |
| [ADR-009](docs/adr/ADR-009-managed-aws-services.md) | Managed AWS Services (RDS, ElastiCache, EKS) with Terraform IaC |
| [ADR-010](docs/adr/ADR-010-sse-status-streaming.md) | Server-Sent Events (SSE) for Real-Time Execution Status Updates |
| [ADR-011](docs/adr/ADR-011-two-container-judge-sandbox-isolation.md) | Two-Container Judge and Sandbox Isolation for Hidden Test Cases |

## 12. Test Strategy & Verified Session Results

Test suites cover contracts, scheduler invariants, unit/security enforcement (fork bombs, memory limits, egress probes, hidden-test isolation), API auth/rate-limit/observability, migrations, end-to-end pipelines, and chaos/reconciliation recovery.

Verified counts recorded in this session (Java tests skipped on host because `javac`/`java` are not installed; Java execution was verified inside Docker `forgerun-runner-java:stage1b`):

| Suite | Result |
| --- | --- |
| `forgerun-contracts` (Rust) | 3 passed |
| `forgerun-scheduler` (Rust) | 22 passed |
| `tests/unit/` + `tests/security/` (Python) | 59 passed, 6 skipped (Java host skips) |
| `services/api/tests/` + `tests/integration/test_migrations.py` | 22 passed |
| `tests/integration/` + `tests/e2e/` | 13 passed, 2 skipped (Java host skips) |
| `tests/chaos/` | 29 passed |

## 13. Trade-offs and Limitations

### Architectural Trade-offs
- **Per-attempt Kubernetes Jobs** trade pod startup latency for clean filesystem/process state and simple crash reconciliation.
- **gVisor (`runsc`)** trades syscall overhead on I/O-heavy workloads for stronger host-kernel isolation.
- **At-least-once delivery + idempotent consumers** avoids distributed two-phase commit complexity at the cost of explicit deduplication caches, unique constraints, and terminal-state guards.
- **Reconciler scrape target:** `services/execution-controller/reconciler.py` serves `/metrics` on `:9104`, which is not yet added to `observability/prometheus/prometheus.yml`.

### Verified Host / Environment Limitations (`2026-12-31`)
- No `javac`/`java` on the host (Java runner tests execute in Docker image `forgerun-runner-java:stage1b`).
- No gVisor (`runsc`) runtime installed on the host.
- No live Kubernetes/EKS cluster available for live Job/NetworkPolicy/RuntimeClass execution.
- `terraform`, `helm`, `kubectl`, `trivy`, `syft`, `cosign`, and `k6` are not installed locally.
- Load test (`k6`), full E2E cluster latency benchmarks, failure-recovery video, and Grafana screenshots have not been executed/captured on this host.
