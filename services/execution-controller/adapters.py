from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from forgerun_contracts.enums import Language, Verdict
from pydantic import ValidationError

from runner.core.models import ExecutionLimits, RunnerResult, TestCase
from runner.dispatcher import execute_submission

logger = logging.getLogger("forgerun.execution-controller.adapters")

DEFAULT_SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
DEFAULT_SA_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
DEFAULT_POD_LOG_LIMIT_BYTES = 1024 * 1024
# Stay under Kubernetes' 1 MiB ConfigMap object size cap.
MAX_CONFIGMAP_PAYLOAD_BYTES = 900_000
LIMIT_RANGE_MAX_MEMORY_MI = 2048
MUTABLE_IMAGE_TAGS = (":latest", ":main", ":master")
ALLOWED_RUNTIME_CLASSES = {"gvisor", "runsc", "runc"}


@dataclass(frozen=True)
class ExecutionRequest:
    attempt_id: UUID
    submission_id: UUID
    language: str
    source_code: str
    test_cases: list[TestCase]
    limits: ExecutionLimits
    correlation_id: UUID | None = None


def build_job_name(attempt_id: UUID) -> str:
    """Returns a deterministic DNS-1123 Job name derived from attempt_id."""
    return f"runner-attempt-{str(attempt_id).lower()}"


def build_payload_configmap_name(attempt_id: UUID) -> str:
    """Returns a deterministic DNS-1123 ConfigMap name holding the attempt payload."""
    return f"runner-payload-{str(attempt_id).lower()}"


def validate_immutable_image_uri(image_uri: str, language: str) -> str:
    """Validates that a runner image URI has a non-empty image ref pinned by immutable sha256 digest."""
    uri = image_uri.strip()
    if not uri:
        raise ValueError(f"Runner image URI for language '{language}' is empty")
    lower = uri.lower()
    if any(lower.endswith(tag) for tag in MUTABLE_IMAGE_TAGS):
        raise ValueError(f"Mutable runner image tag rejected for '{language}': {uri}")
    if "@sha256:" not in uri:
        raise ValueError(
            f"Runner image URI for '{language}' must be pinned by @sha256 digest: {uri}"
        )
    image_ref, digest = uri.split("@sha256:", 1)
    if not image_ref.strip():
        raise ValueError(
            f"Runner image name before @sha256 digest is empty for '{language}': {uri}"
        )
    if len(digest) != 64 or not all(ch in "0123456789abcdef" for ch in digest.lower()):
        raise ValueError(f"Invalid sha256 digest in runner image URI for '{language}': {uri}")
    return uri


def compute_active_deadline_seconds(
    language: str,
    test_case_count: int,
    limits: ExecutionLimits,
) -> int:
    """Computes Job activeDeadlineSeconds from execution limits and compile overhead."""
    lang = language.lower()
    compile_overhead = (
        20 if lang in (Language.CPP.value, Language.JAVA.value, Language.RUST.value) else 0
    )
    runtime_budget = math.ceil((limits.time_limit_ms * max(test_case_count, 1)) / 1000.0)
    return max(30, runtime_budget + compile_overhead + 10)


def parse_runner_artifact_from_logs(logs_text: str, expected_attempt_id: UUID) -> RunnerResult:
    """Extracts and validates the RunnerResult JSON artifact matching `expected_attempt_id`."""
    expected_str = str(expected_attempt_id)
    lines = [line.strip() for line in logs_text.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                doc = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(doc, dict):
                continue
            artifact_attempt_id = doc.get("attempt_id")
            if artifact_attempt_id is None or str(artifact_attempt_id) != expected_str:
                continue
            try:
                return RunnerResult.model_validate(doc)
            except ValidationError:
                continue
    raise ValueError(
        f"No valid RunnerResult JSON artifact for attempt_id={expected_str} found in judge pod logs"
    )


def _infra_failure(test_count: int, message: str) -> RunnerResult:
    return RunnerResult(
        verdict=Verdict.INFRASTRUCTURE_FAILURE,
        execution_ms=0,
        cpu_ms=0,
        peak_memory_bytes=0,
        tests_passed=0,
        tests_total=test_count,
        test_results=[],
        error_message=message[:1000],
    )


class ExecutionAdapter(ABC):
    """Boundary separating the Execution Controller from concrete execution runtimes."""

    @abstractmethod
    async def execute(self, request: ExecutionRequest) -> RunnerResult:
        """Executes a submission attempt and returns a validated RunnerResult."""

    async def close(self) -> None:
        """Releases any held network or runtime resources."""
        return None


class KubernetesJobExecutionAdapter(ExecutionAdapter):
    """Production execution adapter running each attempt as a two-container Kubernetes Job.

    Builds Job manifests matching `deploy/policies/runner-job-template.yaml`:
    - `judge`: holds `/run/forgerun/attempt.json` (hidden tests), never executes user code.
    - `sandbox`: executes user code with NO ConfigMap mount and NO hidden tests.
    Uses deterministic attempt-derived names for idempotent `409 Conflict` reconciliation and
    attaches ConfigMap `ownerReferences` pointing to the Job UID so GC cleans up safely.
    """

    def __init__(
        self,
        *,
        namespace: str | None = None,
        runtime_class_name: str | None = None,
        image_map: dict[str, str] | None = None,
        api_server: str | None = None,
        bearer_token: str | None = None,
        ca_cert_path: str | bool | None = None,
        poll_interval_sec: float = 0.5,
        job_timeout_buffer_sec: int = 30,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.namespace = namespace or os.environ.get("RUNNER_NAMESPACE", "forge-runner")
        resolved_rc = (
            runtime_class_name
            or os.environ.get("RUNNER_RUNTIME_CLASS")
            or os.environ.get("SANDBOX_RUNTIME_CLASS")
            or "gvisor"
        ).strip()
        if not resolved_rc or resolved_rc not in ALLOWED_RUNTIME_CLASSES:
            raise ValueError(
                f"Invalid runtime_class_name={resolved_rc!r}. "
                f"Expected one of {sorted(ALLOWED_RUNTIME_CLASSES)}."
            )
        if resolved_rc == "runc":
            logger.warning(
                "KubernetesJobExecutionAdapter configured with runtimeClassName='runc'; "
                "use 'gvisor' in production for kernel syscall isolation."
            )
        self.runtime_class_name = resolved_rc

        raw_images = image_map if image_map is not None else self._load_image_map_from_env()
        self.image_map: dict[str, str] = {
            lang.lower(): validate_immutable_image_uri(uri, lang)
            for lang, uri in raw_images.items()
        }

        if api_server is not None:
            self.api_server = api_server.rstrip("/")
        elif os.environ.get("KUBERNETES_API_SERVER"):
            self.api_server = os.environ["KUBERNETES_API_SERVER"].rstrip("/")
        elif os.environ.get("KUBERNETES_SERVICE_HOST"):
            host = os.environ["KUBERNETES_SERVICE_HOST"]
            port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
            self.api_server = f"https://{host}:{port}"
        else:
            self.api_server = ""

        if bearer_token is not None:
            self.bearer_token = bearer_token
        elif Path(DEFAULT_SA_TOKEN_PATH).is_file():
            self.bearer_token = Path(DEFAULT_SA_TOKEN_PATH).read_text(encoding="utf-8").strip()
        else:
            self.bearer_token = None

        if ca_cert_path is not None:
            self.ca_cert_path = ca_cert_path
        elif Path(DEFAULT_SA_CA_PATH).is_file():
            self.ca_cert_path = DEFAULT_SA_CA_PATH
        else:
            self.ca_cert_path = True

        self.poll_interval_sec = poll_interval_sec
        self.job_timeout_buffer_sec = job_timeout_buffer_sec
        self._owns_client = http_client is None
        self._client = http_client

    @staticmethod
    def _load_image_map_from_env() -> dict[str, str]:
        mapping: dict[str, str] = {}
        env_keys = {
            Language.PYTHON.value: "RUNNER_IMAGE_PYTHON",
            Language.CPP.value: "RUNNER_IMAGE_CPP",
            Language.JAVA.value: "RUNNER_IMAGE_JAVA",
            Language.RUST.value: "RUNNER_IMAGE_RUST",
        }
        for lang, key in env_keys.items():
            val = os.environ.get(key, "").strip()
            if val:
                mapping[lang] = val
        return mapping

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            if not self.api_server:
                raise RuntimeError(
                    "Kubernetes API server is not configured. Set KUBERNETES_API_SERVER "
                    "or run in-cluster with KUBERNETES_SERVICE_HOST."
                )
            headers: dict[str, str] = {"Accept": "application/json"}
            if self.bearer_token:
                headers["Authorization"] = f"Bearer {self.bearer_token}"
            self._client = httpx.AsyncClient(
                base_url=self.api_server,
                headers=headers,
                verify=self.ca_cert_path,
                timeout=15.0,
            )
        return self._client

    def _resolve_image(self, language: str) -> str:
        lang = language.lower()
        uri = self.image_map.get(lang)
        if not uri:
            raise ValueError(
                f"No pinned runner image configured for language '{lang}'. "
                f"Set RUNNER_IMAGE_{lang.upper()} to an @sha256-pinned image URI."
            )
        return uri

    def build_payload_configmap(self, request: ExecutionRequest) -> dict[str, Any]:
        """Builds an immutable ConfigMap carrying the attempt payload mounted read-only on `judge`."""
        attempt_str = str(request.attempt_id)
        sub_str = str(request.submission_id)
        lang = request.language.lower()
        payload_doc = {
            "attempt_id": attempt_str,
            "language": lang,
            "source_code": request.source_code,
            "test_cases": [tc.model_dump(mode="json") for tc in request.test_cases],
            "limits": request.limits.model_dump(mode="json"),
        }
        encoded = json.dumps(payload_doc, separators=(",", ":"), ensure_ascii=True)
        payload_size = len(encoded.encode("utf-8"))
        if payload_size > MAX_CONFIGMAP_PAYLOAD_BYTES:
            raise ValueError(
                f"Attempt payload exceeds ConfigMap limit ({payload_size} > {MAX_CONFIGMAP_PAYLOAD_BYTES} bytes)"
            )
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "immutable": True,
            "metadata": {
                "name": build_payload_configmap_name(request.attempt_id),
                "namespace": self.namespace,
                "labels": {
                    "app.kubernetes.io/name": "forgerun",
                    "app.kubernetes.io/component": "sandbox-runner",
                    "forgerun.io/submission-id": sub_str,
                    "forgerun.io/attempt-id": attempt_str,
                    "forgerun.io/language": lang,
                },
            },
            "data": {"attempt.json": encoded},
        }

    def build_job_manifest(self, request: ExecutionRequest) -> dict[str, Any]:
        """Builds a hardened two-container batch/v1 Job manifest matching `runner-job-template.yaml`."""
        if request.limits.memory_limit_mb > LIMIT_RANGE_MAX_MEMORY_MI:
            raise ValueError(
                f"Requested memory_limit_mb ({request.limits.memory_limit_mb}Mi) exceeds "
                f"forge-runner LimitRange max ({LIMIT_RANGE_MAX_MEMORY_MI}Mi)"
            )

        attempt_str = str(request.attempt_id)
        sub_str = str(request.submission_id)
        lang = request.language.lower()
        image_uri = self._resolve_image(lang)
        mem_limit_mi = min(
            LIMIT_RANGE_MAX_MEMORY_MI,
            max(512, request.limits.memory_limit_mb * 2),
        )
        active_deadline = compute_active_deadline_seconds(
            lang, len(request.test_cases), request.limits
        )

        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": build_job_name(request.attempt_id),
                "namespace": self.namespace,
                "labels": {
                    "app.kubernetes.io/name": "forgerun",
                    "app.kubernetes.io/component": "sandbox-runner",
                    "forgerun.io/submission-id": sub_str,
                    "forgerun.io/attempt-id": attempt_str,
                    "forgerun.io/language": lang,
                },
            },
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": active_deadline,
                "ttlSecondsAfterFinished": 60,
                "template": {
                    "metadata": {
                        "labels": {
                            "app.kubernetes.io/name": "forgerun",
                            "app.kubernetes.io/component": "sandbox-runner",
                            "forgerun.io/attempt-id": attempt_str,
                        },
                    },
                    "spec": {
                        "runtimeClassName": self.runtime_class_name,
                        "restartPolicy": "Never",
                        "automountServiceAccountToken": False,
                        "shareProcessNamespace": False,
                        "hostNetwork": False,
                        "hostPID": False,
                        "hostIPC": False,
                        "nodeSelector": {"dedicated": "runner"},
                        "tolerations": [
                            {
                                "key": "dedicated",
                                "operator": "Equal",
                                "value": "runner",
                                "effect": "NoSchedule",
                            }
                        ],
                        "securityContext": {
                            "runAsNonRoot": True,
                            "runAsUser": 10001,
                            "runAsGroup": 10001,
                            "fsGroup": 10001,
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "containers": [
                            {
                                "name": "judge",
                                "image": image_uri,
                                "imagePullPolicy": "IfNotPresent",
                                "command": [
                                    "/usr/local/bin/forgerun-runner",
                                    "--mode",
                                    "judge",
                                    "--attempt-id",
                                    attempt_str,
                                    "--input-file",
                                    "/run/forgerun/attempt.json",
                                    "--socket",
                                    "/ipc/judge.sock",
                                ],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "resources": {
                                    "requests": {
                                        "cpu": "50m",
                                        "memory": "64Mi",
                                        "ephemeral-storage": "64Mi",
                                    },
                                    "limits": {
                                        "cpu": "100m",
                                        "memory": "128Mi",
                                        "ephemeral-storage": "128Mi",
                                    },
                                },
                                "volumeMounts": [
                                    {
                                        "name": "payload",
                                        "mountPath": "/run/forgerun",
                                        "readOnly": True,
                                    },
                                    {"name": "ipc", "mountPath": "/ipc"},
                                ],
                            },
                            {
                                "name": "sandbox",
                                "image": image_uri,
                                "imagePullPolicy": "IfNotPresent",
                                "command": [
                                    "/usr/local/bin/forgerun-runner",
                                    "--mode",
                                    "sandbox",
                                    "--socket",
                                    "/ipc/judge.sock",
                                ],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "resources": {
                                    "requests": {
                                        "cpu": "250m",
                                        "memory": "128Mi",
                                        "ephemeral-storage": "100Mi",
                                    },
                                    "limits": {
                                        "cpu": "1000m",
                                        "memory": f"{mem_limit_mi}Mi",
                                        "ephemeral-storage": "500Mi",
                                    },
                                },
                                "volumeMounts": [
                                    {"name": "workspace", "mountPath": "/workspace"},
                                    {"name": "tmp", "mountPath": "/tmp"},
                                    {"name": "ipc", "mountPath": "/ipc"},
                                ],
                            },
                        ],
                        "volumes": [
                            {"name": "workspace", "emptyDir": {"sizeLimit": "256Mi"}},
                            {
                                "name": "tmp",
                                "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"},
                            },
                            {
                                "name": "ipc",
                                "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"},
                            },
                            {
                                "name": "payload",
                                "configMap": {
                                    "name": build_payload_configmap_name(request.attempt_id),
                                    "defaultMode": 0o440,
                                },
                            },
                        ],
                    },
                },
            },
        }

    async def _create_configmap_idempotent(
        self, client: httpx.AsyncClient, cm_manifest: dict[str, Any]
    ) -> None:
        resp = await client.post(
            f"/api/v1/namespaces/{self.namespace}/configmaps",
            json=cm_manifest,
        )
        if resp.status_code in (200, 201, 409):
            if resp.status_code == 409:
                logger.info(
                    "Payload ConfigMap %s already exists (idempotent reuse)",
                    cm_manifest["metadata"]["name"],
                )
            return
        resp.raise_for_status()

    async def _create_or_get_job_idempotent(
        self, client: httpx.AsyncClient, job_manifest: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Returns `(job_object, already_existed)`."""
        job_name = job_manifest["metadata"]["name"]
        resp = await client.post(
            f"/apis/batch/v1/namespaces/{self.namespace}/jobs",
            json=job_manifest,
        )
        if resp.status_code in (200, 201):
            return resp.json(), False
        if resp.status_code == 409:
            logger.info("Runner Job %s already exists; reconciling existing Job", job_name)
            existing = await client.get(
                f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{job_name}"
            )
            existing.raise_for_status()
            return existing.json(), True
        resp.raise_for_status()
        return {}, False

    async def _attach_configmap_owner_ref(
        self, client: httpx.AsyncClient, cm_name: str, job_name: str, job_uid: str
    ) -> None:
        """Sets ownerReference on the payload ConfigMap so Kubernetes GC deletes it with the Job."""
        patch_body = {
            "metadata": {
                "ownerReferences": [
                    {
                        "apiVersion": "batch/v1",
                        "kind": "Job",
                        "name": job_name,
                        "uid": job_uid,
                        "controller": True,
                        "blockOwnerDeletion": False,
                    }
                ]
            }
        }
        try:
            resp = await client.patch(
                f"/api/v1/namespaces/{self.namespace}/configmaps/{cm_name}",
                json=patch_body,
                headers={"Content-Type": "application/strategic-merge-patch+json"},
            )
            if resp.status_code not in (200, 201, 404):
                logger.warning(
                    "Unexpected status %s patching ownerReference on ConfigMap %s",
                    resp.status_code,
                    cm_name,
                )
        except Exception as exc:
            logger.warning("Failed to patch ownerReference on ConfigMap %s: %s", cm_name, exc)

    async def _read_judge_pod_logs(self, client: httpx.AsyncClient, job_name: str) -> str:
        pods_resp = await client.get(
            f"/api/v1/namespaces/{self.namespace}/pods",
            params={"labelSelector": f"job-name={job_name}"},
        )
        pods_resp.raise_for_status()
        items = pods_resp.json().get("items", [])
        if not items:
            raise RuntimeError(f"No pod found for finished Job {job_name}")

        pod_name = items[0]["metadata"]["name"]
        # Read bounded streaming response without limitBytes so JSON line start is not truncated.
        chunks: list[bytes] = []
        total = 0
        async with client.stream(
            "GET",
            f"/api/v1/namespaces/{self.namespace}/pods/{pod_name}/log",
            params={"container": "judge"},
        ) as log_resp:
            log_resp.raise_for_status()
            async for chunk in log_resp.aiter_bytes():
                total += len(chunk)
                if total > DEFAULT_POD_LOG_LIMIT_BYTES:
                    raise RuntimeError(
                        f"Judge pod log exceeded {DEFAULT_POD_LOG_LIMIT_BYTES} bytes"
                    )
                chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")

    async def _cleanup_configmap_best_effort(self, client: httpx.AsyncClient, cm_name: str) -> None:
        try:
            resp = await client.delete(f"/api/v1/namespaces/{self.namespace}/configmaps/{cm_name}")
            if resp.status_code not in (200, 202, 404):
                logger.warning(
                    "Unexpected status %s deleting ConfigMap %s", resp.status_code, cm_name
                )
        except Exception as exc:
            logger.warning("Failed to delete payload ConfigMap %s: %s", cm_name, exc)

    async def execute(self, request: ExecutionRequest) -> RunnerResult:
        client = self._get_client()
        cm_manifest = self.build_payload_configmap(request)
        job_manifest = self.build_job_manifest(request)
        cm_name = cm_manifest["metadata"]["name"]
        job_name = job_manifest["metadata"]["name"]
        deadline_sec = job_manifest["spec"]["activeDeadlineSeconds"] + self.job_timeout_buffer_sec
        existed = False
        owner_ref_attached = False

        try:
            await self._create_configmap_idempotent(client, cm_manifest)
            job_obj, existed = await self._create_or_get_job_idempotent(client, job_manifest)

            job_uid = str(job_obj.get("metadata", {}).get("uid") or "")
            if job_uid:
                await self._attach_configmap_owner_ref(client, cm_name, job_name, job_uid)
                owner_ref_attached = True

            loop = asyncio.get_running_loop()
            poll_deadline = loop.time() + deadline_sec

            while True:
                status = job_obj.get("status", {})
                succeeded = int(status.get("succeeded", 0) or 0)
                failed = int(status.get("failed", 0) or 0)
                conditions = status.get("conditions", [])

                complete = succeeded >= 1 or any(
                    c.get("type") == "Complete" and c.get("status") == "True" for c in conditions
                )
                is_failed = failed >= 1 or any(
                    c.get("type") == "Failed" and c.get("status") == "True" for c in conditions
                )

                if complete or is_failed:
                    try:
                        logs_text = await self._read_judge_pod_logs(client, job_name)
                        return parse_runner_artifact_from_logs(logs_text, request.attempt_id)
                    except Exception as exc:
                        reason = (
                            "Job failed" if is_failed else "Job completed without readable artifact"
                        )
                        return _infra_failure(
                            len(request.test_cases),
                            f"{reason} for {job_name}: {exc}",
                        )

                if loop.time() >= poll_deadline:
                    return _infra_failure(
                        len(request.test_cases),
                        f"Timed out waiting for Kubernetes Job {job_name} after {deadline_sec}s",
                    )

                await asyncio.sleep(self.poll_interval_sec)
                poll_resp = await client.get(
                    f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{job_name}"
                )
                poll_resp.raise_for_status()
                job_obj = poll_resp.json()
        except httpx.HTTPError as exc:
            return _infra_failure(
                len(request.test_cases),
                f"Kubernetes API error managing Job {job_name}: {exc}",
            )
        finally:
            # Never delete the ConfigMap if we attached to a pre-existing Job (409) or
            # ownerReferences already delegate GC cleanly to Kubernetes upon Job TTL expiry.
            if not existed and not owner_ref_attached:
                await self._cleanup_configmap_best_effort(client, cm_name)

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


class LocalDevSubprocessAdapter(ExecutionAdapter):
    """DEV-ONLY adapter executing user submissions in a local subprocess sandbox.

    Explicitly disabled unless `EXECUTION_BACKEND=local-dev`. Never provides
    production gVisor/VM/NetworkPolicy isolation and must never be used in production.
    """

    def __init__(self, *, allow_dev_only: bool = False) -> None:
        backend = os.environ.get("EXECUTION_BACKEND", "kubernetes").strip().lower()
        if not allow_dev_only and backend != "local-dev":
            raise RuntimeError(
                "LocalDevSubprocessAdapter is DEV-ONLY and requires EXECUTION_BACKEND=local-dev."
            )
        logger.warning(
            "DEV-ONLY LocalDevSubprocessAdapter active: executing submissions via local "
            "subprocess sandbox (NOT Kubernetes/gVisor). Do NOT use in production."
        )

    async def execute(self, request: ExecutionRequest) -> RunnerResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            execute_submission,
            request.language,
            request.source_code,
            request.test_cases,
            request.limits,
        )


def create_execution_adapter(*, runtime_class_name: str | None = None) -> ExecutionAdapter:
    """Factory defaulting strictly to Kubernetes; never silently falls back to local-dev."""
    backend = os.environ.get("EXECUTION_BACKEND", "kubernetes").strip().lower()
    if backend == "kubernetes":
        return KubernetesJobExecutionAdapter(runtime_class_name=runtime_class_name)
    if backend == "local-dev":
        return LocalDevSubprocessAdapter()
    raise ValueError(
        f"Unsupported EXECUTION_BACKEND={backend!r}. Expected 'kubernetes' or 'local-dev'."
    )
