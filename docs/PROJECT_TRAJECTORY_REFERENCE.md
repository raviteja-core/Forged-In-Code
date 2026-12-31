# ForgeRun Project Trajectory & Master AI Reference Document

> **Purpose:** Concise, repo-grounded engineering reference summarizing the architecture, verified state across phases, key file locations, and remaining external-environment items. Always verify live checks against the codebase and CI rather than trusting static summaries.

---

## 1. Project Overview & Non-Negotiable Architecture Rules

**ForgeRun** is a distributed online code execution and judging platform.

- Canonical design spec: [`ForgeRun_AI_Reference_Architecture.md`](../ForgeRun_AI_Reference_Architecture.md)
- Stack: Python (FastAPI, SQLAlchemy, Alembic, aiokafka), Rust (custom scheduler, Tokio, rdkafka), React/TypeScript/Vite (`apps/web`), PostgreSQL 16, Redis 7.2, Redpanda/Kafka v24.1.2, Kubernetes & gVisor, Terraform, Helm, Prometheus/Grafana/Loki/OpenTelemetry.

### Non-Negotiable Rules
1. Real Kafka/Redpanda backbone (never replace with an in-process queue).
2. Real PostgreSQL 16 with Alembic migrations at `services/api/alembic.ini` (never SQLite).
3. Custom Rust scheduler (`services/scheduler/`) with per-tenant FIFO queues, head-only heap, time-indexed aging wheel, concurrency quotas, and bounded dedup cache.
4. At-least-once delivery + idempotent consumers — never claim end-to-end exactly-once.
5. No user code executed inside API, scheduler, or controller in production design (`LocalDevSubprocessAdapter` is strictly gated behind `EXECUTION_BACKEND=local-dev`).
6. No invented benchmarks — every reported number comes from executed runs with recorded hardware/environment metadata.
7. Immutable `@sha256` image digests and SHA-pinned GitHub Actions (no `:latest`, `@master`, `@main`).
8. Plain descriptive Git commit messages without conventional-commit prefixes (do not use `feat(...):`, `fix(...):`, etc.).

---

## 2. End-to-End Pipeline

```text
Browser / React UI (`apps/web`)
    | HTTP / SSE
    v
FastAPI Control Plane (`services/api`, :8000)
    | ACID tx: submissions + submission_attempts + outbox_events
    | Redis Lua sliding-window rate limiting (429)
    v
PostgreSQL 16 (:5432) -> Outbox Publisher (`services/outbox-publisher`, :9101)
    | forge.submission.created.v1 (correlation_id, causation_id, traceparent)
    v
Rust Scheduler (`services/scheduler`, :9100) <-> Redis hot quota sync
    | forge.execution.scheduled.v1 (contiguous offset watermarks + backpressure)
    v
Execution Controller (`services/execution-controller/controller.py`, :9102)
    | KubernetesJobExecutionAdapter -> ConfigMap + ephemeral Job (forge-runner, gVisor)
    |   judge container (/run/forgerun/attempt.json:ro)
    |     <-> Unix socket /ipc/judge.sock (no expected_output) <->
    |   sandbox container (NO ConfigMap, PR_SET_DUMPABLE=0, NO_NEW_PRIVS, rlimits)
    v
Result Collector (`services/result-collector`, :9103)
    | Idempotent PostgreSQL finalization + test_results
    | forge.execution.completed.v1 (always frees scheduler slot)
    | forge.execution.failed.v1 (on INFRASTRUCTURE_FAILURE / SANDBOX_ERROR)
    v
Reconciler (`services/execution-controller/reconciler.py`, :9104)
    | Stale-attempt reaper (immutable attempt_no + 1 retry), Job GC, slot-leak repair
```

---

## 3. Phase Status & Key Artifacts

- **Phase 0 — Foundations:** 11 ADRs (`docs/adr/ADR-001` through `ADR-011`, see [`docs/adr/README.md`](adr/README.md)), `docker-compose.yml`, Alembic migrations (`0001_initial_schema.py`, `0002_refresh_tokens.py`), shared Python/Rust event contracts and JSON schemas (`packages/contracts/`).
- **Phase 1 — Vertical Slice:** End-to-end Python pipeline with idempotent HTTP (`client_request_id`) and Kafka delivery (`tests/e2e/test_vertical_slice.py`).
- **Phase 2 — Scheduler Depth:** Incremental head-only `BinaryHeap` with generation-based lazy stale skipping, `BTreeMap` time-indexed aging wheel, deferred quota parking, bounded FIFO dedup cache, contiguous Kafka offset watermark tracker (`offsets.rs`), non-blocking Redis quota sync (`redis_quota.rs`), Prometheus `/metrics` (`:9100`), and Criterion benchmarks ([`docs/benchmarks/scheduler_benchmarks.md`](benchmarks/scheduler_benchmarks.md)).
- **Phase 3 — Execution Platform:** Python, C++, Java, and Rust adapters (`runner/adapters/`), runtime policy manifests (`runner/core/manifest.py`, resolving the real `rustc` sysroot binary when `rustc` is a `rustup` shim), shared sandbox executor (`runner/core/executor.py`), central dispatcher (`runner/dispatcher.py`), 6 seeded problems (`problems/catalog/`), and multi-language E2E tests (`tests/e2e/test_multi_language.py`).
- **Phase 4 — Security Hardening:** Two-container `judge` + `sandbox` isolation (`ADR-011`, `runner/entrypoint.py`), digest-pinned non-root runner Dockerfiles (`runner/images/{python,cpp,java,rust}/Dockerfile`, setuid/setgid stripped), `deploy/runtimeclasses/gvisor.yaml`, `deploy/policies/` (`pod-security-standards.yaml` pinned to `v1.31`, deny-all runner `NetworkPolicy`, control-plane policy, hardened Job template), threat model (`docs/threat-model/threat-model.md`), and `tests/security/`.
- **Phase 5 — Observability:** API + worker Prometheus `/metrics` and `/healthz` (`:8000`, `:9100`–`:9104`), structured JSON logs, W3C `traceparent`/`correlation_id` propagation, 8 Grafana dashboards (`observability/dashboards/`), 36 Prometheus alert rules (`observability/alerts/forgerun-alerts.yml`), and 8 runbooks (`docs/runbooks/`).
- **Frontend (`apps/web/`):** Matte light-paper + deep slate-teal (`#0f4c5c`) engineering workbench (Problems / History / System views, dark-slate code editor surface, live SSE console, auth modal, responsive layout, non-root Nginx Dockerfile).
- **Phase 6 — Cloud & Helm:** 7 Terraform modules (`network`, `eks`, `rds`, `redis`, `s3`, `ecr`, `iam`) across `dev`, `staging`, `prod` (`infra/terraform/`), plus Helm chart (`deploy/helm/forgerun/`) covering API, scheduler, execution-controller, reconciler, result-collector, outbox-publisher, web, PDBs, HPA/KEDA, NetworkPolicies, ResourceQuota, RuntimeClass, and digest-enforced image rendering.
- **Phase 7 — CI/CD & Supply Chain:** `.github/workflows/ci.yml` (Rust fmt/clippy/test, Ruff lint/format, blocking mypy, Python contract/API/unit/integration tests, real Rust scheduler E2E, hardened container security tests, frontend build, Terraform/Helm/Prometheus validation, and build/Trivy-scan/Syft-SBOM for all 10 container images) and `.github/workflows/deploy.yml` (AWS OIDC, ECR push, keyless Cosign sign/verify, atomic staging & protected production Helm rollouts for all 10 images; skipped on push until `AWS_DEPLOY_ROLE_ARN` is configured, fail-loud on manual dispatch).
- **Phase 8 — Reliability & Chaos:** `services/execution-controller/reconciler.py` (immutable retry attempts, infra-only retry policy, exponential backoff, Job GC, slot-leak repair, metrics on `:9104`), `tests/chaos/test_restart_and_duplicate_recovery.py`, `tests/chaos/test_retry_and_reaper.py`, and `tests/chaos/README.md`.
- **Phase 9 — Load Suite & Remaining External Work:** Repeatable k6 suite in `tests/load/` (not yet executed against a live cluster — `k6` is not installed on the dev hosts).

---

## 4. Remaining Environment-Dependent Items
- Live AWS/EKS Terraform apply, OIDC repository variables (`AWS_DEPLOY_ROLE_ARN`, cluster names, API URLs), and real ECR/Cosign deployment.
- Live Kubernetes/gVisor (`runsc`) Job execution, physical runner node drain, and AZ failover drills.
- `k6` load benchmark execution and recorded end-to-end cluster latency breakdown.
- Grafana screenshots and a 60-second failure-recovery demo recording.

---

## 5. Key Commands

```bash
# Infrastructure
docker compose up -d

# Migrations & Seed
alembic -c services/api/alembic.ini upgrade head
python services/api/src/db/seed.py

# Rust checks, tests & benchmarks
cargo fmt --all --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo bench -p forgerun-scheduler --bench scheduler_bench -- --noplot

# Python checks & tests
ruff check packages/ services/ runner/ tests/
ruff format --check packages/ services/ runner/ tests/
pytest packages/contracts/python/tests/ services/api/tests/ tests/unit/ tests/integration/ tests/chaos/ -v

# Frontend
cd apps/web && npm ci && npx tsc --noEmit && npm run build
```
