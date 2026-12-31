import asyncio
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from aiokafka import AIOKafkaProducer
from forgerun_contracts.config import get_settings
from forgerun_contracts.enums import FailureType, Verdict
from forgerun_contracts.events import (
    EventEnvelope,
    ExecutionCompletedPayload,
    ExecutionFailedPayload,
)
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

_THIS_DIR = str(Path(__file__).resolve().parent)
_OUTBOX_DIR = str(Path(__file__).resolve().parent.parent / "outbox-publisher")
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
for _path in (_THIS_DIR, _OUTBOX_DIR, _REPO_ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from telemetry import (  # noqa: E402
    MetricsHttpServer,
    MetricsRegistry,
    configure_json_logging,
    encode_kafka_headers,
    ensure_traceparent,
    extract_trace_id,
    log_event,
)

from runner.core.models import RunnerResult  # noqa: E402
from services.api.src.db.models import SubmissionAttempt, TestResult  # noqa: E402
from services.api.src.db.session import AsyncSessionLocal  # noqa: E402

SERVICE_NAME = "forgerun-result-collector"
DEFAULT_METRICS_ADDR = "0.0.0.0:9103"
TERMINAL_ATTEMPT_STATUSES = ("COMPLETED", "FAILED", "CANCELED", "CANCELLED")

logger = configure_json_logging(SERVICE_NAME)


def build_collector_metrics() -> MetricsRegistry:
    registry = MetricsRegistry()
    registry.register_counter(
        "forgerun_collector_finalized_total",
        "Total execution attempts finalized by result collector",
        label_names=("verdict",),
    )
    registry.register_counter(
        "forgerun_collector_duplicates_skipped_total",
        "Total duplicate finalization requests skipped idempotently",
    )
    registry.register_counter(
        "forgerun_collector_errors_total",
        "Total errors encountered by result collector",
    )
    registry.register_histogram(
        "forgerun_collector_execution_duration_seconds",
        "Observed sandbox execution duration in seconds",
    )
    return registry


def _failure_type_for_verdict(verdict: Verdict) -> FailureType:
    if verdict == Verdict.SANDBOX_ERROR:
        return FailureType.SANDBOX_ERROR
    return FailureType.INFRASTRUCTURE


class ResultCollector:
    def __init__(
        self,
        kafka_brokers: str | None = None,
        metrics: MetricsRegistry | None = None,
        metrics_addr: str | None = None,
    ):
        self.settings = get_settings()
        self.kafka_brokers = kafka_brokers or self.settings.KAFKA_BROKERS
        self.metrics = metrics or build_collector_metrics()
        self.metrics_addr = (
            metrics_addr
            if metrics_addr is not None
            else os.environ.get("COLLECTOR_METRICS_ADDR", DEFAULT_METRICS_ADDR)
        )
        self._metrics_server: MetricsHttpServer | None = None
        self.producer: AIOKafkaProducer | None = None

    def start_metrics_server(self) -> None:
        if self._metrics_server is not None or not self.metrics_addr:
            return
        try:
            server = MetricsHttpServer(self.metrics_addr, self.metrics, SERVICE_NAME)
            host, port = server.start()
            self._metrics_server = server
            log_event(
                logger,
                logging.INFO,
                "metrics_server_started",
                "Serving Prometheus /metrics and /healthz",
                service=SERVICE_NAME,
                addr=f"{host}:{port}",
            )
        except OSError as exc:
            log_event(
                logger,
                logging.WARNING,
                "metrics_server_bind_failed",
                f"Failed to bind metrics listener on {self.metrics_addr}: {exc}",
                service=SERVICE_NAME,
            )

    def stop_metrics_server(self) -> None:
        if self._metrics_server is not None:
            self._metrics_server.stop()
            self._metrics_server = None

    async def start(self) -> None:
        self.producer = AIOKafkaProducer(
            bootstrap_servers=self.kafka_brokers,
            acks="all",
            enable_idempotence=True,
        )
        await self.producer.start()

    async def stop(self) -> None:
        if self.producer:
            await self.producer.stop()
        self.stop_metrics_server()

    async def finalize_attempt(
        self,
        attempt_id: UUID,
        submission_id: UUID,
        result: RunnerResult,
        correlation_id: UUID | None = None,
        causation_id: UUID | None = None,
        traceparent: str | None = None,
    ) -> bool:
        """Idempotently finalizes the attempt in PostgreSQL and emits completion/failure events."""
        now_utc = datetime.now(timezone.utc)
        resolved_corr_id = correlation_id or submission_id
        resolved_tp = ensure_traceparent(traceparent, seed_uuid=resolved_corr_id)
        trace_id = extract_trace_id(resolved_tp)
        is_infra_failure = result.verdict.is_infrastructure_failure
        final_status = "FAILED" if is_infra_failure else "COMPLETED"

        try:
            async with AsyncSessionLocal() as session:
                stmt = select(SubmissionAttempt).where(SubmissionAttempt.id == attempt_id)
                res = await session.execute(stmt)
                attempt = res.scalar_one_or_none()

                if not attempt:
                    self.metrics.inc_counter("forgerun_collector_errors_total")
                    log_event(
                        logger,
                        logging.ERROR,
                        "attempt_not_found",
                        f"Attempt {attempt_id} not found in database",
                        service=SERVICE_NAME,
                        trace_id=trace_id,
                        correlation_id=resolved_corr_id,
                        submission_id=submission_id,
                        attempt_id=attempt_id,
                    )
                    return False

                if attempt.status in TERMINAL_ATTEMPT_STATUSES or attempt.verdict is not None:
                    self.metrics.inc_counter("forgerun_collector_duplicates_skipped_total")
                    log_event(
                        logger,
                        logging.INFO,
                        "duplicate_finalization_skipped",
                        "Attempt already finalized (idempotent no-op)",
                        service=SERVICE_NAME,
                        trace_id=trace_id,
                        correlation_id=resolved_corr_id,
                        submission_id=submission_id,
                        attempt_id=attempt_id,
                        status=attempt.status,
                        verdict=attempt.verdict,
                    )
                    return True

                upd = (
                    update(SubmissionAttempt)
                    .where(
                        SubmissionAttempt.id == attempt_id,
                        SubmissionAttempt.status.notin_(TERMINAL_ATTEMPT_STATUSES),
                        SubmissionAttempt.verdict.is_(None),
                    )
                    .values(
                        status=final_status,
                        verdict=result.verdict.value,
                        execution_ms=result.execution_ms,
                        cpu_ms=result.cpu_ms,
                        peak_memory_bytes=result.peak_memory_bytes,
                        finished_at=now_utc,
                    )
                    .returning(SubmissionAttempt.id)
                )
                upd_res = await session.execute(upd)
                updated_id = upd_res.scalar_one_or_none()
                if updated_id is None:
                    await session.rollback()
                    self.metrics.inc_counter("forgerun_collector_duplicates_skipped_total")
                    log_event(
                        logger,
                        logging.INFO,
                        "duplicate_finalization_skipped",
                        "Attempt transitioned to terminal concurrently (idempotent no-op)",
                        service=SERVICE_NAME,
                        trace_id=trace_id,
                        correlation_id=resolved_corr_id,
                        submission_id=submission_id,
                        attempt_id=attempt_id,
                    )
                    return True

                for tr in result.test_results:
                    ins = (
                        insert(TestResult)
                        .values(
                            id=uuid4(),
                            attempt_id=attempt_id,
                            test_index=tr.test_index,
                            verdict=tr.verdict.value,
                            execution_ms=tr.execution_ms,
                            memory_bytes=tr.memory_bytes,
                            stdout_excerpt=tr.stdout_excerpt,
                            stderr_excerpt=tr.stderr_excerpt,
                        )
                        .on_conflict_do_nothing(constraint="uq_test_result_attempt_index")
                    )
                    await session.execute(ins)

                await session.commit()

            self.metrics.inc_counter(
                "forgerun_collector_finalized_total", verdict=result.verdict.value
            )
            self.metrics.observe_histogram(
                "forgerun_collector_execution_duration_seconds",
                max(0.0, result.execution_ms / 1000.0),
            )
            log_event(
                logger,
                logging.INFO,
                "attempt_finalized",
                f"Attempt finalized with verdict {result.verdict.value} ({result.tests_passed}/{result.tests_total} passed)",
                service=SERVICE_NAME,
                trace_id=trace_id,
                correlation_id=resolved_corr_id,
                submission_id=submission_id,
                attempt_id=attempt_id,
                verdict=result.verdict.value,
                status=final_status,
                execution_ms=result.execution_ms,
                tests_passed=result.tests_passed,
                tests_total=result.tests_total,
            )

            if self.producer:
                headers = encode_kafka_headers(
                    correlation_id=resolved_corr_id,
                    causation_id=causation_id,
                    traceparent=resolved_tp,
                )
                key_bytes = str(attempt_id).encode("utf-8")

                completed_payload = ExecutionCompletedPayload(
                    attempt_id=attempt_id,
                    submission_id=submission_id,
                    verdict=result.verdict,
                    execution_ms=result.execution_ms,
                    cpu_ms=result.cpu_ms,
                    peak_memory_bytes=result.peak_memory_bytes,
                    tests_passed=result.tests_passed,
                    tests_total=result.tests_total,
                    artifact_uri=None,
                )
                completed_envelope = EventEnvelope[ExecutionCompletedPayload](
                    event_id=uuid4(),
                    event_type="execution.completed",
                    schema_version=1,
                    occurred_at=now_utc,
                    correlation_id=resolved_corr_id,
                    causation_id=causation_id,
                    producer="result-collector",
                    payload=completed_payload,
                )
                await self.producer.send_and_wait(
                    topic=self.settings.KAFKA_TOPIC_EXECUTION_COMPLETED,
                    key=key_bytes,
                    value=completed_envelope.model_dump_json().encode("utf-8"),
                    headers=headers,
                )

                if is_infra_failure:
                    failed_payload = ExecutionFailedPayload(
                        attempt_id=attempt_id,
                        submission_id=submission_id,
                        failure_type=_failure_type_for_verdict(result.verdict),
                        error_message=(result.error_message or result.verdict.value)[:1000],
                        retryable=result.verdict == Verdict.INFRASTRUCTURE_FAILURE,
                        details={"verdict": result.verdict.value},
                    )
                    failed_envelope = EventEnvelope[ExecutionFailedPayload](
                        event_id=uuid4(),
                        event_type="execution.failed",
                        schema_version=1,
                        occurred_at=now_utc,
                        correlation_id=resolved_corr_id,
                        causation_id=causation_id,
                        producer="result-collector",
                        payload=failed_payload,
                    )
                    await self.producer.send_and_wait(
                        topic=self.settings.KAFKA_TOPIC_EXECUTION_FAILED,
                        key=key_bytes,
                        value=failed_envelope.model_dump_json().encode("utf-8"),
                        headers=headers,
                    )
                    log_event(
                        logger,
                        logging.WARNING,
                        "execution_failed_emitted",
                        f"Emitted execution.failed for attempt {attempt_id}",
                        service=SERVICE_NAME,
                        trace_id=trace_id,
                        correlation_id=resolved_corr_id,
                        submission_id=submission_id,
                        attempt_id=attempt_id,
                        failure_type=failed_payload.failure_type.value,
                    )

            return True
        except Exception as exc:
            self.metrics.inc_counter("forgerun_collector_errors_total")
            log_event(
                logger,
                logging.ERROR,
                "attempt_finalization_error",
                f"Failed to finalize attempt {attempt_id}: {exc}",
                service=SERVICE_NAME,
                trace_id=trace_id,
                correlation_id=resolved_corr_id,
                submission_id=submission_id,
                attempt_id=attempt_id,
                error=str(exc),
            )
            raise


async def _main() -> None:
    collector = ResultCollector()
    collector.start_metrics_server()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    log_event(
        logger,
        logging.INFO,
        "collector_ready",
        "Result Collector telemetry server running; awaiting shutdown signal",
        service=SERVICE_NAME,
    )
    try:
        await stop_event.wait()
    finally:
        await collector.stop()


if __name__ == "__main__":
    asyncio.run(_main())
