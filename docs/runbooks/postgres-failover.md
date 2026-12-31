# PostgreSQL Outage & Failover

## Alerts Covered
- `ForgeRunOutboxPublisherDown` (`critical` — `up{job="forgerun-outbox-publisher"} == 0` for 1m)
- Related symptom alerts: `ForgeRunApiHighErrorRate`, `ForgeRunOutboxPendingBacklog`, `ForgeRunCollectorErrorsHigh`

## Impact
PostgreSQL is the **system of record** for `users`, `problems`, `problem_versions`, `submissions`, `submission_attempts`, `test_results`, `outbox_events`, and `idempotency_keys`. Write failures stop new submissions, outbox event emission, and result finalization.

## Triage Commands
```bash
# 1. Check PostgreSQL readiness
pg_isready -h localhost -p 5432 -U forgerun -d forgerun
docker exec forgerun-postgres pg_isready -U forgerun -d forgerun

# 2. Check active connections, locks, and long-running queries
psql "$DATABASE_URL" -c "
  SELECT state, count(*) AS cnt
  FROM pg_stat_activity
  WHERE datname = current_database()
  GROUP BY state;
"
psql "$DATABASE_URL" -c "
  SELECT pid, now() - query_start AS duration, wait_event_type, state, left(query, 120) AS query
  FROM pg_stat_activity
  WHERE datname = current_database()
    AND state <> 'idle'
    AND now() - query_start > interval '5 seconds'
  ORDER BY duration DESC;
"

# 3. Check outbox backlog & latest finalized attempt timestamp
psql "$DATABASE_URL" -c "
  SELECT count(*) AS unpublished_outbox, min(created_at) AS oldest_unpublished
  FROM outbox_events
  WHERE published_at IS NULL;
"
psql "$DATABASE_URL" -c "
  SELECT max(finished_at) AS last_finalized_attempt FROM submission_attempts;
"

# 4. Check outbox publisher status and pods
curl -s http://localhost:9101/metrics | grep '^forgerun_outbox_'
kubectl -n forge-control get pods -l app=forgerun-outbox-publisher -o wide
kubectl -n forge-control logs -l app=forgerun-outbox-publisher --tail=100
```

## Root-Cause Checklist
- [ ] **Primary instance down / unreachable:** Pod/container crash, disk full, or network policy issue (egress TCP `5432` to `forge-data`).
- [ ] **Failover completed but stale connections remain:** Services holding pooled connections to the old primary IP/endpoint.
- [ ] **Read-only standby promoted incorrectly:** Writes failing with `cannot execute ... in a read-only transaction`.
- [ ] **Connection exhaustion:** `remaining connection slots are reserved` due to unclosed sessions or excess replicas.
- [ ] **Blocking DDL / long transaction:** Lock wait blocking `outbox_events` (`FOR UPDATE SKIP LOCKED` avoids publisher contention, but table locks still block).
- [ ] **Schema migration mismatch:** Recent deploy expected columns/constraints not present in `alembic_version`.

## Mitigation & Failover Recovery
1. **Verify primary is writable before restarting clients:**
   ```bash
   psql "$DATABASE_URL" -c "SELECT pg_is_in_recovery();"
   ```
   Expected result on primary: `f` (false). If `t`, traffic is still pointed at a replica — update DNS/Service endpoint to the promoted primary.
2. **Roll restart ForgeRun control-plane services after failover to refresh DB pools:**
   ```bash
   kubectl -n forge-control rollout restart deployment/forgerun-api
   kubectl -n forge-control rollout restart deployment/forgerun-outbox-publisher
   kubectl -n forge-control rollout restart deployment/forgerun-execution-controller
   kubectl -n forge-control rollout restart deployment/forgerun-result-collector
   ```
3. **Terminate runaway blocking query (only after confirming it is safe):**
   ```sql
   SELECT pg_terminate_backend(<PID>);
   ```
4. **Verify outbox catches up without duplication bugs:**
   - Outbox publisher emits at-least-once; scheduler and execution controller deduplicate idempotently.
   - Monitor `forgerun_outbox_pending_rows` draining back to `0`.
5. **Reconcile any attempts interrupted during outage:**
   - Follow [stale-attempts-reconciliation.md](stale-attempts-reconciliation.md).

## Verification
- `pg_isready` succeeds and `SELECT pg_is_in_recovery();` returns `f`.
- `up{job="forgerun-outbox-publisher"} == 1`.
- `forgerun_outbox_pending_rows` returns near `0` and `forgerun_outbox_publish_errors_total` stops incrementing.
- Canary `POST` submission writes to `submissions`, `submission_attempts`, and `outbox_events` and completes with expected verdict.

## Escalation Criteria
- Primary unavailable or stuck in recovery for > 5 minutes.
- Any evidence of WAL corruption, split-brain primary, or missing committed rows.
- Engage DBA / infrastructure lead immediately for restore from verified backup/PITR.

## Post-Incident Actions
- Verify backup/PITR lag and restore drill status.
- Deploy `postgres_exporter` (`:9187`) to capture engine-level connections, locks, deadlocks, and replication lag (noted on Grafana dashboard `ForgeRun PostgreSQL & Redis`).
- Confirm Alembic migration safety checks prevent destructive blocking DDL in future releases.
