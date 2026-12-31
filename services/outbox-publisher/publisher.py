import asyncio
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from aiokafka import AIOKafkaProducer
from forgerun_contracts.config import get_settings
from forgerun_contracts.events import EventEnvelope, SubmissionCreatedPayload
from sqlalchemy import func, select, update

_THIS_DIR = str(Path(__file__).resolve().parent)
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
for _path in (_THIS_DIR, _REPO_ROOT):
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

from services.api.src.db.models import OutboxEvent  # noqa: E402
from services.api.src.db.session import AsyncSessionLocal  # noqa: E402

SERVICE_NAME = "forgerun-outbox-publisher"
DEFAULT_METRICS_ADDR = "0.0.0.0:9101"

logger = configure_json_logging(SERVICE_NAME)


def build_outbox_metrics() -> MetricsRegistry:
    registry = MetricsRegistry()
    registry.register_counter(
        "forgerun_outbox_published_total",
        "Total outbox events published to Kafka",
    )
    registry.register_counter(
        "forgerun_outbox_publish_errors_total",
        "Total Kafka publish errors encountered by outbox publisher",
    )
    registry.register_gauge(
        "forgerun_outbox_pending_rows",
        "Current count of unpublished rows remaining in outbox_events",
    )
    registry.register_histogram(
        "forgerun_outbox_batch_duration_seconds",
        "Duration of each outbox publish_batch cycle in seconds",
    )
    return registry


def _extract_correlation_id(
    column_value: UUID | str | None,
    payload_data: dict,
    fallback_id: UUID,
) -> UUID:
    for raw in (column_value, payload_data.get("correlation_id")):
        if raw is None:
            continue
        if isinstance(raw, UUID):
            return raw
        raw_str = str(raw).strip()
        if not raw_str:
            continue
        try:
            return UUID(raw_str)
        except (TypeError, ValueError):
            continue
    return fallback_id


def _extract_traceparent(column_value: str | None, payload_data: dict) -> str | None:
    for raw in (column_value, payload_data.get("traceparent")):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _strip_envelope_metadata(payload_data: dict) -> dict:
    """Removes optional trace/correlation keys before strict Pydantic payload validation."""
    if "correlation_id" not in payload_data and "traceparent" not in payload_data:
        return payload_data
    return {k: v for k, v in payload_data.items() if k not in ("correlation_id", "traceparent")}


class OutboxPublisher:
    def __init__(
        self,
        kafka_brokers: str | None = None,
        metrics: MetricsRegistry | None = None,
        metrics_addr: str | None = None,
    ):
        self.settings = get_settings()
        self.kafka_brokers = kafka_brokers or self.settings.KAFKA_BROKERS
        self.metrics = metrics or build_outbox_metrics()
        self.metrics_addr = (
            metrics_addr
            if metrics_addr is not None
            else os.environ.get("OUTBOX_METRICS_ADDR", DEFAULT_METRICS_ADDR)
        )
        self._metrics_server: MetricsHttpServer | None = None
        self.producer: AIOKafkaProducer | None = None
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
            "outbox_starting",
            f"Starting Outbox Publisher with Kafka brokers: {self.kafka_brokers}",
            service=SERVICE_NAME,
            brokers=self.kafka_brokers,
        )
        self.producer = AIOKafkaProducer(
            bootstrap_servers=self.kafka_brokers,
            acks="all",
            enable_idempotence=True,
        )
        await self.producer.start()
        self._running = True

    async def stop(self) -> None:
        self._running = False
        if self.producer:
            await self.producer.stop()
            log_event(
                logger,
                logging.INFO,
                "outbox_stopped",
                "Outbox Publisher stopped",
                service=SERVICE_NAME,
            )
        self.stop_metrics_server()

    async def publish_batch(self, batch_size: int = 50) -> int:
        """Pulls unpublished outbox events and publishes them to Kafka with at-least-once guarantee."""
        if not self.producer:
            raise RuntimeError("Producer not started")

        batch_start = time.monotonic()
        published_ids: list[UUID] = []
        try:
            async with AsyncSessionLocal() as session:
                pending_count_res = await session.execute(
                    select(func.count(OutboxEvent.id)).where(OutboxEvent.published_at.is_(None))
                )
                pending_before = int(pending_count_res.scalar() or 0)
                self.metrics.set_gauge("forgerun_outbox_pending_rows", pending_before)

                if pending_before == 0:
                    return 0

                # Query pending events using FOR UPDATE SKIP LOCKED to support multi-replica scaling.
                stmt = (
                    select(OutboxEvent)
                    .where(OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.created_at.asc())
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
                res = await session.execute(stmt)
                events = res.scalars().all()

                if not events:
                    return 0

                for event in events:
                    payload_data = event.payload if isinstance(event.payload, dict) else {}
                    correlation_id = _extract_correlation_id(
                        getattr(event, "correlation_id", None), payload_data, event.id
                    )
                    incoming_tp = _extract_traceparent(
                        getattr(event, "traceparent", None), payload_data
                    )
                    traceparent = ensure_traceparent(incoming_tp, seed_uuid=correlation_id)
                    trace_id = extract_trace_id(traceparent)
                    submission_id = payload_data.get("submission_id")
                    attempt_id = payload_data.get("attempt_id")

                    try:
                        topic = self.settings.KAFKA_TOPIC_SUBMISSION_CREATED
                        user_id_str = str(payload_data.get("user_id", ""))
                        key_bytes = user_id_str.encode("utf-8") if user_id_str else None
                        strict_payload = _strip_envelope_metadata(payload_data)

                        envelope = EventEnvelope[SubmissionCreatedPayload](
                            event_id=event.id,
                            event_type=event.event_type,
                            schema_version=1,
                            occurred_at=event.created_at,
                            correlation_id=correlation_id,
                            causation_id=None,
                            producer="outbox-publisher",
                            payload=SubmissionCreatedPayload.model_validate(strict_payload),
                        )

                        headers = encode_kafka_headers(
                            correlation_id=correlation_id,
                            traceparent=traceparent,
                        )
                        value_bytes = envelope.model_dump_json().encode("utf-8")
                        await self.producer.send_and_wait(
                            topic=topic,
                            key=key_bytes,
                            value=value_bytes,
                            headers=headers,
                        )
                        published_ids.append(event.id)
                        self.metrics.inc_counter("forgerun_outbox_published_total")
                        log_event(
                            logger,
                            logging.INFO,
                            "outbox_event_published",
                            "Published outbox event to Kafka",
                            service=SERVICE_NAME,
                            trace_id=trace_id,
                            correlation_id=correlation_id,
                            submission_id=submission_id,
                            attempt_id=attempt_id,
                            event_id=str(event.id),
                            topic=topic,
                        )
                    except Exception as exc:
                        self.metrics.inc_counter("forgerun_outbox_publish_errors_total")
                        log_event(
                            logger,
                            logging.ERROR,
                            "outbox_publish_failed",
                            f"Failed to publish event {event.id}: {exc}",
                            service=SERVICE_NAME,
                            trace_id=trace_id,
                            correlation_id=correlation_id,
                            submission_id=submission_id,
                            attempt_id=attempt_id,
                            event_id=str(event.id),
                            error=str(exc),
                        )
                        break

                if published_ids:
                    now_utc = datetime.now(timezone.utc)
                    update_stmt = (
                        update(OutboxEvent)
                        .where(OutboxEvent.id.in_(published_ids))
                        .values(published_at=now_utc)
                    )
                    await session.execute(update_stmt)
                    await session.commit()
                    self.metrics.set_gauge(
                        "forgerun_outbox_pending_rows",
                        max(0, pending_before - len(published_ids)),
                    )
                    log_event(
                        logger,
                        logging.INFO,
                        "outbox_batch_committed",
                        f"Successfully published {len(published_ids)} outbox events to Kafka",
                        service=SERVICE_NAME,
                        published_count=len(published_ids),
                    )

                return len(published_ids)
        finally:
            self.metrics.observe_histogram(
                "forgerun_outbox_batch_duration_seconds",
                time.monotonic() - batch_start,
            )

    async def run_forever(self, poll_interval_ms: int = 200) -> None:
        self.start_metrics_server()
        await self.start()
        try:
            while self._running:
                try:
                    count = await self.publish_batch()
                except Exception as exc:
                    self.metrics.inc_counter("forgerun_outbox_publish_errors_total")
                    log_event(
                        logger,
                        logging.ERROR,
                        "outbox_batch_error",
                        f"Outbox batch loop error: {exc}",
                        service=SERVICE_NAME,
                        error=str(exc),
                    )
                    count = 0
                if count == 0:
                    await asyncio.sleep(poll_interval_ms / 1000.0)
        finally:
            await self.stop()


async def _main() -> None:
    publisher = OutboxPublisher()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: setattr(publisher, "_running", False))
        except NotImplementedError:
            pass
    await publisher.run_forever()


if __name__ == "__main__":
    asyncio.run(_main())
