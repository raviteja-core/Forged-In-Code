import asyncio
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

_THIS_DIR = str(Path(__file__).resolve().parent)
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
_COLLECTOR_DIR = str(Path(__file__).resolve().parent.parent / "result-collector")
_OUTBOX_DIR = str(Path(__file__).resolve().parent.parent / "outbox-publisher")
for _path in (_THIS_DIR, _COLLECTOR_DIR, _OUTBOX_DIR, _REPO_ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from adapters import (  # noqa: E402
    ExecutionAdapter,
    ExecutionRequest,
    KubernetesJobExecutionAdapter,
    build_job_name,
    create_execution_adapter,
)
from aiokafka import AIOKafkaConsumer  # noqa: E402
from collector import ResultCollector  # noqa: E402
from forgerun_contracts.config import get_settings  # noqa: E402
from forgerun_contracts.events import ExecutionScheduledEvent  # noqa: E402
from sqlalchemy import select, update  # noqa: E402
from sqlalchemy.orm import selectinload  # noqa: E402
from telemetry import (  # noqa: E402
    MetricsHttpServer,
    MetricsRegistry,
    configure_json_logging,
    ensure_traceparent,
    extract_kafka_header,
    extract_trace_id,
    log_event,
)

from runner.core.models import ExecutionLimits, TestCase  # noqa: E402
from services.api.src.db.models import Submission, SubmissionAttempt  # noqa: E402
from services.api.src.db.session import AsyncSessionLocal  # noqa: E402

SERVICE_NAME = "forgerun-execution-controller"
DEFAULT_METRICS_ADDR = "0.0.0.0:9102"
TERMINAL_ATTEMPT_STATUSES = ("COMPLETED", "FAILED", "CANCELED", "CANCELLED")

logger = configure_json_logging(SERVICE_NAME)


def build_controller_metrics() -> MetricsRegistry:
    registry = MetricsRegistry()
    registry.register_counter(
        "forgerun_controller_dispatched_total",
        "Total execution attempts dispatched to a runner backend",
        label_names=("backend", "language"),
    )
    registry.register_counter(
        "forgerun_controller_duplicates_skipped_total",
        "Total duplicate scheduled attempt deliveries skipped idempotently",
    )
    registry.register_counter(
        "forgerun_controller_errors_total",
        "Total execution controller errors grouped by processing stage",
        label_names=("stage",),
    )
    registry.register_counter(
        "forgerun_controller_retries_total",
        "Total execution attempt retries observed by controller",
    )
    registry.register_histogram(
        "forgerun_controller_job_duration_seconds",
        "Duration of runner adapter execute() calls in seconds",
    )
    return registry


def _adapter_backend_label(adapter: ExecutionAdapter) -> str:
    if isinstance(adapter, KubernetesJobExecutionAdapter):
        return "kubernetes"
    name = type(adapter).__name__.lower()
    if "localdev" in name:
        return "local-dev"
    return name


class ExecutionController:
    def __init__(
        self,
        kafka_brokers: str | None = None,
        adapter: ExecutionAdapter | None = None,
        metrics: MetricsRegistry | None = None,
        metrics_addr: str | None = None,
    ):
        self.settings = get_settings()
        self.kafka_brokers = kafka_brokers or self.settings.KAFKA_BROKERS
        runtime_class = (
            os.environ.get("RUNNER_RUNTIME_CLASS") or self.settings.SANDBOX_RUNTIME_CLASS
        )
        self.adapter: ExecutionAdapter = adapter or create_execution_adapter(
            runtime_class_name=runtime_class
        )
        self.metrics = metrics or build_controller_metrics()
        self.metrics_addr = (
            metrics_addr
            if metrics_addr is not None
            else os.environ.get("CONTROLLER_METRICS_ADDR", DEFAULT_METRICS_ADDR)
        )
        self._metrics_server: MetricsHttpServer | None = None
        self.consumer: AIOKafkaConsumer | None = None
        self.result_collector = ResultCollector(self.kafka_brokers)
        self._running = False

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
        log_event(
            logger,
            logging.INFO,
            "controller_starting",
            f"Starting Execution Controller with adapter={type(self.adapter).__name__}",
            service=SERVICE_NAME,
            adapter=type(self.adapter).__name__,
            backend=_adapter_backend_label(self.adapter),
        )
        await self.result_collector.start()

        self.consumer = AIOKafkaConsumer(
            self.settings.KAFKA_TOPIC_EXECUTION_SCHEDULED,
            bootstrap_servers=self.kafka_brokers,
            group_id="forgerun-execution-controller",
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        await self.consumer.start()
        self._running = True

    async def stop(self) -> None:
        self._running = False
        if self.consumer:
            await self.consumer.stop()
        await self.adapter.close()
        await self.result_collector.stop()
        self.stop_metrics_server()

    async def process_attempt(
        self,
        attempt_id: UUID,
        submission_id: UUID,
        correlation_id: UUID | None = None,
        causation_id: UUID | None = None,
        traceparent: str | None = None,
    ) -> bool:
        """Atomically guards terminal state, executes via ExecutionAdapter, and finalizes."""
        now_utc = datetime.now(timezone.utc)
        resolved_corr_id = correlation_id or submission_id
        resolved_tp = ensure_traceparent(traceparent, seed_uuid=resolved_corr_id)
        trace_id = extract_trace_id(resolved_tp)
        backend_label = _adapter_backend_label(self.adapter)
        pod_name = (
            build_job_name(attempt_id)
            if isinstance(self.adapter, KubernetesJobExecutionAdapter)
            else f"local-dev-{attempt_id}"
        )

        async with AsyncSessionLocal() as session:
            attempt_res = await session.execute(
                select(SubmissionAttempt.status, SubmissionAttempt.verdict).where(
                    SubmissionAttempt.id == attempt_id
                )
            )
            attempt_row = attempt_res.one_or_none()
            if attempt_row is None:
                self.metrics.inc_counter("forgerun_controller_errors_total", stage="db_lookup")
                log_event(
                    logger,
                    logging.ERROR,
                    "attempt_not_found",
                    f"Attempt {attempt_id} not found for submission {submission_id}",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=resolved_corr_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                )
                return False

            current_status, current_verdict = attempt_row
            if current_status in TERMINAL_ATTEMPT_STATUSES or current_verdict is not None:
                self.metrics.inc_counter("forgerun_controller_duplicates_skipped_total")
                log_event(
                    logger,
                    logging.INFO,
                    "duplicate_attempt_skipped",
                    "Attempt already terminal; skipping duplicate delivery",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=resolved_corr_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                    status=current_status,
                    verdict=current_verdict,
                )
                return True

            stmt = (
                select(Submission)
                .where(Submission.id == submission_id)
                .options(selectinload(Submission.problem_version))
            )
            res = await session.execute(stmt)
            submission = res.scalar_one_or_none()
            if not submission:
                self.metrics.inc_counter("forgerun_controller_errors_total", stage="db_lookup")
                log_event(
                    logger,
                    logging.ERROR,
                    "submission_not_found",
                    f"Submission {submission_id} not found for attempt {attempt_id}",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=resolved_corr_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                )
                return False

            # Atomic transition guard prevents concurrent duplicates from reverting terminal rows.
            upd = (
                update(SubmissionAttempt)
                .where(
                    SubmissionAttempt.id == attempt_id,
                    SubmissionAttempt.status.notin_(TERMINAL_ATTEMPT_STATUSES),
                    SubmissionAttempt.verdict.is_(None),
                )
                .values(
                    status="RUNNING",
                    started_at=now_utc,
                    pod_name=pod_name,
                )
                .returning(SubmissionAttempt.retry_count)
            )
            upd_res = await session.execute(upd)
            retry_count = upd_res.scalar_one_or_none()
            if retry_count is None:
                await session.rollback()
                self.metrics.inc_counter("forgerun_controller_duplicates_skipped_total")
                log_event(
                    logger,
                    logging.INFO,
                    "duplicate_attempt_skipped",
                    "Attempt transitioned to terminal concurrently; skipping duplicate delivery",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=resolved_corr_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                )
                return True
            if retry_count > 0:
                self.metrics.inc_counter("forgerun_controller_retries_total")
            await session.commit()

            manifest = submission.problem_version.runtime_manifest
            raw_tests = manifest.get("test_cases", [])
            test_cases = [
                TestCase(input=t["input"], expected_output=t["expected_output"]) for t in raw_tests
            ]
            limits = ExecutionLimits(
                time_limit_ms=manifest.get("time_limit_ms", self.settings.DEFAULT_TIME_LIMIT_MS),
                memory_limit_mb=manifest.get(
                    "memory_limit_mb", self.settings.DEFAULT_MEMORY_LIMIT_MB
                ),
                max_output_bytes=manifest.get("max_output_bytes", self.settings.MAX_OUTPUT_BYTES),
            )
            request = ExecutionRequest(
                attempt_id=attempt_id,
                submission_id=submission_id,
                language=submission.language,
                source_code=submission.source_code,
                test_cases=test_cases,
                limits=limits,
                correlation_id=resolved_corr_id,
            )

        self.metrics.inc_counter(
            "forgerun_controller_dispatched_total",
            backend=backend_label,
            language=str(request.language).lower(),
        )
        exec_start = time.monotonic()
        try:
            runner_result = await self.adapter.execute(request)
        except Exception as exc:
            self.metrics.inc_counter("forgerun_controller_errors_total", stage="execute")
            log_event(
                logger,
                logging.ERROR,
                "execution_adapter_error",
                f"Runner adapter failed for attempt {attempt_id}: {exc}",
                service=SERVICE_NAME,
                trace_id=trace_id,
                correlation_id=resolved_corr_id,
                submission_id=submission_id,
                attempt_id=attempt_id,
                backend=backend_label,
                error=str(exc),
            )
            raise
        finally:
            self.metrics.observe_histogram(
                "forgerun_controller_job_duration_seconds",
                time.monotonic() - exec_start,
            )

        try:
            await self.result_collector.finalize_attempt(
                attempt_id=attempt_id,
                submission_id=submission_id,
                result=runner_result,
                correlation_id=resolved_corr_id,
                causation_id=causation_id,
                traceparent=resolved_tp,
            )
        except Exception as exc:
            self.metrics.inc_counter("forgerun_controller_errors_total", stage="finalize")
            log_event(
                logger,
                logging.ERROR,
                "finalize_attempt_error",
                f"Failed to finalize attempt {attempt_id}: {exc}",
                service=SERVICE_NAME,
                trace_id=trace_id,
                correlation_id=resolved_corr_id,
                submission_id=submission_id,
                attempt_id=attempt_id,
                error=str(exc),
            )
            raise

        return True

    async def process_one_event(self, timeout_sec: float = 3.0) -> bool:
        """Processes one scheduled execution event from Kafka."""
        if not self.consumer:
            raise RuntimeError("Consumer not started")

        try:
            msg = await asyncio.wait_for(self.consumer.getone(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            return False

        header_traceparent = extract_kafka_header(getattr(msg, "headers", None), "traceparent")
        header_corr_raw = extract_kafka_header(getattr(msg, "headers", None), "correlation_id")
        trace_id = extract_trace_id(header_traceparent)

        try:
            data = json.loads(msg.value.decode("utf-8"))
            event = ExecutionScheduledEvent.model_validate(data)
            attempt_id = event.payload.attempt_id
            submission_id = event.payload.submission_id

            correlation_id = event.correlation_id
            if correlation_id is None and header_corr_raw:
                try:
                    correlation_id = UUID(header_corr_raw)
                except ValueError:
                    correlation_id = submission_id

            traceparent = ensure_traceparent(header_traceparent, seed_uuid=correlation_id)
            trace_id = extract_trace_id(traceparent)

            log_event(
                logger,
                logging.INFO,
                "execution_scheduled_received",
                "Executing scheduled attempt",
                service=SERVICE_NAME,
                trace_id=trace_id,
                correlation_id=correlation_id,
                submission_id=submission_id,
                attempt_id=attempt_id,
                event_id=str(event.event_id),
            )
            success = await self.process_attempt(
                attempt_id,
                submission_id,
                correlation_id=correlation_id,
                causation_id=event.event_id,
                traceparent=traceparent,
            )
            if success:
                await self.consumer.commit()
            return success
        except Exception as exc:
            self.metrics.inc_counter("forgerun_controller_errors_total", stage="consume")
            log_event(
                logger,
                logging.ERROR,
                "scheduled_event_processing_failed",
                f"Failed to process scheduled event: {exc}",
                service=SERVICE_NAME,
                trace_id=trace_id,
                correlation_id=header_corr_raw,
                error=str(exc),
            )
            return False

    async def run_forever(self) -> None:
        self.start_metrics_server()
        if os.environ.get("COLLECTOR_METRICS_ENABLED", "true").lower() != "false":
            self.result_collector.start_metrics_server()
        await self.start()
        try:
            while self._running:
                await self.process_one_event(timeout_sec=1.0)
        finally:
            await self.stop()


async def _main() -> None:
    controller = ExecutionController()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: setattr(controller, "_running", False))
        except NotImplementedError:
            pass
    await controller.run_forever()


if __name__ == "__main__":
    asyncio.run(_main())
