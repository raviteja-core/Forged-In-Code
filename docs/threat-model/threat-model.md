# ForgeRun Threat Model & Security Posture

## 1. Threat Profile

All submitted source code is treated as hostile by default. Primary attack vectors addressed:

- **Hidden Test Exfiltration:** Reading `/run/forgerun/attempt.json` or inspecting grader process memory / `/proc/<pid>/fd` to steal `expected_output` values.
- **Host Resource Exhaustion:** CPU spinning, memory bombing, fork bombs, pipe/stdout flooding, and disk exhaustion.
- **Privilege Escalation & Container Breakout:** Setuid binaries, capability abuse, Linux kernel syscall exploits, writable root filesystems, and host namespace escapes.
- **Information Disclosure (Secrets & Env):** Reading control-plane environment variables, `PYTHONPATH`, cloud metadata (`169.254.169.254`), Kubernetes ServiceAccount tokens, or hidden test fixtures via public API responses.
- **Network Attacks:** Outbound botnet/C2 traffic, SSRF, and lateral movement inside cluster VPC subnets.
- **Authentication & API Abuse:** Credential stuffing, timing-based user enumeration, JWT algorithm confusion or missing claims, refresh token replay, forged `X-Forwarded-For` headers, CORS misconfiguration, and burst DoS.
- **Supply-Chain Tampering:** Mutable container tags (`latest`), unpinned GitHub Actions, vulnerable base images, and unsigned artifacts.
- **Tenant Starvation:** Flooding the submission queue to monopolize runner capacity.

---

## 2. Implemented & Verified Controls (Stages 1A–2)

### 2.1 Two-Container `judge` + `sandbox` Hidden-Test Isolation
Defined in `deploy/policies/runner-job-template.yaml`, `runner/entrypoint.py`, and `services/execution-controller/adapters.py` (see [ADR-011](../adr/ADR-011-two-container-judge-sandbox-isolation.md)):
- **Physical mount separation:** The payload ConfigMap (`/run/forgerun/attempt.json`, read-only `0440`) is mounted **only** into the `judge` container and is completely absent from `sandbox`.
- **No user code in `judge`:** `judge` only validates the payload, sends `{attempt_id, language, source_code, limits}` and one test `input` at a time over `/ipc/judge.sock`, evaluates verdicts, and emits a bounded single-line JSON artifact (`MAX_ARTIFACT_BYTES = 256 KiB`). **`expected_output` never crosses the IPC socket.**
- **Process isolation:** `shareProcessNamespace: false` prevents `sandbox` from traversing `judge`'s `/proc` entries.
- **Non-dumpable processes:** `prctl(PR_SET_DUMPABLE, 0)` is applied inside `sandbox` at startup and inside every child `preexec_fn`, disabling core dumps and hardening `/proc/<pid>/{mem,fd}`.
- **Single-accept unlinked IPC socket:** `sandbox` binds `/ipc/judge.sock` with mode `0600`, accepts exactly **one** client connection, closes the listening socket, and immediately calls `unlink()`.
- **Bounded payload & GC hygiene:** Payload ConfigMaps are capped at `MAX_PAYLOAD_BYTES = 900_000` bytes (strictly below Kubernetes' 1 MiB etcd limit) and patched with `ownerReferences` pointing to the Job UID so Kubernetes GC deletes them upon Job TTL expiry.

### 2.2 Compile-Time & Subprocess Environment Isolation
Defined in `runner/core/manifest.py`, `runner/core/executor.py`, and `runner/images/*/Dockerfile`:
- **Sanitized environment:** Every compile and execution subprocess receives `SAFE_SUBPROCESS_ENV` only (`PATH`, `LANG=C.UTF-8`, `LC_ALL=C.UTF-8`, `HOME=/tmp`, `RUST_BACKTRACE=0`) with `close_fds=True`, stripping host secrets and `PYTHONPATH`.
- **Rust toolchain shim bypass:** `runner/images/rust/Dockerfile` creates a direct symlink `/usr/local/bin/rustc -> /usr/local/rustup/toolchains/*/bin/rustc` so compilation runs without relying on `rustup` proxy shims or writable toolchain metadata.
- **Sandboxed compilation (`run_sandboxed_compile`):** Compilers execute inside the same `preexec_fn` boundary with dedicated `RLIMIT_FSIZE` (`COMPILE_FSIZE_BYTES = 64 MiB`), `RLIMIT_CPU`, `RLIMIT_AS` (where runtime-compatible), `RLIMIT_NPROC`, `PR_SET_NO_NEW_PRIVS`, `PR_SET_DUMPABLE=0`, and bounded compile output (`MAX_COMPILE_OUTPUT_BYTES = 256 KiB`).

### 2.3 Privilege Dropping & Image Hardening
- **Unprivileged namespace wrapping (non-container / dev fallback):** `wrap_with_sandbox()` invokes `unshare --map-user=65534 --map-group=65534 -n -- setpriv --no-new-privs --`. It explicitly **refuses** to fall back to `unshare -r -n` (which maps the caller to UID 0 inside the user namespace) and fails closed if `unshare` lacks `--map-user=65534`.
- **Container hardening:** All runner images run as non-root `10001:10001` (`runner`) with `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities: { drop: ["ALL"] }`, `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`, `hostNetwork: false`, `hostPID: false`, and `hostIPC: false`.
- **Zero setuid/setgid binaries:** All 4 runner Dockerfiles (`python`, `cpp`, `java`, `rust`) remove `/usr/bin/chfn`, `/usr/bin/chsh`, and `/usr/bin/passwd`, and strip all `4000`/`2000` mode bits via `find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} +`.
- **Hardened base digests:** All 4 runner Dockerfiles pin immutable `@sha256:...` base image digests (no mutable tags).

### 2.4 Resource Exhaustion Bounds
- **Process / fork-bomb limits:** Runner container launch guidelines enforce `--pids-limit 32` (Python) / `--pids-limit 64` (C++, Java, Rust), layered with `RLIMIT_NPROC` in `make_preexec_fn()`.
- **CPU, memory, core, file size limits:** `RLIMIT_CORE = 0`, `RLIMIT_FSIZE`, `RLIMIT_CPU`, and `RLIMIT_AS` (applied for native/Python targets; JVM relies on heap flags + container cgroup memory limits).
- **Streaming output byte caps:** `selectors.DefaultSelector`-based streaming reader kills the entire process group (`os.killpg(pid, SIGKILL)`) immediately when stdout/stderr crosses configured byte limits, neutralizing pipe/disk floods.
- **Kubernetes bounds:** `LimitRange` (`deploy/helm/forgerun/templates/resource-quota.yaml` & `values.yaml`) caps runner containers at `maxMemory: "2Gi"` (`2048Mi`), default `512Mi`, with `backoffLimit: 0`, `activeDeadlineSeconds: 30`, and `ttlSecondsAfterFinished: 60` on every Job.

### 2.5 API, Authentication & Rate-Limiting Controls
- **Bcrypt async + timing equalization:** `services/api/src/auth.py` runs `bcrypt.hashpw`/`bcrypt.checkpw` directly via `asyncio.to_thread()` (no event-loop blocking) and verifies against a precomputed `_DUMMY_BCRYPT_HASH` when an email is not found to equalize login latency and mitigate user enumeration. Passwords > 72 UTF-8 bytes are rejected cleanly.
- **Strict JWT validation:** `JWT_ALGORITHM` is validated against an explicit allowlist (`HS256`, `HS384`, `HS512`). Production refuses startup with missing, short (< 32 bytes), or placeholder secrets. `decode_access_token()` enforces `require_exp`, `require_iat`, `require_sub`, issuer, audience, and `typ == "access"`.
- **Refresh token rotation & replay family revocation:** `0002_refresh_tokens` stores SHA-256 hashes of opaque refresh tokens grouped by `family_id`. `/auth/refresh` locks rows with `SELECT ... FOR UPDATE`, rotates on every use, and if a revoked token is replayed, **immediately revokes the entire `family_id`** and emits `auth.refresh_replay_detected`.
- **Proxy-gated client IP extraction:** `hash_client_ip()` only reads `X-Forwarded-For` when `trust_proxy_headers` is explicitly enabled and selects the hop offset by `trusted_proxy_count`, then SHA-256-hashes the IP before storing Redis keys.
- **Atomic Redis Lua sliding-window rate limiting:** `services/api/src/rate_limit.py` executes a single Lua script (`ZREMRANGEBYSCORE`, `ZCARD`, `ZADD`, `PEXPIRE`) returning HTTP `429` with `Retry-After` headers.
- **Strict CORS & hidden-test stripping:** Wildcard `*` is rejected in production when `allow_credentials=True`. `_extract_public_manifest()` in `services/api/src/routes/problems.py` explicitly projects only public fields (`examples`, `statement_md`, `constraints`, `starter_code`, `test_case_count`) and never exposes `test_cases`.

### 2.6 Cloud, Kubernetes & Supply-Chain Posture
- **Node & runtime isolation:** Dedicated EKS runner node group (`infra/terraform/modules/eks/main.tf`) tainted `dedicated=runner:NoSchedule`, labeled `dedicated=runner` and `sandbox.forgerun.io/gvisor-enabled=true`, with pre-baked gVisor (`runsc`, `containerd-shim-runsc-v1`, `network = "sandbox"`, `platform = "systrap"`).
- **IMDSv2 & zero runner AWS permissions:** Both control and runner EC2 launch templates enforce `http_tokens = "required"` and `http_put_response_hop_limit = 1`, preventing pods from reaching instance metadata. The `runner_nodes` IAM role attaches **only** `AmazonEKSWorkerNodePolicy`, `AmazonEKS_CNI_Policy`, and `AmazonEC2ContainerRegistryReadOnly` (no RDS, Redis, S3, or Secrets Manager access). Control-plane AWS access uses **EKS Pod Identity** (`eks-pod-identity-agent`).
- **Network isolation:** Amazon VPC CNI `enableNetworkPolicy = "true"` enforces Kubernetes `NetworkPolicy` denying ingress and egress from `forge-runner` pods (`deploy/policies/network-policy-runner.yaml`).
- **CI/CD hardening:** All 16 unique GitHub Actions across `.github/workflows/ci.yml` and `.github/workflows/deploy.yml` are pinned to full commit SHAs. AWS deploys use **GitHub OIDC federation** (`id-token: write`, no long-lived AWS keys). Container images are deployed by immutable digest only, scanned with **Trivy**, accompanied by **Syft/Anchore SPDX SBOMs**, and signed/verified keylessly with **Sigstore Cosign**.

---

## 3. Residual Risks & Honest Limitations

| Risk / Limitation | Impact | Mitigation / Rationale |
| --- | --- | --- |
| **Local dev host has no gVisor (`runsc`)** | Local execution shares the host Linux kernel instead of gVisor's user-space Sentry. | Production/staging Terraform & Helm default to `runtimeClassName: gvisor`; local runs fail closed on missing `unshare --map-user=65534` and explicitly document the non-gVisor limitation. |
| **Refresh token in `localStorage` (`apps/web/src/api.ts`)** | Vulnerable to theft if an XSS flaw occurs on the web origin (access token is kept in memory only). | Conscious trade-off for cross-origin/API ergonomics in v1; mitigated by short-lived access tokens, refresh rotation + replay-family revocation, and strict CSP/escaping. Moving refresh tokens to `HttpOnly; Secure; SameSite=Strict` cookies is a hardening follow-up. |
| **DB-commit-before-Kafka-publish / slot-leak crash window** | If the scheduler or controller crashes between updating Redis/DB quota state and publishing/ack'ing Kafka, an attempt or concurrency slot can stall. | At-least-once replay handles duplicates safely; stale attempts and leaked slots are recovered by the reconciliation loop (`docs/runbooks/stale-attempts-reconciliation.md`). |
| **Same-UID `judge` vs. `sandbox` single-test spoofing** | Both containers run as UID `10001` inside the pod; if untrusted code escaped its subprocess boundary inside `sandbox`, it could fabricate stdout for the single test case currently executing over the open IPC channel. | `judge` never sends `expected_output` or future test inputs, `shareProcessNamespace: false`, and `/ipc/judge.sock` is unlinked after single accept—blocking hidden test exfiltration across tests. |
| **No `javac`/`java`, `kubectl`, `terraform`, `helm`, `trivy`, `syft`, `cosign`, or `k6` on current dev host** | Live EKS apply, runtime gVisor verification, container signing, and Java host execution cannot be executed locally on this machine. | Those checks run in GitHub Actions CI/CD pipelines (or staging AWS) rather than being skipped or weakened. |
