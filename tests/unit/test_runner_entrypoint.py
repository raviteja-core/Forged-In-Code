from __future__ import annotations

import json
import resource
import threading
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from forgerun_contracts.enums import Verdict

from runner import entrypoint
from runner.core.executor import make_preexec_fn
from runner.core.models import ExecutionLimits


def test_entrypoint_executes_python_attempt_and_emits_artifact(tmp_path: Path):
    attempt_id = str(uuid4())
    payload_file = tmp_path / "attempt.json"
    out_file = tmp_path / "result.json"
    payload_file.write_text(
        json.dumps(
            {
                "attempt_id": attempt_id,
                "language": "python",
                "source_code": "print(sum(map(int, input().split())))",
                "test_cases": [{"input": "2 5\n", "expected_output": "7"}],
                "limits": {"time_limit_ms": 2000, "memory_limit_mb": 128, "max_output_bytes": 4096},
            }
        ),
        encoding="utf-8",
    )

    rc = entrypoint.main(
        [
            "--mode",
            "standalone",
            "--attempt-id",
            attempt_id,
            "--input-file",
            str(payload_file),
            "--output-file",
            str(out_file),
        ]
    )
    assert rc == 0
    artifact = json.loads(out_file.read_text(encoding="utf-8"))
    assert artifact["attempt_id"] == attempt_id
    assert artifact["verdict"] == Verdict.ACCEPTED.value
    assert artifact["tests_passed"] == 1
    assert artifact["tests_total"] == 1


def test_judge_and_sandbox_ipc_pair_never_sends_expected_output(tmp_path: Path):
    attempt_id = str(uuid4())
    secret_answer = "SECRET_HIDDEN_ANSWER_42"
    payload_file = tmp_path / "attempt.json"
    out_file = tmp_path / "result.json"
    sock_path = str(tmp_path / "judge.sock")
    payload_file.write_text(
        json.dumps(
            {
                "attempt_id": attempt_id,
                "language": "python",
                "source_code": "import sys\nprint(sys.stdin.read().strip())\n",
                "test_cases": [
                    {"input": "visible_input", "expected_output": secret_answer},
                ],
                "limits": {"time_limit_ms": 2000, "memory_limit_mb": 128, "max_output_bytes": 4096},
            }
        ),
        encoding="utf-8",
    )

    sandbox_rc: list[int] = []
    sent_frames: list[dict] = []
    orig_send = entrypoint._send_frame

    def spy_send(sock, msg):
        sent_frames.append(msg)
        return orig_send(sock, msg)

    def run_sandbox():
        sandbox_rc.append(entrypoint.main(["--mode", "sandbox", "--socket", sock_path]))

    t = threading.Thread(target=run_sandbox, daemon=True)
    t.start()
    try:
        with patch.object(entrypoint, "_send_frame", side_effect=spy_send):
            judge_rc = entrypoint.main(
                [
                    "--mode",
                    "judge",
                    "--attempt-id",
                    attempt_id,
                    "--input-file",
                    str(payload_file),
                    "--output-file",
                    str(out_file),
                    "--socket",
                    sock_path,
                ]
            )
    finally:
        t.join(timeout=5)

    assert judge_rc == 0
    assert sandbox_rc == [0]
    assert not Path(sock_path).exists(), "Sandbox must unlink Unix socket after accepting judge"
    assert all("expected_output" not in frame for frame in sent_frames)
    assert all("test_cases" not in frame for frame in sent_frames)
    assert all(secret_answer not in json.dumps(frame) for frame in sent_frames)
    artifact = json.loads(out_file.read_text(encoding="utf-8"))
    assert artifact["verdict"] == Verdict.WRONG_ANSWER.value
    assert artifact["attempt_id"] == attempt_id


def test_entrypoint_rejects_mismatched_attempt_id(tmp_path: Path):
    payload_file = tmp_path / "attempt.json"
    out_file = tmp_path / "result.json"
    payload_file.write_text(
        json.dumps(
            {
                "attempt_id": str(uuid4()),
                "language": "python",
                "source_code": "print(1)",
                "test_cases": [{"input": "", "expected_output": "1"}],
            }
        ),
        encoding="utf-8",
    )

    rc = entrypoint.main(
        [
            "--attempt-id",
            str(uuid4()),
            "--input-file",
            str(payload_file),
            "--output-file",
            str(out_file),
        ]
    )
    assert rc == 2
    artifact = json.loads(out_file.read_text(encoding="utf-8"))
    assert artifact["verdict"] == Verdict.SANDBOX_ERROR.value


def test_entrypoint_returns_zero_for_wrong_answer_and_nonzero_for_unsupported(tmp_path: Path):
    attempt_id = str(uuid4())
    payload_file = tmp_path / "attempt.json"
    out_file = tmp_path / "result.json"
    payload_file.write_text(
        json.dumps(
            {
                "attempt_id": attempt_id,
                "language": "python",
                "source_code": "print('wrong')",
                "test_cases": [{"input": "", "expected_output": "right"}],
            }
        ),
        encoding="utf-8",
    )
    rc = entrypoint.main(
        [
            "--attempt-id",
            attempt_id,
            "--input-file",
            str(payload_file),
            "--output-file",
            str(out_file),
        ]
    )
    assert rc == 0
    assert json.loads(out_file.read_text(encoding="utf-8"))["verdict"] == Verdict.WRONG_ANSWER.value

    bad_payload = tmp_path / "bad.json"
    bad_payload.write_text(
        json.dumps(
            {
                "attempt_id": attempt_id,
                "language": "cobol",
                "source_code": "DISPLAY 1",
                "test_cases": [{"input": "", "expected_output": "1"}],
            }
        ),
        encoding="utf-8",
    )
    rc_bad = entrypoint.main(
        [
            "--attempt-id",
            attempt_id,
            "--input-file",
            str(bad_payload),
            "--output-file",
            str(out_file),
        ]
    )
    assert rc_bad == 2
    assert (
        json.loads(out_file.read_text(encoding="utf-8"))["verdict"] == Verdict.SANDBOX_ERROR.value
    )


def test_make_preexec_fn_enforces_rlimit_nproc_and_dumpable():
    limits = ExecutionLimits(
        time_limit_ms=1000,
        memory_limit_mb=64,
        max_output_bytes=2048,
        max_processes=16,
    )
    hook = make_preexec_fn(limits, apply_memory_limit=True)
    with (
        patch("runner.core.executor.os.setsid") as mock_setsid,
        patch("runner.core.executor._apply_no_new_privs") as mock_nnp,
        patch("runner.core.executor.set_not_dumpable") as mock_dump,
        patch("runner.core.executor.resource.setrlimit") as mock_setrlimit,
    ):
        hook()

    mock_setsid.assert_called_once()
    mock_nnp.assert_called_once()
    mock_dump.assert_called_once()
    calls = {args[0]: args[1] for args, _ in mock_setrlimit.call_args_list}

    assert calls[resource.RLIMIT_CORE] == (0, 0)
    assert calls[resource.RLIMIT_FSIZE] == (8192, 8192)
    assert calls[resource.RLIMIT_CPU] == (2, 2)
    assert calls[resource.RLIMIT_AS] == (64 * 1024 * 1024, 64 * 1024 * 1024)
    assert calls[resource.RLIMIT_NPROC] == (16, 16)
