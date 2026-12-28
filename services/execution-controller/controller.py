import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from adapters import (
    ExecutionAdapter,
    ExecutionRequest,
    KubernetesJobExecutionAdapter,
    build_job_name,
    create_execution_adapter,
)
from aiokafka import AIOKafkaConsumer
from forgerun_contracts.config import get_settings
from forgerun_contracts.events import ExecutionScheduledEvent
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from runner.core.models import ExecutionLimits, TestCase
from services.api.src.db.models import Submission, SubmissionAttempt
from services.api.src.db.session import AsyncSessionLocal

_COLLECTOR_DIR = str(Path(__file__).resolve().parent.parent / "result-collector")
if _COLLECTOR_DIR not in sys.path:
    sys.path.insert(0, _COLLECTOR_DIR)

from collector import ResultCollector  # noqa: E402

logger = logging.getLogger("forgerun.execution-controller")

TERMINAL_ATTEMPT_STATUSES = ("COMPLETED", "FAILED", "CANCELED", "CANCELLED")


class ExecutionController:
    def __init__(
        self,
        kafka_brokers: str | None = None,
        adapter: ExecutionAdapter | None = None,
    ):
        self.settings = get_settings()
        self.kafka_brokers = kafka_brokers or self.settings.KAFKA_BROKERS
        runtime_class = (
            os.environ.get("RUNNER_RUNTIME_CLASS") or self.settings.SANDBOX_RUNTIME_CLASS
        )
        self.adapter: ExecutionAdapter = adapter or create_execution_adapter(
            runtime_class_name=runtime_class
        )
        self.consumer: AIOKafkaConsumer | None = None
        self.result_collector = ResultCollector(self.kafka_brokers)
        self._running = False

    async def start(self) -> None:
        logger.info("Starting Execution Controller with adapter=%s", type(self.adapter).__name__)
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

    async def process_attempt(
        self,
        attempt_id: UUID,
        submission_id: UUID,
        correlation_id: UUID | None = None,
    ) -> bool:
        """Atomically guards terminal state, executes via ExecutionAdapter, and finalizes."""
        now_utc = datetime.now(timezone.utc)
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
                logger.error("Attempt %s not found for submission %s", attempt_id, submission_id)
                return False

            current_status, current_verdict = attempt_row
            if current_status in TERMINAL_ATTEMPT_STATUSES or current_verdict is not None:
                logger.info(
                    "Attempt %s already terminal (status=%s, verdict=%s); skipping duplicate delivery",
                    attempt_id,
                    current_status,
                    current_verdict,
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
                logger.error("Submission %s not found for attempt %s", submission_id, attempt_id)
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
            )
            upd_res = await session.execute(upd)
            if upd_res.rowcount == 0:
                await session.rollback()
                logger.info(
                    "Attempt %s transitioned to terminal concurrently; skipping duplicate delivery",
                    attempt_id,
                )
                return True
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
                correlation_id=correlation_id,
            )

        runner_result = await self.adapter.execute(request)

        await self.result_collector.finalize_attempt(
            attempt_id=attempt_id,
            submission_id=submission_id,
            result=runner_result,
        )

        return True

    async def process_one_event(self, timeout_sec: float = 3.0) -> bool:
        """Processes one scheduled execution event from Kafka."""
        if not self.consumer:
            raise RuntimeError("Consumer not started")

        try:
            msg = await asyncio.wait_for(self.consumer.getone(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            return False

        try:
            data = json.loads(msg.value.decode("utf-8"))
            event = ExecutionScheduledEvent.model_validate(data)
            attempt_id = event.payload.attempt_id
            submission_id = event.payload.submission_id

            logger.info("Executing scheduled attempt %s (submission %s)", attempt_id, submission_id)
            success = await self.process_attempt(
                attempt_id, submission_id, correlation_id=event.correlation_id
            )
            if success:
                await self.consumer.commit()
            return success
        except Exception as e:
            logger.error("Failed to process scheduled event: %s", e)
            return False

    async def run_forever(self) -> None:
        await self.start()
        try:
            while self._running:
                await self.process_one_event(timeout_sec=1.0)
        finally:
            await self.stop()
