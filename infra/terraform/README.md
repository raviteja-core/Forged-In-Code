# ForgeRun Terraform Infrastructure (AWS)

Modular Terraform configurations for deploying ForgeRun onto AWS following `ForgeRun_AI_Reference_Architecture.md` §§12–15.

## Layout

```text
infra/terraform/
  modules/
    network/   # 3-AZ VPC (public/private/isolated), NAT, flow logs, SGs, S3/ECR/STS/Logs VPC endpoints
    eks/       # EKS 1.31, KMS secrets encryption, separate control & tainted gVisor runner node groups, IMDSv2 hop_limit=1
    rds/       # PostgreSQL 16 in isolated subnets, KMS, rds.force_ssl=1, Secrets Manager managed password
    redis/     # ElastiCache Valkey 7.2 in isolated subnets, TLS + KMS + Secrets Manager auth token
    s3/        # Versioned SSE-KMS artifacts/logs bucket, public access blocked, TLS-only policy, lifecycle rules
    ecr/       # 10 IMMUTABLE repositories with scan_on_push, KMS encryption, and lifecycle policies
    iam/       # Least-privilege EKS Pod Identity roles (NONE for forge-runner) + GitHub Actions OIDC deploy role
  environments/
    dev/       # Single NAT, single-AZ RDS/Redis, smaller instance sizing
    staging/   # Single NAT, Multi-AZ RDS/Redis, private-only EKS API
    prod/      # Multi-AZ NAT, Multi-AZ RDS/Redis, private-only EKS API, 90d flow/control logs
```

## Security Controls

- **Sandbox isolation at the cloud layer:** Dedicated `runner` Managed Node Group tainted `dedicated=runner:NoSchedule` with labels `dedicated=runner` and `sandbox.forgerun.io/gvisor-enabled=true`.
- **Metadata protection:** Both node groups enforce IMDSv2 (`http_tokens = "required"`) with `http_put_response_hop_limit = 1`, preventing pods (even if NetworkPolicy were bypassed) from reaching EC2 instance IAM metadata.
- **No AWS permissions for sandboxes:** Zero IAM roles or EKS Pod Identity associations are granted to `forge-runner`.
- **Database/cache network isolation:** RDS and ElastiCache reside in isolated subnets (no NAT/IGW routes) and accept traffic strictly from the `eks_control_nodes` security group — never from `eks_runner_nodes`.
- **Zero hardcoded secrets:** RDS uses `manage_master_user_password = true`; ElastiCache generates a random token persisted to AWS Secrets Manager; CI/CD uses GitHub Actions OIDC (no static AWS access keys).
- **Immutable registries:** All 10 ECR repositories enforce `image_tag_mutability = "IMMUTABLE"` and `scan_on_push = true`.

## Remote State Bootstrap

Create the remote state S3 bucket (versioned, SSE-KMS, public access blocked) and DynamoDB lock table (`LockID` string hash key) once per AWS account before running `terraform init`:

```bash
cd infra/terraform/environments/dev
terraform init \
  -backend-config="bucket=<STATE_BUCKET>" \
  -backend-config="dynamodb_table=<LOCK_TABLE>" \
  -backend-config="region=us-east-1"

cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your account-specific values (never commit terraform.tfvars).
terraform plan -var-file=terraform.tfvars
```

## Environment Sizing Summary

| Component | dev | staging | prod |
|---|---|---|---|
| NAT Gateways | 1 (cost control) | 1 | 3 (per AZ) |
| EKS Control Nodes | `t3.large` (1–4, desired 2) | `m6i.large` (2–6, desired 2) | `m6i.xlarge` (3–9, desired 3) |
| EKS Runner Nodes | `c6i.large` (0–3, desired 1) | `c6i.xlarge` (1–6, desired 2) | `c6i.2xlarge` (2–12, desired 3) |
| RDS PostgreSQL 16 | `db.t4g.small`, Single-AZ | `db.t4g.medium`, Multi-AZ | `db.r6g.large`, Multi-AZ |
| ElastiCache Valkey 7.2 | `cache.t4g.micro`, 1 node | `cache.t4g.small`, 2 nodes Multi-AZ | `cache.r6g.large`, 2 nodes Multi-AZ |
| EKS API Endpoint | Private (public optional via CIDR allowlist) | Private only | Private only |

Note: Kafka / MSK / Redpanda cluster provisioning is intentionally kept outside this v1 Terraform baseline so teams can choose between Amazon MSK Serverless, Redpanda Cloud, or an in-cluster StatefulSet in `forge-data` without forcing high idle cost.

## gVisor Runner AMI Note

The `runner` node group launch template includes a fail-closed MIME bootstrap script that registers `runsc` and `containerd-shim-runsc-v1` in `/etc/containerd/config.toml` and verifies the binaries exist on disk. **Production deployments should bake a pinned, SHA-256-verified `runsc` release into a custom AMI (e.g., via Packer)** rather than downloading binaries at instance boot time.

## Local Validation Status

`terraform` and `tflint` binaries are **not installed** in the local build environment where these files were authored. Therefore:

- `terraform fmt -check -recursive` was **NOT executed** locally.
- `terraform validate` was **NOT executed** locally.
- `terraform plan` / `terraform apply` were **NOT executed** against AWS.

Run `terraform fmt -check -recursive`, `terraform init -backend=false && terraform validate` per environment in CI (with `hashicorp/terraform` pinned) before applying.
