from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from forgerun_contracts.enums import Language, SubmissionStatus, Verdict
from forgerun_contracts.events import (
    EventEnvelope,
    ExecutionCompletedPayload,
    SubmissionCreatedPayload,
)
from sqlalchemy import delete, select

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROLLER_DIR = str(REPO_ROOT / "services" / "execution-controller")
OUTBOX_DIR = str(REPO_ROOT / "services" / "outbox-publisher")
for _dir in (CONTROLLER_DIR, OUTBOX_DIR):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from adapters import KubernetesJobExecutionAdapter, build_job_name  # noqa: E402
from reconciler import (  # noqa: E402
    Reconciler,
    ReconcilerConfig,
    build_reconciler_metrics,
    cleanup_finished_jobs,
    compute_retry_backoff_seconds,
    reap_stale_attempts,
    repair_unreleased_completions,
    should_retry_attempt,
)
from telemetry import parse_traceparent  # noqa: E402

from services.api.src.db.models import (  # noqa: E402
    OutboxEvent,
    Problem,
    ProblemVersion,
    Submission,
    SubmissionAttempt,
    User,
)
from services.api.src.db.models import TestResult as TestResultModel  # noqa: E402
from services.api.src.db.session import AsyncSessionLocal  # noqa: E402

PINNED_PY_IMAGE = (
    "registry.example.com/forgerun/runner-python"
    "@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
)


class _RecordingProducer:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_and_wait(
        self,
        *,
        topic: str,
        key: bytes,
        value: bytes,
        headers: list[tuple[str, bytes]] | None = None,
    ) -> None:
        self.sent.append({"topic": topic, "key": key, "value": value, "headers": headers or []})


async def _seed_submission(
    *,
    attempt_status: str = SubmissionStatus.RUNNING.value,
    attempt_verdict: str | None = None,
    retry_count: int = 0,
    started_at: datetime | None = None,
    scheduled_at: datetime | None = None,
    finished_at: datetime | None = None,
    submission_created_at: datetime | None = None,
    source_code: str = "print(42)\n",
    execution_ms: int | None = None,
    cpu_ms: int | None = None,
    peak_memory_bytes: int | None = None,
    with_test_results: list[tuple[int, str]] | None = None,
) -> dict[str, UUID]:
    now = datetime.now(timezone.utc)
    user_id = uuid4()
    problem_id = uuid4()
    pv_id = uuid4()
    submission_id = uuid4()
    attempt_id = uuid4()

    async with AsyncSessionLocal() as session:
        session.add(
            User(
                id=user_id,
                email=f"chaos-{user_id}@example.test",
                password_hash="not-a-real-hash-chaos-test",
                role="user",
            )
        )
        session.add(
            Problem(
                id=problem_id,
                slug=f"chaos-prob-{problem_id.hex[:10]}",
                title="Chaos Test Problem",
                difficulty="EASY",
                status="PUBLISHED",
            )
        )
        session.add(
            ProblemVersion(
                id=pv_id,
                problem_id=problem_id,
                version=1,
                runtime_manifest={
                    "supported_languages": ["python"],
                    "time_limit_ms": 2000,
                    "memory_limit_mb": 128,
                    "test_cases": [{"input": "", "expected_output": "42"}],
                },
                published_at=now,
            )
        )
        session.add(
            Submission(
                id=submission_id,
                user_id=user_id,
                problem_version_id=pv_id,
                language=Language.PYTHON.value,
                source_code=source_code,
                source_sha256=hashlib.sha256(source_code.encode("utf-8")).hexdigest(),
                client_request_id=uuid4(),
                created_at=submission_created_at or now,
            )
        )
        session.add(
            SubmissionAttempt(
                id=attempt_id,
                submission_id=submission_id,
                attempt_no=1,
                status=attempt_status,
                verdict=attempt_verdict,
                retry_count=retry_count,
                scheduled_at=scheduled_at,
                started_at=started_at,
                finished_at=finished_at,
                execution_ms=execution_ms,
                cpu_ms=cpu_ms,
                peak_memory_bytes=peak_memory_bytes,
            )
        )
        if with_test_results:
            for idx, v in with_test_results:
                session.add(
                    TestResultModel(
                        id=uuid4(),
                        attempt_id=attempt_id,
                        test_index=idx,
                        verdict=v,
                        execution_ms=10,
                        memory_bytes=4096,
                    )
                )
        await session.commit()

    return {
        "user_id": user_id,
        "problem_id": problem_id,
        "problem_version_id": pv_id,
        "submission_id": submission_id,
        "attempt_id": attempt_id,
    }


async def _cleanup_seeded(ids: dict[str, UUID]) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(OutboxEvent).where(OutboxEvent.aggregate_id == ids["submission_id"])
        )
        await session.execute(delete(Submission).where(Submission.id == ids["submission_id"]))
        await session.execute(
            delete(ProblemVersion).where(ProblemVersion.id == ids["problem_version_id"])
        )
        await session.execute(delete(Problem).where(Problem.id == ids["problem_id"]))
        await session.execute(delete(User).where(User.id == ids["user_id"]))
        await session.commit()


@pytest.mark.parametrize(
    "verdict",
    [
        Verdict.ACCEPTED,
        Verdict.WRONG_ANSWER,
        Verdict.COMPILE_ERROR,
        Verdict.RUNTIME_ERROR,
        Verdict.TIME_LIMIT,
        Verdict.MEMORY_LIMIT,
        Verdict.OUTPUT_LIMIT,
        Verdict.CANCELED,
    ],
)
def test_retry_policy_rejects_every_user_code_verdict(verdict: Verdict):
    assert should_retry_attempt(verdict, retry_count=0, max_retries=5) is False
    assert should_retry_attempt(verdict.value, retry_count=0, max_retries=5) is False
    assert should_retry_attempt(verdict, retry_count=0, max_retries=5, infra_eviction=True) is False


def test_retry_policy_infra_only_and_backoff():
    assert should_retry_attempt(Verdict.INFRASTRUCTURE_FAILURE, retry_count=0, max_retries=2)
    assert should_retry_attempt(Verdict.INFRASTRUCTURE_FAILURE, retry_count=1, max_retries=2)
    assert not should_retry_attempt(Verdict.INFRASTRUCTURE_FAILURE, retry_count=2, max_retries=2)
    assert not should_retry_attempt(Verdict.INFRASTRUCTURE_FAILURE, retry_count=3, max_retries=2)
    assert not should_retry_attempt(Verdict.INFRASTRUCTURE_FAILURE, retry_count=-1, max_retries=2)

    assert not should_retry_attempt(
        Verdict.SANDBOX_ERROR, retry_count=0, max_retries=2, infra_eviction=False
    )
    assert should_retry_attempt(
        Verdict.SANDBOX_ERROR, retry_count=0, max_retries=2, infra_eviction=True
    )
    assert not should_retry_attempt(
        Verdict.SANDBOX_ERROR, retry_count=2, max_retries=2, infra_eviction=True
    )
    assert not should_retry_attempt("UNKNOWN_VERDICT", retry_count=0, max_retries=2)
    assert not should_retry_attempt(None, retry_count=0, max_retries=2)

    assert compute_retry_backoff_seconds(0, base_backoff_sec=5.0, max_backoff_sec=60.0) == 5.0
    assert compute_retry_backoff_seconds(1, base_backoff_sec=5.0, max_backoff_sec=60.0) == 10.0
    assert compute_retry_backoff_seconds(2, base_backoff_sec=5.0, max_backoff_sec=60.0) == 20.0
    assert compute_retry_backoff_seconds(10, base_backoff_sec=5.0, max_backoff_sec=60.0) == 60.0


@pytest.mark.asyncio
async def test_reaper_retries_stale_running_attempt_preserving_immutable_submission():
    now = datetime.now(timezone.utc)
    original_source = "x = int(input())\nprint(x * 2)\n"
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.RUNNING.value,
        retry_count=0,
        started_at=now - timedelta(seconds=180),
        submission_created_at=now - timedelta(seconds=200),
        source_code=original_source,
    )
    metrics = build_reconciler_metrics()
    try:
        report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            stale_queued_sec=300.0,
            max_retries=2,
            base_backoff_sec=5.0,
            submission_ids=[ids["submission_id"]],
            metrics=metrics,
        )
        assert ids["attempt_id"] in report.retried_attempt_ids
        assert len(report.new_attempt_ids) >= 1

        async with AsyncSessionLocal() as session:
            sub = (
                await session.execute(
                    select(Submission).where(Submission.id == ids["submission_id"])
                )
            ).scalar_one()
            assert sub.source_code == original_source

            attempts = (
                (
                    await session.execute(
                        select(SubmissionAttempt)
                        .where(SubmissionAttempt.submission_id == ids["submission_id"])
                        .order_by(SubmissionAttempt.attempt_no.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 2
            old_att, new_att = attempts
            assert old_att.id == ids["attempt_id"]
            assert old_att.attempt_no == 1
            assert old_att.status == SubmissionStatus.FAILED.value
            assert old_att.verdict == Verdict.INFRASTRUCTURE_FAILURE.value
            assert old_att.finished_at is not None

            assert new_att.id != old_att.id
            assert new_att.attempt_no == 2
            assert new_att.retry_count == 1
            assert new_att.status == SubmissionStatus.QUEUED.value
            assert new_att.verdict is None

            outbox_rows = (
                (
                    await session.execute(
                        select(OutboxEvent).where(OutboxEvent.aggregate_id == ids["submission_id"])
                    )
                )
                .scalars()
                .all()
            )
            assert len(outbox_rows) == 1
            ev = outbox_rows[0]
            assert ev.event_type == "submission.created"
            assert ev.published_at is None
            assert ev.correlation_id == str(ids["submission_id"])
            assert parse_traceparent(ev.traceparent) is not None
            validated = SubmissionCreatedPayload.model_validate(ev.payload)
            assert validated.submission_id == ids["submission_id"]
            assert validated.attempt_id == new_att.id
            assert validated.language == Language.PYTHON

        rendered = metrics.render_prometheus()
        assert "forgerun_reconciler_attempts_retried_total 1" in rendered
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reaper_defers_retry_during_exponential_backoff_window():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.RUNNING.value,
        retry_count=1,
        started_at=now - timedelta(seconds=135),
        submission_created_at=now - timedelta(seconds=150),
    )
    try:
        # stale_running_sec=120 + backoff(retry_count=1, base=10)=20 -> 140s; age 135s is deferred
        deferred_report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            max_retries=2,
            base_backoff_sec=10.0,
            enforce_backoff=True,
            submission_ids=[ids["submission_id"]],
        )
        assert ids["attempt_id"] not in deferred_report.retried_attempt_ids
        assert deferred_report.deferred_backoff == 1

        # Once age passes 140s (at now + 10s -> age 145s), reaper retries cleanly.
        retry_report = await reap_stale_attempts(
            now=now + timedelta(seconds=10),
            stale_running_sec=120.0,
            max_retries=2,
            base_backoff_sec=10.0,
            enforce_backoff=True,
            submission_ids=[ids["submission_id"]],
        )
        assert ids["attempt_id"] in retry_report.retried_attempt_ids
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reaper_exhausted_retries_creates_no_new_attempt_or_outbox():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.RUNNING.value,
        retry_count=2,
        started_at=now - timedelta(seconds=200),
        submission_created_at=now - timedelta(seconds=210),
    )
    try:
        report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            max_retries=2,
            submission_ids=[ids["submission_id"]],
        )
        assert ids["attempt_id"] in report.exhausted_attempt_ids
        assert ids["attempt_id"] not in report.retried_attempt_ids

        async with AsyncSessionLocal() as session:
            attempts = (
                (
                    await session.execute(
                        select(SubmissionAttempt).where(
                            SubmissionAttempt.submission_id == ids["submission_id"]
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 1
            assert attempts[0].status == SubmissionStatus.FAILED.value
            assert attempts[0].verdict == Verdict.INFRASTRUCTURE_FAILURE.value
            assert attempts[0].finished_at is not None

            outbox_rows = (
                (
                    await session.execute(
                        select(OutboxEvent).where(OutboxEvent.aggregate_id == ids["submission_id"])
                    )
                )
                .scalars()
                .all()
            )
            assert outbox_rows == []
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reaper_reaps_stale_queued_attempt():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.QUEUED.value,
        retry_count=0,
        submission_created_at=now - timedelta(seconds=400),
    )
    try:
        report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            stale_queued_sec=300.0,
            max_retries=2,
            submission_ids=[ids["submission_id"]],
        )
        assert ids["attempt_id"] in report.retried_attempt_ids
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reaper_does_not_reap_fresh_queued_retry_attempt_on_old_submission():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.FAILED.value,
        attempt_verdict=Verdict.INFRASTRUCTURE_FAILURE.value,
        retry_count=0,
        started_at=now - timedelta(seconds=450),
        finished_at=now - timedelta(seconds=5),
        submission_created_at=now - timedelta(seconds=500),
    )
    retry_queued_id = uuid4()
    starting_null_id = uuid4()
    try:
        async with AsyncSessionLocal() as session:
            # Fresh QUEUED retry (attempt_no=2, scheduled_at=NULL) on a submission >300s old.
            session.add(
                SubmissionAttempt(
                    id=retry_queued_id,
                    submission_id=ids["submission_id"],
                    attempt_no=2,
                    status=SubmissionStatus.QUEUED.value,
                    verdict=None,
                    retry_count=1,
                    scheduled_at=None,
                    started_at=None,
                )
            )
            await session.commit()

        queued_report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            stale_queued_sec=300.0,
            max_retries=3,
            submission_ids=[ids["submission_id"]],
        )
        assert retry_queued_id not in queued_report.retried_attempt_ids
        assert retry_queued_id not in queued_report.exhausted_attempt_ids
        assert queued_report.scanned == 0

        # Active STARTING retry with NULL started_at/scheduled_at is also anchored to prev.finished_at.
        async with AsyncSessionLocal() as session:
            session.add(
                SubmissionAttempt(
                    id=starting_null_id,
                    submission_id=ids["submission_id"],
                    attempt_no=3,
                    status=SubmissionStatus.STARTING.value,
                    verdict=None,
                    retry_count=2,
                    scheduled_at=None,
                    started_at=None,
                )
            )
            await session.commit()

        starting_report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            stale_queued_sec=300.0,
            max_retries=3,
            submission_ids=[ids["submission_id"]],
        )
        assert starting_null_id not in starting_report.retried_attempt_ids
        assert starting_null_id not in starting_report.exhausted_attempt_ids
        assert starting_report.scanned == 0
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reaper_never_reverts_already_terminal_attempt():
    now = datetime.now(timezone.utc)
    finished = now - timedelta(seconds=500)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.COMPLETED.value,
        attempt_verdict=Verdict.ACCEPTED.value,
        retry_count=0,
        started_at=now - timedelta(seconds=600),
        finished_at=finished,
        submission_created_at=now - timedelta(seconds=610),
    )
    try:
        report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            stale_queued_sec=300.0,
            max_retries=2,
            submission_ids=[ids["submission_id"]],
        )
        assert ids["attempt_id"] not in report.retried_attempt_ids
        assert ids["attempt_id"] not in report.exhausted_attempt_ids

        async with AsyncSessionLocal() as session:
            attempts = (
                (
                    await session.execute(
                        select(SubmissionAttempt).where(
                            SubmissionAttempt.submission_id == ids["submission_id"]
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 1
            assert attempts[0].status == SubmissionStatus.COMPLETED.value
            assert attempts[0].verdict == Verdict.ACCEPTED.value
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_concurrent_two_reconcilers_create_only_one_retry_attempt():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.RUNNING.value,
        retry_count=0,
        started_at=now - timedelta(seconds=240),
        submission_created_at=now - timedelta(seconds=260),
    )
    try:
        r1, r2 = await asyncio.gather(
            reap_stale_attempts(
                now=now,
                stale_running_sec=120.0,
                max_retries=2,
                submission_ids=[ids["submission_id"]],
            ),
            reap_stale_attempts(
                now=now,
                stale_running_sec=120.0,
                max_retries=2,
                submission_ids=[ids["submission_id"]],
            ),
        )
        assert (ids["attempt_id"] in r1.retried_attempt_ids) ^ (
            ids["attempt_id"] in r2.retried_attempt_ids
        )
        assert (r1.skipped_concurrent + r2.skipped_concurrent) >= 1

        async with AsyncSessionLocal() as session:
            attempts = (
                (
                    await session.execute(
                        select(SubmissionAttempt).where(
                            SubmissionAttempt.submission_id == ids["submission_id"]
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 2
            assert sorted(a.attempt_no for a in attempts) == [1, 2]

            outbox_rows = (
                (
                    await session.execute(
                        select(OutboxEvent).where(OutboxEvent.aggregate_id == ids["submission_id"])
                    )
                )
                .scalars()
                .all()
            )
            assert len(outbox_rows) == 1
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_cleanup_finished_jobs_deletes_expired_and_terminal_spares_active():
    now = datetime.now(timezone.utc)
    terminal_ids = await _seed_submission(
        attempt_status=SubmissionStatus.COMPLETED.value,
        attempt_verdict=Verdict.ACCEPTED.value,
        finished_at=now - timedelta(seconds=10),
    )
    active_ids = await _seed_submission(
        attempt_status=SubmissionStatus.RUNNING.value,
        started_at=now - timedelta(seconds=15),
    )
    expired_orphan_attempt_id = uuid4()

    terminal_job_name = build_job_name(terminal_ids["attempt_id"])
    active_job_name = build_job_name(active_ids["attempt_id"])
    expired_job_name = build_job_name(expired_orphan_attempt_id)
    deleted_calls: list[str] = []

    jobs_payload = {
        "apiVersion": "batch/v1",
        "kind": "JobList",
        "items": [
            {
                "metadata": {
                    "name": terminal_job_name,
                    "labels": {"forgerun.io/attempt-id": str(terminal_ids["attempt_id"])},
                },
                "status": {
                    "succeeded": 1,
                    "completionTime": (now - timedelta(seconds=5)).isoformat(),
                },
            },
            {
                "metadata": {
                    "name": expired_job_name,
                    "labels": {"forgerun.io/attempt-id": str(expired_orphan_attempt_id)},
                },
                "status": {
                    "succeeded": 1,
                    "completionTime": (now - timedelta(seconds=240)).isoformat(),
                },
            },
            {
                "metadata": {
                    "name": active_job_name,
                    "labels": {"forgerun.io/attempt-id": str(active_ids["attempt_id"])},
                },
                "status": {"active": 1},
            },
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/jobs"):
            assert request.url.params.get("labelSelector") == (
                "app.kubernetes.io/component=sandbox-runner"
            )
            return httpx.Response(200, json=jobs_payload)
        if request.method == "DELETE" and "/jobs/" in request.url.path:
            name = request.url.path.rsplit("/", 1)[-1]
            deleted_calls.append(name)
            if name == expired_job_name:
                # Simulate race with Kubernetes TTL GC returning 404 (still counted cleanly).
                return httpx.Response(404, json={"reason": "NotFound"})
            return httpx.Response(200, json={"status": "Success"})
        return httpx.Response(500, json={"error": "unexpected request"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(base_url="https://k8s.local:6443", transport=transport) as client:
        adapter = KubernetesJobExecutionAdapter(
            namespace="forge-runner",
            runtime_class_name="gvisor",
            image_map={"python": PINNED_PY_IMAGE},
            api_server="https://k8s.local:6443",
            bearer_token="test-token",
            http_client=client,
        )
        try:
            metrics = build_reconciler_metrics()
            report = await cleanup_finished_jobs(
                adapter,
                now=now,
                ttl_grace_sec=120.0,
                metrics=metrics,
            )
            assert report.listed == 3
            assert report.deleted_terminal == 1
            assert report.deleted_expired == 1
            assert report.spared == 1
            assert report.errors == 0
            assert set(deleted_calls) == {terminal_job_name, expired_job_name}
            assert active_job_name not in deleted_calls
            rendered = metrics.render_prometheus()
            assert 'forgerun_reconciler_jobs_deleted_total{reason="terminal"} 1' in rendered
            assert 'forgerun_reconciler_jobs_deleted_total{reason="expired"} 1' in rendered
        finally:
            await _cleanup_seeded(terminal_ids)
            await _cleanup_seeded(active_ids)


@pytest.mark.asyncio
async def test_repair_unreleased_completions_emits_idempotent_event():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.COMPLETED.value,
        attempt_verdict=Verdict.ACCEPTED.value,
        started_at=now - timedelta(seconds=30),
        finished_at=now - timedelta(seconds=5),
        execution_ms=42,
        cpu_ms=30,
        peak_memory_bytes=10240,
        with_test_results=[(0, Verdict.ACCEPTED.value), (1, Verdict.ACCEPTED.value)],
    )
    producer = _RecordingProducer()
    emitted: set[UUID] = set()
    try:
        r1 = await repair_unreleased_completions(
            producer,
            topic="forge.execution.completed.test",
            now=now,
            attempt_ids=[ids["attempt_id"]],
            already_emitted=emitted,
        )
        assert r1.emitted == 1
        assert len(producer.sent) == 1
        msg = producer.sent[0]
        assert msg["topic"] == "forge.execution.completed.test"
        assert msg["key"] == str(ids["attempt_id"]).encode("utf-8")

        envelope = EventEnvelope[ExecutionCompletedPayload].model_validate(
            json.loads(msg["value"].decode("utf-8"))
        )
        assert envelope.event_type == "execution.completed"
        assert envelope.producer == "reconciler"
        assert envelope.payload.attempt_id == ids["attempt_id"]
        assert envelope.payload.submission_id == ids["submission_id"]
        assert envelope.payload.verdict == Verdict.ACCEPTED
        assert envelope.payload.execution_ms == 42
        assert envelope.payload.tests_passed == 2
        assert envelope.payload.tests_total == 2

        # Second pass with same tracked set skips without re-emitting.
        r2 = await repair_unreleased_completions(
            producer,
            topic="forge.execution.completed.test",
            now=now,
            attempt_ids=[ids["attempt_id"]],
            already_emitted=emitted,
        )
        assert r2.emitted == 0
        assert r2.skipped_already_emitted == 1
        assert len(producer.sent) == 1
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reconciler_run_once_wires_reaper_and_slot_repair():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.RUNNING.value,
        retry_count=2,
        started_at=now - timedelta(seconds=240),
        submission_created_at=now - timedelta(seconds=250),
    )
    producer = _RecordingProducer()
    cfg = ReconcilerConfig(
        max_retries=2,
        stale_running_sec=120.0,
        enable_k8s_cleanup=False,
        enable_completion_repair=True,
        metrics_addr="127.0.0.1:0",
    )
    reconciler = Reconciler(config=cfg, producer=producer)
    try:
        reap_report, cleanup_report, repair_report = await reconciler.run_once(now=now)
        assert ids["attempt_id"] in reap_report.exhausted_attempt_ids
        assert cleanup_report.listed == 0
        assert ids["attempt_id"] in repair_report.emitted_attempt_ids

        # Second cycle does not re-emit the already-tracked completion for this attempt.
        _, _, repair_report_2 = await reconciler.run_once(now=now)
        assert ids["attempt_id"] not in repair_report_2.emitted_attempt_ids
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_repair_unreleased_completions_paginates_cursor_without_starvation():
    now = datetime.now(timezone.utc)
    tied_ts = now - timedelta(seconds=20)
    # 5 completions inside lookback with batch_limit=2; two share tied_ts across a page boundary.
    timestamps = [
        now - timedelta(seconds=5),
        tied_ts,
        tied_ts,
        now - timedelta(seconds=30),
        now - timedelta(seconds=40),
    ]
    seeded: list[dict[str, UUID]] = []
    try:
        for ts in timestamps:
            seeded.append(
                await _seed_submission(
                    attempt_status=SubmissionStatus.COMPLETED.value,
                    attempt_verdict=Verdict.ACCEPTED.value,
                    started_at=ts - timedelta(seconds=5),
                    finished_at=ts,
                )
            )

        all_ids = {s["attempt_id"] for s in seeded}
        # Pre-mark the newest two as already emitted to verify pagination reaches older pages.
        newest_ids = [seeded[0]["attempt_id"], seeded[1]["attempt_id"], seeded[2]["attempt_id"]]
        already_emitted = {newest_ids[0]}
        tied_ids = sorted([seeded[1]["attempt_id"], seeded[2]["attempt_id"]], reverse=True)
        already_emitted.add(tied_ids[0])
        expected_emitted = all_ids - already_emitted

        producer = _RecordingProducer()
        report = await repair_unreleased_completions(
            producer,
            topic="forge.execution.completed.test",
            now=now,
            lookback_sec=120.0,
            batch_limit=2,
            already_emitted=already_emitted,
        )
        assert expected_emitted.issubset(set(report.emitted_attempt_ids))
        assert set(report.emitted_attempt_ids).isdisjoint({newest_ids[0], tied_ids[0]})
        # No duplicate emits across pages even with tied finished_at.
        assert len(report.emitted_attempt_ids) == len(set(report.emitted_attempt_ids))
    finally:
        for s in seeded:
            await _cleanup_seeded(s)


@pytest.mark.asyncio
async def test_repair_unreleased_completions_respects_lookback_cutoff():
    now = datetime.now(timezone.utc)
    old_ids = await _seed_submission(
        attempt_status=SubmissionStatus.COMPLETED.value,
        attempt_verdict=Verdict.ACCEPTED.value,
        started_at=now - timedelta(seconds=400),
        finished_at=now - timedelta(seconds=301),
    )
    fresh_ids = await _seed_submission(
        attempt_status=SubmissionStatus.COMPLETED.value,
        attempt_verdict=Verdict.ACCEPTED.value,
        started_at=now - timedelta(seconds=30),
        finished_at=now - timedelta(seconds=10),
    )
    producer = _RecordingProducer()
    try:
        report = await repair_unreleased_completions(
            producer,
            topic="forge.execution.completed.test",
            now=now,
            lookback_sec=60.0,
            batch_limit=100,
        )
        assert fresh_ids["attempt_id"] in report.emitted_attempt_ids
        assert old_ids["attempt_id"] not in report.emitted_attempt_ids
    finally:
        await _cleanup_seeded(old_ids)
        await _cleanup_seeded(fresh_ids)


@pytest.mark.asyncio
async def test_cleanup_finished_jobs_catches_runtime_error_and_allows_repair():
    now = datetime.now(timezone.utc)
    ids = await _seed_submission(
        attempt_status=SubmissionStatus.COMPLETED.value,
        attempt_verdict=Verdict.ACCEPTED.value,
        started_at=now - timedelta(seconds=20),
        finished_at=now - timedelta(seconds=5),
    )
    # Uninitialized adapter: _get_client() raises RuntimeError because no client/token is configured.
    uninit_adapter = KubernetesJobExecutionAdapter(
        namespace="forge-runner",
        runtime_class_name="gvisor",
        image_map={"python": PINNED_PY_IMAGE},
    )
    producer = _RecordingProducer()
    metrics = build_reconciler_metrics()
    cfg = ReconcilerConfig(
        enable_k8s_cleanup=True,
        enable_completion_repair=True,
        metrics_addr="127.0.0.1:0",
    )
    reconciler = Reconciler(
        config=cfg,
        k8s_adapter=uninit_adapter,
        producer=producer,
        metrics=metrics,
    )
    try:
        _, cleanup_report, repair_report = await reconciler.run_once(now=now)
        assert cleanup_report.errors == 1
        assert cleanup_report.listed == 0
        assert ids["attempt_id"] in repair_report.emitted_attempt_ids
        rendered = metrics.render_prometheus()
        assert 'forgerun_reconciler_errors_total{stage="k8s_list_jobs"} 1' in rendered
    finally:
        await _cleanup_seeded(ids)


@pytest.mark.asyncio
async def test_reconciler_run_forever_exits_immediately_on_request_stop():
    producer = _RecordingProducer()
    cfg = ReconcilerConfig(
        interval_sec=30.0,
        enable_k8s_cleanup=False,
        enable_completion_repair=True,
        metrics_addr="",
    )
    reconciler = Reconciler(config=cfg, producer=producer)

    async def _stop_soon() -> None:
        await asyncio.sleep(0.1)
        reconciler.request_stop()

    start = time.monotonic()
    stopper = asyncio.create_task(_stop_soon())
    await reconciler.run_forever()
    await stopper
    elapsed = time.monotonic() - start
    assert elapsed < 5.0
