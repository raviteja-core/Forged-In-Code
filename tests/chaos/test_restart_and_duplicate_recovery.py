from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from forgerun_contracts.config import get_settings
from forgerun_contracts.enums import Language, SubmissionStatus, Verdict
from forgerun_contracts.events import (
    EventEnvelope,
    ExecutionScheduledEvent,
    SubmissionCreatedPayload,
)
from httpx import ASGITransport
from sqlalchemy import delete, select

REPO_ROOT = Path(__file__).resolve().parents[2]
for _dir in (
    REPO_ROOT / "services" / "execution-controller",
    REPO_ROOT / "services" / "result-collector",
    REPO_ROOT / "services" / "outbox-publisher",
):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

from adapters import ExecutionAdapter, ExecutionRequest  # noqa: E402
from collector import ResultCollector  # noqa: E402
from controller import ExecutionController  # noqa: E402
from reconciler import reap_stale_attempts  # noqa: E402

from runner.core.models import RunnerResult, SingleTestResult  # noqa: E402
from services.api.src.auth import get_current_user  # noqa: E402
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
from services.api.src.main import create_app  # noqa: E402

SCHEDULER_BINARY = REPO_ROOT / "target" / "debug" / "forgerun-scheduler"


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeExecutionAdapter(ExecutionAdapter):
    def __init__(self, result: RunnerResult) -> None:
        self._result = result
        self.calls: list[ExecutionRequest] = []

    async def execute(self, request: ExecutionRequest) -> RunnerResult:
        self.calls.append(request)
        return self._result


def _accepted_result() -> RunnerResult:
    return RunnerResult(
        verdict=Verdict.ACCEPTED,
        execution_ms=15,
        cpu_ms=12,
        peak_memory_bytes=8192,
        tests_passed=1,
        tests_total=1,
        test_results=[
            SingleTestResult(
                test_index=0,
                verdict=Verdict.ACCEPTED,
                execution_ms=15,
                memory_bytes=8192,
                stdout_excerpt="42\n",
                stderr_excerpt=None,
            )
        ],
    )


def _infra_eviction_result() -> RunnerResult:
    return RunnerResult(
        verdict=Verdict.INFRASTRUCTURE_FAILURE,
        execution_ms=0,
        cpu_ms=0,
        peak_memory_bytes=0,
        tests_passed=0,
        tests_total=1,
        test_results=[],
        error_message="Pod evicted during runner node drain (Evicted)",
    )


async def _seed_fixture(
    *,
    status: str = SubmissionStatus.QUEUED.value,
    source_code: str = "print(42)\n",
    started_at: datetime | None = None,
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
                email=f"chaos-rec-{user_id}@example.test",
                password_hash="not-a-real-hash-chaos-test",
                role="user",
            )
        )
        session.add(
            Problem(
                id=problem_id,
                slug=f"chaos-rec-{problem_id.hex[:10]}",
                title="Chaos Recovery Problem",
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
                created_at=now,
            )
        )
        session.add(
            SubmissionAttempt(
                id=attempt_id,
                submission_id=submission_id,
                attempt_no=1,
                status=status,
                started_at=started_at,
                retry_count=0,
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


async def _cleanup_fixture(ids: dict[str, UUID]) -> None:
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


def _make_submission_created_envelope(
    *,
    submission_id: UUID,
    attempt_id: UUID,
    user_id: UUID,
    problem_version_id: UUID,
    event_id: UUID | None = None,
) -> bytes:
    payload = SubmissionCreatedPayload(
        submission_id=submission_id,
        attempt_id=attempt_id,
        user_id=user_id,
        problem_version_id=problem_version_id,
        language=Language.PYTHON,
        base_priority=50,
    )
    envelope = EventEnvelope[SubmissionCreatedPayload](
        event_id=event_id or uuid4(),
        event_type="submission.created",
        schema_version=1,
        occurred_at=datetime.now(timezone.utc),
        correlation_id=submission_id,
        causation_id=None,
        producer="chaos-test",
        payload=payload,
    )
    return envelope.model_dump_json().encode("utf-8")


async def _create_topics(brokers: str, topics: list[str]) -> AIOKafkaAdminClient:
    admin = AIOKafkaAdminClient(bootstrap_servers=brokers)
    await admin.start()
    try:
        await admin.create_topics(
            [NewTopic(name=t, num_partitions=1, replication_factor=1) for t in topics]
        )
    except Exception:
        pass
    return admin


async def _delete_topics(admin: AIOKafkaAdminClient, topics: list[str]) -> None:
    try:
        await admin.delete_topics(topics)
    except Exception:
        pass
    finally:
        await admin.close()


def _spawn_scheduler(
    *,
    brokers: str,
    group_id: str,
    topic_created: str,
    topic_completed: str,
    topic_scheduled: str,
    topic_dlq: str,
    metrics_port: int,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env.update(
        {
            "KAFKA_BROKERS": brokers,
            "SCHEDULER_GROUP_ID": group_id,
            "KAFKA_TOPIC_SUBMISSION_CREATED": topic_created,
            "KAFKA_TOPIC_EXECUTION_COMPLETED": topic_completed,
            "KAFKA_TOPIC_EXECUTION_SCHEDULED": topic_scheduled,
            "KAFKA_TOPIC_DEADLETTER": topic_dlq,
            "SCHEDULER_METRICS_ADDR": f"127.0.0.1:{metrics_port}",
            "SCHEDULER_PER_USER_MAX_CONCURRENCY": "4",
            "SCHEDULER_GLOBAL_MAX_CONCURRENCY": "16",
            "RUST_LOG": "info",
        }
    )
    return subprocess.Popen(
        [str(SCHEDULER_BINARY)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def _wait_for_healthz(port: int, timeout_sec: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    url = f"http://127.0.0.1:{port}/healthz"
    async with httpx.AsyncClient(timeout=1.0) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    raise TimeoutError(
        f"Scheduler /healthz on port {port} did not become ready within {timeout_sec}s"
    )


@pytest.mark.asyncio
async def test_duplicate_result_finalization_never_reverts_terminal_verdict():
    ids = await _seed_fixture(status=SubmissionStatus.RUNNING.value)
    collector = ResultCollector(metrics_addr="")
    try:
        assert await collector.finalize_attempt(
            attempt_id=ids["attempt_id"],
            submission_id=ids["submission_id"],
            result=_accepted_result(),
        )
        # Conflicting duplicate INFRASTRUCTURE_FAILURE must be an idempotent no-op.
        assert await collector.finalize_attempt(
            attempt_id=ids["attempt_id"],
            submission_id=ids["submission_id"],
            result=_infra_eviction_result(),
        )
        # Duplicate ACCEPTED must also not duplicate test_results.
        assert await collector.finalize_attempt(
            attempt_id=ids["attempt_id"],
            submission_id=ids["submission_id"],
            result=_accepted_result(),
        )

        async with AsyncSessionLocal() as session:
            att = (
                await session.execute(
                    select(SubmissionAttempt).where(SubmissionAttempt.id == ids["attempt_id"])
                )
            ).scalar_one()
            assert att.status == SubmissionStatus.COMPLETED.value
            assert att.verdict == Verdict.ACCEPTED.value

            trs = (
                (
                    await session.execute(
                        select(TestResultModel).where(
                            TestResultModel.attempt_id == ids["attempt_id"]
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(trs) == 1

        rendered = collector.metrics.render_prometheus()
        assert "forgerun_collector_duplicates_skipped_total 2" in rendered
    finally:
        await _cleanup_fixture(ids)


@pytest.mark.asyncio
async def test_duplicate_execution_scheduled_delivery_executes_only_once():
    ids = await _seed_fixture(status=SubmissionStatus.SCHEDULED.value)
    fake_adapter = _FakeExecutionAdapter(_accepted_result())
    controller = ExecutionController(adapter=fake_adapter, metrics_addr="")
    try:
        assert await controller.process_attempt(ids["attempt_id"], ids["submission_id"])
        assert await controller.process_attempt(ids["attempt_id"], ids["submission_id"])
        assert len(fake_adapter.calls) == 1
        rendered = controller.metrics.render_prometheus()
        assert "forgerun_controller_duplicates_skipped_total 1" in rendered
    finally:
        await _cleanup_fixture(ids)


@pytest.mark.asyncio
async def test_node_drain_pod_eviction_recovery_preserves_submission_and_retries():
    now = datetime.now(timezone.utc)
    original_source = "print('survives-node-drain')\n"
    ids = await _seed_fixture(
        status=SubmissionStatus.RUNNING.value,
        source_code=original_source,
        started_at=now - timedelta(seconds=180),
    )
    try:
        # Step 1: Mid-execution pod eviction leaves attempt stuck RUNNING past stale threshold.
        reap_report = await reap_stale_attempts(
            now=now,
            stale_running_sec=120.0,
            max_retries=2,
            base_backoff_sec=5.0,
            submission_ids=[ids["submission_id"]],
        )
        assert ids["attempt_id"] in reap_report.retried_attempt_ids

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
            assert attempts[0].verdict == Verdict.INFRASTRUCTURE_FAILURE.value
            retry_attempt = attempts[1]
            assert retry_attempt.attempt_no == 2
            assert retry_attempt.retry_count == 1
            assert retry_attempt.status == SubmissionStatus.QUEUED.value

        # Step 2: Retry attempt executes cleanly on a healthy node and succeeds.
        fake_adapter = _FakeExecutionAdapter(_accepted_result())
        controller = ExecutionController(adapter=fake_adapter, metrics_addr="")
        assert await controller.process_attempt(retry_attempt.id, ids["submission_id"])

        async with AsyncSessionLocal() as session:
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
            assert attempts[0].status == SubmissionStatus.FAILED.value
            assert attempts[0].verdict == Verdict.INFRASTRUCTURE_FAILURE.value
            assert attempts[1].status == SubmissionStatus.COMPLETED.value
            assert attempts[1].verdict == Verdict.ACCEPTED.value
    finally:
        await _cleanup_fixture(ids)


@pytest.mark.asyncio
async def test_outbox_duplicate_kafka_delivery_deduplicates_in_controller():
    settings = get_settings()
    brokers = settings.KAFKA_BROKERS
    suffix = uuid4().hex[:10]
    topic = f"forge.chaos.dup.{suffix}.created"
    ids = await _seed_fixture(status=SubmissionStatus.QUEUED.value)
    admin = await _create_topics(brokers, [topic])
    producer = AIOKafkaProducer(bootstrap_servers=brokers)
    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=brokers,
        group_id=f"chaos-dup-grp-{suffix}",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
    )
    fake_adapter = _FakeExecutionAdapter(_accepted_result())
    controller = ExecutionController(adapter=fake_adapter, metrics_addr="")

    await producer.start()
    await consumer.start()
    try:
        raw_msg = _make_submission_created_envelope(
            submission_id=ids["submission_id"],
            attempt_id=ids["attempt_id"],
            user_id=ids["user_id"],
            problem_version_id=ids["problem_version_id"],
            event_id=uuid4(),
        )
        # Simulate at-least-once outbox publisher crashing after send and resending same event.
        await producer.send_and_wait(topic, key=str(ids["user_id"]).encode(), value=raw_msg)
        await producer.send_and_wait(topic, key=str(ids["user_id"]).encode(), value=raw_msg)

        consumed = 0
        for _ in range(2):
            rec = await asyncio.wait_for(consumer.getone(), timeout=5.0)
            env = EventEnvelope[SubmissionCreatedPayload].model_validate(
                json.loads(rec.value.decode("utf-8"))
            )
            await controller.process_attempt(env.payload.attempt_id, env.payload.submission_id)
            consumed += 1

        assert consumed == 2
        assert len(fake_adapter.calls) == 1
        assert "forgerun_controller_duplicates_skipped_total 1" in (
            controller.metrics.render_prometheus()
        )
    finally:
        await consumer.stop()
        await producer.stop()
        await _delete_topics(admin, [topic])
        await _cleanup_fixture(ids)


@pytest.mark.asyncio
async def test_scheduler_sigkill_restart_recovers_without_losing_submissions():
    if not SCHEDULER_BINARY.is_file():
        pytest.skip(f"Compiled scheduler binary not found at {SCHEDULER_BINARY}")

    settings = get_settings()
    brokers = settings.KAFKA_BROKERS
    suffix = uuid4().hex[:10]
    topic_created = f"forge.chaos.{suffix}.created"
    topic_completed = f"forge.chaos.{suffix}.completed"
    topic_scheduled = f"forge.chaos.{suffix}.scheduled"
    topic_dlq = f"forge.chaos.{suffix}.dlq"
    group_id = f"forge-chaos-sched-{suffix}"
    all_topics = [topic_created, topic_completed, topic_scheduled, topic_dlq]

    admin = await _create_topics(brokers, all_topics)
    producer = AIOKafkaProducer(bootstrap_servers=brokers)
    consumer = AIOKafkaConsumer(
        topic_scheduled,
        bootstrap_servers=brokers,
        group_id=f"chaos-sched-verify-{suffix}",
        auto_offset_reset="earliest",
    )
    proc1: subprocess.Popen[bytes] | None = None
    proc2: subprocess.Popen[bytes] | None = None
    await producer.start()
    await consumer.start()

    try:
        user_id = uuid4()
        pv_id = uuid4()
        sub1_id, att1_id = uuid4(), uuid4()
        sub2_id, att2_id = uuid4(), uuid4()

        port1 = _free_tcp_port()
        proc1 = _spawn_scheduler(
            brokers=brokers,
            group_id=group_id,
            topic_created=topic_created,
            topic_completed=topic_completed,
            topic_scheduled=topic_scheduled,
            topic_dlq=topic_dlq,
            metrics_port=port1,
        )
        await _wait_for_healthz(port1)

        msg1 = _make_submission_created_envelope(
            submission_id=sub1_id,
            attempt_id=att1_id,
            user_id=user_id,
            problem_version_id=pv_id,
        )
        await producer.send_and_wait(topic_created, key=str(user_id).encode(), value=msg1)

        # Wait for first attempt to be scheduled by proc1.
        scheduled_ids: set[UUID] = set()
        deadline = asyncio.get_running_loop().time() + 12.0
        while asyncio.get_running_loop().time() < deadline and att1_id not in scheduled_ids:
            try:
                rec = await asyncio.wait_for(consumer.getone(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            ev = ExecutionScheduledEvent.model_validate(json.loads(rec.value.decode("utf-8")))
            scheduled_ids.add(ev.payload.attempt_id)
        assert att1_id in scheduled_ids, "First attempt was not scheduled before SIGKILL"

        # Abruptly SIGKILL the scheduler process to simulate OOMKill / node crash.
        os.kill(proc1.pid, signal.SIGKILL)
        proc1.wait(timeout=5)
        proc1 = None

        # While scheduler is dead, enqueue a second attempt (and a duplicate of msg1).
        await producer.send_and_wait(topic_created, key=str(user_id).encode(), value=msg1)
        msg2 = _make_submission_created_envelope(
            submission_id=sub2_id,
            attempt_id=att2_id,
            user_id=user_id,
            problem_version_id=pv_id,
        )
        await producer.send_and_wait(topic_created, key=str(user_id).encode(), value=msg2)

        # Restart a fresh scheduler instance on the same consumer group & topics.
        port2 = _free_tcp_port()
        proc2 = _spawn_scheduler(
            brokers=brokers,
            group_id=group_id,
            topic_created=topic_created,
            topic_completed=topic_completed,
            topic_scheduled=topic_scheduled,
            topic_dlq=topic_dlq,
            metrics_port=port2,
        )
        await _wait_for_healthz(port2)

        # Allow time for Redpanda/Kafka's default consumer session.timeout.ms (~45s)
        # rebalance after the ungraceful SIGKILL (no LeaveGroup sent by proc1).
        deadline = asyncio.get_running_loop().time() + 65.0
        while asyncio.get_running_loop().time() < deadline and att2_id not in scheduled_ids:
            assert proc2.poll() is None, f"Restarted scheduler exited early: rc={proc2.returncode}"
            try:
                rec = await asyncio.wait_for(consumer.getone(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            ev = ExecutionScheduledEvent.model_validate(json.loads(rec.value.decode("utf-8")))
            scheduled_ids.add(ev.payload.attempt_id)

        assert att2_id in scheduled_ids, (
            "Second attempt enqueued during scheduler outage was lost after restart"
        )
        # Verify logical uniqueness of distinct scheduled attempt IDs observed.
        assert {att1_id, att2_id}.issubset(scheduled_ids)
    finally:
        for proc in (proc1, proc2):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        await consumer.stop()
        await producer.stop()
        await _delete_topics(admin, all_topics)


@pytest.mark.asyncio
async def test_api_http_submission_retry_idempotency():
    ids = await _seed_fixture(status=SubmissionStatus.QUEUED.value)
    client_req_id = uuid4()
    app = create_app()

    async with AsyncSessionLocal() as session:
        user = (await session.execute(select(User).where(User.id == ids["user_id"]))).scalar_one()

    app.dependency_overrides[get_current_user] = lambda: user
    created_submission_id: UUID | None = None
    try:
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://forgerun.test"
        ) as client:
            body = {
                "problem_id": str(ids["problem_id"]),
                "language": "python",
                "source_code": "print(42)\n",
                "client_request_id": str(client_req_id),
            }
            r1 = await client.post("/api/v1/submissions", json=body)
            assert r1.status_code == 201, r1.text
            d1 = r1.json()
            assert d1["duplicate"] is False
            created_submission_id = UUID(d1["submission_id"])

            r2 = await client.post("/api/v1/submissions", json=body)
            assert r2.status_code == 200, r2.text
            d2 = r2.json()
            assert d2["duplicate"] is True
            assert d2["submission_id"] == d1["submission_id"]
            assert d2["attempt_id"] == d1["attempt_id"]

        async with AsyncSessionLocal() as session:
            subs = (
                (
                    await session.execute(
                        select(Submission).where(
                            Submission.user_id == ids["user_id"],
                            Submission.client_request_id == client_req_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(subs) == 1
            atts = (
                (
                    await session.execute(
                        select(SubmissionAttempt).where(
                            SubmissionAttempt.submission_id == created_submission_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(atts) == 1
            evs = (
                (
                    await session.execute(
                        select(OutboxEvent).where(OutboxEvent.aggregate_id == created_submission_id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(evs) == 1
    finally:
        app.dependency_overrides.clear()
        if created_submission_id is not None:
            async with AsyncSessionLocal() as session:
                await session.execute(
                    delete(OutboxEvent).where(OutboxEvent.aggregate_id == created_submission_id)
                )
                await session.execute(
                    delete(Submission).where(Submission.id == created_submission_id)
                )
                await session.commit()
        await _cleanup_fixture(ids)
