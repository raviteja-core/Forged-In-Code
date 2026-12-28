import os
import sys
import tempfile

from forgerun_contracts.enums import Verdict

from runner.core.executor import evaluate_test_case, get_workspace_parent
from runner.core.models import ExecutionLimits, RunnerResult, SingleTestResult, TestCase


def execute_python_submission(
    source_code: str,
    test_cases: list[TestCase],
    limits: ExecutionLimits,
) -> RunnerResult:
    """Executes a Python submission in an isolated directory with resource and output boundaries."""
    total_execution_ms = 0
    total_cpu_ms = 0
    peak_memory_bytes = 0
    tests_passed = 0
    test_results: list[SingleTestResult] = []
    overall_verdict = Verdict.ACCEPTED

    with tempfile.TemporaryDirectory(dir=get_workspace_parent(), prefix="forge_py_") as workspace:
        solution_path = os.path.join(workspace, "solution.py")
        with open(solution_path, "w", encoding="utf-8") as f:
            f.write(source_code)

        for idx, tc in enumerate(test_cases):
            single_res, cpu_ms, mem_bytes = evaluate_test_case(
                idx=idx,
                cmd=[sys.executable, "-u", "solution.py"],
                cwd=workspace,
                test_case=tc,
                limits=limits,
                apply_memory_limit=True,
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
