# ForgeRun k6 Load Testing Suite

Repeatable load and fault-injection load tests implementing `ForgeRun_AI_Reference_Architecture.md` §20.4 and §21.3.

All requests target the real FastAPI endpoints under `/api/v1`:
- `GET /healthz` (pre-flight check in `setup()`)
- `POST /api/v1/auth/login` or `POST /api/v1/auth/register` (`Authorization: Bearer <access_token>`)
- `GET /api/v1/problems` and `GET /api/v1/problems/{slug}`
- `POST /api/v1/submissions` (`problem_id`, `language`, `source_code`, `client_request_id`)
- `GET /api/v1/submissions/{submission_id}` (end-to-end polling until `COMPLETED` / `FAILED` or verdict set)

## Execution Status on This Host

- **`k6` is NOT installed on the dev host (`omarchy`).** No `k6 run` execution was performed here, and no benchmark numbers have been recorded or invented.
- Static syntax validation was run with Node.js (stripping `k6` built-in imports in-memory).
- Never record synthetic or estimated numbers in README/resume. Capture real JSON summaries under `tests/load/results/<scenario>-summary.json` alongside exact hardware/cluster specs.

## Scenarios (§20.4)

Default `Makefile` target (`make load`) runs `k6 run tests/load/scenarios.js`, which defaults to `SCENARIO=normal_100`.

### 1. `normal_100` — 100 concurrent virtual users with realistic think time
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=normal_100 \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  tests/load/scenarios.js
```

### 2. `burst_1000` — 1,000-submission burst (queue absorption & `429` vs `201`)
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=burst_1000 \
  -e BURST_VUS=100 \
  -e BURST_ITERATIONS=1000 \
  -e REGISTER_USERS=true \
  -e REGISTER_USER_COUNT=10 \
  tests/load/scenarios.js
```
Polling defaults to `false` for `burst_1000` so VU slots are not blocked while measuring ingestion absorption. Pass `-e POLL_RESULTS=true` to also poll completions.

### 3. `mixed_languages` — Python, C++, Java, and Rust across the problem catalog
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=mixed_languages \
  -e VUS=20 \
  -e DURATION=2m \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  tests/load/scenarios.js
```
Uses each published problem's `starter_code` from `GET /api/v1/problems/{slug}` and falls back to the embedded valid `two-sum` implementations in `lib/common.js`.

### 4. `slow_queue` — Fast + slow bounded-loop mix (head-of-line fairness & tail latency)
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=slow_queue \
  -e VUS=30 \
  -e DURATION=2m \
  -e SLOW_RATIO=0.3 \
  -e SLOW_ITERATIONS=15000000 \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  tests/load/scenarios.js
```
Tune `SLOW_ITERATIONS` for the target sandbox CPU speed so slow submissions remain valid (`ACCEPTED`) below `time_limit_ms` (default `2000` ms in catalog problems) while still adding measurable CPU work.

### 5. `duplicate_requests` — High duplicate `client_request_id` idempotency check
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=duplicate_requests \
  -e VUS=20 \
  -e DURATION=1m \
  -e DUPLICATE_RATE=0.7 \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  tests/load/scenarios.js
```
Pins each VU to a single authenticated user token so `(user_id, client_request_id)` matches identically on retries. Asserts `forgerun_duplicate_id_match_rate == 1` and `forgerun_duplicate_logical_error_total == 0`.

### 6. `scheduler_restart` — Sustained load during external scheduler kill/restart
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=scheduler_restart \
  -e ARRIVAL_RATE=5 \
  -e DURATION=3m \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  tests/load/scenarios.js
```
**Operator action required:** This script does NOT kill the scheduler itself. Start the load test, wait for steady state after `[MARKER] scheduler_restart started`, then trigger the scheduler kill/restart externally (e.g., `docker compose restart scheduler` or `kubectl rollout restart deployment/scheduler` / `tests/chaos/` once added).

### 7. `worker_drain` — Sustained load template for runner node drain / controller kill
```bash
k6 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=worker_drain \
  -e ARRIVAL_RATE=4 \
  -e DURATION=3m \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  tests/load/scenarios.js
```
**Operator action required:** Trigger runner node drain or execution-controller termination externally (e.g., `kubectl drain <runner-node> --ignore-daemonsets` or `docker stop <controller-container>`). Observe `forgerun_verdict_infra_failure_total`, `forgerun_poll_timeout_total`, and `forgerun_retry_observed_total`.

## Running with Docker (when `k6` is not installed locally)

Do **not** use mutable tags like `:latest`. Pin a specific release tag or digest of `grafana/k6`:
```bash
docker run --rm --network host \
  -v "$(pwd)/tests/load:/work" -w /work \
  grafana/k6:0.54.0 run \
  -e BASE_URL=http://localhost:8000 \
  -e SCENARIO=normal_100 \
  -e SUMMARY_PATH=results/normal_100-summary.json \
  -e AUTH_EMAIL=demo@forgerun.io \
  -e AUTH_PASSWORD="$FORGERUN_DEMO_PASSWORD" \
  scenarios.js
```
(Replace `0.54.0` with your approved pinned version/digest as needed.)

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `BASE_URL` | `http://localhost:8000` | Target ForgeRun API base URL |
| `SCENARIO` | `normal_100` | One of the 7 scenario names above |
| `AUTH_EMAIL` | `""` | Existing user email (required when `REGISTER_USERS=false`) |
| `AUTH_PASSWORD` | `""` | Existing user password (required when `REGISTER_USERS=false`; no secrets are hard-coded) |
| `REGISTER_USERS` | `false` | If `true`, register synthetic user(s) with random ephemeral passwords in `setup()` |
| `REGISTER_USER_COUNT` | `1` | Number of synthetic users to register when `REGISTER_USERS=true` |
| `PROBLEM_SLUG` | `two-sum` | Primary problem slug for single-problem scenarios |
| `MAX_DURATION_MS` | `60000` | Max polling wait per submission before counting a timeout |
| `POLL_INTERVAL_MS` | `500` | Poll cadence against `GET /api/v1/submissions/{id}` |
| `POLL_RESULTS` | `false` for `burst_1000`, `true` otherwise | Whether to poll submissions until terminal state |
| `BURST_VUS` | `100` | VU count for `burst_1000` |
| `BURST_ITERATIONS` | `1000` | Total iterations for `burst_1000` |
| `VUS` | scenario default | Override VU count for VU-based scenarios |
| `DURATION` | scenario default | Override duration (e.g. `5m`) |
| `ARRIVAL_RATE` | scenario default | Override req/s for `scheduler_restart` and `worker_drain` |
| `SLOW_RATIO` | `0.3` | Fraction of slow submissions in `slow_queue` |
| `SLOW_ITERATIONS` | `15000000` | Bounded loop count in slow Python submissions |
| `DUPLICATE_RATE` | `0.7` | Probability of replaying a prior `client_request_id` |
| `USER_THINK_MIN_S` / `USER_THINK_MAX_S` | `1.0` / `3.0` | Think-time bounds in `normal_100` |
| `SUMMARY_PATH` | `tests/load/results/<scenario>-summary.json` | JSON summary output path |

## Interpreting `201` vs `200` vs `429`

- **`201 Created` (`duplicate: false`)**: New logical submission persisted transactionally alongside initial attempt and outbox event. Counted in `forgerun_submit_201_created_total`.
- **`200 OK` (`duplicate: true`)**: Idempotent replay matching `(user_id, client_request_id)`. Returns the existing `submission_id` and `attempt_id` without creating a second logical submission. Counted in `forgerun_submit_200_duplicate_total`.
- **`429 Too Many Requests`**: Rate-limiter protection triggered (`X-RateLimit-Limit`, `X-RateLimit-Remaining`, `Retry-After`). Counted separately in `forgerun_submit_429_rate_limited_total` and `forgerun_submit_429_rate`, **not** as an unexpected server error.
  - Default API limits (`services/api/src/config.py`):
    - `RATE_LIMIT_USER_MAX=30` per `60s` per user
    - `RATE_LIMIT_IP_MAX=60` per `60s` per IP
    - `RATE_LIMIT_AUTH_IP_MAX=20` per `60s` per IP (applies to `REGISTER_USERS=true` in `setup()`)
  - To measure backend scheduler/sandbox saturation instead of Redis rate-limiter rejection, raise these limits explicitly in an isolated staging/test environment and record the exact values alongside the summary JSON.
- **Unexpected errors (5xx / 4xx other than 429 / network failures)**: Counted in `forgerun_submit_error_total` and `forgerun_submit_unexpected_error_rate`.

## Latency Breakdown (§21.3)

Queue latency is never folded into execution latency:

- `forgerun_http_submit_ms`: HTTP round-trip for `POST /api/v1/submissions`
- `forgerun_queue_wait_ms`: `scheduled_at - created_at`
- `forgerun_startup_ms`: `started_at - scheduled_at`
- `forgerun_execution_ms`: backend-reported `execution_ms` from `SubmissionDetailResponse`
- `forgerun_run_wall_ms`: `finished_at - started_at`
- `forgerun_total_e2e_ms`: `finished_at - created_at`
- `forgerun_poll_wall_ms`: client-observed wall time from submission response to terminal poll response

`slow_queue` additionally emits `forgerun_fast_queue_wait_ms`, `forgerun_slow_queue_wait_ms`, `forgerun_fast_e2e_ms`, and `forgerun_slow_e2e_ms` so head-of-line blocking is directly visible.

## Output Files & Git Note

- Ensure `tests/load/results/` exists before running (`results/.gitkeep` is committed).
- Note: The repository root `.gitignore` currently contains `lib/` (line 17), which ignores `tests/load/lib/` unless negated with `!tests/load/lib/` in `.gitignore` or force-added.
