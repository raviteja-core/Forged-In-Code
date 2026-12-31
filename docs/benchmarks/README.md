# ForgeRun Benchmark Methodology and Results

## Non-Negotiable Rule
All performance numbers reported in documentation must come from executed benchmarks on documented hardware, OS, and toolchain configurations. Invented, interpolated, or unattributed numbers are not permitted.

## Benchmark Suite Status

| Benchmark | Harness | Status on Current Host (`2026-12-31`) | Report / Files |
| --- | --- | --- | --- |
| **Scheduler Data Structures** | Criterion.rs `0.5.1` | **Executed** (in-memory microbenchmarks of `SchedulerEngine`) | [`scheduler_benchmarks.md`](scheduler_benchmarks.md), [`services/scheduler/benches/scheduler_bench.rs`](../../services/scheduler/benches/scheduler_bench.rs) |
| **Control Plane / API Load Test** | k6 | **Not executed** (`k6` is not installed on this host; harness & thresholds authored) | [`tests/load/README.md`](../../tests/load/README.md), [`tests/load/scenarios.js`](../../tests/load/scenarios.js) |
| **End-to-End Pipeline Latency** | Full stack + K8s/gVisor | **Not executed** (requires live Kubernetes cluster with gVisor `runsc` and broker/DB load) | Planned: `Ingress -> API -> Outbox -> Kafka -> Scheduler -> Controller -> K8s Pod -> Runner -> Collector -> DB Commit` |

## Reproducing the Scheduler Benchmark

```bash
cargo bench -p forgerun-scheduler --bench scheduler_bench -- --noplot
```

Record the full Criterion output alongside `uname -a`, `lscpu`, `free -h`, `rustc --version`, and UTC timestamp when updating [`scheduler_benchmarks.md`](scheduler_benchmarks.md).
