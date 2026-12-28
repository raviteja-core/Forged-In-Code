import os
import tempfile

from forgerun_contracts.enums import Verdict

from runner.core.executor import evaluate_test_case, get_workspace_parent, run_sandboxed_compile
from runner.core.manifest import get_default_policy
from runner.core.models import ExecutionLimits, RunnerResult, SingleTestResult, TestCase


def execute_java_submission(
    source_code: str,
    test_cases: list[TestCase],
    limits: ExecutionLimits,
) -> RunnerResult:
    """Compiles and executes a Java submission in an isolated workspace."""
    policy = get_default_policy("java")
    total_execution_ms = 0
    total_cpu_ms = 0
    peak_memory_bytes = 0
    tests_passed = 0
    test_results: list[SingleTestResult] = []
    overall_verdict = Verdict.ACCEPTED

    with tempfile.TemporaryDirectory(dir=get_workspace_parent(), prefix="forge_java_") as workspace:
        source_path = os.path.join(workspace, policy.source_filename)

        with open(source_path, "w", encoding="utf-8") as f:
            f.write(source_code)

        # Stage 1: Sandboxed compilation (uses -J-Xmx512m rather than RLIMIT_AS for JVM)
        ok, is_sandbox_err, err_msg = run_sandboxed_compile(
            cmd=policy.compile_cmd,
            cwd=workspace,
            timeout_sec=policy.compile_timeout_sec,
            memory_limit_mb=policy.compile_memory_limit_mb,
            apply_memory_limit=policy.compile_apply_rlimit_as,
        )
        if not ok:
            return RunnerResult(
                verdict=Verdict.SANDBOX_ERROR if is_sandbox_err else Verdict.COMPILE_ERROR,
                execution_ms=0,
                cpu_ms=0,
                peak_memory_bytes=0,
                tests_passed=0,
                tests_total=len(test_cases),
                test_results=[],
                error_message=err_msg,
            )

        # Stage 2: Test Case Execution (JVM uses -Xmx/-XX:MaxMetaspaceSize + container cgroup
        # memory limits rather than RLIMIT_AS, which breaks virtual memory reservations.)
        run_cmd = [
            arg.format(memory_limit_mb=limits.memory_limit_mb)
            if "{memory_limit_mb}" in arg
            else arg
            for arg in policy.run_cmd
        ]

        for idx, tc in enumerate(test_cases):
            single_res, cpu_ms, mem_bytes = evaluate_test_case(
                idx=idx,
                cmd=run_cmd,
                cwd=workspace,
                test_case=tc,
                limits=limits,
                apply_memory_limit=False,
            )
            total_execution_ms += single_res.execution_ms
            total_cpu_ms += cpu_ms
            peak_memory_bytes = max(peak_memory_bytes, mem_bytes)
            test_results.append(single_res)

            if single_res.verdict == Verdict.ACCEPTED:
                tests_passed += 1
            else:
                overall_verdict = single_res.verdict
                break

    return RunnerResult(
        verdict=overall_verdict,
        execution_ms=total_execution_ms,
        cpu_ms=total_cpu_ms,
        peak_memory_bytes=peak_memory_bytes,
        tests_passed=tests_passed,
        tests_total=len(test_cases),
        test_results=test_results,
    )
