# Sandbox & Control-Plane Security Incident

## Alerts Covered
- `ForgeRunRateLimitRejectionsSpike` (`warning` — `rate(forgerun_rate_limit_rejected_total[5m]) > 5`)
- `ForgeRunAuthFailureSpike` (`warning` — `rate(forgerun_auth_events_total{outcome="failure"}[5m]) > 1`)
- `ForgeRunSandboxTimeoutOrOomSpike` (`warning` — `TIME_LIMIT`/`MEMORY_LIMIT`/`OUTPUT_LIMIT` > 40% of finalized attempts for 5m)
- `ForgeRunSandboxErrorBurst` (`critical` — `increase(forgerun_collector_finalized_total{verdict="SANDBOX_ERROR"}[5m]) >= 5`)
- `ForgeRunRedpandaSecurityAuditErrors` (`critical` — `rate(redpanda_security_audit_errors_total[5m]) > 0`)
- `ForgeRunRedpandaAuthzDenials` (`warning` — `rate(redpanda_authorization_result{type="deny"}[5m]) > 0.1`)

## Impact
Potential credential stuffing, API abuse/DoS, malicious user code attempting resource exhaustion or sandbox escape, misconfigured isolation policy (`gvisor`, `restricted` PSS, `NetworkPolicy`), or broken broker audit logging.

## Immediate Safety Principles
- **Never** relax `pod-security.kubernetes.io/enforce: restricted`, `runner-complete-isolation` NetworkPolicy, `runtimeClassName: gvisor`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, or `capabilities.drop: [ALL]` to clear an alert.
- **Never** execute suspicious user submissions on a developer workstation or control-plane host.

## Triage Commands
```bash
# 1. Inspect recent security-related metrics
curl -s http://localhost:8000/metrics | grep -E '^forgerun_(rate_limit_rejected_total|auth_events_total)'
curl -s http://localhost:9103/metrics | grep '^forgerun_collector_finalized_total'
curl -s http://localhost:9644/public_metrics | grep -E '^redpanda_(authorization_result|security_audit_errors_total)'

# 2. Verify Kubernetes isolation controls are intact
kubectl get namespace forge-runner --show-labels
kubectl -n forge-runner get networkpolicy runner-complete-isolation -o yaml
kubectl get runtimeclass gvisor -o yaml

# 3. Check for any runner pods violating expected runtimeClass or securityContext
kubectl -n forge-runner get pods -l app.kubernetes.io/component=sandbox-runner \
  -o custom-columns='NAME:.metadata.name,RUNTIME:.spec.runtimeClassName,SA_TOKEN:.spec.automountServiceAccountToken,HOSTNET:.spec.hostNetwork,PHASE:.status.phase'

# 4. Identify accounts/submissions triggering SANDBOX_ERROR or resource limits
psql "$DATABASE_URL" -c "
  SELECT s.user_id, s.language, sa.verdict, count(*) AS cnt, max(sa.finished_at) AS last_seen
  FROM submission_attempts sa
  JOIN submissions s ON s.id = sa.submission_id
  WHERE sa.finished_at > now() - interval '30 minutes'
    AND sa.verdict IN ('SANDBOX_ERROR', 'TIME_LIMIT', 'MEMORY_LIMIT', 'OUTPUT_LIMIT', 'INFRASTRUCTURE_FAILURE')
  GROUP BY s.user_id, s.language, sa.verdict
  ORDER BY cnt DESC
  LIMIT 20;
"

# 5. Inspect runner/controller logs for denied syscalls, policy denials, or unexpected exits
kubectl -n forge-control logs -l app=forgerun-execution-controller --since=30m | grep -iE 'sandbox|denied|seccomp|gvisor|policy|oom'
```

## Root-Cause Checklist
- [ ] **Automated credential stuffing / scraping:** Elevated `forgerun_auth_events_total{outcome="failure"}` or `forgerun_rate_limit_rejected_total` from narrow IP/scope.
- [ ] **Fork bomb / memory bomb / stdout flood:** Burst of `TIME_LIMIT`, `MEMORY_LIMIT`, or `OUTPUT_LIMIT` from one or a few `user_id`s.
- [ ] **Sandbox runtime regression or escape probe:** `SANDBOX_ERROR` burst; confirm `gvisor` runtimeClass, `seccompProfile: RuntimeDefault`, and non-root UID `10001` are enforced on every runner pod.
- [ ] **Unexpected egress attempt or lateral scan:** Inspect CNI/NetworkPolicy drop logs for `forge-runner` pods (all ingress and egress must be blocked by `runner-complete-isolation`).
- [ ] **Broker ACL drift or audit outage:** `redpanda_authorization_result{type="deny"}` or `redpanda_security_audit_errors_total` rising.

## Containment & Mitigation
1. **Isolate suspect tenant(s):**
   - Temporarily tighten rate limits or revoke offending API tokens/sessions (preserve DB rows and logs for forensics — do not delete `submissions`/`submission_attempts`).
2. **If sandbox escape or policy bypass is suspected (SEV-1):**
   - Pause dispatching new jobs by scaling `forgerun-execution-controller` to `0`:
     ```bash
     kubectl -n forge-control scale deployment/forgerun-execution-controller --replicas=0
     ```
   - Terminate active runner jobs in `forge-runner` only after capturing pod descriptions/events for forensic preservation:
     ```bash
     kubectl -n forge-runner get jobs -o yaml > /tmp/forgerun-jobs-evidence.yaml
     kubectl -n forge-runner delete jobs -l app.kubernetes.io/component=sandbox-runner
     ```
   - Verify `runner-complete-isolation`, `pod-security.kubernetes.io/enforce: restricted`, and immutable runner image digests before resuming.
3. **If broker audit logging is failing:**
   - Check Redpanda disk health and audit sink configuration immediately; broker audit loss breaks incident forensics.

## Verification
- `ForgeRunSandboxErrorBurst` resolves and new canary submissions return expected verdicts under `runtimeClassName: gvisor`.
- All `forge-runner` pods report `RUNTIME=gvisor`, `SA_TOKEN=false`, `HOSTNET=false`.
- Auth failure and rate-limit rejection rates return to baseline.
- `redpanda_security_audit_errors_total` rate returns to `0`.

## Escalation Criteria
- **Immediate Security Lead / SEV-1 page:** Any evidence of host breakout, unexpected outbound traffic from `forge-runner`, unauthorized access to hidden tests (`/run/forgerun/attempt.json` mounted only in `judge` container), or `SANDBOX_ERROR` burst paired with node instability.
- **High priority:** Sustained auth failure spike targeting privileged accounts or Redpanda audit log failure > 5 minutes.

## Post-Incident Actions
- Rotate affected credentials/secrets if compromise is possible (never hardcode replacements).
- Preserve submission IDs, hashes (`source_sha256`), pod logs, and Redpanda audit logs.
- Add regression test cases or tighter cgroup/seccomp/gVisor rules and record changes in an ADR under `docs/adr/`.
