import asyncio
import json
import os
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import forgerun_contracts.config as contracts_config
import httpx
import pytest
from aiokafka import AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import TopicAlreadyExistsError
from controller import ExecutionController
from forgerun_contracts.events import (
    EventEnvelope,
    ExecutionScheduledEvent,
    ExecutionScheduledPayload,
)
from httpx import ASGITransport, AsyncClient
from publisher import OutboxPublisher
from sqlalchemy import func, select

from services.api.src.db.models import OutboxEvent, Submission, SubmissionAttempt
from services.api.src.db.seed import DEFAULT_PROBLEM_ID, seed_initial_data
from services.api.src.db.session import AsyncSessionLocal
from services.api.src.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEDULER_BINARY = REPO_ROOT / "target" / "debug" / "forgerun-scheduler"
SCHEDULER_METRICS_ADDR = "127.0.0.1:19100"
SCHEDULER_METRICS_BASE_URL = f"http://{SCHEDULER_METRICS_ADDR}"


@dataclass
class E2EPipeline:
    run_id: str
    brokers: str
    redis_url: str
    metrics_base_url: str
    topic_submission_created: str
    topic_execution_scheduled: str
    topic_execution_completed: str
    topic_execution_failed: str
    topic_deadletter: str
    _auth_cache: dict[str, str] = field(default_factory=dict)

    @property
    def all_topics(self) -> list[str]:
        return [
            self.topic_submission_created,
            self.topic_execution_scheduled,
            self.topic_execution_completed,
            self.topic_execution_failed,
            self.topic_deadletter,
        ]


def _parse_prometheus_metric(metrics_text: str, metric_name: str) -> float:
    for line in metrics_text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0] == metric_name:
            return float(parts[1])
    raise AssertionError(f"Metric {metric_name!r} not found in /metrics:\n{metrics_text}")


def _fetch_scheduler_metrics(metrics_base_url: str) -> str:
    resp = httpx.get(f"{metrics_base_url}/metrics", timeout=2.0)
    assert resp.status_code == 200, f"Scheduler /metrics returned {resp.status_code}"
    return resp.text


def _wait_for_scheduler_ready(
    proc: subprocess.Popen[bytes],
    log_file: tempfile.TemporaryFile,  # type: ignore[type-arg]
    metrics_base_url: str,
    timeout_sec: float = 15.0,
) -> str:
    deadline = time.monotonic() + timeout_sec
    last_err: str = ""
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            log_file.seek(0)
            logs = log_file.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"forgerun-scheduler exited prematurely with code {exit_code}.\nLogs:\n{logs}"
            )
        try:
            health = httpx.get(f"{metrics_base_url}/healthz", timeout=1.0)
            if health.status_code == 200:
                return _fetch_scheduler_metrics(metrics_base_url)
            last_err = f"healthz returned {health.status_code}"
        except httpx.HTTPError as exc:
            last_err = str(exc)
        time.sleep(0.15)
    log_file.seek(0)
    logs = log_file.read().decode("utf-8", errors="replace")
    raise RuntimeError(
        f"forgerun-scheduler did not become ready within {timeout_sec}s ({last_err}).\nLogs:\n{logs}"
    )


async def _create_topics(brokers: str, topics: list[str]) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=brokers)
    await admin.start()
    try:
        new_topics = [NewTopic(name=t, num_partitions=1, replication_factor=1) for t in topics]
        try:
            await admin.create_topics(new_topics=new_topics, validate_only=False)
        except TopicAlreadyExistsError:
            pass
    finally:
        await admin.close()


async def _delete_topics(brokers: str, topics: list[str]) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=brokers)
    await admin.start()
    try:
        await admin.delete_topics(topics)
    except Exception:
        pass
    finally:
        await admin.close()


@dataclass
class _SharedSchedulerState:
    pipeline: E2EPipeline
    proc: subprocess.Popen[bytes]
    log_file: tempfile.TemporaryFile  # type: ignore[type-arg]
    saved_env: dict[str, str | None]
    saved_settings: object
    refcount: int = 1


def _start_shared_pipeline() -> _SharedSchedulerState:
    assert SCHEDULER_BINARY.is_file() and os.access(SCHEDULER_BINARY, os.X_OK), (
        f"Real Rust scheduler binary missing or not executable: {SCHEDULER_BINARY}. "
        "Run `cargo build --bin forgerun-scheduler` first."
    )

    # Fail fast before mutating env or creating topics if the metrics port is already bound.
    host, port_str = SCHEDULER_METRICS_ADDR.rsplit(":", 1)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, int(port_str)))
        except OSError as exc:
            raise RuntimeError(
                f"SCHEDULER_METRICS_ADDR {SCHEDULER_METRICS_ADDR} is already in use: {exc}"
            ) from exc

    run_id = uuid4().hex[:10]
    brokers = os.environ.get("KAFKA_BROKERS", "localhost:9092")
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

    pipeline = E2EPipeline(
        run_id=run_id,
        brokers=brokers,
        redis_url=redis_url,
        metrics_base_url=SCHEDULER_METRICS_BASE_URL,
        topic_submission_created=f"e2e.{run_id}.submission.created.v1",
        topic_execution_scheduled=f"e2e.{run_id}.execution.scheduled.v1",
        topic_execution_completed=f"e2e.{run_id}.execution.completed.v1",
        topic_execution_failed=f"e2e.{run_id}.execution.failed.v1",
        topic_deadletter=f"e2e.{run_id}.deadletter.v1",
    )

    env_overrides = {
        "KAFKA_BROKERS": brokers,
        "REDIS_URL": redis_url,
        "KAFKA_TOPIC_SUBMISSION_CREATED": pipeline.topic_submission_created,
        "KAFKA_TOPIC_EXECUTION_SCHEDULED": pipeline.topic_execution_scheduled,
        "KAFKA_TOPIC_EXECUTION_COMPLETED": pipeline.topic_execution_completed,
        "KAFKA_TOPIC_EXECUTION_FAILED": pipeline.topic_execution_failed,
        "KAFKA_TOPIC_DEADLETTER": pipeline.topic_deadletter,
        # DEV-ONLY test harness backend (never used in production).
        "EXECUTION_BACKEND": "local-dev",
    }
    saved_env = {k: os.environ.get(k) for k in env_overrides}
    saved_settings = contracts_config._settings

    for key, val in env_overrides.items():
        os.environ[key] = val
    contracts_config._settings = None

    asyncio.run(_create_topics(brokers, pipeline.all_topics))

    scheduler_env = os.environ.copy()
    scheduler_env.update(
        {
            "SCHEDULER_GROUP_ID": f"e2e-scheduler-{run_id}",
            "SCHEDULER_METRICS_ADDR": SCHEDULER_METRICS_ADDR,
            "SCHEDULER_PER_USER_MAX_CONCURRENCY": "10",
            "SCHEDULER_GLOBAL_MAX_CONCURRENCY": "100",
            "RUST_LOG": "info",
        }
    )

    log_file = tempfile.TemporaryFile()
    proc = subprocess.Popen(
        [str(SCHEDULER_BINARY)],
        env=scheduler_env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    try:
        initial_metrics = _wait_for_scheduler_ready(proc, log_file, pipeline.metrics_base_url)
        assert "forgerun_scheduler_enqueued_total" in initial_metrics
        assert "forgerun_scheduler_scheduled_total" in initial_metrics
    except Exception:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        log_file.close()
        asyncio.run(_delete_topics(brokers, pipeline.all_topics))
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        contracts_config._settings = saved_settings
        raise

    return _SharedSchedulerState(
        pipeline=pipeline,
        proc=proc,
        log_file=log_file,
        saved_env=saved_env,
        saved_settings=saved_settings,
    )


def _stop_shared_pipeline(state: _SharedSchedulerState) -> None:
    if state.proc.poll() is None:
        state.proc.terminate()
        try:
            state.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            state.proc.kill()
            state.proc.wait(timeout=5.0)
    state.log_file.close()
    asyncio.run(_delete_topics(state.pipeline.brokers, state.pipeline.all_topics))
    for key, prev in state.saved_env.items():
        if prev is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prev
    contracts_config._settings = state.saved_settings  # type: ignore[assignment]


@pytest.fixture(scope="session")
def e2e_pipeline(request: pytest.FixtureRequest):
    """Starts a single real compiled Rust forgerun-scheduler binary shared across E2E modules."""
    # Store on pytest's session config because test_vertical_slice.py may be imported both
    # as `test_vertical_slice` (pytest collector) and `tests.e2e.test_vertical_slice`.
    attr = "_forgerun_e2e_scheduler_state"
    state: _SharedSchedulerState | None = getattr(request.config, attr, None)
    if state is None:
        state = _start_shared_pipeline()
        setattr(request.config, attr, state)
    else:
        state.refcount += 1

    try:
        yield state.pipeline
    finally:
        state.refcount -= 1
        if state.refcount <= 0:
            setattr(request.config, attr, None)
            _stop_shared_pipeline(state)


async def get_auth_context(
    client: AsyncClient, pipeline: E2EPipeline
) -> tuple[dict[str, str], UUID]:
    """Registers a fresh E2E user once per session and verifies real login + Bearer JWT auth."""
    if "access_token" not in pipeline._auth_cache:
        email = f"e2e-{pipeline.run_id}@forgerun.test"
        password = f"E2e-{pipeline.run_id}-Pass!"
        reg_resp = await client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": password},
        )
        assert reg_resp.status_code == 201, (
            f"Register failed: {reg_resp.status_code} {reg_resp.text}"
        )

        login_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        assert login_resp.status_code == 200, (
            f"Login failed: {login_resp.status_code} {login_resp.text}"
        )
        body = login_resp.json()
        pipeline._auth_cache["access_token"] = body["access_token"]
        pipeline._auth_cache["user_id"] = body["user"]["id"]

    headers = {"Authorization": f"Bearer {pipeline._auth_cache['access_token']}"}
    user_id = UUID(pipeline._auth_cache["user_id"])
    return headers, user_id


async def _wait_outbox_published(publisher: OutboxPublisher, sub_id: UUID) -> None:
    for _ in range(20):
        await publisher.publish_batch(batch_size=100)
        async with AsyncSessionLocal() as session:
            published_at = await session.scalar(
                select(OutboxEvent.published_at).where(OutboxEvent.aggregate_id == sub_id)
            )
            if published_at is not None:
                return
        await asyncio.sleep(0.05)
    raise AssertionError(f"OutboxEvent for submission {sub_id} was not published")


async def run_pipeline_step(
    sub_id: str,
    attempt_id: str,
    pipeline: E2EPipeline,
    timeout_sec: float = 30.0,
) -> None:
    """Runs OutboxPublisher -> Kafka -> REAL forgerun-scheduler -> ExecutionController -> ResultCollector -> DB."""
    before_metrics = _fetch_scheduler_metrics(pipeline.metrics_base_url)
    enqueued_before = _parse_prometheus_metric(before_metrics, "forgerun_scheduler_enqueued_total")
    scheduled_before = _parse_prometheus_metric(
        before_metrics, "forgerun_scheduler_scheduled_total"
    )

    target_sub_uuid = UUID(sub_id)
    target_attempt_uuid = UUID(attempt_id)

    # 1. Publish submission.created via real OutboxPublisher
    publisher = OutboxPublisher(kafka_brokers=pipeline.brokers, metrics_addr="")
    await publisher.start()
    try:
        await _wait_outbox_published(publisher, target_sub_uuid)
    finally:
        await publisher.stop()

    # 2. Consume from execution.scheduled populated by the REAL Rust forgerun-scheduler binary
    controller = ExecutionController(kafka_brokers=pipeline.brokers, metrics_addr="")
    await controller.start()
    processed_target = False
    deadline = time.monotonic() + timeout_sec
    try:
        assert controller.consumer is not None
        while time.monotonic() < deadline:
            remaining = max(0.5, min(2.0, deadline - time.monotonic()))
            try:
                msg = await asyncio.wait_for(controller.consumer.getone(), timeout=remaining)
            except asyncio.TimeoutError:
                continue

            data = json.loads(msg.value.decode("utf-8"))
            event = ExecutionScheduledEvent.model_validate(data)
            assert event.producer == "forgerun-scheduler", (
                f"Expected real forgerun-scheduler producer, got {event.producer!r}"
            )
            if event.payload.attempt_id != target_attempt_uuid:
                # Skip unrelated events (e.g., stale outbox rows from other tests) and advance offset.
                await controller.consumer.commit()
                continue

            success = await controller.process_attempt(
                attempt_id=event.payload.attempt_id,
                submission_id=event.payload.submission_id,
                correlation_id=event.correlation_id,
                causation_id=event.event_id,
            )
            assert success, f"ExecutionController failed to process attempt {attempt_id}"
            await controller.consumer.commit()
            processed_target = True
            break
    finally:
        await controller.stop()

    assert processed_target, (
        f"Attempt {attempt_id} was not scheduled by real forgerun-scheduler within {timeout_sec}s"
    )

    # 3. Verify real Rust scheduler counters incremented
    after_metrics = _fetch_scheduler_metrics(pipeline.metrics_base_url)
    enqueued_after = _parse_prometheus_metric(after_metrics, "forgerun_scheduler_enqueued_total")
    scheduled_after = _parse_prometheus_metric(after_metrics, "forgerun_scheduler_scheduled_total")
    assert enqueued_after >= enqueued_before + 1, (
        f"Expected forgerun_scheduler_enqueued_total to increment: {enqueued_before} -> {enqueued_after}"
    )
    assert scheduled_after >= scheduled_before + 1, (
        f"Expected forgerun_scheduler_scheduled_total to increment: {scheduled_before} -> {scheduled_after}"
    )


@pytest.mark.asyncio
async def test_acceptance_1_correct_solution_accepted(e2e_pipeline: E2EPipeline):  # noqa: F811
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    correct_source = """
import sys
lines = sys.stdin.read().split()
if lines:
    nums = [int(x) for x in lines[:-1]]
    target = int(lines[-1])
    for i in range(len(nums)):
        for j in range(i+1, len(nums)):
            if nums[i] + nums[j] == target:
                print(f"{i} {j}")
                sys.exit(0)
"""

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth_headers, _ = await get_auth_context(client, e2e_pipeline)
        resp = await client.post(
            "/api/v1/submissions",
            headers=auth_headers,
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": correct_source,
                "client_request_id": str(uuid4()),
            },
        )
        assert resp.status_code == 201
        sub_id = resp.json()["submission_id"]
        attempt_id = resp.json()["attempt_id"]

        await run_pipeline_step(sub_id, attempt_id, e2e_pipeline)

        resp_detail = await client.get(f"/api/v1/submissions/{sub_id}", headers=auth_headers)
        assert resp_detail.status_code == 200
        detail = resp_detail.json()
        assert detail["status"] == "COMPLETED"
        assert detail["verdict"] == "ACCEPTED"
        assert len(detail["test_results"]) == 5


@pytest.mark.asyncio
async def test_acceptance_2_wrong_solution_wrong_answer(e2e_pipeline: E2EPipeline):  # noqa: F811
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    wrong_source = "print('999 999')"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth_headers, _ = await get_auth_context(client, e2e_pipeline)
        resp = await client.post(
            "/api/v1/submissions",
            headers=auth_headers,
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": wrong_source,
                "client_request_id": str(uuid4()),
            },
        )
        assert resp.status_code == 201
        sub_id = resp.json()["submission_id"]
        attempt_id = resp.json()["attempt_id"]

        await run_pipeline_step(sub_id, attempt_id, e2e_pipeline)

        resp_detail = await client.get(f"/api/v1/submissions/{sub_id}", headers=auth_headers)
        assert resp_detail.status_code == 200
        detail = resp_detail.json()
        assert detail["status"] == "COMPLETED"
        assert detail["verdict"] == "WRONG_ANSWER"


@pytest.mark.asyncio
async def test_acceptance_3_infinite_loop_time_limit(e2e_pipeline: E2EPipeline):  # noqa: F811
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    loop_source = "while True:\n    pass"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth_headers, _ = await get_auth_context(client, e2e_pipeline)
        resp = await client.post(
            "/api/v1/submissions",
            headers=auth_headers,
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": loop_source,
                "client_request_id": str(uuid4()),
            },
        )
        assert resp.status_code == 201
        sub_id = resp.json()["submission_id"]
        attempt_id = resp.json()["attempt_id"]

        await run_pipeline_step(sub_id, attempt_id, e2e_pipeline)

        resp_detail = await client.get(f"/api/v1/submissions/{sub_id}", headers=auth_headers)
        assert resp_detail.status_code == 200
        detail = resp_detail.json()
        assert detail["status"] == "COMPLETED"
        assert detail["verdict"] == "TIME_LIMIT"


@pytest.mark.asyncio
async def test_acceptance_4_excessive_output_output_limit(e2e_pipeline: E2EPipeline):  # noqa: F811
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    bomb_source = "print('Z' * 300000)"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth_headers, _ = await get_auth_context(client, e2e_pipeline)
        resp = await client.post(
            "/api/v1/submissions",
            headers=auth_headers,
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": bomb_source,
                "client_request_id": str(uuid4()),
            },
        )
        assert resp.status_code == 201
        sub_id = resp.json()["submission_id"]
        attempt_id = resp.json()["attempt_id"]

        await run_pipeline_step(sub_id, attempt_id, e2e_pipeline)

        resp_detail = await client.get(f"/api/v1/submissions/{sub_id}", headers=auth_headers)
        assert resp_detail.status_code == 200
        detail = resp_detail.json()
        assert detail["status"] == "COMPLETED"
        assert detail["verdict"] == "OUTPUT_LIMIT"


@pytest.mark.asyncio
async def test_acceptance_5_duplicate_client_request_id_idempotency(
    e2e_pipeline: E2EPipeline,  # noqa: F811
):
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    client_req_id = str(uuid4())
    req_body = {
        "problem_id": str(DEFAULT_PROBLEM_ID),
        "language": "python",
        "source_code": "print('1 2')",
        "client_request_id": client_req_id,
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth_headers, user_id = await get_auth_context(client, e2e_pipeline)
        resp1 = await client.post("/api/v1/submissions", headers=auth_headers, json=req_body)
        assert resp1.status_code == 201
        sub1_id = resp1.json()["submission_id"]

        resp2 = await client.post("/api/v1/submissions", headers=auth_headers, json=req_body)
        assert resp2.status_code == 200
        assert resp2.json()["duplicate"] is True
        sub2_id = resp2.json()["submission_id"]

        assert sub1_id == sub2_id

        async with AsyncSessionLocal() as session:
            count = await session.scalar(
                select(func.count(Submission.id)).where(
                    Submission.user_id == user_id,
                    Submission.client_request_id == UUID(client_req_id),
                )
            )
            assert count == 1, "Duplicate submission rows created in database"


@pytest.mark.asyncio
async def test_acceptance_6_duplicate_kafka_event_no_second_attempt(
    e2e_pipeline: E2EPipeline,  # noqa: F811
):
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth_headers, user_id = await get_auth_context(client, e2e_pipeline)
        resp = await client.post(
            "/api/v1/submissions",
            headers=auth_headers,
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": "print('hello')",
                "client_request_id": str(uuid4()),
            },
        )
        assert resp.status_code == 201
        sub_id = resp.json()["submission_id"]
        attempt_id = resp.json()["attempt_id"]

        await run_pipeline_step(sub_id, attempt_id, e2e_pipeline)

        resp_before = await client.get(f"/api/v1/submissions/{sub_id}", headers=auth_headers)
        assert resp_before.status_code == 200
        original_verdict = resp_before.json()["verdict"]
        assert original_verdict == "WRONG_ANSWER"

    # Simulate duplicate delivery of the exact same Kafka execution.scheduled event
    producer = AIOKafkaProducer(bootstrap_servers=e2e_pipeline.brokers)
    await producer.start()
    try:
        dup_payload = ExecutionScheduledPayload(
            attempt_id=UUID(attempt_id),
            submission_id=UUID(sub_id),
            user_id=user_id,
            priority=50,
            scheduled_at=datetime.now(timezone.utc),
            scheduler_partition=0,
        )
        duplicate_event = EventEnvelope[ExecutionScheduledPayload](
            event_id=uuid4(),
            event_type="execution.scheduled",
            schema_version=1,
            occurred_at=datetime.now(timezone.utc),
            correlation_id=uuid4(),
            producer="scheduler-retransmit",
            payload=dup_payload,
        )
        await producer.send_and_wait(
            e2e_pipeline.topic_execution_scheduled,
            key=attempt_id.encode("utf-8"),
            value=duplicate_event.model_dump_json().encode("utf-8"),
        )
    finally:
        await producer.stop()

    controller = ExecutionController(kafka_brokers=e2e_pipeline.brokers, metrics_addr="")
    await controller.start()
    duplicate_handled = False
    deadline = time.monotonic() + 15.0
    try:
        assert controller.consumer is not None
        while time.monotonic() < deadline:
            try:
                msg = await asyncio.wait_for(controller.consumer.getone(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
            data = json.loads(msg.value.decode("utf-8"))
            event = ExecutionScheduledEvent.model_validate(data)
            if event.payload.attempt_id != UUID(attempt_id):
                await controller.consumer.commit()
                continue
            ok = await controller.process_attempt(
                attempt_id=event.payload.attempt_id,
                submission_id=event.payload.submission_id,
                correlation_id=event.correlation_id,
                causation_id=event.event_id,
            )
            assert ok is True
            await controller.consumer.commit()
            duplicate_handled = True
            break
    finally:
        await controller.stop()

    assert duplicate_handled, "Duplicate execution.scheduled event was not consumed"
    dup_skipped = _parse_prometheus_metric(
        controller.metrics.render_prometheus(),
        "forgerun_controller_duplicates_skipped_total",
    )
    assert dup_skipped >= 1, "Expected duplicate delivery to be suppressed idempotently"

    async with AsyncSessionLocal() as session:
        attempts_count = await session.scalar(
            select(func.count(SubmissionAttempt.id)).where(
                SubmissionAttempt.submission_id == UUID(sub_id)
            )
        )
        assert attempts_count == 1, "Duplicate attempt row was created!"
        verdict = await session.scalar(
            select(SubmissionAttempt.verdict).where(SubmissionAttempt.id == UUID(attempt_id))
        )
        assert verdict == original_verdict, "Original verdict was overwritten by duplicate delivery"
