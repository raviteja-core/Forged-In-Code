from __future__ import annotations

import importlib
import io
import json
import logging
import sys
import threading
import types
import urllib.error
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from forgerun_contracts.enums import Verdict
from forgerun_contracts.events import (
    EventEnvelope,
    ExecutionCompletedPayload,
    ExecutionFailedPayload,
    SubmissionCreatedPayload,
)

from runner.core.models import RunnerResult, SingleTestResult


def _load_worker_modules(monkeypatch: pytest.MonkeyPatch):
    fake_aiokafka = types.ModuleType("aiokafka")
    fake_aiokafka.AIOKafkaConsumer = object
    fake_aiokafka.AIOKafkaProducer = object
    monkeypatch.setitem(sys.modules, "aiokafka", fake_aiokafka)

    telemetry = importlib.import_module("telemetry")
    publisher = importlib.import_module("publisher")
    collector = importlib.import_module("collector")
    return telemetry, publisher, collector


def test_metrics_http_server_get_head_404_405_and_timeout(monkeypatch: pytest.MonkeyPatch):
    telemetry, _, _ = _load_worker_modules(monkeypatch)
    reg = telemetry.MetricsRegistry()
    reg.register_counter("forgerun_test_counter", "Test counter", label_names=("kind",))
    reg.inc_counter("forgerun_test_counter", kind="ok")
    reg.register_histogram("forgerun_test_hist", "Test histogram", buckets=(0.1, 1.0))
    reg.observe_histogram("forgerun_test_hist", 0.05)
    reg.observe_histogram("forgerun_test_hist", 0.5)

    srv = telemetry.MetricsHttpServer("127.0.0.1:0", reg, "forgerun-test")
    host, port = srv.start()
    try:
        assert srv._handler_class.timeout == 2

        with urllib.request.urlopen(f"http://{host}:{port}/metrics", timeout=2) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
            assert 'forgerun_test_counter{kind="ok"} 1' in body
            assert 'forgerun_test_hist_bucket{le="0.1"} 1' in body
            assert 'forgerun_test_hist_bucket{le="1.0"} 2' in body
            assert 'forgerun_test_hist_bucket{le="+Inf"} 2' in body
            assert "forgerun_test_hist_count 2" in body

        for path in ("/healthz", "/readyz"):
            with urllib.request.urlopen(f"http://{host}:{port}{path}", timeout=2) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data == {"status": "ok", "service": "forgerun-test"}

        head_req = urllib.request.Request(f"http://{host}:{port}/metrics", method="HEAD")
        with urllib.request.urlopen(head_req, timeout=2) as resp:
            assert resp.status == 200
            assert resp.read() == b""

        with pytest.raises(urllib.error.HTTPError) as exc_404:
            urllib.request.urlopen(f"http://{host}:{port}/unknown", timeout=2)
        assert exc_404.value.code == 404

        for method in ("POST", "PUT", "DELETE"):
            req = urllib.request.Request(f"http://{host}:{port}/metrics", method=method)
            with pytest.raises(urllib.error.HTTPError) as exc_405:
                urllib.request.urlopen(req, timeout=2)
            assert exc_405.value.code == 405
    finally:
        srv.stop()


def test_metrics_http_server_connection_cap_returns_503(monkeypatch: pytest.MonkeyPatch):
    telemetry, _, _ = _load_worker_modules(monkeypatch)
    reg = telemetry.MetricsRegistry()
    srv = telemetry.MetricsHttpServer("127.0.0.1:0", reg, "forgerun-cap", max_connections=1)
    host, port = srv.start()
    try:
        # Exhaust the single permit to deterministically verify 503 under saturation.
        assert srv._conn_semaphore.acquire(blocking=False)
        try:
            with pytest.raises(urllib.error.HTTPError) as exc_503:
                urllib.request.urlopen(f"http://{host}:{port}/metrics", timeout=2)
            assert exc_503.value.code == 503
        finally:
            srv._conn_semaphore.release()

        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=2) as resp:
            assert resp.status == 200
    finally:
        srv.stop()


def test_traceparent_parse_propagate_and_json_logging(monkeypatch: pytest.MonkeyPatch):
    telemetry, _, _ = _load_worker_modules(monkeypatch)

    assert (
        telemetry.parse_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01")
        is None
    )
    assert (
        telemetry.parse_traceparent("ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
        is None
    )
    assert (
        telemetry.parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01")
        is None
    )

    incoming = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    child = telemetry.ensure_traceparent(incoming)
    assert child != incoming
    assert telemetry.extract_trace_id(child) == "4bf92f3577b34da6a3ce929d0e0e4736"

    headers = telemetry.encode_kafka_headers(
        correlation_id="corr-1", causation_id="cause-1", traceparent=child
    )
    assert telemetry.extract_kafka_header(headers, "CORRELATION_ID") == "corr-1"
    assert telemetry.extract_kafka_header(headers, "causation_id") == "cause-1"
    assert telemetry.extract_kafka_header(headers, "traceparent") == child

    buf = io.StringIO()
    logger = logging.getLogger(f"test-json-{uuid4()}")
    handler = logging.StreamHandler(buf)
    handler.setFormatter(telemetry.StructuredJsonFormatter("forgerun-worker"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    telemetry.log_event(
        logger,
        logging.INFO,
        "worker_step",
        "step completed",
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        correlation_id="corr-1",
        submission_id="sub-1",
        attempt_id="att-1",
    )
    doc = json.loads(buf.getvalue().strip())
    assert doc["service"] == "forgerun-worker"
    assert doc["event"] == "worker_step"
    assert doc["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert doc["correlation_id"] == "corr-1"
    assert doc["submission_id"] == "sub-1"
    assert doc["attempt_id"] == "att-1"
    assert "timestamp" in doc and "level" in doc


def test_atomic_histogram_snapshot_under_concurrency(monkeypatch: pytest.MonkeyPatch):
    telemetry, _, _ = _load_worker_modules(monkeypatch)
    reg = telemetry.MetricsRegistry()
    reg.register_histogram("forgerun_concurrent_hist", "Concurrent test", buckets=(0.5, 1.0))

    def writer():
        for _ in range(200):
            reg.observe_histogram("forgerun_concurrent_hist", 0.25)

    threads = [threading.Thread(target=writer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rendered = reg.render_prometheus()
    assert 'forgerun_concurrent_hist_bucket{le="0.5"} 800' in rendered
    assert 'forgerun_concurrent_hist_bucket{le="+Inf"} 800' in rendered
    assert "forgerun_concurrent_hist_count 800" in rendered


@pytest.mark.asyncio
async def test_outbox_publisher_column_precedence_and_headers(monkeypatch: pytest.MonkeyPatch):
    telemetry, publisher_mod, _ = _load_worker_modules(monkeypatch)

    col_corr = uuid4()
    payload_corr = uuid4()
    col_tp = "00-11111111111111111111111111111111-2222222222222222-01"
    payload_tp = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
    event_id = uuid4()

    outbox_event = SimpleNamespace(
        id=event_id,
        event_type="submission.created",
        created_at=datetime.now(timezone.utc),
        correlation_id=str(col_corr),
        traceparent=col_tp,
        payload={
            "submission_id": str(uuid4()),
            "attempt_id": str(uuid4()),
            "user_id": str(uuid4()),
            "problem_version_id": str(uuid4()),
            "language": "python",
            "base_priority": 50,
            "correlation_id": str(payload_corr),
            "traceparent": payload_tp,
        },
    )

    count_result = MagicMock()
    count_result.scalar.return_value = 1
    events_result = MagicMock()
    events_result.scalars.return_value.all.return_value = [outbox_event]
    update_result = MagicMock()

    fake_session = AsyncMock()
    fake_session.execute.side_effect = [count_result, events_result, update_result]
    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=fake_session)
    fake_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(publisher_mod, "AsyncSessionLocal", lambda: fake_cm)

    pub = publisher_mod.OutboxPublisher(kafka_brokers="localhost:9092", metrics_addr="")
    pub.producer = MagicMock()
    pub.producer.send_and_wait = AsyncMock()

    published = await pub.publish_batch()
    assert published == 1

    call_kwargs = pub.producer.send_and_wait.call_args.kwargs
    env = EventEnvelope[SubmissionCreatedPayload].model_validate_json(
        call_kwargs["value"].decode("utf-8")
    )
    assert env.correlation_id == col_corr
    hdrs = call_kwargs["headers"]
    assert telemetry.extract_kafka_header(hdrs, "correlation_id") == str(col_corr)
    assert (
        telemetry.extract_trace_id(telemetry.extract_kafka_header(hdrs, "traceparent"))
        == "11111111111111111111111111111111"
    )


def test_outbox_publisher_fallback_to_payload_and_event_id(monkeypatch: pytest.MonkeyPatch):
    _, publisher_mod, _ = _load_worker_modules(monkeypatch)
    fallback_id = uuid4()
    payload_corr = uuid4()

    assert publisher_mod._extract_correlation_id(None, {}, fallback_id) == fallback_id
    assert (
        publisher_mod._extract_correlation_id(None, {"correlation_id": str(payload_corr)}, uuid4())
        == payload_corr
    )
    assert (
        publisher_mod._extract_traceparent(
            None, {"traceparent": "00-11111111111111111111111111111111-2222222222222222-01"}
        )
        == "00-11111111111111111111111111111111-2222222222222222-01"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["COMPLETED", "FAILED", "CANCELED", "CANCELLED"])
async def test_collector_skips_all_terminal_statuses(monkeypatch: pytest.MonkeyPatch, status: str):
    _, _, collector_mod = _load_worker_modules(monkeypatch)

    attempt = SimpleNamespace(status=status, verdict=None)
    select_res = MagicMock()
    select_res.scalar_one_or_none.return_value = attempt
    fake_session = AsyncMock()
    fake_session.execute.return_value = select_res
    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=fake_session)
    fake_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(collector_mod, "AsyncSessionLocal", lambda: fake_cm)

    col = collector_mod.ResultCollector(kafka_brokers="localhost:9092", metrics_addr="")
    col.producer = MagicMock()
    col.producer.send_and_wait = AsyncMock()

    result = RunnerResult(
        verdict=Verdict.ACCEPTED,
        execution_ms=10,
        cpu_ms=5,
        peak_memory_bytes=1024,
        tests_passed=1,
        tests_total=1,
        test_results=[],
    )
    ok = await col.finalize_attempt(uuid4(), uuid4(), result)
    assert ok is True
    col.producer.send_and_wait.assert_not_awaited()
    assert "forgerun_collector_duplicates_skipped_total 1" in col.metrics.render_prometheus()


@pytest.mark.asyncio
async def test_collector_cas_loser_skips_insert_and_kafka(monkeypatch: pytest.MonkeyPatch):
    _, _, collector_mod = _load_worker_modules(monkeypatch)

    attempt = SimpleNamespace(status="RUNNING", verdict=None)
    select_res = MagicMock()
    select_res.scalar_one_or_none.return_value = attempt
    cas_res = MagicMock()
    cas_res.scalar_one_or_none.return_value = None  # Lost concurrent CAS race

    fake_session = AsyncMock()
    fake_session.execute.side_effect = [select_res, cas_res]
    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=fake_session)
    fake_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(collector_mod, "AsyncSessionLocal", lambda: fake_cm)

    col = collector_mod.ResultCollector(kafka_brokers="localhost:9092", metrics_addr="")
    col.producer = MagicMock()
    col.producer.send_and_wait = AsyncMock()

    result = RunnerResult(
        verdict=Verdict.ACCEPTED,
        execution_ms=10,
        cpu_ms=5,
        peak_memory_bytes=1024,
        tests_passed=1,
        tests_total=1,
        test_results=[
            SingleTestResult(
                test_index=0,
                verdict=Verdict.ACCEPTED,
                execution_ms=10,
                memory_bytes=1024,
            )
        ],
    )
    ok = await col.finalize_attempt(uuid4(), uuid4(), result)
    assert ok is True
    fake_session.rollback.assert_awaited_once()
    fake_session.commit.assert_not_awaited()
    col.producer.send_and_wait.assert_not_awaited()
    assert "forgerun_collector_duplicates_skipped_total 1" in col.metrics.render_prometheus()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "expect_failed_event"),
    [
        (Verdict.ACCEPTED, False),
        (Verdict.INFRASTRUCTURE_FAILURE, True),
        (Verdict.SANDBOX_ERROR, True),
    ],
)
async def test_collector_emits_completed_and_failed_with_trace_headers(
    monkeypatch: pytest.MonkeyPatch,
    verdict: Verdict,
    expect_failed_event: bool,
):
    telemetry, _, collector_mod = _load_worker_modules(monkeypatch)
    attempt_id = uuid4()
    submission_id = uuid4()
    corr_id = uuid4()
    cause_id = uuid4()
    incoming_tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    attempt = SimpleNamespace(status="RUNNING", verdict=None)
    select_res = MagicMock()
    select_res.scalar_one_or_none.return_value = attempt
    cas_res = MagicMock()
    cas_res.scalar_one_or_none.return_value = attempt_id

    fake_session = AsyncMock()
    fake_session.execute.side_effect = [select_res, cas_res]
    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=fake_session)
    fake_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(collector_mod, "AsyncSessionLocal", lambda: fake_cm)

    col = collector_mod.ResultCollector(kafka_brokers="localhost:9092", metrics_addr="")
    col.producer = MagicMock()
    col.producer.send_and_wait = AsyncMock()

    result = RunnerResult(
        verdict=verdict,
        execution_ms=25,
        cpu_ms=20,
        peak_memory_bytes=2048,
        tests_passed=1 if verdict == Verdict.ACCEPTED else 0,
        tests_total=1,
        test_results=[],
        error_message="boom" if expect_failed_event else None,
    )
    ok = await col.finalize_attempt(
        attempt_id,
        submission_id,
        result,
        correlation_id=corr_id,
        causation_id=cause_id,
        traceparent=incoming_tp,
    )
    assert ok is True

    calls = col.producer.send_and_wait.call_args_list
    expected_count = 2 if expect_failed_event else 1
    assert len(calls) == expected_count

    comp_kwargs = calls[0].kwargs
    comp_env = EventEnvelope[ExecutionCompletedPayload].model_validate_json(
        comp_kwargs["value"].decode("utf-8")
    )
    assert comp_env.correlation_id == corr_id
    assert comp_env.causation_id == cause_id
    assert comp_env.payload.verdict == verdict
    assert (
        telemetry.extract_trace_id(
            telemetry.extract_kafka_header(comp_kwargs["headers"], "traceparent")
        )
        == "4bf92f3577b34da6a3ce929d0e0e4736"
    )
    assert telemetry.extract_kafka_header(comp_kwargs["headers"], "causation_id") == str(cause_id)

    if expect_failed_event:
        fail_kwargs = calls[1].kwargs
        fail_env = EventEnvelope[ExecutionFailedPayload].model_validate_json(
            fail_kwargs["value"].decode("utf-8")
        )
        assert fail_env.correlation_id == corr_id
        assert fail_env.causation_id == cause_id
        assert fail_env.event_type == "execution.failed"
        assert fail_env.payload.retryable == (verdict == Verdict.INFRASTRUCTURE_FAILURE)
        assert isinstance(UUID(str(fail_env.payload.attempt_id)), UUID)
