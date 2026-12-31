# Deployment Rollback

## Alerts Covered
- `ForgeRunApiDown` (`critical` — `up{job="forgerun-api"} == 0` for 1m)
- `ForgeRunApiHighErrorRate` (`warning` — API 5xx ratio > 5% for 5m)
- Also triggered manually when any post-deploy regression affects scheduler, outbox publisher, execution controller, or result collector.

## Impact
Users see HTTP 5xx errors, failed submissions, or degraded execution throughput immediately following a release.

## Golden Rules
- **Restore service first; debug root cause after rollback.**
- **Never deploy mutable tags (`latest`, `main`, `master`).** Roll back to a verified previous revision or immutable SHA256 image digest.
- **Check database migrations before rolling back application code** — only roll back code directly if the previous revision is schema-compatible with current tables.

## Triage Commands
```bash
# 1. Verify API health & current error breakdown
curl -i http://localhost:8000/healthz
curl -sG 'http://localhost:9090/api/v1/query' \
  --data-urlencode 'query=sum by (method, route, status) (rate(forgerun_http_requests_total{status=~"5.."}[5m]))'

# 2. Check recent rollout history and pod states in forge-control
kubectl -n forge-control rollout history deployment/forgerun-api
kubectl -n forge-control get deployments -o wide
kubectl -n forge-control get pods -o wide
kubectl -n forge-control describe pods -l app=forgerun-api | tail -n 50

# 3. Check logs from failing new pods
kubectl -n forge-control logs -l app=forgerun-api --tail=150

# 4. Check current Alembic schema version in PostgreSQL
psql "$DATABASE_URL" -c "SELECT * FROM alembic_version;"
```

## Rollback Procedure
1. **Confirm the regression correlates with a recent deployment** (`rollout history`, image digest change, config change).
2. **Roll back the affected deployment(s) in `forge-control`:**
   ```bash
   # API control plane
   kubectl -n forge-control rollout undo deployment/forgerun-api
   kubectl -n forge-control rollout status deployment/forgerun-api --timeout=120s

   # Only if also impacted by the same release:
   # kubectl -n forge-control rollout undo deployment/forgerun-scheduler
   # kubectl -n forge-control rollout undo deployment/forgerun-outbox-publisher
   # kubectl -n forge-control rollout undo deployment/forgerun-execution-controller
   # kubectl -n forge-control rollout undo deployment/forgerun-result-collector
   ```
   To target an explicit known-good revision:
   ```bash
   kubectl -n forge-control rollout undo deployment/forgerun-api --to-revision=<N>
   ```
3. **If a runner image digest change caused `SANDBOX_ERROR` or `INFRASTRUCTURE_FAILURE`:**
   - Revert `RUNNER_IMAGE_URI` to the previous immutable `@sha256:<digest>` in `forgerun-execution-controller` config and restart the controller.
   - Follow [sandbox-security-incident.md](sandbox-security-incident.md) if any isolation control regressed.
4. **If an incompatible database migration already ran:**
   - Do **not** blindly run destructive downgrades (`alembic downgrade`) on production data without lead/DBA sign-off and backup verification.
   - Prefer shipping a forward-compatible fix or hotfix migration.

## Verification
- `up{job="forgerun-api"} == 1` and `/healthz` returns HTTP `200`.
- HTTP 5xx ratio (`forgerun_http_requests_total{status=~"5.."}` / total) drops below `1%` over 5m.
- `ForgeRunApiDown` and `ForgeRunApiHighErrorRate` alerts clear.
- End-to-end smoke check: submit a known-good solution and confirm `ACCEPTED` verdict flows through outbox -> scheduler -> controller -> collector.
- Verify no new `forgerun_outbox_pending_rows` or `forgerun_scheduler_queue_depth` buildup.

## Escalation Criteria
- Rollback does not stabilize error rate within 5 minutes (investigate downstream dependency outages: [postgres-failover.md](postgres-failover.md), [redis-outage.md](redis-outage.md), [kafka-lag-and-dlq.md](kafka-lag-and-dlq.md)).
- Schema mismatch prevents previous revision from starting.

## Post-Incident Actions
- Document the faulty image digest/commit SHA and mark it blocked from re-deploy.
- Record root cause, customer impact window, and missing pre-release gate (unit/integration/canary check).
- Add automated regression test coverage before re-attempting rollout.
