# ADR-011: Two-Container Judge and Sandbox Isolation for Hidden Test Cases

**Status:** Accepted  
**Date:** 2026-12-30  
**Deciders:** ForgeRun Engineering Team  

## Context
In a single-container online judge runner, the trusted harness reads the attempt payload (containing hidden test inputs and `expected_output` values), compiles untrusted code, runs it, and compares stdout against `expected_output` inside the same container mount namespace and filesystem view. Even when running as a non-root user with `rlimits`, `NO_NEW_PRIVS`, and `PR_SET_DUMPABLE=0`, any vulnerability or path-discovery flaw inside the sandbox (or misconfigured file permission on the payload mount) puts hidden test cases at risk of exfiltration. Additionally, mounting the full attempt ConfigMap directly into the container that executes user code couples trusted grading logic with untrusted process execution.

At the same time, ForgeRun still runs each attempt as an ephemeral Kubernetes `Job` (`ADR-003`) under gVisor (`ADR-004`) with a strict zero-network `NetworkPolicy`, no ServiceAccount token (`automountServiceAccountToken: false`), and Kubernetes' 1 MiB ConfigMap data ceiling.

## Decision
ForgeRun splits each sandbox runner Kubernetes `Job` Pod into **two distinct containers** built from the same digest-pinned runner image (`runner/images/<lang>/Dockerfile`), orchestrated by `services/execution-controller/adapters.py` and defined in `deploy/policies/runner-job-template.yaml` and `runner/entrypoint.py`:

1. **`judge` container (`--mode judge`) — Trusted Grader**
   - Mounts `/run/forgerun/attempt.json` (read-only ConfigMap, mode `0440`, capped at `MAX_PAYLOAD_BYTES = 900_000` bytes with `ownerReferences` pointing to the Job UID for automatic Kubernetes garbage collection).
   - Mounts the pod-local `emptyDir` IPC volume at `/ipc`.
   - **Never compiles or executes user code.**
   - Connects to `/ipc/judge.sock` and sends `{attempt_id, language, source_code, limits}` (`init`), followed by one test case `input` at a time (`run_test`). **`expected_output` never crosses the IPC socket.**
   - Evaluates verdicts inside `judge` and writes a bounded single-line JSON result artifact (`MAX_ARTIFACT_BYTES = 256 * 1024`) to stdout.

2. **`sandbox` container (`--mode sandbox`) — Untrusted Execution**
   - Mounts **only** `/ipc`, `/workspace`, and `/tmp`. The payload ConfigMap (`/run/forgerun/attempt.json`) is **not mounted** in `sandbox`.
   - Calls `prctl(PR_SET_DUMPABLE, 0)` immediately at startup to disable core dumps and restrict `/proc/<pid>/{mem,fd}` access.
   - Creates `/ipc/judge.sock` (`chmod 0o600`), accepts **exactly one** connection from `judge`, immediately closes the listening socket, and **unlinks `/ipc/judge.sock`**.
   - Compiles and executes untrusted user code with `close_fds=True`, sanitized environment (`SAFE_SUBPROCESS_ENV`), `PR_SET_NO_NEW_PRIVS`, `PR_SET_DUMPABLE=0`, process-group isolation (`os.setsid()` + `killpg`), streaming byte caps, and `rlimits` (`RLIMIT_CORE`, `RLIMIT_FSIZE`, `RLIMIT_CPU`, `RLIMIT_AS`, `RLIMIT_NPROC`).
   - Returns raw stdout/stderr excerpts and resource metrics over the socket back to `judge`.

3. **Pod-Level Boundaries**
   - `shareProcessNamespace: false` prevents `sandbox` from inspecting `judge` processes via `/proc`.
   - `automountServiceAccountToken: false`, `hostNetwork: false`, `hostPID: false`, `hostIPC: false`, `runAsNonRoot: true` (`10001:10001`), `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, and `runtimeClassName: gvisor`.
   - Single-process `--mode standalone` is retained strictly for local unit tests and trusted harnesses and is never invoked by `KubernetesJobExecutionAdapter`.

## Alternatives Considered
- **Single-container runner with `chmod 0400` payload owned by a different UID:** Requires either running the entrypoint as UID 0 to drop privileges (violating `runAsNonRoot: true` / Pod Security `restricted`) or granting `CAP_SETUID`/`CAP_SETGID` (violating `capabilities.drop: ["ALL"]`).
- **Fetching hidden test cases over HTTP from the API:** Requires granting runner pods egress network access and an auth credential to call the control plane, violating the deny-all `NetworkPolicy` and zero-credential runner guarantee.
- **Two separate Kubernetes Pods communicating over TCP/Pod network:** Requires network ingress/egress exceptions, doubles scheduling/cold-start latency, and breaks atomic Job lifecycle and co-located `emptyDir` IPC.

## Consequences
- **Positive:**
  - Hidden test inputs for unexecuted tests and all `expected_output` values are physically absent from the `sandbox` container's mount namespace.
  - Even full user-space compromise of the compiled binary or language interpreter inside `sandbox` cannot read `/run/forgerun/attempt.json` or inspect the `judge` container's memory (`shareProcessNamespace: false`, `PR_SET_DUMPABLE=0`).
  - Both containers reuse the exact same digest-pinned runner image, avoiding extra image build/scan/sign overhead in CI/CD.
  - ConfigMap `ownerReferences` delegate payload cleanup cleanly to Kubernetes garbage collection when the Job TTL expires.
- **Negative / Trade-offs:**
  - Slight per-attempt memory and CPU reservation overhead for the lightweight `judge` sidecar (`50m` CPU / `64Mi` memory request; `100m` CPU / `128Mi` limit).
  - Additional IPC framing complexity (`MAX_IPC_FRAME_BYTES = 2 MiB`) and container lifecycle coordination when `sandbox` crashes or OOMs mid-test.
  - Kubernetes Job payload ConfigMaps are bounded to `900_000` bytes (below etcd's 1 MiB limit); larger test suites would require a separate artifact delivery design.

## Security Impact
- Eliminates direct filesystem and `/proc` access to hidden test cases from untrusted user code.
- Closes reconnect/hijack attacks against the Unix domain socket via `0o600` permissions, single `accept()`, immediate listener close, and `unlink()`.
- Keeps `judge` isolated from user-code execution while enforcing identical `restricted` Pod Security Standard controls on both containers.
- **Residual risk:** Both containers run under UID `10001` within the same pod, and a compromised child inside `sandbox` that escapes its subprocess boundary (or intercepts stdout) could still spoof output for the single test case currently executing—it cannot, however, read hidden `expected_output` values or future test inputs.

## Operational Impact
- Result collection reads structured single-line JSON output specifically from the `judge` container logs (`container=judge`).
- Pod diagnostics must inspect both `judge` and `sandbox` container exit codes/termination reasons (e.g., `OOMKilled` in `sandbox` vs. IPC EOF or timeout in `judge`).
- Local development harnesses without Kubernetes use `--mode standalone` or hardened Docker containers, which do not mirror the full two-container Kubernetes pod topology unless explicitly run in split-container mode.
