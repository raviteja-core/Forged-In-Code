import json
import shutil
import subprocess
from uuid import uuid4

import pytest
from forgerun_contracts.enums import Language, Verdict

from runner.core.models import ExecutionLimits, TestCase
from runner.dispatcher import execute_submission

RUNNER_IMAGE = "forgerun-runner-python:stage1a"


def test_fork_bomb_mitigated():
    # Enforce real concurrent process-limit exhaustion inside a hardened container (--pids-limit 32).
    if shutil.which("docker") is None:
        pytest.fail("Docker is required to verify real cgroup --pids-limit fork-bomb containment")

    inspect = subprocess.run(
        ["docker", "image", "inspect", RUNNER_IMAGE],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if inspect.returncode != 0:
        pytest.fail(
            f"Hardened runner image {RUNNER_IMAGE} is not built. "
            f"Build via: docker build -f runner/images/python/Dockerfile -t {RUNNER_IMAGE} ."
        )

    attempt_id = str(uuid4())
    fork_bomb_py = r"""
import os
import sys
import time

children = []
try:
    for _ in range(200):
        pid = os.fork()
        if pid == 0:
            # Close inherited stdout/stderr so parent result flushes immediately.
            try:
                os.close(1)
                os.close(2)
            except OSError:
                pass
            time.sleep(2)
            os._exit(0)
        children.append(pid)
    print("UNBOUNDED_FORKS_ALLOWED")
    sys.exit(0)
except BlockingIOError as exc:
    print(f"FORK_BLOCKED_EAGAIN:{exc.errno}:SPAWNED={len(children)}", flush=True)
    sys.exit(1)
finally:
    for pid in children:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    for pid in children:
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
"""
    payload = {
        "attempt_id": attempt_id,
        "language": "python",
        "source_code": fork_bomb_py,
        "test_cases": [{"input": "", "expected_output": "UNBOUNDED_FORKS_ALLOWED"}],
        "limits": {"time_limit_ms": 2000, "memory_limit_mb": 64, "max_output_bytes": 4096},
    }
    proc = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "32",
            "--memory",
            "128m",
            "--user",
            "10001:10001",
            "--tmpfs",
            "/workspace:rw,nosuid,nodev,uid=10001,gid=10001,mode=0700",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,uid=10001,gid=10001,mode=0700",
            RUNNER_IMAGE,
            "--mode",
            "standalone",
            "--attempt-id",
            attempt_id,
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"Runner failed unexpectedly: {proc.stderr} {proc.stdout}"
    artifact = json.loads(proc.stdout.strip().splitlines()[-1])
    assert artifact["verdict"] in (Verdict.RUNTIME_ERROR.value, Verdict.TIME_LIMIT.value)
    assert artifact["verdict"] != Verdict.ACCEPTED.value
    stdout_excerpt = artifact["test_results"][0]["stdout_excerpt"] or ""
    assert "FORK_BLOCKED_EAGAIN" in stdout_excerpt
    assert "UNBOUNDED_FORKS_ALLOWED" not in stdout_excerpt


def test_memory_exhaustion_mitigated():
    source_py = r"""
# Attempt to allocate 500MB when limit is 64MB
chunks = []
for _ in range(100):
    chunks.append(b"M" * (5 * 1024 * 1024))
print("MEMORY_ALLOCATED")
"""
    limits = ExecutionLimits(memory_limit_mb=64, time_limit_ms=1000)
    res = execute_submission(
        Language.PYTHON,
        source_py,
        [TestCase(input="", expected_output="MEMORY_ALLOCATED")],
        limits,
    )
    # Must fail with MemoryError (RUNTIME_ERROR) or TIME_LIMIT, not succeed
    assert res.verdict in (Verdict.RUNTIME_ERROR, Verdict.TIME_LIMIT)


def test_infinite_loop_mitigated():
    source_cpp = r"""
int main() {
    while (1) {}
    return 0;
}
"""
    limits = ExecutionLimits(time_limit_ms=300)
    res = execute_submission(
        Language.CPP,
        source_cpp,
        [TestCase(input="", expected_output="")],
        limits,
    )
    assert res.verdict == Verdict.TIME_LIMIT
