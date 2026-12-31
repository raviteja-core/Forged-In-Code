# ForgeRun Project Trajectory & Master AI Reference Document

> **Purpose:** This document is the canonical reference manual and project trajectory history for ForgeRun. Any AI assistant or engineer starting a new session can read this single document to understand the architecture, exact verified status across all phases, key design patterns, file locations, and remaining work without needing to re-scan the entire codebase.

---

## 1. Project Overview & Non-Negotiable Architecture Rules

**ForgeRun** is a distributed online code execution and judging platform designed as an industry-grade distributed systems project.

### Canonical Specification
- Canonical design document: [`ForgeRun_AI_Reference_Architecture.md`](../ForgeRun_AI_Reference_Architecture.md)
- Root workspace: repository root (all paths in this document are repo-relative)
- Technology Stack: Python (FastAPI, SQLAlchemy, Alembic, aiokafka), Rust (Custom Scheduler, Tokio, rdkafka), PostgreSQL 16, Redpanda/Kafka, Redis 7.2, Kubernetes & gVisor.

### Non-Negotiable Design Rules
1. **Real Kafka Event Backbone**: Do not replace Kafka with in-process channels or lightweight queues.
2. **Real PostgreSQL**: Do not replace PostgreSQL with SQLite. Uses Alembic (`services/api/alembic.ini`) for migrations and asyncpg.
3. **Real Custom Rust Scheduler**: Algorithmic showcase. Uses per-tenant FIFO subqueues, O(M) lazy wait-time priority aging, deterministic tie-breaking, concurrency quotas, bounded dedup cache, contiguous offset watermark tracking with bounded-growth backpressure, and Redis hot-state sync.
4. **At-Least-Once Delivery with Idempotent Consumers**: Never claim "exactly-once" messaging. All consumers and database updates must be strictly idempotent (`client_request_id` unique constraints, `uq_test_result_attempt_index` with `ON CONFLICT DO NOTHING`, terminal-state CAS guards in the execution controller, and attempt deduplication in the scheduler).
5. **No Code Execution in API, Scheduler, or Controller**: Production design delegates all untrusted compilation and execution to isolated two-container runner Jobs (`judge` + `sandbox`). Local subprocess fallback (`LocalDevSubprocessAdapter`) is strictly gated behind `EXECUTION_BACKEND=local-dev`.
6. **No Fake/Invented Benchmarks**: All performance numbers reported in documentation are measured via Criterion (see [`docs/benchmarks/scheduler_benchmarks.md`](benchmarks/scheduler_benchmarks.md)) or recorded from real runs.
7. **Immutable Images & Commit Messages**: Pin base images and runner references by `@sha256` digest (no `:latest`, `:main`, `:master`). Use plain descriptive commit sentences without conventional commit prefixes.

---

## 2. Core Execution Flow (End-to-End Pipeline)

```text
Browser / Client (HTTP POST /api/v1/submissions)
    |
    v
FastAPI API Gateway (`services/api/src/routes/submissions.py`)
    | (Checks idempotency key; writes submission + outbox event in single ACID transaction)
    v
PostgreSQL Database (`outbox_events` table)
    |
    v (Async polling daemon: `services/outbox-publisher/publisher.py`, metrics `:9101`)
Kafka Topic: `forge.submission.created.v1` (headers: correlation_id, traceparent)
    |
    v
Rust Scheduler Engine (`services/scheduler/src/main.rs` + `engine.rs`, metrics `:9100`)
    | (Per-tenant FIFO queues -> Max-Heap with lazy aging -> Quota tracker -> Contiguous offset watermark)
    v
Kafka Topic: `forge.execution.scheduled.v1`
    |
    v
Execution Controller (`services/execution-controller/controller.py`, metrics `:9102`)
    | (Atomic terminal-state guard; dispatches via ExecutionAdapter to two-container Job)
    v
Two-Container Sandbox Runner (`runner/entrypoint.py` -> `--mode judge` + `--mode sandbox`)
    | (`judge` holds hidden tests `/run/forgerun/attempt.json:ro`, never executes user code;
    |  `sandbox` compiles/executes user code with NO hidden tests over Unix socket `/ipc/judge.sock`)
    v
Result Collector (`services/result-collector/collector.py`, metrics `:9103`)
    | (Finalizes attempt verdict idempotently in PostgreSQL; inserts `test_results`)
    v
Kafka Topics: `forge.execution.completed.v1` (always frees scheduler slot)
              `forge.execution.failed.v1` (on INFRASTRUCTURE_FAILURE / SANDBOX_ERROR)
    |
    v
Browser / Client (SSE `/api/v1/submissions/{id}/events` or GET `/api/v1/submissions/{id}`)
```

---

## 3. Phase-by-Phase Implementation History & Honest Status

### Phase 0 — Foundations (`9c6087f`, `38a8505`) — Implemented
- **10 Architecture Decision Records** (`docs/adr/ADR-001` through `ADR-010`):
  - `ADR-001`: Event-Driven Architecture with Transactional Outbox
  - `ADR-002`: Apache Kafka / Redpanda as Primary Event Backbone
  - `ADR-003`: Per-Attempt Ephemeral Kubernetes Jobs for Sandbox Execution
  - `ADR-004`: gVisor RuntimeClass for Hostile Untrusted Code Execution
  - `ADR-005`: PostgreSQL as Authoritative State Store and Outbox Source
  - `ADR-006`: At-Least-Once Delivery Semantics with Idempotent Consumers
  - `ADR-007`: Scheduler Fairness Algorithm: Partition-Aware Heap with Aging
  - `ADR-008`: Dedicated Runner Node Group with Taints and Tolerations
  - `ADR-009`: Managed AWS Services (RDS, ElastiCache, EKS) with Terraform IaC
  - `ADR-010`: Server-Sent Events (SSE) for Real-Time Execution Status Updates
- **Infrastructure Setup**: `docker-compose.yml` (PostgreSQL 16 on `5432`, Redis 7.2 on `6379`, Redpanda Kafka on `9092`).
- **Database Migrations**: Alembic configuration at `services/api/alembic.ini` and initial schema migration `0001_initial_schema.py` (`problems`, `problem_versions`, `users`, `submissions`, `submission_attempts`, `test_results`, `outbox_events`, `idempotency_keys`).
- **Shared Event Contracts**:
  - Python: `packages/contracts/python/forgerun_contracts` (Pydantic models, Enums, Settings).
  - Rust: `packages/contracts/rust/src` (Serde models, EventEnvelope, Enums).
- **CI/CD Pipeline**: `.github/workflows/ci.yml` (Python lint/test, Rust fmt/clippy/test).

### Phase 1 — Vertical Slice (`f78027a`) — Implemented (Re-verification against live stack pending after `099be3f`)
- **Catalog Seeding**: `problems/catalog/two_sum.json` and `services/api/src/db/seed.py`.
- **FastAPI Ingress**: `services/api/src/routes/submissions.py` (submissions, idempotency keys, SSE streaming).
- **Outbox Publisher**: `services/outbox-publisher/publisher.py` (`FOR UPDATE SKIP LOCKED` polling daemon, standalone `__main__` entrypoint).
- **Execution Controller & Result Collector**: `services/execution-controller/controller.py` and `services/result-collector/collector.py`.
- **End-to-end tests**: `tests/e2e/test_vertical_slice.py` covers `ACCEPTED`, `WRONG_ANSWER`, `TIME_LIMIT`, `OUTPUT_LIMIT`, duplicate `client_request_id`, and duplicate Kafka event delivery. Re-running full live-stack E2E with the hardened `099be3f` + worker telemetry pipeline remains required before claiming production-ready E2E verification.

### Phase 2 — Scheduler Depth (`e0fe7e1`, `f4911b0`, hardened in `099be3f`) — Implemented
- **Queue Architecture** (`services/scheduler/src/queue.rs`): Per-tenant FIFO `VecDeque<QueuedTask>` and deterministic `HeapCandidate` tie-breaking (Priority -> Timestamp -> Sequence -> UUID).
- **Lazy Aging & Bounded Dedup** (`services/scheduler/src/engine.rs`): O(M) lazy wait-time priority aging over active tenant heads, bounded attempt dedup cache, and publish-failure restoration.
- **Concurrency Quotas & Redis Sync** (`services/scheduler/src/quota.rs`, `services/scheduler/src/redis_quota.rs`): Enforces `per_user_max_concurrency` and `global_max_concurrency` with safe degradation when Redis is unavailable.
- **Contiguous Offset Watermark Tracker** (`services/scheduler/src/offsets.rs`): Prevents committing past pending/failed/parked offsets. Hardened with bounded-growth backpressure guard (`DEFAULT_MAX_PENDING_OFFSETS_PER_PARTITION = 10_000`, `pending_offsets_count()`, `is_backpressured()`, and `forgerun_scheduler_pending_offsets` gauge).
- **Prometheus Metrics Server** (`services/scheduler/src/metrics.rs`): Serves `/metrics` and `/healthz` on `:9100`.
- **Criterion Benchmarks** (`services/scheduler/benches/scheduler_bench.rs`, report at [`docs/benchmarks/scheduler_benchmarks.md`](benchmarks/scheduler_benchmarks.md)):
  - Prior measured run on Intel Core i7-9850H @ 2.60GHz (12 vCPUs), 2026-09-29 (not re-run after `099be3f` durability hardening):
    - `scheduler_enqueue/tenants/100`: 99.45 µs / 1,000 tasks (~10.05 M ops/sec)
    - `scheduler_dequeue/tasks/5000`: 10.207 ms / 5,000 tasks (~489.8 K ops/sec)
    - `scheduler_duplicate_suppression`: 26.14 ns / event (~38.2 M ops/sec)
    - `scheduler_fairness_under_spam`: 21.19 µs / cycle (~47.1 K fair cycles/sec)

### Phase 3 — Execution Platform (`2e5d004`, refactored in `099be3f`) — Implemented
- **Runtime Policy Manifests** (`runner/core/manifest.py`) and shared sandbox executor (`runner/core/executor.py`).
- **Multi-Language Runner Adapters**: Python (`runner/adapters/python_adapter.py`), C++ (`runner/adapters/cpp_adapter.py`), Java (`runner/adapters/java_adapter.py`), Rust (`runner/adapters/rust_adapter.py`), central dispatcher (`runner/dispatcher.py`).
- **Compilation Diagnostics**: Syntax/compile errors emit `Verdict.COMPILE_ERROR` with stderr excerpt and 0 tests executed.
- **Multi-Language E2E Suite**: `tests/e2e/test_multi_language.py` (unit tests pass locally; full live-stack E2E re-verification with updated runner images and worker telemetry pending).

### Phase 4 — Security Hardening & Two-Container Isolation (`a782a5d`, `099be3f`, Track 1A followups) — Implemented (Host/Cluster Limits Noted)
- **Two-Container Entrypoint** (`runner/entrypoint.py`): Separates trusted `judge` (holds `/run/forgerun/attempt.json:ro`, evaluates verdicts) from untrusted `sandbox` (no hidden tests, Unix socket IPC `/ipc/judge.sock`, `PR_SET_DUMPABLE=0`).
- **Production Execution Adapter** (`services/execution-controller/adapters.py`): `KubernetesJobExecutionAdapter` enforces immutable `@sha256` image URIs, deterministic attempt Job/ConfigMap names, `409 Conflict` idempotent reconciliation, and ConfigMap `ownerReferences`. `LocalDevSubprocessAdapter` is strictly gated behind `EXECUTION_BACKEND=local-dev`.
- **Kubernetes Policies** (`deploy/`):
  - `deploy/runtimeclasses/gvisor.yaml` (`handler: runsc`)
  - `deploy/policies/pod-security-standards.yaml` (`restricted` PSS, `ResourceQuota`, `LimitRange`)
  - `deploy/policies/network-policy-runner.yaml` & `deploy/policies/network-policy-control-plane.yaml`
  - `deploy/policies/runner-job-template.yaml` (two-container `judge` + `sandbox`, UID `10001`, `readOnlyRootFilesystem: true`, `capabilities: drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`, runner node taint/toleration)
- **Digest-Pinned Runner Dockerfiles** (`runner/images/{python,cpp,java,rust}/Dockerfile`): Non-root user `10001:10001`, digest-pinned base images, pinned `pydantic==2.14.4`, extraneous privilege binaries removed, and leftover setuid/setgid bits stripped (`chmod a-s`).
- **Security Test Suite** (`tests/security/`): `test_environment_isolation.py`, `test_network_restrictions.py`, `test_filesystem_boundaries.py`, `test_privilege_escalation.py`, `test_process_limits.py`.
- **Verified Host Limitations**:
  - Live gVisor (`runsc`) kernel syscall isolation is NOT verified on this host (requires a gVisor-enabled Kubernetes node).
  - Hardened two-container Docker runs (`--network none --read-only --cap-drop ALL --security-opt no-new-privileges --user 10001:10001`) exercise container isolation without `runsc`.

### Phase 5 — Observability (In Progress — Track 1A Worker Telemetry Implemented)
- **Scheduler Telemetry** (`services/scheduler/src/metrics.rs`): JSON logs + Prometheus `/metrics` & `/healthz` on `:9100` including `forgerun_scheduler_pending_offsets`.
- **Worker Telemetry** (`services/outbox-publisher/telemetry.py`, `publisher.py`, `services/execution-controller/controller.py`, `services/result-collector/collector.py`):
  - Zero-dependency stdlib Prometheus `/metrics` + `/healthz` HTTP servers on `:9101` (outbox), `:9102` (controller), `:9103` (collector).
  - Structured JSON logs with `timestamp`, `level`, `service`, `trace_id`, `correlation_id`, `submission_id`, `attempt_id`, `event`.
  - W3C `traceparent` generation/validation and Kafka header propagation (`correlation_id`, `causation_id`, `traceparent`).
  - `execution.failed` emission on `INFRASTRUCTURE_FAILURE` and `SANDBOX_ERROR` alongside `execution.completed` (so scheduler slots are always released).
  - Standalone `if __name__ == "__main__":` entrypoints on all three worker scripts.
- **Remaining in Phase 5**: End-to-end trace/metric scrape verification with Prometheus/Grafana/Loki/OTel Collector (`observability/`), API gateway OpenTelemetry instrumentation, and dashboard alignment with emitted metric names.

---

## 4. Key Repository Files & Directory Guide

```text
.
├── ForgeRun_AI_Reference_Architecture.md    # Canonical architectural blueprint
├── docker-compose.yml                       # Postgres 16, Redis 7.2, Redpanda Kafka
├── pyproject.toml                           # pytest pythonpath and ruff config
├── packages/contracts/
│   ├── python/forgerun_contracts/           # Pydantic models, Enums, Settings
│   └── rust/src/                            # Serde models, EventEnvelope
├── services/
│   ├── api/                                 # FastAPI control plane & Alembic config
│   │   ├── alembic.ini                      # Alembic config file
│   │   ├── migrations/                      # Alembic schema versions
│   │   └── src/routes/                      # /submissions, /problems
│   ├── scheduler/                           # Custom Rust priority & fairness engine
│   │   ├── src/                             # config, engine, main, metrics, offsets, queue, quota, redis_quota
│   │   └── benches/                         # Criterion benchmarks
│   ├── execution-controller/                # ExecutionAdapter + Kafka consumer (`:9102`)
│   ├── result-collector/                    # Idempotent PG finalizer + Kafka producer (`:9103`)
│   └── outbox-publisher/                    # Transactional outbox daemon + telemetry.py (`:9101`)
├── runner/
│   ├── core/                                # executor.py, manifest.py, models.py
│   ├── adapters/                            # python, cpp, java, rust adapters
│   ├── dispatcher.py                        # Central language dispatcher
│   ├── entrypoint.py                        # Two-container judge/sandbox entrypoint
│   └── images/                              # Digest-pinned Dockerfiles (python, cpp, java, rust)
├── deploy/
│   ├── policies/                            # NetworkPolicies, Pod Security, two-container Job template
│   └── runtimeclasses/                      # gVisor runtime class definition
├── observability/                           # Prometheus, Grafana, Loki, OTel configs
├── problems/catalog/                        # two_sum.json problem definition
├── docs/
│   ├── adr/                                 # ADR-001 through ADR-010
│   ├── benchmarks/                          # scheduler_benchmarks.md
│   └── PROJECT_TRAJECTORY_REFERENCE.md      # This document
└── tests/
    ├── unit/                                # Runner, entrypoint, and adapter unit tests
    ├── integration/                         # Outbox & migration tests
    ├── e2e/                                 # Vertical slice & multi-language pipeline tests
    └── security/                            # Isolation & exploit mitigation tests
```

---

## 5. Remaining Roadmap (Honest Next Steps)

1. **Finish Phase 5 — Observability Verification**:
   - Wire Prometheus scrape configs/alerts for `:9100`–`:9103` (including `forgerun_scheduler_pending_offsets` backpressure alert) and verify live dashboards + Loki logs + OTel trace propagation end-to-end.
2. **Re-run Full Live-Stack E2E**:
   - Run `tests/e2e/` against PostgreSQL + Redpanda + Redis + Rust scheduler + Python workers (`outbox-publisher`, `execution-controller`, `result-collector`) with updated runner images.
3. **Phase 6 — Cloud Infrastructure**:
   - Terraform manifests for AWS VPC, EKS cluster (with dedicated tainted gVisor runner node group), RDS PostgreSQL, Valkey/Redis, S3, ECR, and IAM OIDC roles.
4. **Phase 7 — Reliability & Chaos**:
   - Chaos and failure injection (scheduler restarts under load, stale attempt reaper, broker disconnects, DLQ outage backpressure verification).
   - Reconciliation loop for lost/orphaned runner Jobs.
5. **Phase 8 — Load Benchmarking & Portfolio Showcase**:
   - Re-run Criterion benchmarks on hardened scheduler; run k6 API load tests (P50/P95/P99 latency distributions) and record exact measured hardware/environment details.

---

## 6. How to Run & Verify

```bash
# 1. Activate Python conda environment
source /opt/miniconda3/etc/profile.d/conda.sh && conda activate forgerun

# 2. Start Infrastructure
docker compose up -d

# 3. Run Database Migrations & Seed
alembic -c services/api/alembic.ini upgrade head
python services/api/src/db/seed.py

# 4. Run Rust Checks, Tests, and Benchmarks
cargo fmt --all --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo bench -p forgerun-scheduler --bench scheduler_bench

# 5. Run Python Lint, Format, and Tests
ruff check .
ruff format --check .
pytest tests/unit/ tests/security/ -v
```
