from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import yaml
from forgerun_contracts.enums import Language, Verdict

CONTROLLER_DIR = str(Path(__file__).resolve().parents[2] / "services" / "execution-controller")
if CONTROLLER_DIR not in sys.path:
    sys.path.insert(0, CONTROLLER_DIR)

from adapters import (  # noqa: E402
    MAX_CONFIGMAP_PAYLOAD_BYTES,
    ExecutionRequest,
    KubernetesJobExecutionAdapter,
    LocalDevSubprocessAdapter,
    build_job_name,
    create_execution_adapter,
    parse_runner_artifact_from_logs,
    validate_immutable_image_uri,
)

from runner.core.models import ExecutionLimits, RunnerResult, SingleTestResult, TestCase  # noqa: E402

PINNED_PY_IMAGE = (
    "registry.example.com/forgerun/runner-python"
    "@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
)


def _sample_request(memory_limit_mb: int = 128) -> ExecutionRequest:
    return ExecutionRequest(
        attempt_id=uuid4(),
        submission_id=uuid4(),
        language=Language.PYTHON.value,
        source_code="print('0 1')",
        test_cases=[TestCase(input="2 7\n9\n", expected_output="0 1")],
        limits=ExecutionLimits(
            time_limit_ms=2000, memory_limit_mb=memory_limit_mb, max_output_bytes=4096
        ),
    )


def _sample_artifact(attempt_id: str) -> str:
    res = RunnerResult(
        verdict=Verdict.ACCEPTED,
        execution_ms=12,
        cpu_ms=10,
        peak_memory_bytes=8_388_608,
        tests_passed=1,
        tests_total=1,
        test_results=[
            SingleTestResult(
                test_index=0,
                verdict=Verdict.ACCEPTED,
                execution_ms=12,
                memory_bytes=8_388_608,
                stdout_excerpt="0 1\n",
                stderr_excerpt=None,
            )
        ],
    )
    data = res.model_dump(mode="json")
    data["attempt_id"] = attempt_id
    return json.dumps(data)


def test_job_manifest_matches_two_container_runner_job_template():
    template_path = (
        Path(__file__).resolve().parents[2] / "deploy" / "policies" / "runner-job-template.yaml"
    )
    template = yaml.safe_load(template_path.read_text(encoding="utf-8"))
    t_spec = template["spec"]
    t_pod = t_spec["template"]["spec"]
    t_judge, t_sandbox = t_pod["containers"]

    req = _sample_request()
    adapter = KubernetesJobExecutionAdapter(
        namespace="forge-runner",
        runtime_class_name="gvisor",
        image_map={"python": PINNED_PY_IMAGE},
        api_server="https://k8s.local:6443",
        bearer_token="test-token",
    )
    manifest = adapter.build_job_manifest(req)
    spec = manifest["spec"]
    pod = spec["template"]["spec"]
    judge, sandbox = pod["containers"]

    assert manifest["apiVersion"] == template["apiVersion"]
    assert manifest["kind"] == template["kind"]
    assert manifest["metadata"]["name"] == build_job_name(req.attempt_id)
    assert manifest["metadata"]["name"] == f"runner-attempt-{req.attempt_id}"
    assert len(manifest["metadata"]["name"]) <= 63
    assert manifest["metadata"]["namespace"] == template["metadata"]["namespace"]

    assert spec["backoffLimit"] == t_spec["backoffLimit"] == 0
    assert spec["ttlSecondsAfterFinished"] == t_spec["ttlSecondsAfterFinished"]
    assert spec["activeDeadlineSeconds"] >= t_spec["activeDeadlineSeconds"]

    assert pod["runtimeClassName"] == t_pod["runtimeClassName"] == "gvisor"
    assert pod["restartPolicy"] == t_pod["restartPolicy"] == "Never"
    assert pod["automountServiceAccountToken"] is False
    assert pod["shareProcessNamespace"] is False
    assert pod["hostNetwork"] is False
    assert pod["hostPID"] is False
    assert pod["hostIPC"] is False
    assert pod["nodeSelector"] == t_pod["nodeSelector"]
    assert pod["tolerations"] == t_pod["tolerations"]
    assert pod["securityContext"] == t_pod["securityContext"]
    assert pod["securityContext"]["runAsUser"] == 10001
    assert pod["securityContext"]["runAsGroup"] == 10001
    assert pod["securityContext"]["fsGroup"] == 10001

    assert judge["name"] == t_judge["name"] == "judge"
    assert judge["image"] == PINNED_PY_IMAGE
    assert judge["command"][:3] == ["/usr/local/bin/forgerun-runner", "--mode", "judge"]
    assert judge["securityContext"] == t_judge["securityContext"]
    assert [m["mountPath"] for m in judge["volumeMounts"]] == ["/run/forgerun", "/ipc"]

    assert sandbox["name"] == t_sandbox["name"] == "sandbox"
    assert sandbox["image"] == PINNED_PY_IMAGE
    assert sandbox["command"][:3] == ["/usr/local/bin/forgerun-runner", "--mode", "sandbox"]
    assert sandbox["securityContext"] == t_sandbox["securityContext"]
    assert [m["mountPath"] for m in sandbox["volumeMounts"]] == ["/workspace", "/tmp", "/ipc"]
    assert all(m["mountPath"] != "/run/forgerun" for m in sandbox["volumeMounts"])

    assert [v["name"] for v in pod["volumes"]] == [v["name"] for v in t_pod["volumes"]]
    payload_vol = next(v for v in pod["volumes"] if v["name"] == "payload")
    assert payload_vol["configMap"]["defaultMode"] == 0o440


def test_memory_limit_bounded_to_limit_range_max():
    adapter = KubernetesJobExecutionAdapter(
        image_map={"python": PINNED_PY_IMAGE},
        api_server="https://k8s.local:6443",
        bearer_token="tok",
    )
    m_max = adapter.build_job_manifest(_sample_request(memory_limit_mb=2048))
    sandbox = next(
        c for c in m_max["spec"]["template"]["spec"]["containers"] if c["name"] == "sandbox"
    )
    assert sandbox["resources"]["limits"]["memory"] == "2048Mi"

    with pytest.raises(ValueError, match="LimitRange max"):
        adapter.build_job_manifest(_sample_request(memory_limit_mb=2049))


def test_configmap_payload_cap_enforced():
    adapter = KubernetesJobExecutionAdapter(
        image_map={"python": PINNED_PY_IMAGE},
        api_server="https://k8s.local:6443",
        bearer_token="tok",
    )
    huge = ExecutionRequest(
        attempt_id=uuid4(),
        submission_id=uuid4(),
        language="python",
        source_code="x" * (MAX_CONFIGMAP_PAYLOAD_BYTES + 100),
        test_cases=[TestCase(input="", expected_output="")],
        limits=ExecutionLimits(),
    )
    with pytest.raises(ValueError, match="ConfigMap limit"):
        adapter.build_payload_configmap(huge)


def test_validate_immutable_image_uri_rejects_mutable_tags_and_empty_ref():
    with pytest.raises(ValueError, match="Mutable"):
        validate_immutable_image_uri("registry.example.com/runner:latest", "python")
    with pytest.raises(ValueError, match="Mutable"):
        validate_immutable_image_uri("registry.example.com/runner:main", "python")
    with pytest.raises(ValueError, match="@sha256"):
        validate_immutable_image_uri("registry.example.com/runner:v1.0.0", "python")
    with pytest.raises(ValueError, match="empty"):
        validate_immutable_image_uri(
            "@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2",
            "python",
        )
    assert validate_immutable_image_uri(PINNED_PY_IMAGE, "python") == PINNED_PY_IMAGE


def test_parse_runner_artifact_rejects_mismatched_attempt_id():
    expected = uuid4()
    other = uuid4()
    with pytest.raises(ValueError, match=str(expected)):
        parse_runner_artifact_from_logs(_sample_artifact(str(other)), expected)
    parsed = parse_runner_artifact_from_logs(_sample_artifact(str(expected)), expected)
    assert parsed.verdict == Verdict.ACCEPTED


@pytest.mark.asyncio
async def test_k8s_adapter_creates_patches_owner_ref_reads_judge_logs():
    req = _sample_request()
    job_name = build_job_name(req.attempt_id)
    cm_name = f"runner-payload-{req.attempt_id}"
    artifact = _sample_artifact(str(req.attempt_id))
    calls: list[tuple[str, str]] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path.endswith("/configmaps"):
            return httpx.Response(201, json={"metadata": {"name": cm_name}})
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            return httpx.Response(
                201, json={"metadata": {"name": job_name, "uid": "job-uid-123"}, "status": {}}
            )
        if request.method == "PATCH" and request.url.path.endswith(f"/configmaps/{cm_name}"):
            patch = json.loads(request.content.decode("utf-8"))
            assert patch["metadata"]["ownerReferences"][0]["uid"] == "job-uid-123"
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path.endswith(f"/jobs/{job_name}"):
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"status": {"active": 1}})
            return httpx.Response(200, json={"status": {"succeeded": 1}})
        if request.method == "GET" and request.url.path.endswith("/pods"):
            return httpx.Response(
                200, json={"items": [{"metadata": {"name": f"{job_name}-abcde"}}]}
            )
        if request.method == "GET" and request.url.path.endswith(f"/pods/{job_name}-abcde/log"):
            assert request.url.params.get("container") == "judge"
            return httpx.Response(200, text=f"startup notice\n{artifact}\n")
        return httpx.Response(404, json={"message": f"unhandled {request.method} {request.url}"})

    client = httpx.AsyncClient(
        base_url="https://k8s.local:6443",
        transport=httpx.MockTransport(handler),
    )
    adapter = KubernetesJobExecutionAdapter(
        image_map={"python": PINNED_PY_IMAGE},
        api_server="https://k8s.local:6443",
        bearer_token="tok",
        poll_interval_sec=0.01,
        http_client=client,
    )
    try:
        result = await adapter.execute(req)
    finally:
        await client.aclose()

    assert result.verdict == Verdict.ACCEPTED
    assert result.tests_passed == 1
    assert ("PATCH", f"/api/v1/namespaces/forge-runner/configmaps/{cm_name}") in calls
    assert not any(m == "DELETE" for m, _ in calls)


@pytest.mark.asyncio
async def test_k8s_adapter_409_conflict_reconciles_without_deleting_configmap():
    req = _sample_request()
    job_name = build_job_name(req.attempt_id)
    artifact = _sample_artifact(str(req.attempt_id))
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path.endswith("/configmaps"):
            return httpx.Response(409, json={"reason": "AlreadyExists"})
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            return httpx.Response(409, json={"reason": "AlreadyExists"})
        if request.method == "GET" and request.url.path.endswith(f"/jobs/{job_name}"):
            return httpx.Response(
                200,
                json={
                    "metadata": {"name": job_name, "uid": "existing-uid"},
                    "status": {"succeeded": 1},
                },
            )
        if request.method == "PATCH":
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path.endswith("/pods"):
            return httpx.Response(
                200, json={"items": [{"metadata": {"name": f"{job_name}-existing"}}]}
            )
        if request.method == "GET" and request.url.path.endswith(f"/pods/{job_name}-existing/log"):
            return httpx.Response(200, text=artifact + "\n")
        return httpx.Response(404)

    client = httpx.AsyncClient(
        base_url="https://k8s.local:6443",
        transport=httpx.MockTransport(handler),
    )
    adapter = KubernetesJobExecutionAdapter(
        image_map={"python": PINNED_PY_IMAGE},
        api_server="https://k8s.local:6443",
        bearer_token="tok",
        poll_interval_sec=0.01,
        http_client=client,
    )
    try:
        result = await adapter.execute(req)
    finally:
        await client.aclose()

    assert result.verdict == Verdict.ACCEPTED
    assert not any(m == "DELETE" for m, _ in calls)


@pytest.mark.asyncio
async def test_k8s_adapter_returns_infra_failure_when_job_fails_without_artifact():
    req = _sample_request()
    job_name = build_job_name(req.attempt_id)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/configmaps"):
            return httpx.Response(201, json={})
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            return httpx.Response(201, json={"metadata": {"uid": "uid-1"}, "status": {"failed": 1}})
        if request.method == "PATCH":
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path.endswith("/pods"):
            return httpx.Response(200, json={"items": [{"metadata": {"name": f"{job_name}-oom"}}]})
        if request.method == "GET" and request.url.path.endswith(f"/pods/{job_name}-oom/log"):
            return httpx.Response(200, text="killed by oom\n")
        return httpx.Response(404)

    client = httpx.AsyncClient(
        base_url="https://k8s.local:6443",
        transport=httpx.MockTransport(handler),
    )
    adapter = KubernetesJobExecutionAdapter(
        image_map={"python": PINNED_PY_IMAGE},
        api_server="https://k8s.local:6443",
        bearer_token="tok",
        poll_interval_sec=0.01,
        http_client=client,
    )
    try:
        result = await adapter.execute(req)
    finally:
        await client.aclose()

    assert result.verdict == Verdict.INFRASTRUCTURE_FAILURE
    assert result.error_message is not None


def test_local_dev_adapter_explicitly_gated(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("EXECUTION_BACKEND", raising=False)
    adapter = create_execution_adapter()
    assert isinstance(adapter, KubernetesJobExecutionAdapter)
    assert adapter.runtime_class_name == "gvisor"

    with pytest.raises(RuntimeError, match="DEV-ONLY"):
        LocalDevSubprocessAdapter()

    monkeypatch.setenv("EXECUTION_BACKEND", "invalid-backend")
    with pytest.raises(ValueError, match="Unsupported EXECUTION_BACKEND"):
        create_execution_adapter()

    monkeypatch.setenv("EXECUTION_BACKEND", "local-dev")
    dev_adapter = create_execution_adapter()
    assert isinstance(dev_adapter, LocalDevSubprocessAdapter)


@pytest.mark.asyncio
async def test_controller_skips_already_completed_attempt_without_invoking_adapter(
    monkeypatch: pytest.MonkeyPatch,
):
    # Stub aiokafka so controller module imports cleanly without live broker dependency in unit env.
    fake_aiokafka = types.ModuleType("aiokafka")
    fake_aiokafka.AIOKafkaConsumer = object
    fake_aiokafka.AIOKafkaProducer = object
    monkeypatch.setitem(sys.modules, "aiokafka", fake_aiokafka)

    import importlib

    controller_mod = importlib.import_module("controller")

    fake_result = MagicMock()
    fake_result.one_or_none.return_value = ("COMPLETED", "ACCEPTED")
    fake_session = AsyncMock()
    fake_session.execute.return_value = fake_result
    fake_session_cm = MagicMock()
    fake_session_cm.__aenter__ = AsyncMock(return_value=fake_session)
    fake_session_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(controller_mod, "AsyncSessionLocal", lambda: fake_session_cm)

    mock_adapter = MagicMock()
    mock_adapter.execute = AsyncMock()
    ctrl = controller_mod.ExecutionController(adapter=mock_adapter)
    ctrl.result_collector = MagicMock()
    ctrl.result_collector.finalize_attempt = AsyncMock()

    ok = await ctrl.process_attempt(uuid4(), uuid4())
    assert ok is True
    mock_adapter.execute.assert_not_awaited()
    ctrl.result_collector.finalize_attempt.assert_not_awaited()
    # Only the status SELECT ran; no UPDATE to RUNNING was issued.
    assert fake_session.execute.await_count == 1
