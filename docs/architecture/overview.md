# ForgeRun Architecture Overview

## 1. System Vision & Architecture

ForgeRun is an asynchronous, event-driven online code judging and execution platform engineered for durable state, at-least-once delivery with idempotent consumers, tenant-fair scheduling, and multi-layer isolation of hostile untrusted code.

```mermaid
flowchart LR
    B["Browser / React Web UI<br/>(vite:3000 / nginx:8080)"]
    A["FastAPI Control Plane<br/>(api:8000)"]
    P[("PostgreSQL 16<br/>(:5432)")]
    R[("Redis 7.2<br/>(:6379)")]
    OP["Outbox Publisher<br/>(metrics:9101)"]
    K[("Kafka / Redpanda v24.1.2<br/>(:9092 / :9644)")]
    S["Rust Scheduler<br/>(metrics:9100)"]
    C["Execution Controller<br/>(metrics:9102)"]
    RC["Result Collector<br/>(metrics:9103)"]
    REC["Reconciler<br/>(metrics:9104)*"]
    subgraph K8S["Kubernetes Job Pod (forge-runner, gVisor / runsc)"]
        JG["judge container<br/>(--mode judge, /run/forgerun/attempt.json)"]
        SB["sandbox container<br/>(--mode sandbox, NO ConfigMap)"]
        JG <-->|"Unix socket /ipc/judge.sock<br/>(no expected_output)"| SB
    end
    OT["OTel Collector<br/>(:4317 / :4318 / :8889)"]
    PR["Prometheus<br/>(:9090)"]
    LO["Loki<br/>(:3100)"]
    GF["Grafana<br/>(:3001)"]

    B -->|"HTTP / SSE"| A
    A -->|"ACID tx: submissions + outbox_events + refresh_tokens"| P
    A -->|"Lua sliding-window 429"| R
    OP -->|"poll unpublished outbox_events"| P
    OP -->|"forge.submission.created.v1"| K
    K -->|"forge.submission.created.v1"| S
    S <-->|"concurrency quotas (hot state)"| R
    S -->|"forge.execution.scheduled.v1"| K
    K -->|"forge.execution.scheduled.v1"| C
    C -->|"create ConfigMap (<=900KB) + Job"| K8S
    C -->|"execution.started / completed / failed"| K
    K -->|"execution.completed / failed"| RC
    RC -->|"idempotent finalization"| P
    REC -.->|"stale attempts / slot-leak recovery"| P
    REC -.->|"requeue / fail stuck attempts"| K
    A -.->|"OTLP + /metrics"| OT
    OP -.->|"OTLP + /metrics"| OT
    S -.->|"OTLP + /metrics"| OT
    C -.->|"OTLP + /metrics"| OT
    RC -.->|"OTLP + /metrics"| OT
    OT --> PR
    PR --> GF
    LO --> GF
```

*\* `services/execution-controller/reconciler.py` (metrics and `/healthz` on port `9104`) implements stale-attempt reaping, finished/orphaned Kubernetes Job cleanup, and missing `execution.completed` slot-leak repair. Note that `observability/prometheus/prometheus.yml` currently scrapes `8000`, `9100`, `9101`, `9102`, `9103`, `8889`, `9090`, and Redpanda `9644` (`9104` is not yet configured as a scrape target).*

## 2. Core Services & Ports

| Component | Language / Tech | Default Port(s) | Primary Responsibility |
| --- | --- | --- | --- |
| **Web UI** (`apps/web`) | React + TypeScript + Vite / Nginx | `3000` (Vite dev), `8080` (Nginx container) | Split-pane workbench, auth modal, problem viewer, SSE execution console, history, system status. Never talks directly to Postgres, Redis, Kafka, or K8s. |
| **API / Control Plane** (`services/api`) | Python + FastAPI | `8000` | Auth (bcrypt async + JWT + rotating refresh tokens), problem catalog (hidden tests stripped), submissions, idempotency keys, Redis Lua rate limiting, transactional outbox writes, SSE streaming, `/metrics`. |
| **Outbox Publisher** (`services/outbox-publisher`) | Python | `9101` (metrics) | Polls unpublished rows in `outbox_events`, propagates `correlation_id` and W3C `traceparent`, and publishes to Kafka with at-least-once semantics. |
| **Scheduler** (`services/scheduler`) | Rust (`tokio`, `rdkafka`) | `9100` (metrics) | Consumes `forge.submission.created.v1`, enforces per-tenant FIFO queues with time-indexed aging wheel, generation-based heap, deferred user parking, bounded dedup ring, and Redis-backed quotas; emits `forge.execution.scheduled.v1`. |
| **Execution Controller** (`services/execution-controller`) | Python | `9102` (metrics) | Consumes `forge.execution.scheduled.v1`, creates payload ConfigMap (`<= 900_000` bytes, `ownerReferences` to Job UID) and ephemeral two-container Kubernetes Job (or isolated dev-only adapter), emits lifecycle events. |
| **Result Collector** (`services/result-collector`) | Python | `9103` (metrics) | Consumes execution terminal events, maps verdicts/failure types, updates `submission_attempts` and `submissions` idempotently in PostgreSQL. |
| **Reconciler** (`services/execution-controller/reconciler.py`) | Python | `9104` (metrics & `/healthz`) | Reaps stale attempts (creating new retry attempt rows + outbox events atomically), cleans up finished/orphaned Kubernetes Jobs, and repairs DB-commit-before-Kafka-publish slot leaks (see `docs/runbooks/stale-attempts-reconciliation.md`). |
| **Sandbox Runner** (`runner/`) | Python entrypoint + lang images | pod-local `/ipc/judge.sock` | Two-container pod (`judge` + `sandbox`) built from digest-pinned Python, C++, Java, and Rust images (`runner/images/*/Dockerfile`). |

## 3. Kafka Topic Topology (6 Topics)

Defined in `packages/contracts/python/forgerun_contracts/config.py` with JSON Schemas under `packages/contracts/schemas/`:

| Topic | Producer | Consumer(s) | Purpose |
| --- | --- | --- | --- |
| `forge.submission.created.v1` | Outbox Publisher | Scheduler | Durable event emitted after transactional API submission commit. |
| `forge.execution.scheduled.v1` | Scheduler | Execution Controller | Assigned attempt dispatched after fairness/aging/quota admission. |
| `forge.execution.started.v1` | Execution Controller | Result Collector / Observability | Attempt execution started on a sandbox runtime. |
| `forge.execution.completed.v1` | Execution Controller | Result Collector | Attempt reached a terminal judging verdict. |
| `forge.execution.failed.v1` | Execution Controller | Result Collector | Attempt terminated due to infrastructure or sandbox error. |
| `forge.deadletter.v1` | Workers / Consumers | Ops / Replay tooling | Poison or unparseable messages quarantined for manual inspection. |

All messaging is **at-least-once**; consumers are designed and tested to be **idempotent** against duplicate delivery (see [ADR-006](../adr/ADR-006-at-least-once-idempotent-consumers.md)).

## 4. Two-Container `judge` + `sandbox` Job Flow

See [ADR-011](../adr/ADR-011-two-container-judge-sandbox-isolation.md) for the full rationale.

1. Execution Controller validates payload size (`<= 900_000` bytes), creates an idempotent payload ConfigMap (`0440`), creates the Kubernetes `Job` (`runner-attempt-<attempt_id>`, `backoffLimit: 0`, `activeDeadlineSeconds: 30`, `ttlSecondsAfterFinished: 60`), and patches ConfigMap `ownerReferences` to point at the Job UID.
2. Pod starts with `runtimeClassName: gvisor`, `shareProcessNamespace: false`, `automountServiceAccountToken: false`, `runAsNonRoot: true` (`10001:10001`), `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, and a deny-all `NetworkPolicy`.
3. `sandbox` sets `PR_SET_DUMPABLE=0`, binds `/ipc/judge.sock` (`0600`), accepts **one** connection from `judge`, closes the listener, and immediately unlinks `/ipc/judge.sock`.
4. `judge` (the only container with `/run/forgerun/attempt.json` mounted) sends `{attempt_id, language, source_code, limits}`, waits for compile confirmation, then sends one test `input` at a time — **never sending `expected_output`**.
5. `sandbox` executes untrusted code with `close_fds=True`, `SAFE_SUBPROCESS_ENV`, `NO_NEW_PRIVS`, `PR_SET_DUMPABLE=0`, `os.setsid()` process-group cleanup, streaming output caps, and `rlimits`, returning raw stdout/stderr/metrics.
6. `judge` compares output locally against hidden `expected_output` and prints a bounded single-line JSON artifact (`<= 256 KiB`) to stdout.

## 5. Authoritative Storage & Schema

- **PostgreSQL 16** (authoritative store, migrations under `services/api/migrations/versions/`):
  - `0001_initial_schema.py`: core domain tables (`users`, `problems`, `problem_versions`, `submissions`, `submission_attempts`, `outbox_events`, etc.).
  - `0002_refresh_tokens.py`: adds `refresh_tokens` (`id`, `user_id` FK cascade, unique `token_hash`, `family_id`, `expires_at`, `revoked_at`, `created_at` with indexes on `user_id` and `family_id`) for rotating refresh tokens with replay-family revocation, and adds `correlation_id` and `traceparent` columns to `outbox_events` for distributed trace continuity.
- **Redis 7.2:** ephemeral sliding-window API rate limiting (atomic Lua script) and scheduler hot-state concurrency counters.
- **Redpanda v24.1.2 (Kafka API):** durable, partitioned append-only event log.

## 6. Observability Stack

- **OpenTelemetry Collector** (`4317` gRPC, `4318` HTTP, `8889` Prometheus exporter)
- **Prometheus** (`9090`) scraping API, scheduler, outbox-publisher, execution-controller, result-collector, OTel collector, and Redpanda (`9644`)
- **Loki** (`3100`) for structured JSON logs
- **Grafana** (`3001`) provisioned with **8 dashboards** (`observability/dashboards/*.json`): `overview`, `api-control-plane`, `scheduler`, `execution-fleet`, `kafka`, `postgres-redis`, `security-sandbox`, `load-test`
- **34 Prometheus alert rules** across 5 groups in `observability/alerts/forgerun-alerts.yml`, each linked to runbooks in `docs/runbooks/` (8 operational runbooks)
