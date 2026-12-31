# ForgeRun Production Helm Chart

Helm v2 chart deploying the ForgeRun control plane, RBAC, namespaces, `gvisor` RuntimeClass, NetworkPolicies, runner digest ConfigMap, PDBs, HPA/KEDA autoscaling, and ALB Ingress.

## Security Guarantees

- **Immutable digests enforced at render time:** `forgerun.requireDigestImage` rejects missing digests, malformed digests, and mutable tags (`latest`, `main`, `master`) for all 6 service images and all 4 language runner images (`python`, `cpp`, `java`, `rust`).
- **Two-container sandbox alignment:** Runner image digests are exported via ConfigMap `forgerun-runner-images` (`RUNNER_IMAGE_PYTHON`, `RUNNER_IMAGE_CPP`, `RUNNER_IMAGE_JAVA`, `RUNNER_IMAGE_RUST`) along with `RUNNER_NAMESPACE=forge-runner` and `RUNNER_RUNTIME_CLASS=gvisor`, aligned with `deploy/policies/runner-job-template.yaml` and `services/execution-controller/adapters.py`.
- **Restricted Pod Security Standards (v1.31):** Both `forge-runner` and `forge-control` enforce `restricted` PSS pinned to `v1.31`.
- **Zero sandbox egress / zero sandbox credentials:** `runner-complete-isolation` blocks all Ingress and Egress on sandbox Pods; no ServiceAccount or AWS permissions are created in `forge-runner`.
- **Least-privilege RBAC:** `execution-controller` gets a namespace-scoped `Role` strictly in `forge-runner` covering only `batch/jobs`, `pods`, `pods/log`, and `configmaps` (no `cluster-admin`, no `secrets`, no `pods/exec`).
- **No hardcoded secrets:** Credentials must come from `secrets.existingSecret` or External Secrets Operator (`ExternalSecret` referencing AWS Secrets Manager).

## Service & Metrics Port Mapping

Matches the live ForgeRun codebase:

| Service | Port | Env Var | Endpoints |
|---|---|---|---|
| `forgerun-api` | `8000` | — | `/api/v1/*`, `/healthz`, `/metrics` |
| `forgerun-scheduler` | `9100` | `SCHEDULER_METRICS_ADDR` | `/healthz`, `/metrics` |
| `forgerun-outbox-publisher` | `9101` | `OUTBOX_METRICS_ADDR` | `/healthz`, `/metrics` |
| `forgerun-execution-controller` | `9102` | `CONTROLLER_METRICS_ADDR` | `/healthz`, `/metrics` |
| `forgerun-result-collector` | `9103` | `COLLECTOR_METRICS_ADDR` | `/healthz`, `/metrics` |
| `forgerun-web` | `8080` | — | `/` |

## Example Render / Deploy Command

All images must be supplied as real immutable digests from CI/CD:

```bash
helm upgrade --install forgerun deploy/helm/forgerun \
  -f deploy/helm/forgerun/values-prod.yaml \
  --set global.registry="<account-id>.dkr.ecr.us-east-1.amazonaws.com" \
  --set config.s3Bucket="forgerun-prod-artifacts-<account-id>" \
  --set services.api.image.digest="sha256:<64-hex>" \
  --set services.scheduler.image.digest="sha256:<64-hex>" \
  --set services.executionController.image.digest="sha256:<64-hex>" \
  --set services.resultCollector.image.digest="sha256:<64-hex>" \
  --set services.outboxPublisher.image.digest="sha256:<64-hex>" \
  --set services.web.image.digest="sha256:<64-hex>" \
  --set runner.images.python.digest="sha256:<64-hex>" \
  --set runner.images.cpp.digest="sha256:<64-hex>" \
  --set runner.images.java.digest="sha256:<64-hex>" \
  --set runner.images.rust.digest="sha256:<64-hex>"
```

## Local Validation Status

`helm`, `kubectl`, and `kubeconform` binaries are **not installed** in the local build environment where this chart was authored. Therefore:

- `helm lint` was **NOT executed** locally.
- `helm template` was **NOT executed** locally.
- `kubeconform` / cluster dry-run validation was **NOT executed** locally.

Only static Python/PyYAML structural validation (YAML syntax on non-template manifests, `Chart.yaml`, and `values*.yaml`; digest-guard presence; mutable-tag and hardcoded-secret checks; bracket/template-delimiter balance across templates) was run locally. Run `helm lint`, `helm template` (with both valid digests and an intentional `:latest` negative test), and `kubeconform` in CI.
