# Scheduler Criterion Benchmark Report

**Run Date:** `2026-12-31T01:46:44Z`  
**Target:** `forgerun-scheduler` (`services/scheduler/benches/scheduler_bench.rs`)  
**Command:** `cargo bench -p forgerun-scheduler --bench scheduler_bench -- --noplot`  
**Harness:** Criterion.rs `0.5.1` (`[profile.bench]` optimized release build, 100 samples, 3.0 s warmup per benchmark; gnuplot not installed, plotters backend used)

## Hardware & Software Environment (Current Run)

| Field | Value |
| --- | --- |
| **OS / Kernel** | `Linux omarchy 7.3.10-6-omarchy #1 SMP PREEMPT_DYNAMIC Wed, 23 Dec 2026 09:56:18 +0000 x86_64 GNU/Linux` |
| **CPU** | `11th Gen Intel(R) Core(TM) i3-1115G4 @ 3.00GHz` (1 socket, 2 cores, 2 threads/core = 4 logical CPUs) |
| **Memory** | 11 GiB total RAM (8.3 GiB available at capture), 11 GiB swap |
| **Rust / Cargo** | `rustc 1.100.1 (20ddd0171 2026-11-25)` / `cargo 1.100.1 (3acc79c0c 2026-11-05)` |

> **Scope note:** These are single-process, in-memory microbenchmarks of `SchedulerEngine` (no Kafka broker, Redis round-trip, or Kubernetes API latency). They measure core scheduling data-structure overhead only.

---

## 1. Current Run Results (`2026-12-31`, i3-1115G4)

All latencies are exact Criterion.rs 95% confidence intervals `[low  estimate  high]`. Effective throughput is computed strictly as `ops / estimate`.

| Benchmark | Workload | Time `[low  estimate  high]` | Effective Throughput | Outliers (of 100) |
| --- | --- | --- | --- | --- |
| `scheduler_enqueue/tenants/10` | Fresh engine + 1,000 enqueues across 10 tenants | `[238.32 µs  252.96 µs  266.18 µs]` | 3.95 M tasks/s | 10 (10.00%) |
| `scheduler_enqueue/tenants/100` | Fresh engine + 1,000 enqueues across 100 tenants | `[364.06 µs  379.13 µs  395.75 µs]` | 2.64 M tasks/s | 4 (4.00%) |
| `scheduler_enqueue/tenants/500` | Fresh engine + 1,000 enqueues across 500 tenants | `[367.66 µs  408.19 µs  461.14 µs]` | 2.45 M tasks/s | 0 |
| `scheduler_dequeue/tasks/100` | Drain 100 tasks across 50 tenants (`iter_batched`) | `[143.11 µs  147.00 µs  150.39 µs]` | 680.3 K tasks/s | 0 |
| `scheduler_dequeue/tasks/1000` | Drain 1,000 tasks across 50 tenants (`iter_batched`) | `[1.3852 ms  1.4472 ms  1.5251 ms]` | 691.0 K tasks/s | 12 (12.00%) |
| `scheduler_dequeue/tasks/5000` | Drain 5,000 tasks across 50 tenants (`iter_batched`) | `[4.3117 ms  4.6063 ms  4.9074 ms]` | 1.09 M tasks/s | 0 |
| `scheduler_duplicate_suppression` | Repeat enqueue of an already-queued `attempt_id` | `[32.456 ns  35.438 ns  38.353 ns]` | 28.22 M checks/s | 1 (1.00%) |
| `scheduler_fairness_under_spam` | Drain 12 schedulable tasks (2 spammer + 10 normal) with 198 spammer tasks deferred (`per_user_max_concurrency=2`) | `[16.184 µs  17.621 µs  19.156 µs]` | 56.8 K cycles/s | 11 (11.00%) |

### Raw Criterion Outlier Breakdown (Current Run)

- `scheduler_enqueue/tenants/10`: 2 low severe, 1 low mild, 6 high mild, 1 high severe (25k iterations)
- `scheduler_enqueue/tenants/100`: 1 high mild, 3 high severe (15k iterations)
- `scheduler_enqueue/tenants/500`: none reported (10k iterations)
- `scheduler_dequeue/tasks/100`: none reported (45k iterations)
- `scheduler_dequeue/tasks/1000`: 5 high mild, 7 high severe (2,100 iterations)
- `scheduler_dequeue/tasks/5000`: none reported (400 iterations)
- `scheduler_duplicate_suppression`: 1 high mild (111M iterations)
- `scheduler_fairness_under_spam`: 5 low mild, 5 high mild, 1 high severe (25k iterations)

---

## 2. Historical (Prior Machine)

> **Historical (prior machine):** Captured on `2026-09-29` on a different CPU and earlier `SchedulerEngine` implementation prior to the incremental heap + time-indexed aging wheel + deferred user parking refactor. Do **not** compare directly against the current run as an apples-to-apples delta.

- **Date:** `2026-09-29`
- **CPU:** `Intel(R) Core(TM) i7-9850H CPU @ 2.60GHz` (12 vCPUs)
- **OS:** Ubuntu Linux (`x86_64`)
- **Rust Toolchain:** `rustc 1.85+` (stable), Criterion.rs `0.5.1`

| Benchmark | Measured Mean Latency | Effective Throughput | Outliers |
| --- | --- | --- | --- |
| `scheduler_enqueue/tenants/10` | 110.39 µs | 9.05 M ops/sec | 9.0% |
| `scheduler_enqueue/tenants/100` | 99.45 µs | 10.05 M ops/sec | 2.0% |
| `scheduler_enqueue/tenants/500` | 140.04 µs | 7.14 M ops/sec | 2.0% |
| `scheduler_dequeue/tasks/100` | 243.79 µs | 410.2 K ops/sec | 2.0% |
| `scheduler_dequeue/tasks/1000` | 2.218 ms | 450.8 K ops/sec | 11.0% |
| `scheduler_dequeue/tasks/5000` | 10.207 ms | 489.8 K ops/sec | 6.0% |
| `scheduler_duplicate_suppression` | 26.14 ns | 38.2 M ops/sec | 4.0% |
| `scheduler_fairness_under_spam` | 21.19 µs | 47.1 K fair cycles/sec | 14.0% |

---

## 3. Algorithmic Notes (Current Implementation)

In `services/scheduler/src/engine.rs` (`SchedulerEngine`):

- **Per-tenant FIFO subqueues + head-only max-heap:** Each tenant's pending submissions live in a `VecDeque<QueuedTask>` (cleaned up when empty). Only the head of each active, non-deferred tenant sits in `candidate_heap` (`BinaryHeap<HeapCandidate>`), paired with a per-tenant `generation` counter so superseded entries are skipped lazily in $O(1)$.
- **Time-indexed aging wheel:** `aging_wheel: BTreeMap<(DateTime<Utc>, Uuid), u64>` tracks each tenant's next aging interval boundary so `try_schedule_next()` re-scores only the $K$ tenants that actually crossed an aging boundary instead of rebuilding the entire heap.
- **Deferred parking for quota-blocked tenants:** When a tenant hits `per_user_max_concurrency`, it moves into `deferred_by_user` and leaves the candidate heap until `on_attempt_completed()` unparks it.
- **Bounded FIFO deduplication cache:** `queued_attempts` and `scheduled_attempts` (`max_dedup_entries`, default `100_000`) suppress duplicate Kafka deliveries in $O(1)$ average time while bounding memory.
- **Enqueue vs dequeue trade-off:** Enqueue maintains the generation counter, `aging_wheel` entry, and `queued_attempts` set in exchange for avoiding full-heap rebuilds during `try_schedule_next()` (see `scheduler_dequeue/tasks/5000`: 4.6063 ms / 1.09 M tasks/s on 2 physical cores).
