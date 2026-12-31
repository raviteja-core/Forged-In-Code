# Stale Attempts Reconciliation

## Alerts Covered
- `ForgeRunExecutionControllerDown` (`critical` — `up{job="forgerun-execution-controller"} == 0` for 1m)
- `ForgeRunResultCollectorDown` (`critical` — `up{job="forgerun-result-collector"} == 0` for 1m)
- `ForgeRunControllerErrorsHigh` (`warning` — `rate(forgerun_controller_errors_total[5m]) > 0.1` for 3m)
- `ForgeRunControllerRetriesHigh` (`warning` — `rate(forgerun_controller_retries_total[5m]) > 0.5` for 5m)
- `ForgeRunControllerJobDurationP95High` (`warning` — p95 job duration > 20s for 5m)
- `ForgeRunCollectorErrorsHigh` (`warning` — `rate(forgerun_collector_errors_total[5m]) > 0.1` for 3m)
- `ForgeRunCollectorInfraFailureRateHigh` (`critical` — `INFRASTRUCTURE_FAILURE` + `SANDBOX_ERROR` ratio > 5% for 5m)

## Impact
Attempts get stuck in non-terminal statuses (`SCHEDULED`, `STARTING`, `COMPILING`, `RUNNING`, `JUDGING`), leaving users waiting indefinitely and pinning concurrency slots in the scheduler (`forgerun_scheduler_global_running`).

## Triage Commands
```bash
# 1. Check controller and collector health/metrics
curl -s http://localhost:9102/metrics | grep '^forgerun_controller_'
curl -s http://localhost:9103/metrics | grep '^forgerun_collector_'

# 2. Find stale non-terminal attempts older than 2 minutes (runner activeDeadlineSeconds is 30s)
psql "$DATABASE_URL" -c "
  SELECT id, submission_id, attempt_no, status, pod_name, retry_count,
         scheduled_at, started_at, now() - COALESCE(started_at, scheduled_at) AS age
  FROM submission_attempts
  WHERE status NOT IN ('COMPLETED', 'FAILED', 'CANCELED', 'CANCELLED')
    AND COALESCE(started_at, scheduled_at) < now() - interval '2 minutes'
  ORDER BY age DESC
  LIMIT 50;
"

# 3. Inspect matching Kubernetes Jobs and Pods in forge-runner
kubectl -n forge-runner get jobs -l app.kubernetes.io/component=sandbox-runner --sort-by='.metadata.creationTimestamp'
kubectl -n forge-runner get pods -l app.kubernetes.io/component=sandbox-runner --field-selector=status.phase!=Succeeded

# 4. Inspect controller/collector logs and consumer group lag
kubectl -n forge-control logs -l app=forgerun-execution-controller --tail=150
kubectl -n forge-control logs -l app=forgerun-result-collector --tail=150
docker exec forgerun-redpanda rpk group describe forgerun-execution-controller
```

## Root-Cause Checklist
- [ ] **Controller or collector pod down / crash-looping:** Verify `up{job="forgerun-execution-controller"}` and `up{job="forgerun-result-collector"}`.
- [ ] **Node drain / spot eviction:** Runner pods evicted mid-execution leaving `submission_attempts` in `RUNNING` with no active pod.
- [ ] **Image pull failure or wrong immutable digest:** Check `ImagePullBackOff` / `ErrImagePull` on `forge-runner` pods; never substitute mutable tags (`latest`, `main`).
- [ ] **Kubernetes API throttling / RBAC issue:** Check `forgerun_controller_errors_total{stage=...}` for API errors creating Jobs or ConfigMaps (`runner-payload-${ATTEMPT_ID}`).
- [ ] **Database finalization failure:** Check `forgerun_collector_errors_total` and PostgreSQL connectivity/locks.
- [ ] **ConfigMap leaks:** Orphaned `runner-payload-*` ConfigMaps left behind after aborted jobs.

## Mitigation & Reconciliation
1. **Restore controller and collector first:**
   ```bash
   kubectl -n forge-control rollout status deployment/forgerun-execution-controller --timeout=120s
   kubectl -n forge-control rollout status deployment/forgerun-result-collector --timeout=120s
   ```
   When restarted, the controller consumes uncommitted offsets from `forge.execution.scheduled.v1`. Already-terminal attempts are safely skipped (`forgerun_controller_duplicates_skipped_total`).
2. **Confirm no live Job exists for stale attempts before marking terminal:**
   ```bash
   kubectl -n forge-runner get job runner-attempt-<ATTEMPT_ID>
   ```
3. **For confirmed orphaned attempts (no live Job/Pod, older than 5m):**
   Reconcile in a scoped transaction (verify exact IDs first with `SELECT`, never run an unbounded `UPDATE`):
   ```sql
   BEGIN;
   UPDATE submission_attempts
   SET status = 'FAILED',
       verdict = 'INFRASTRUCTURE_FAILURE',
       finished_at = now()
   WHERE id = '<ATTEMPT_ID>'
     AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELED', 'CANCELLED')
     AND verdict IS NULL;
   COMMIT;
   ```
   Ensure the corresponding `execution.completed` event is emitted or the scheduler concurrency slot is released if the attempt had already been dispatched.
4. **Clean up orphaned runner payload ConfigMaps only after confirming their Job is gone:**
   ```bash
   kubectl -n forge-runner get configmaps -l app.kubernetes.io/component=sandbox-runner
   ```

## Verification
- Stale non-terminal attempt query returns `0` rows older than 2 minutes.
- `forgerun_controller_errors_total` and `forgerun_collector_errors_total` rates return to baseline (`~0`).
- `INFRASTRUCTURE_FAILURE` + `SANDBOX_ERROR` ratio drops below `5%`.
- `forgerun_scheduler_global_running` matches actual active pods in `forge-runner`.

## Escalation Criteria
- Infra failure ratio stays `> 5%` for more than 10 minutes.
- Stuck attempts reappear immediately after reconciliation (indicates systemic runner image, gVisor, or node pool defect).

## Post-Incident Actions
- Verify whether automated reconciliation timeout thresholds need adjustment.
- Audit runner node pool eviction signals and ensure `backoffLimit: 0` remains enforced so retries are governed solely by the platform reliability loop.
