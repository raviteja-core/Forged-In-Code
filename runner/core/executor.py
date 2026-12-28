import ctypes
import math
import os
import resource
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

from forgerun_contracts.enums import Verdict

from runner.core.manifest import SAFE_SUBPROCESS_ENV, wrap_with_sandbox
from runner.core.models import ExecutionLimits, SingleTestResult, TestCase

PR_SET_DUMPABLE = 4
PR_SET_NO_NEW_PRIVS = 38
MAX_COMPILE_OUTPUT_BYTES = 256 * 1024
COMPILE_FSIZE_BYTES = 64 * 1024 * 1024

# Load libc once at module import time (never inside preexec_fn after fork()).
_LIBC = ctypes.CDLL("libc.so.6", use_errno=True) if sys.platform.startswith("linux") else None


def get_workspace_parent() -> str | None:
    """Prefers `/workspace` over memory-backed `/tmp` when running inside runner containers."""
    if os.path.isdir("/workspace") and os.access("/workspace", os.W_OK):
        return "/workspace"
    return None


def _apply_no_new_privs() -> None:
    if _LIBC is None:
        return
    if _LIBC.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")


def set_not_dumpable() -> None:
    """Disables core dumps and restricts /proc/<pid>/{mem,fd} access via PR_SET_DUMPABLE=0."""
    if _LIBC is None:
        return
    if _LIBC.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_DUMPABLE, 0) failed: {os.strerror(err)}")


def make_preexec_fn(
    limits: ExecutionLimits,
    apply_memory_limit: bool = True,
    *,
    fsize_override: int | None = None,
    cpu_secs_override: int | None = None,
):
    """Builds a preexec hook enforcing process group isolation, NO_NEW_PRIVS, non-dumpable, and rlimits."""
    mem_bytes = limits.memory_limit_mb * 1024 * 1024
    fsize = fsize_override if fsize_override is not None else max(limits.max_output_bytes * 4, 4096)
    cpu_secs = (
        cpu_secs_override
        if cpu_secs_override is not None
        else max(1, math.ceil(limits.time_limit_ms / 1000.0) + 1)
    )
    max_procs = limits.max_processes

    def _preexec() -> None:
        # New session/process group so timeout, output limit, or finally cleanup reaps the entire tree.
        os.setsid()
        _apply_no_new_privs()
        set_not_dumpable()
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_secs, cpu_secs))
        if apply_memory_limit:
            resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        if max_procs is not None:
            resource.setrlimit(resource.RLIMIT_NPROC, (max_procs, max_procs))

    return _preexec


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@dataclass
class ProcessOutcome:
    verdict: Verdict
    stdout_text: str
    stderr_text: str
    execution_ms: int
    cpu_ms: int
    peak_memory_bytes: int
    returncode: int | None
    timed_out: bool = False
    output_limit: bool = False


def run_sandboxed_process(
    cmd: list[str],
    cwd: str,
    stdin_data: str,
    limits: ExecutionLimits,
    apply_memory_limit: bool = True,
    *,
    fsize_override: int | None = None,
    cpu_secs_override: int | None = None,
    max_stderr_keep: int | None = None,
) -> ProcessOutcome:
    """Executes a sandboxed subprocess with streaming output caps and unconditional group cleanup."""
    start_wall = time.perf_counter()
    timeout_sec = limits.time_limit_ms / 1000.0
    deadline = time.monotonic() + timeout_sec
    stderr_flood_cap = max(limits.max_output_bytes * 4, 262144)
    stderr_keep_cap = (
        max_stderr_keep if max_stderr_keep is not None else max(limits.max_output_bytes, 65536)
    )

    wrapped_cmd = wrap_with_sandbox(cmd)
    proc = subprocess.Popen(
        wrapped_cmd,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        close_fds=True,
        env=SAFE_SUBPROCESS_ENV,
        preexec_fn=make_preexec_fn(
            limits,
            apply_memory_limit=apply_memory_limit,
            fsize_override=fsize_override,
            cpu_secs_override=cpu_secs_override,
        ),
    )

    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    sel = selectors.DefaultSelector()
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_total = 0
    stderr_total = 0
    stderr_kept = 0
    timed_out = False
    output_exceeded = False

    stdin_bytes = stdin_data.encode("utf-8")
    stdin_offset = 0
    stdin_fd: int | None = proc.stdin.fileno()
    stdout_fd: int | None = proc.stdout.fileno()
    stderr_fd: int | None = proc.stderr.fileno()

    def _safe_close(stream_obj) -> None:
        try:
            stream_obj.close()
        except Exception:
            pass

    def _unregister(fd: int | None) -> None:
        if fd is None:
            return
        try:
            sel.unregister(fd)
        except Exception:
            pass

    try:
        os.set_blocking(stdin_fd, False)
        os.set_blocking(stdout_fd, False)
        os.set_blocking(stderr_fd, False)

        if stdin_bytes:
            sel.register(stdin_fd, selectors.EVENT_WRITE, data="stdin")
        else:
            _safe_close(proc.stdin)
            stdin_fd = None

        sel.register(stdout_fd, selectors.EVENT_READ, data="stdout")
        sel.register(stderr_fd, selectors.EVENT_READ, data="stderr")

        while stdout_fd is not None or stderr_fd is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_process_group(proc.pid)
                break

            events = sel.select(timeout=min(remaining, 0.05))
            if not events:
                continue

            for key, _ in events:
                tag = key.data
                if tag == "stdin" and stdin_fd is not None:
                    try:
                        chunk = stdin_bytes[stdin_offset : stdin_offset + 65536]
                        written = os.write(stdin_fd, chunk)
                        stdin_offset += written
                        if stdin_offset >= len(stdin_bytes):
                            _unregister(stdin_fd)
                            _safe_close(proc.stdin)
                            stdin_fd = None
                    except BlockingIOError:
                        continue
                    except (BrokenPipeError, OSError):
                        _unregister(stdin_fd)
                        _safe_close(proc.stdin)
                        stdin_fd = None
                elif tag == "stdout" and stdout_fd is not None:
                    try:
                        data = os.read(stdout_fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if not data:
                        _unregister(stdout_fd)
                        _safe_close(proc.stdout)
                        stdout_fd = None
                    else:
                        stdout_total += len(data)
                        if stdout_total > limits.max_output_bytes:
                            output_exceeded = True
                            _kill_process_group(proc.pid)
                            break
                        stdout_chunks.append(data)
                elif tag == "stderr" and stderr_fd is not None:
                    try:
                        data = os.read(stderr_fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if not data:
                        _unregister(stderr_fd)
                        _safe_close(proc.stderr)
                        stderr_fd = None
                    else:
                        stderr_total += len(data)
                        if stderr_kept < stderr_keep_cap:
                            take = data[: stderr_keep_cap - stderr_kept]
                            stderr_chunks.append(take)
                            stderr_kept += len(take)
                        if stderr_total > stderr_flood_cap:
                            output_exceeded = True
                            _kill_process_group(proc.pid)
                            break

            if output_exceeded or timed_out:
                break
    finally:
        # Always reap any surviving grandchildren in the child's process group.
        _kill_process_group(proc.pid)
        sel.close()
        if stdin_fd is not None:
            _safe_close(proc.stdin)
        if stdout_fd is not None:
            _safe_close(proc.stdout)
        if stderr_fd is not None:
            _safe_close(proc.stderr)

    cpu_ms = 0
    peak_memory_bytes = 0
    returncode: int | None = None
    try:
        _, status, rusage = os.wait4(proc.pid, 0)
        returncode = os.waitstatus_to_exitcode(status)
        proc.returncode = returncode
        cpu_ms = int((rusage.ru_utime + rusage.ru_stime) * 1000)
        # Linux reports ru_maxrss in KiB.
        peak_memory_bytes = int(rusage.ru_maxrss * 1024)
    except ChildProcessError:
        returncode = proc.poll()

    elapsed_ms = int((time.perf_counter() - start_wall) * 1000)
    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")

    if timed_out:
        verdict = Verdict.TIME_LIMIT
    elif output_exceeded:
        verdict = Verdict.OUTPUT_LIMIT
    elif returncode != 0:
        verdict = Verdict.RUNTIME_ERROR
    else:
        verdict = Verdict.ACCEPTED

    return ProcessOutcome(
        verdict=verdict,
        stdout_text=stdout_text,
        stderr_text=stderr_text,
        execution_ms=elapsed_ms,
        cpu_ms=cpu_ms,
        peak_memory_bytes=peak_memory_bytes,
        returncode=returncode,
        timed_out=timed_out,
        output_limit=output_exceeded,
    )


def run_sandboxed_compile(
    cmd: list[str],
    cwd: str,
    timeout_sec: float,
    memory_limit_mb: int = 1536,
    apply_memory_limit: bool = True,
) -> tuple[bool, bool, str]:
    """Compiles inside the sandbox with sanitized env, rlimits, and bounded output.

    Returns `(ok, is_sandbox_error, message)`.
    """
    compile_limits = ExecutionLimits(
        time_limit_ms=max(1000, int(timeout_sec * 1000)),
        memory_limit_mb=max(64, memory_limit_mb),
        max_output_bytes=MAX_COMPILE_OUTPUT_BYTES,
    )
    try:
        outcome = run_sandboxed_process(
            cmd=cmd,
            cwd=cwd,
            stdin_data="",
            limits=compile_limits,
            apply_memory_limit=apply_memory_limit,
            fsize_override=COMPILE_FSIZE_BYTES,
            cpu_secs_override=max(2, math.ceil(timeout_sec) + 2),
            max_stderr_keep=MAX_COMPILE_OUTPUT_BYTES,
        )
    except RuntimeError as exc:
        return False, True, str(exc)[:2000]
    except Exception as exc:
        return False, True, f"Compiler execution failed: {exc}"[:2000]

    if outcome.timed_out:
        return False, False, "Compilation timed out"
    if outcome.output_limit:
        return False, False, "Compiler output exceeded limit"
    if outcome.returncode != 0:
        err = outcome.stderr_text.strip() or outcome.stdout_text.strip() or "Compilation failed"
        return False, False, err[:2000]
    return True, False, ""


def evaluate_test_case(
    idx: int,
    cmd: list[str],
    cwd: str,
    test_case: TestCase,
    limits: ExecutionLimits,
    apply_memory_limit: bool = True,
) -> tuple[SingleTestResult, int, int]:
    """Runs a test case and returns `(SingleTestResult, cpu_ms, peak_memory_bytes)`."""
    try:
        outcome = run_sandboxed_process(
            cmd=cmd,
            cwd=cwd,
            stdin_data=test_case.input,
            limits=limits,
            apply_memory_limit=apply_memory_limit,
        )
        verdict = outcome.verdict
        if verdict == Verdict.ACCEPTED:
            if outcome.stdout_text.strip() != test_case.expected_output.strip():
                verdict = Verdict.WRONG_ANSWER
        return (
            SingleTestResult(
                test_index=idx,
                verdict=verdict,
                execution_ms=outcome.execution_ms,
                memory_bytes=outcome.peak_memory_bytes,
                stdout_excerpt=outcome.stdout_text[:1000] if outcome.stdout_text else None,
                stderr_excerpt=outcome.stderr_text[:1000] if outcome.stderr_text else None,
            ),
            outcome.cpu_ms,
            outcome.peak_memory_bytes,
        )
    except RuntimeError as exc:
        return (
            SingleTestResult(
                test_index=idx,
                verdict=Verdict.SANDBOX_ERROR,
                execution_ms=0,
                memory_bytes=0,
                stdout_excerpt=None,
                stderr_excerpt=str(exc)[:1000],
            ),
            0,
            0,
        )
    except Exception as exc:
        return (
            SingleTestResult(
                test_index=idx,
                verdict=Verdict.RUNTIME_ERROR,
                execution_ms=0,
                memory_bytes=0,
                stdout_excerpt=None,
                stderr_excerpt=str(exc)[:1000],
            ),
            0,
            0,
        )
