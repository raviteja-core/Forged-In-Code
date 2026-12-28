#!/usr/bin/env python3
"""Trusted ForgeRun sandbox runner entrypoint (`/usr/local/bin/forgerun-runner`).

Supports two-container production isolation matching `deploy/policies/runner-job-template.yaml`:
- `--mode judge`: Mounts `/run/forgerun/attempt.json` (read-only ConfigMap, 0440) and `/ipc`.
  NEVER executes user code. Sends `{attempt_id, language, source_code, limits}` and one
  test case `input` at a time over Unix domain socket `/ipc/judge.sock` (never sending
  `expected_output`). Evaluates verdicts inside `judge` and emits a bounded single-line
  JSON artifact to stdout.
- `--mode sandbox`: Mounts ONLY `/ipc`, `/workspace`, `/tmp` (NO ConfigMap, NO hidden tests).
  Sets `PR_SET_DUMPABLE=0`, accepts exactly ONE connection, immediately unlinks the socket,
  compiles and executes untrusted code with `close_fds=True`, sanitized env, and rlimits,
  returning raw stdout/stderr/metrics back to `judge`.
- `--mode standalone`: Single-process mode retained strictly for local unit tests / trusted
  harnesses (never used by `KubernetesJobExecutionAdapter`).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import UUID

# Ensure bundled contracts + runner package are importable without leaking
# PYTHONPATH into child subprocess environments.
for _candidate in ("/opt/forgerun", "/opt/forgerun/packages/contracts/python"):
    if os.path.isdir(_candidate) and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from forgerun_contracts.enums import Language, Verdict  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from runner.core.executor import (  # noqa: E402
    get_workspace_parent,
    run_sandboxed_compile,
    run_sandboxed_process,
    set_not_dumpable,
)
from runner.core.manifest import get_default_policy  # noqa: E402
from runner.core.models import ExecutionLimits, RunnerResult, SingleTestResult, TestCase  # noqa: E402
from runner.dispatcher import execute_submission  # noqa: E402

# Stay strictly below Kubernetes' 1 MiB ConfigMap data limit.
MAX_PAYLOAD_BYTES = 900_000
MAX_SOURCE_BYTES = 512 * 1024
MAX_TEST_CASES = 200
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_IPC_FRAME_BYTES = 2 * 1024 * 1024
DEFAULT_PAYLOAD_PATH = "/run/forgerun/attempt.json"
DEFAULT_SOCKET_PATH = "/ipc/judge.sock"


def _emit_artifact(payload: dict[str, Any], output_file: str | None) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    if len(encoded.encode("utf-8")) > MAX_ARTIFACT_BYTES:
        trimmed = dict(payload)
        trimmed["test_results"] = [
            {
                "test_index": tr.get("test_index", 0),
                "verdict": tr.get("verdict"),
                "execution_ms": tr.get("execution_ms", 0),
                "memory_bytes": tr.get("memory_bytes", 0),
                "stdout_excerpt": (tr.get("stdout_excerpt") or "")[:200] or None,
                "stderr_excerpt": (tr.get("stderr_excerpt") or "")[:200] or None,
            }
            for tr in payload.get("test_results", [])
        ]
        if trimmed.get("error_message"):
            trimmed["error_message"] = str(trimmed["error_message"])[:1000]
        encoded = json.dumps(trimmed, separators=(",", ":"), ensure_ascii=True)

    if output_file:
        Path(output_file).write_text(encoded + "\n", encoding="utf-8")
    else:
        sys.stdout.write(encoded + "\n")
        sys.stdout.flush()


def _error_artifact(attempt_id: str, message: str, tests_total: int = 0) -> dict[str, Any]:
    return {
        "attempt_id": attempt_id,
        "verdict": Verdict.SANDBOX_ERROR.value,
        "execution_ms": 0,
        "cpu_ms": 0,
        "peak_memory_bytes": 0,
        "tests_passed": 0,
        "tests_total": tests_total,
        "test_results": [],
        "error_message": message[:1000],
    }


def _read_raw_payload(input_file: str | None) -> bytes:
    path_str = input_file or os.environ.get("FORGERUN_PAYLOAD_PATH")
    if path_str:
        path = Path(path_str)
        if not path.is_file():
            raise ValueError(f"Payload file not found: {path_str}")
        size = path.stat().st_size
        if size > MAX_PAYLOAD_BYTES:
            raise ValueError(f"Payload exceeds max size ({size} > {MAX_PAYLOAD_BYTES} bytes)")
        return path.read_bytes()

    default_path = Path(DEFAULT_PAYLOAD_PATH)
    if default_path.is_file():
        size = default_path.stat().st_size
        if size > MAX_PAYLOAD_BYTES:
            raise ValueError(f"Payload exceeds max size ({size} > {MAX_PAYLOAD_BYTES} bytes)")
        return default_path.read_bytes()

    if not sys.stdin.isatty():
        data = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
        if len(data) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"Stdin payload exceeds max size ({MAX_PAYLOAD_BYTES} bytes)")
        return data

    raise ValueError("No attempt payload supplied (--input-file, FORGERUN_PAYLOAD_PATH, or stdin)")


def _validate_request(
    raw_bytes: bytes,
    cli_attempt_id: UUID,
) -> tuple[Language, str, list[TestCase], ExecutionLimits]:
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid UTF-8 JSON payload: {exc}") from exc

    if not isinstance(doc, dict):
        raise ValueError("Payload root must be a JSON object")

    payload_attempt_raw = doc.get("attempt_id")
    if payload_attempt_raw is not None:
        try:
            payload_attempt_id = UUID(str(payload_attempt_raw))
        except Exception as exc:
            raise ValueError(f"Invalid attempt_id in payload: {payload_attempt_raw!r}") from exc
        if payload_attempt_id != cli_attempt_id:
            raise ValueError(
                f"Payload attempt_id ({payload_attempt_id}) does not match --attempt-id ({cli_attempt_id})"
            )

    raw_lang = doc.get("language")
    if not isinstance(raw_lang, str):
        raise ValueError("Payload field 'language' must be a string")
    try:
        language = Language(raw_lang.lower())
    except ValueError as exc:
        raise ValueError(f"Unsupported language: {raw_lang!r}") from exc

    source_code = doc.get("source_code")
    if not isinstance(source_code, str) or not source_code:
        raise ValueError("Payload field 'source_code' must be a non-empty string")
    if len(source_code.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ValueError(f"source_code exceeds max size ({MAX_SOURCE_BYTES} bytes)")

    raw_tests = doc.get("test_cases")
    if not isinstance(raw_tests, list) or not raw_tests:
        raise ValueError("Payload field 'test_cases' must be a non-empty list")
    if len(raw_tests) > MAX_TEST_CASES:
        raise ValueError(f"test_cases exceeds max count ({MAX_TEST_CASES})")

    try:
        test_cases = [TestCase.model_validate(tc) for tc in raw_tests]
    except ValidationError as exc:
        raise ValueError(f"Invalid test_cases entry: {exc}") from exc

    raw_limits = doc.get("limits", {})
    if not isinstance(raw_limits, dict):
        raise ValueError("Payload field 'limits' must be a JSON object")
    try:
        limits = ExecutionLimits.model_validate(raw_limits)
    except ValidationError as exc:
        raise ValueError(f"Invalid limits entry: {exc}") from exc

    return language, source_code, test_cases, limits


def _send_frame(sock: socket.socket, msg: dict[str, Any]) -> None:
    data = json.dumps(msg, separators=(",", ":"), ensure_ascii=True).encode("utf-8") + b"\n"
    if len(data) > MAX_IPC_FRAME_BYTES:
        raise ValueError(f"IPC frame exceeds max size ({len(data)} > {MAX_IPC_FRAME_BYTES} bytes)")
    sock.sendall(data)


def _recv_frame(sock_file) -> dict[str, Any] | None:
    line = sock_file.readline(MAX_IPC_FRAME_BYTES + 1)
    if not line:
        return None
    if len(line) > MAX_IPC_FRAME_BYTES:
        raise ValueError("IPC frame exceeded max allowed size")
    doc = json.loads(line.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("IPC frame must be a JSON object")
    return doc


def _connect_with_retry(socket_path: str, timeout_sec: float = 30.0) -> socket.socket:
    deadline = time.monotonic() + timeout_sec
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(5.0)
            sock.connect(socket_path)
            sock.settimeout(None)
            return sock
        except OSError as exc:
            last_err = exc
            sock.close()
            time.sleep(0.05)
    raise RuntimeError(f"Timed out connecting to sandbox socket {socket_path}: {last_err}")


def _run_sandbox_server(socket_path: str) -> int:
    # Restrict /proc/<pid>/{mem,fd} access before touching any untrusted code.
    set_not_dumpable()

    sock_file_path = Path(socket_path)
    sock_file_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_file_path.exists():
        sock_file_path.unlink()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn: socket.socket | None = None
    try:
        srv.bind(socket_path)
        os.chmod(socket_path, 0o600)
        srv.listen(1)

        conn, _ = srv.accept()
        # Single-client lifecycle: immediately close listener and unlink socket path.
        srv.close()
        if sock_file_path.exists():
            sock_file_path.unlink()

        reader = conn.makefile("rb")
        try:
            init_msg = _recv_frame(reader)
            if not init_msg or init_msg.get("cmd") != "init":
                _send_frame(conn, {"ok": False, "error": "Expected init command"})
                return 2

            language = Language(str(init_msg["language"]).lower())
            source_code = str(init_msg["source_code"])
            if not source_code or len(source_code.encode("utf-8")) > MAX_SOURCE_BYTES:
                _send_frame(conn, {"ok": False, "error": "Invalid source_code size"})
                return 2
            limits = ExecutionLimits.model_validate(init_msg.get("limits", {}))
            policy = get_default_policy(language)

            with tempfile.TemporaryDirectory(
                dir=get_workspace_parent(), prefix="forge_sb_"
            ) as workspace:
                source_path = os.path.join(workspace, policy.source_filename)
                Path(source_path).write_text(source_code, encoding="utf-8")

                compile_failed = False
                if policy.is_compiled:
                    ok, is_sandbox_err, err_msg = run_sandboxed_compile(
                        cmd=policy.compile_cmd,
                        cwd=workspace,
                        timeout_sec=policy.compile_timeout_sec,
                        memory_limit_mb=policy.compile_memory_limit_mb,
                        apply_memory_limit=policy.compile_apply_rlimit_as,
                    )
                    if not ok:
                        compile_failed = True
                        _send_frame(
                            conn,
                            {
                                "ok": True,
                                "compile_error": not is_sandbox_err,
                                "sandbox_error": is_sandbox_err,
                                "compile_stderr": err_msg[:2000],
                            },
                        )
                    else:
                        _send_frame(conn, {"ok": True, "compile_error": False})
                else:
                    _send_frame(conn, {"ok": True, "compile_error": False})

                if language == Language.PYTHON:
                    run_cmd = list(policy.run_cmd)
                elif language == Language.JAVA:
                    run_cmd = [
                        arg.format(memory_limit_mb=limits.memory_limit_mb)
                        if "{memory_limit_mb}" in arg
                        else arg
                        for arg in policy.run_cmd
                    ]
                else:
                    run_cmd = [os.path.join(workspace, policy.binary_filename or "solution")]

                apply_mem = language != Language.JAVA

                while True:
                    msg = _recv_frame(reader)
                    if msg is None:
                        break
                    cmd = msg.get("cmd")
                    if cmd == "shutdown":
                        try:
                            _send_frame(conn, {"ok": True})
                        except (BrokenPipeError, OSError):
                            pass
                        break
                    if cmd != "run_test" or compile_failed:
                        _send_frame(conn, {"ok": False, "error": f"Unexpected cmd: {cmd!r}"})
                        continue

                    tc_input = str(msg.get("input", ""))
                    outcome = run_sandboxed_process(
                        cmd=run_cmd,
                        cwd=workspace,
                        stdin_data=tc_input,
                        limits=limits,
                        apply_memory_limit=apply_mem,
                    )
                    _send_frame(
                        conn,
                        {
                            "ok": True,
                            "exit_code": outcome.returncode,
                            "timed_out": outcome.timed_out,
                            "output_limit": outcome.output_limit,
                            "stdout": outcome.stdout_text,
                            "stderr": outcome.stderr_text,
                            "execution_ms": outcome.execution_ms,
                            "cpu_ms": outcome.cpu_ms,
                            "peak_memory_bytes": outcome.peak_memory_bytes,
                        },
                    )
            return 0
        finally:
            reader.close()
    except Exception as exc:
        if conn is not None:
            try:
                _send_frame(conn, {"ok": False, "error": f"Sandbox internal error: {exc}"[:1000]})
            except Exception:
                pass
        return 1
    finally:
        if conn is not None:
            conn.close()
        try:
            srv.close()
        except Exception:
            pass
        if sock_file_path.exists():
            try:
                sock_file_path.unlink()
            except OSError:
                pass


def _run_judge_client(
    attempt_id: UUID,
    input_file: str | None,
    output_file: str | None,
    socket_path: str,
) -> int:
    try:
        raw_bytes = _read_raw_payload(input_file)
        language, source_code, test_cases, limits = _validate_request(raw_bytes, attempt_id)
    except ValueError as exc:
        _emit_artifact(_error_artifact(str(attempt_id), str(exc)), output_file)
        return 2

    sock: socket.socket | None = None
    reader = None
    try:
        sock = _connect_with_retry(socket_path)
        reader = sock.makefile("rb")
        # Never transmit test_cases or expected_output to the sandbox container.
        _send_frame(
            sock,
            {
                "cmd": "init",
                "attempt_id": str(attempt_id),
                "language": language.value,
                "source_code": source_code,
                "limits": limits.model_dump(mode="json"),
            },
        )
        init_resp = _recv_frame(reader)
        if not init_resp or not init_resp.get("ok"):
            err = (init_resp or {}).get("error", "Sandbox failed during initialization")
            result = RunnerResult(
                verdict=Verdict.SANDBOX_ERROR,
                execution_ms=0,
                cpu_ms=0,
                peak_memory_bytes=0,
                tests_passed=0,
                tests_total=len(test_cases),
                test_results=[],
                error_message=str(err)[:1000],
            )
        elif init_resp.get("sandbox_error"):
            result = RunnerResult(
                verdict=Verdict.SANDBOX_ERROR,
                execution_ms=0,
                cpu_ms=0,
                peak_memory_bytes=0,
                tests_passed=0,
                tests_total=len(test_cases),
                test_results=[],
                error_message=str(init_resp.get("compile_stderr", "Sandbox error"))[:2000],
            )
        elif init_resp.get("compile_error"):
            result = RunnerResult(
                verdict=Verdict.COMPILE_ERROR,
                execution_ms=0,
                cpu_ms=0,
                peak_memory_bytes=0,
                tests_passed=0,
                tests_total=len(test_cases),
                test_results=[],
                error_message=str(init_resp.get("compile_stderr", "Compilation failed"))[:2000],
            )
        else:
            total_execution_ms = 0
            total_cpu_ms = 0
            peak_memory_bytes = 0
            tests_passed = 0
            test_results: list[SingleTestResult] = []
            overall_verdict = Verdict.ACCEPTED

            for idx, tc in enumerate(test_cases):
                _send_frame(sock, {"cmd": "run_test", "input": tc.input})
                resp = _recv_frame(reader)
                if not resp or not resp.get("ok"):
                    overall_verdict = Verdict.SANDBOX_ERROR
                    test_results.append(
                        SingleTestResult(
                            test_index=idx,
                            verdict=Verdict.SANDBOX_ERROR,
                            execution_ms=0,
                            memory_bytes=0,
                            stdout_excerpt=None,
                            stderr_excerpt=str((resp or {}).get("error", "IPC error"))[:1000],
                        )
                    )
                    break

                stdout_text = str(resp.get("stdout", ""))
                stderr_text = str(resp.get("stderr", ""))
                exec_ms = int(resp.get("execution_ms", 0))
                cpu_ms = int(resp.get("cpu_ms", 0))
                mem_bytes = int(resp.get("peak_memory_bytes", 0))

                if resp.get("timed_out"):
                    verdict = Verdict.TIME_LIMIT
                elif resp.get("output_limit"):
                    verdict = Verdict.OUTPUT_LIMIT
                elif resp.get("exit_code") != 0:
                    verdict = Verdict.RUNTIME_ERROR
                elif stdout_text.strip() == tc.expected_output.strip():
                    verdict = Verdict.ACCEPTED
                else:
                    verdict = Verdict.WRONG_ANSWER

                total_execution_ms += exec_ms
                total_cpu_ms += cpu_ms
                peak_memory_bytes = max(peak_memory_bytes, mem_bytes)
                test_results.append(
                    SingleTestResult(
                        test_index=idx,
                        verdict=verdict,
                        execution_ms=exec_ms,
                        memory_bytes=mem_bytes,
                        stdout_excerpt=stdout_text[:1000] if stdout_text else None,
                        stderr_excerpt=stderr_text[:1000] if stderr_text else None,
                    )
                )
                if verdict == Verdict.ACCEPTED:
                    tests_passed += 1
                else:
                    overall_verdict = verdict
                    break

            result = RunnerResult(
                verdict=overall_verdict,
                execution_ms=total_execution_ms,
                cpu_ms=total_cpu_ms,
                peak_memory_bytes=peak_memory_bytes,
                tests_passed=tests_passed,
                tests_total=len(test_cases),
                test_results=test_results,
            )
    except Exception as exc:
        _emit_artifact(
            _error_artifact(str(attempt_id), f"Judge IPC error: {exc}", len(test_cases)),
            output_file,
        )
        return 1
    finally:
        if sock is not None:
            try:
                _send_frame(sock, {"cmd": "shutdown"})
            except Exception:
                pass
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass
        if sock is not None:
            sock.close()

    artifact = result.model_dump(mode="json")
    artifact["attempt_id"] = str(attempt_id)
    _emit_artifact(artifact, output_file)
    return 1 if result.verdict in (Verdict.SANDBOX_ERROR, Verdict.INFRASTRUCTURE_FAILURE) else 0


def _run_standalone(
    attempt_id: UUID,
    input_file: str | None,
    output_file: str | None,
) -> int:
    try:
        raw_bytes = _read_raw_payload(input_file)
        language, source_code, test_cases, limits = _validate_request(raw_bytes, attempt_id)
    except ValueError as exc:
        _emit_artifact(_error_artifact(str(attempt_id), str(exc)), output_file)
        return 2

    work_dir = get_workspace_parent()
    if work_dir is not None:
        os.chdir(work_dir)

    try:
        result: RunnerResult = execute_submission(language, source_code, test_cases, limits)
    except Exception as exc:
        _emit_artifact(
            _error_artifact(str(attempt_id), f"Internal runner error: {exc}", len(test_cases)),
            output_file,
        )
        return 1

    artifact = result.model_dump(mode="json")
    artifact["attempt_id"] = str(attempt_id)
    _emit_artifact(artifact, output_file)
    return 1 if result.verdict in (Verdict.SANDBOX_ERROR, Verdict.INFRASTRUCTURE_FAILURE) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ForgeRun trusted sandbox runner entrypoint")
    parser.add_argument(
        "--mode",
        choices=("judge", "sandbox", "standalone"),
        default="standalone",
        help="Execution mode: two-container judge/sandbox (production) or standalone (local tests only)",
    )
    parser.add_argument("--attempt-id", default=None, help="UUID of the execution attempt")
    parser.add_argument(
        "--input-file",
        default=None,
        help="Path to attempt JSON payload (defaults to FORGERUN_PAYLOAD_PATH, /run/forgerun/attempt.json, or stdin)",
    )
    parser.add_argument(
        "--output-file",
        default=None,
        help="Optional path to write result JSON artifact (defaults to stdout)",
    )
    parser.add_argument(
        "--socket",
        default=DEFAULT_SOCKET_PATH,
        help="Unix domain socket path shared between judge and sandbox containers",
    )
    args = parser.parse_args(argv)

    if args.mode == "sandbox":
        return _run_sandbox_server(args.socket)

    if not args.attempt_id:
        _emit_artifact(_error_artifact("", "--attempt-id is required"), args.output_file)
        return 2

    try:
        attempt_id = UUID(args.attempt_id)
    except ValueError:
        _emit_artifact(
            _error_artifact(args.attempt_id, f"Invalid --attempt-id UUID: {args.attempt_id!r}"),
            args.output_file,
        )
        return 2

    if args.mode == "judge":
        return _run_judge_client(attempt_id, args.input_file, args.output_file, args.socket)
    return _run_standalone(attempt_id, args.input_file, args.output_file)


if __name__ == "__main__":
    raise SystemExit(main())
