"""ForgeRun Reliability Reconciler daemon.

Responsibilities (Reference Architecture §§4.1, 4.2, 18.1–18.3):
1. Infrastructure-only retry policy (`should_retry_attempt` + exponential backoff).
2. Stale-attempt reaper (`reap_stale_attempts`) with atomic conditional updates.
   When a stale attempt is eligible for retry, it finalizes the lost attempt as
   `FAILED`/`INFRASTRUCTURE_FAILURE` and inserts a NEW `submission_attempt`
   (`attempt_no + 1`, `retry_count = prev.retry_count + 1`) plus an `outbox_events`
   row inside one ACID transaction. Creating a new attempt row (rather than mutating
   the lost attempt in place) preserves the immutable attempt audit trail (§4.2),
   avoids collisions with deterministic Kubernetes Job/ConfigMap names
   (`runner-attempt-{attempt_id}`), prevents `scheduled_attempts` dedup suppression
   in the Rust scheduler, and never mutates `submissions.source_code`.
3. Finished/orphaned Kubernetes Job cleanup (`cleanup_finished_jobs`) via the
   injectable `KubernetesJobExecutionAdapter` REST client interface.
4. Missing `execution.completed` slot-leak repair (`repair_unreleased_completions`)
   closing the crash window between PostgreSQL terminal commit and Kafka publish.
5. Prometheus `/metrics` + `/healthz` HTTP server (`:9104`) and structured JSON logs.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import httpx
from sqlalchemy import case, func, select, tuple_, update
from sqlalchemy.orm import aliased

_THIS_DIR = str(Path(__file__).resolve().parent)
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
_OUTBOX_DIR = str(Path(__file__).resolve().parent.parent / "outbox-publisher")
for _path in (_THIS_DIR, _OUTBOX_DIR, _REPO_ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from adapters import KubernetesJobExecutionAdapter  # noqa: E402
from aiokafka import AIOKafkaProducer  # noqa: E402
from forgerun_contracts.config import get_settings  # noqa: E402
from forgerun_contracts.enums import Language, SubmissionStatus, Verdict  # noqa: E402
from forgerun_contracts.events import (  # noqa: E402
    EventEnvelope,
    ExecutionCompletedPayload,
    SubmissionCreatedPayload,  # noqa: E402
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: E402
from telemetry import (  # noqa: E402
    MetricsHttpServer,
    MetricsRegistry,
    configure_json_logging,
    encode_kafka_headers,
    ensure_traceparent,
    extract_trace_id,
    log_event,
)

from services.api.src.db.models import (  # noqa: E402
    OutboxEvent,
    Submission,
    SubmissionAttempt,
    TestResult,
)
from services.api.src.db.session import AsyncSessionLocal  # noqa: E402

SERVICE_NAME = "forgerun-reconciler"
DEFAULT_METRICS_ADDR = "0.0.0.0:9104"
JOB_NAME_PREFIX = "runner-attempt-"
SANDBOX_COMPONENT_LABEL = "app.kubernetes.io/component=sandbox-runner"
ATTEMPT_ID_LABEL = "forgerun.io/attempt-id"

TERMINAL_ATTEMPT_STATUSES: tuple[str, ...] = ("COMPLETED", "FAILED", "CANCELED", "CANCELLED")
ACTIVE_EXECUTION_STATUSES: tuple[str, ...] = ("STARTING", "COMPILING", "RUNNING", "JUDGING")
QUEUED_STATUSES: tuple[str, ...] = ("QUEUED", "SCHEDULED")
USER_CODE_NON_RETRYABLE_VERDICTS: frozenset[Verdict] = frozenset(
    {
        Verdict.ACCEPTED,
        Verdict.WRONG_ANSWER,
        Verdict.COMPILE_ERROR,
        Verdict.RUNTIME_ERROR,
        Verdict.TIME_LIMIT,
        Verdict.MEMORY_LIMIT,
        Verdict.OUTPUT_LIMIT,
        Verdict.CANCELED,
    }
)

logger = configure_json_logging(SERVICE_NAME)


class CompletionProducerProtocol(Protocol):
    """Minimal Kafka producer interface for dependency injection and testing."""

    async def send_and_wait(
        self,
        *,
        topic: str,
        key: bytes,
        value: bytes,
        headers: list[tuple[str, bytes]] | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class ReconcilerConfig:
    """Configuration for the reliability reconciler loop."""

    max_retries: int = 2
    base_backoff_sec: float = 5.0
    max_backoff_sec: float = 60.0
    stale_running_sec: float = 120.0
    stale_queued_sec: float = 300.0
    ttl_grace_sec: float = 120.0
    completion_lookback_sec: float = 3600.0
    interval_sec: float = 15.0
    batch_limit: int = 100
    max_tracked_completions: int = 50_000
    metrics_addr: str = DEFAULT_METRICS_ADDR
    runner_namespace: str = "forge-runner"
    enable_k8s_cleanup: bool = True
    enable_completion_repair: bool = True

    @classmethod
    def from_env(cls) -> ReconcilerConfig:
        return cls(
            max_retries=int(os.environ.get("RECONCILER_MAX_RETRIES", "2")),
            base_backoff_sec=float(os.environ.get("RECONCILER_BASE_BACKOFF_SEC", "5.0")),
            max_backoff_sec=float(os.environ.get("RECONCILER_MAX_BACKOFF_SEC", "60.0")),
            stale_running_sec=float(os.environ.get("RECONCILER_STALE_RUNNING_SEC", "120.0")),
            stale_queued_sec=float(os.environ.get("RECONCILER_STALE_QUEUED_SEC", "300.0")),
            ttl_grace_sec=float(os.environ.get("RECONCILER_TTL_GRACE_SEC", "120.0")),
            completion_lookback_sec=float(
                os.environ.get("RECONCILER_COMPLETION_LOOKBACK_SEC", "3600.0")
            ),
            interval_sec=float(os.environ.get("RECONCILER_INTERVAL_SEC", "15.0")),
            batch_limit=int(os.environ.get("RECONCILER_BATCH_LIMIT", "100")),
            metrics_addr=os.environ.get("RECONCILER_METRICS_ADDR", DEFAULT_METRICS_ADDR),
            runner_namespace=os.environ.get("RUNNER_NAMESPACE", "forge-runner"),
            enable_k8s_cleanup=(
                os.environ.get("RECONCILER_ENABLE_K8S_CLEANUP", "true").lower() == "true"
            ),
            enable_completion_repair=(
                os.environ.get("RECONCILER_ENABLE_COMPLETION_REPAIR", "true").lower() == "true"
            ),
        )


@dataclass
class ReapReport:
    scanned: int = 0
    retried: int = 0
    exhausted: int = 0
    deferred_backoff: int = 0
    skipped_concurrent: int = 0
    retried_attempt_ids: list[UUID] = field(default_factory=list)
    exhausted_attempt_ids: list[UUID] = field(default_factory=list)
    new_attempt_ids: list[UUID] = field(default_factory=list)


@dataclass
class JobCleanupReport:
    listed: int = 0
    deleted_expired: int = 0
    deleted_terminal: int = 0
    spared: int = 0
    errors: int = 0
    deleted_job_names: list[str] = field(default_factory=list)


@dataclass
class SlotRepairReport:
    scanned: int = 0
    emitted: int = 0
    skipped_already_emitted: int = 0
    errors: int = 0
    emitted_attempt_ids: list[UUID] = field(default_factory=list)


def build_reconciler_metrics() -> MetricsRegistry:
    registry = MetricsRegistry()
    registry.register_counter(
        "forgerun_reconciler_stale_scanned_total",
        "Total stale non-terminal attempts inspected by the reaper",
    )
    registry.register_counter(
        "forgerun_reconciler_attempts_retried_total",
        "Total stale attempts finalized as INFRASTRUCTURE_FAILURE and retried as new attempts",
    )
    registry.register_counter(
        "forgerun_reconciler_attempts_exhausted_total",
        "Total stale attempts finalized as INFRASTRUCTURE_FAILURE with retries exhausted",
    )
    registry.register_counter(
        "forgerun_reconciler_concurrent_skips_total",
        "Total reaper updates skipped because another worker finalized the attempt first",
    )
    registry.register_counter(
        "forgerun_reconciler_jobs_deleted_total",
        "Total Kubernetes runner Jobs deleted by cleanup",
        label_names=("reason",),
    )
    registry.register_counter(
        "forgerun_reconciler_completions_repaired_total",
        "Total execution.completed events re-emitted to prevent scheduler slot leaks",
    )
    registry.register_counter(
        "forgerun_reconciler_errors_total",
        "Total errors encountered by reconciler grouped by stage",
        label_names=("stage",),
    )
    registry.register_histogram(
        "forgerun_reconciler_cycle_duration_seconds",
        "Duration of each full reconciliation cycle in seconds",
    )
    return registry


def compute_retry_backoff_seconds(
    retry_count: int,
    *,
    base_backoff_sec: float = 5.0,
    max_backoff_sec: float = 60.0,
) -> float:
    """Computes capped exponential backoff delay for retry attempts."""
    if base_backoff_sec <= 0:
        return 0.0
    exponent = max(0, retry_count)
    return min(max_backoff_sec, base_backoff_sec * (2**exponent))


def should_retry_attempt(
    verdict: Verdict | str | None,
    retry_count: int,
    *,
    max_retries: int = 2,
    infra_eviction: bool = False,
) -> bool:
    """Returns True ONLY for retryable infrastructure failures under `max_retries`.

    Never retries user-code verdicts (`ACCEPTED`, `WRONG_ANSWER`, `COMPILE_ERROR`,
    `RUNTIME_ERROR`, `TIME_LIMIT`, `MEMORY_LIMIT`, `OUTPUT_LIMIT`, `CANCELED`).
    `SANDBOX_ERROR` is retried only when explicitly attributed to infrastructure or
    pod eviction (`infra_eviction=True`).
    """
    if verdict is None or retry_count < 0 or max_retries <= 0 or retry_count >= max_retries:
        return False

    try:
        parsed = verdict if isinstance(verdict, Verdict) else Verdict(str(verdict))
    except ValueError:
        return False

    if parsed in USER_CODE_NON_RETRYABLE_VERDICTS:
        return False
    if parsed == Verdict.INFRASTRUCTURE_FAILURE:
        return True
    if parsed == Verdict.SANDBOX_ERROR:
        return infra_eviction
    return False


def _parse_k8s_timestamp(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_attempt_id_from_job(job: dict[str, Any]) -> UUID | None:
    metadata = job.get("metadata") or {}
    labels = metadata.get("labels") or {}
    raw_label = labels.get(ATTEMPT_ID_LABEL)
    if isinstance(raw_label, str):
        try:
            return UUID(raw_label.strip())
        except ValueError:
            pass
    name = metadata.get("name")
    if isinstance(name, str) and name.startswith(JOB_NAME_PREFIX):
        suffix = name[len(JOB_NAME_PREFIX) :]
        try:
            return UUID(suffix)
        except ValueError:
            pass
    return None


def _job_finished_at(job: dict[str, Any]) -> tuple[bool, datetime | None]:
    """Returns `(is_finished, finished_timestamp)` for a Kubernetes batch/v1 Job."""
    status = job.get("status") or {}
    conditions = status.get("conditions") or []
    succeeded = int(status.get("succeeded", 0) or 0)
    failed = int(status.get("failed", 0) or 0)

    is_complete = succeeded >= 1 or any(
        c.get("type") == "Complete" and c.get("status") == "True" for c in conditions
    )
    is_failed = failed >= 1 or any(
        c.get("type") == "Failed" and c.get("status") == "True" for c in conditions
    )
    if not (is_complete or is_failed):
        return False, None

    completion_ts = _parse_k8s_timestamp(status.get("completionTime"))
    if completion_ts is not None:
        return True, completion_ts

    for cond in conditions:
        if cond.get("status") == "True" and cond.get("type") in ("Complete", "Failed"):
            ts = _parse_k8s_timestamp(cond.get("lastTransitionTime"))
            if ts is not None:
                return True, ts

    metadata = job.get("metadata") or {}
    return True, _parse_k8s_timestamp(metadata.get("creationTimestamp"))


async def reap_stale_attempts(
    session_factory: async_sessionmaker[AsyncSession] = AsyncSessionLocal,
    *,
    now: datetime | None = None,
    stale_running_sec: float = 120.0,
    stale_queued_sec: float = 300.0,
    max_retries: int = 2,
    base_backoff_sec: float = 5.0,
    max_backoff_sec: float = 60.0,
    enforce_backoff: bool = True,
    batch_limit: int = 100,
    submission_ids: list[UUID] | None = None,
    metrics: MetricsRegistry | None = None,
) -> ReapReport:
    """Reaps attempts stuck in non-terminal states past configured thresholds.

    Atomic conditional updates ensure concurrent reconcilers or the Result Collector
    never clobber terminal verdicts and never create duplicate retry attempts.
    """
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    running_cutoff = current_time - timedelta(seconds=stale_running_sec)
    queued_cutoff = current_time - timedelta(seconds=stale_queued_sec)
    report = ReapReport()

    async with session_factory() as session:
        prev_attempt = aliased(SubmissionAttempt, name="prev")
        attempt_created_at = func.coalesce(
            select(func.max(prev_attempt.finished_at))
            .where(
                prev_attempt.submission_id == SubmissionAttempt.submission_id,
                prev_attempt.attempt_no < SubmissionAttempt.attempt_no,
            )
            .correlate(SubmissionAttempt)
            .scalar_subquery(),
            Submission.created_at,
        )
        running_ref = func.coalesce(
            SubmissionAttempt.started_at,
            SubmissionAttempt.scheduled_at,
            attempt_created_at,
        )
        queued_ref = func.coalesce(
            SubmissionAttempt.scheduled_at,
            attempt_created_at,
        )
        stmt = (
            select(
                SubmissionAttempt.id,
                SubmissionAttempt.submission_id,
                SubmissionAttempt.status,
                SubmissionAttempt.retry_count,
                running_ref.label("running_ref_ts"),
                queued_ref.label("queued_ref_ts"),
                Submission.user_id,
                Submission.problem_version_id,
                Submission.language,
            )
            .join(Submission, Submission.id == SubmissionAttempt.submission_id)
            .where(
                SubmissionAttempt.status.notin_(TERMINAL_ATTEMPT_STATUSES),
                SubmissionAttempt.verdict.is_(None),
                (
                    SubmissionAttempt.status.in_(ACTIVE_EXECUTION_STATUSES)
                    & (running_ref <= running_cutoff)
                )
                | (SubmissionAttempt.status.in_(QUEUED_STATUSES) & (queued_ref <= queued_cutoff)),
            )
        )
        if submission_ids is not None:
            if not submission_ids:
                return report
            stmt = stmt.where(SubmissionAttempt.submission_id.in_(submission_ids))
        stmt = stmt.order_by(running_ref.asc()).limit(batch_limit)
        candidates = (await session.execute(stmt)).all()

    report.scanned = len(candidates)
    if metrics and candidates:
        metrics.inc_counter("forgerun_reconciler_stale_scanned_total", float(len(candidates)))

    for row in candidates:
        attempt_id: UUID = row.id
        submission_id: UUID = row.submission_id
        attempt_status: str = row.status
        prev_retry_count: int = int(row.retry_count or 0)
        ref_ts: datetime = (
            row.running_ref_ts if attempt_status in ACTIVE_EXECUTION_STATUSES else row.queued_ref_ts
        )
        if ref_ts.tzinfo is None:
            ref_ts = ref_ts.replace(tzinfo=timezone.utc)

        can_retry = should_retry_attempt(
            Verdict.INFRASTRUCTURE_FAILURE,
            prev_retry_count,
            max_retries=max_retries,
        )
        if can_retry and enforce_backoff:
            threshold = (
                stale_running_sec
                if attempt_status in ACTIVE_EXECUTION_STATUSES
                else stale_queued_sec
            )
            backoff_sec = compute_retry_backoff_seconds(
                prev_retry_count,
                base_backoff_sec=base_backoff_sec,
                max_backoff_sec=max_backoff_sec,
            )
            age_sec = (current_time - ref_ts).total_seconds()
            if age_sec < threshold + backoff_sec:
                report.deferred_backoff += 1
                continue

        correlation_id = submission_id
        traceparent = ensure_traceparent(seed_uuid=correlation_id)
        trace_id = extract_trace_id(traceparent)

        async with session_factory() as tx:
            upd = (
                update(SubmissionAttempt)
                .where(
                    SubmissionAttempt.id == attempt_id,
                    SubmissionAttempt.status.notin_(TERMINAL_ATTEMPT_STATUSES),
                    SubmissionAttempt.verdict.is_(None),
                )
                .values(
                    status=SubmissionStatus.FAILED.value,
                    verdict=Verdict.INFRASTRUCTURE_FAILURE.value,
                    finished_at=current_time,
                )
                .returning(
                    SubmissionAttempt.id,
                    SubmissionAttempt.attempt_no,
                    SubmissionAttempt.retry_count,
                )
            )
            won_row = (await tx.execute(upd)).one_or_none()
            if won_row is None:
                await tx.rollback()
                report.skipped_concurrent += 1
                if metrics:
                    metrics.inc_counter("forgerun_reconciler_concurrent_skips_total")
                log_event(
                    logger,
                    logging.INFO,
                    "stale_reap_skipped_concurrent",
                    "Attempt already transitioned before reaper update; skipping",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=correlation_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                )
                continue

            db_retry_count = int(won_row.retry_count or 0)
            if should_retry_attempt(
                Verdict.INFRASTRUCTURE_FAILURE,
                db_retry_count,
                max_retries=max_retries,
            ):
                # Re-compute next attempt_no inside the same transaction so immutable
                # history stays strictly monotonic even under multi-attempt submissions.
                max_no_res = await tx.execute(
                    select(func.coalesce(func.max(SubmissionAttempt.attempt_no), 0)).where(
                        SubmissionAttempt.submission_id == submission_id
                    )
                )
                next_attempt_no = int(max_no_res.scalar_one()) + 1
                new_attempt_id = uuid4()
                new_retry_count = db_retry_count + 1

                new_attempt = SubmissionAttempt(
                    id=new_attempt_id,
                    submission_id=submission_id,
                    attempt_no=next_attempt_no,
                    status=SubmissionStatus.QUEUED.value,
                    retry_count=new_retry_count,
                )
                tx.add(new_attempt)

                # Keep payload strictly aligned with SubmissionCreatedPayload (extra="forbid").
                event_payload = SubmissionCreatedPayload(
                    submission_id=submission_id,
                    attempt_id=new_attempt_id,
                    user_id=row.user_id,
                    problem_version_id=row.problem_version_id,
                    language=Language(row.language),
                    base_priority=50,
                )
                outbox_event = OutboxEvent(
                    id=uuid4(),
                    aggregate_type="submission",
                    aggregate_id=submission_id,
                    event_type="submission.created",
                    payload=event_payload.model_dump(mode="json"),
                    correlation_id=str(correlation_id),
                    traceparent=traceparent,
                    created_at=current_time,
                )
                tx.add(outbox_event)
                await tx.commit()

                report.retried += 1
                report.retried_attempt_ids.append(attempt_id)
                report.new_attempt_ids.append(new_attempt_id)
                if metrics:
                    metrics.inc_counter("forgerun_reconciler_attempts_retried_total")
                log_event(
                    logger,
                    logging.WARNING,
                    "stale_attempt_retried",
                    f"Reaped stale {attempt_status} attempt and created retry attempt_no={next_attempt_no}",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=correlation_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                    new_attempt_id=str(new_attempt_id),
                    next_attempt_no=next_attempt_no,
                    retry_count=new_retry_count,
                )
            else:
                await tx.commit()
                report.exhausted += 1
                report.exhausted_attempt_ids.append(attempt_id)
                if metrics:
                    metrics.inc_counter("forgerun_reconciler_attempts_exhausted_total")
                log_event(
                    logger,
                    logging.ERROR,
                    "stale_attempt_exhausted",
                    f"Finalized stale {attempt_status} attempt as INFRASTRUCTURE_FAILURE (retries exhausted)",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=correlation_id,
                    submission_id=submission_id,
                    attempt_id=attempt_id,
                    retry_count=db_retry_count,
                    max_retries=max_retries,
                )

    return report


async def cleanup_finished_jobs(
    adapter: KubernetesJobExecutionAdapter,
    session_factory: async_sessionmaker[AsyncSession] = AsyncSessionLocal,
    *,
    now: datetime | None = None,
    ttl_grace_sec: float = 120.0,
    metrics: MetricsRegistry | None = None,
) -> JobCleanupReport:
    """Deletes expired finished Jobs and orphaned Jobs whose attempts are already terminal.

    Active (non-finished) Jobs for non-terminal attempts are always spared.
    """
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    report = JobCleanupReport()
    namespace = adapter.namespace

    try:
        client = adapter._get_client()
        resp = await client.get(
            f"/apis/batch/v1/namespaces/{namespace}/jobs",
            params={"labelSelector": SANDBOX_COMPONENT_LABEL},
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
    except (httpx.HTTPError, RuntimeError) as exc:
        report.errors += 1
        if metrics:
            metrics.inc_counter("forgerun_reconciler_errors_total", stage="k8s_list_jobs")
        log_event(
            logger,
            logging.ERROR,
            "k8s_list_jobs_failed",
            f"Failed to list sandbox runner Jobs in namespace {namespace}: {exc}",
            service=SERVICE_NAME,
            error=str(exc),
        )
        return report

    report.listed = len(items)
    if not items:
        return report

    job_entries: list[tuple[dict[str, Any], str, UUID | None]] = []
    attempt_ids: list[UUID] = []
    for job in items:
        name = str((job.get("metadata") or {}).get("name") or "")
        attempt_id = _extract_attempt_id_from_job(job)
        job_entries.append((job, name, attempt_id))
        if attempt_id is not None:
            attempt_ids.append(attempt_id)

    terminal_attempt_ids: set[UUID] = set()
    if attempt_ids:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        SubmissionAttempt.id,
                        SubmissionAttempt.status,
                        SubmissionAttempt.verdict,
                    ).where(SubmissionAttempt.id.in_(attempt_ids))
                )
            ).all()
            for r in rows:
                if r.status in TERMINAL_ATTEMPT_STATUSES or r.verdict is not None:
                    terminal_attempt_ids.add(r.id)

    for job, job_name, attempt_id in job_entries:
        if not job_name:
            continue
        is_finished, finished_ts = _job_finished_at(job)
        is_terminal_in_db = attempt_id is not None and attempt_id in terminal_attempt_ids
        is_expired = (
            is_finished
            and finished_ts is not None
            and (current_time - finished_ts).total_seconds() >= ttl_grace_sec
        )

        if is_terminal_in_db:
            reason = "terminal"
        elif is_expired:
            reason = "expired"
        else:
            report.spared += 1
            continue

        try:
            del_resp = await client.delete(
                f"/apis/batch/v1/namespaces/{namespace}/jobs/{job_name}",
                params={"propagationPolicy": "Background"},
            )
            if del_resp.status_code not in (200, 202, 404):
                del_resp.raise_for_status()
            if reason == "terminal":
                report.deleted_terminal += 1
            else:
                report.deleted_expired += 1
            report.deleted_job_names.append(job_name)
            if metrics:
                metrics.inc_counter("forgerun_reconciler_jobs_deleted_total", reason=reason)
            log_event(
                logger,
                logging.INFO,
                "k8s_job_deleted",
                f"Deleted runner Job {job_name} (reason={reason})",
                service=SERVICE_NAME,
                attempt_id=attempt_id,
                job_name=job_name,
                reason=reason,
            )
        except httpx.HTTPError as exc:
            report.errors += 1
            if metrics:
                metrics.inc_counter("forgerun_reconciler_errors_total", stage="k8s_delete_job")
            log_event(
                logger,
                logging.WARNING,
                "k8s_job_delete_failed",
                f"Failed to delete runner Job {job_name}: {exc}",
                service=SERVICE_NAME,
                attempt_id=attempt_id,
                job_name=job_name,
                error=str(exc),
            )

    return report


async def repair_unreleased_completions(
    producer: CompletionProducerProtocol,
    session_factory: async_sessionmaker[AsyncSession] = AsyncSessionLocal,
    *,
    topic: str | None = None,
    now: datetime | None = None,
    lookback_sec: float = 3600.0,
    batch_limit: int = 100,
    attempt_ids: list[UUID] | None = None,
    already_emitted: set[UUID] | None = None,
    on_emitted: Callable[[UUID], None] | None = None,
    metrics: MetricsRegistry | None = None,
) -> SlotRepairReport:
    """Re-emits `execution.completed` idempotently for terminal attempts.

    Closes the crash window between PostgreSQL terminal commit and Kafka
    `execution.completed` publication so concurrency slots in the Rust scheduler
    never leak permanently. Scheduler slot release is idempotent on `attempt_id`.
    """
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    target_topic = topic or get_settings().KAFKA_TOPIC_EXECUTION_COMPLETED
    page_size = max(1, batch_limit)
    report = SlotRepairReport()

    if attempt_ids is not None and not attempt_ids:
        return report

    cutoff = current_time - timedelta(seconds=lookback_sec)
    cursor: tuple[datetime, UUID] | None = None
    id_offset = 0

    while True:
        async with session_factory() as session:
            stmt = select(SubmissionAttempt).where(
                SubmissionAttempt.status.in_(TERMINAL_ATTEMPT_STATUSES),
                SubmissionAttempt.verdict.is_not(None),
            )
            if attempt_ids is not None:
                chunk = attempt_ids[id_offset : id_offset + page_size]
                if not chunk:
                    break
                id_offset += len(chunk)
                stmt = stmt.where(SubmissionAttempt.id.in_(chunk)).order_by(
                    SubmissionAttempt.id.asc()
                )
            else:
                stmt = stmt.where(
                    SubmissionAttempt.finished_at.is_not(None),
                    SubmissionAttempt.finished_at >= cutoff,
                )
                if cursor is not None:
                    stmt = stmt.where(
                        tuple_(SubmissionAttempt.finished_at, SubmissionAttempt.id) < cursor
                    )
                stmt = stmt.order_by(
                    SubmissionAttempt.finished_at.desc(),
                    SubmissionAttempt.id.desc(),
                ).limit(page_size)
            attempts = (await session.execute(stmt)).scalars().all()

            test_counts: dict[UUID, tuple[int, int]] = {}
            if attempts:
                att_ids = [a.id for a in attempts]
                counts_stmt = (
                    select(
                        TestResult.attempt_id,
                        func.count(TestResult.id).label("total"),
                        func.coalesce(
                            func.sum(
                                case((TestResult.verdict == Verdict.ACCEPTED.value, 1), else_=0)
                            ),
                            0,
                        ).label("passed"),
                    )
                    .where(TestResult.attempt_id.in_(att_ids))
                    .group_by(TestResult.attempt_id)
                )
                for row in (await session.execute(counts_stmt)).all():
                    test_counts[row.attempt_id] = (int(row.passed), int(row.total))

        if not attempts:
            if attempt_ids is not None and id_offset < len(attempt_ids):
                continue
            break

        report.scanned += len(attempts)
        for attempt in attempts:
            if already_emitted is not None and attempt.id in already_emitted:
                report.skipped_already_emitted += 1
                continue

            try:
                verdict = Verdict(str(attempt.verdict))
            except ValueError:
                report.errors += 1
                if metrics:
                    metrics.inc_counter("forgerun_reconciler_errors_total", stage="repair_verdict")
                continue

            passed, total = test_counts.get(attempt.id, (0, 0))
            correlation_id = attempt.submission_id
            traceparent = ensure_traceparent(seed_uuid=correlation_id)
            trace_id = extract_trace_id(traceparent)

            payload = ExecutionCompletedPayload(
                attempt_id=attempt.id,
                submission_id=attempt.submission_id,
                verdict=verdict,
                execution_ms=max(0, int(attempt.execution_ms or 0)),
                cpu_ms=max(0, int(attempt.cpu_ms or 0)),
                peak_memory_bytes=max(0, int(attempt.peak_memory_bytes or 0)),
                tests_passed=passed,
                tests_total=total,
                artifact_uri=None,
            )
            envelope = EventEnvelope[ExecutionCompletedPayload](
                event_id=uuid4(),
                event_type="execution.completed",
                schema_version=1,
                occurred_at=attempt.finished_at or current_time,
                correlation_id=correlation_id,
                causation_id=None,
                producer="reconciler",
                payload=payload,
            )
            headers = encode_kafka_headers(
                correlation_id=correlation_id,
                traceparent=traceparent,
            )
            try:
                await producer.send_and_wait(
                    topic=target_topic,
                    key=str(attempt.id).encode("utf-8"),
                    value=envelope.model_dump_json().encode("utf-8"),
                    headers=headers,
                )
                if on_emitted is not None:
                    on_emitted(attempt.id)
                elif already_emitted is not None:
                    already_emitted.add(attempt.id)
                report.emitted += 1
                report.emitted_attempt_ids.append(attempt.id)
                if metrics:
                    metrics.inc_counter("forgerun_reconciler_completions_repaired_total")
                log_event(
                    logger,
                    logging.INFO,
                    "completion_repaired",
                    f"Re-emitted execution.completed for terminal attempt {attempt.id}",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=correlation_id,
                    submission_id=attempt.submission_id,
                    attempt_id=attempt.id,
                    verdict=verdict.value,
                )
            except Exception as exc:
                report.errors += 1
                if metrics:
                    metrics.inc_counter("forgerun_reconciler_errors_total", stage="repair_publish")
                log_event(
                    logger,
                    logging.ERROR,
                    "completion_repair_failed",
                    f"Failed to re-emit execution.completed for attempt {attempt.id}: {exc}",
                    service=SERVICE_NAME,
                    trace_id=trace_id,
                    correlation_id=correlation_id,
                    submission_id=attempt.submission_id,
                    attempt_id=attempt.id,
                    error=str(exc),
                )

        if attempt_ids is not None:
            if id_offset >= len(attempt_ids):
                break
        else:
            if len(attempts) < page_size:
                break
            last = attempts[-1]
            if last.finished_at is None:
                break
            cursor = (last.finished_at, last.id)

    return report


class Reconciler:
    """Standalone reliability loop combining reaping, Job cleanup, and slot-leak repair."""

    def __init__(
        self,
        config: ReconcilerConfig | None = None,
        *,
        session_factory: async_sessionmaker[AsyncSession] = AsyncSessionLocal,
        k8s_adapter: KubernetesJobExecutionAdapter | None = None,
        producer: CompletionProducerProtocol | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self.config = config or ReconcilerConfig.from_env()
        self.settings = get_settings()
        self.session_factory = session_factory
        self.k8s_adapter = k8s_adapter
        self._owns_adapter = False
        self.producer = producer
        self._owns_producer = False
        self.metrics = metrics or build_reconciler_metrics()
        self._metrics_server: MetricsHttpServer | None = None
        self._emitted_set: set[UUID] = set()
        self._emitted_order: deque[UUID] = deque()
        self._running = False
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._running = False
        self._stop_event.set()

    def _track_emitted(self, attempt_id: UUID) -> None:
        if attempt_id in self._emitted_set:
            return
        self._emitted_set.add(attempt_id)
        self._emitted_order.append(attempt_id)
        while len(self._emitted_order) > self.config.max_tracked_completions:
            evicted = self._emitted_order.popleft()
            self._emitted_set.discard(evicted)

    def start_metrics_server(self) -> None:
        if self._metrics_server is not None or not self.config.metrics_addr:
            return
        try:
            server = MetricsHttpServer(self.config.metrics_addr, self.metrics, SERVICE_NAME)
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
                f"Failed to bind metrics listener on {self.config.metrics_addr}: {exc}",
                service=SERVICE_NAME,
            )

    def stop_metrics_server(self) -> None:
        if self._metrics_server is not None:
            self._metrics_server.stop()
            self._metrics_server = None

    async def start(self) -> None:
        if self.config.enable_k8s_cleanup and self.k8s_adapter is None:
            self.k8s_adapter = KubernetesJobExecutionAdapter(
                namespace=self.config.runner_namespace,
                image_map={},
            )
            self._owns_adapter = True

        if self.config.enable_completion_repair and self.producer is None:
            kafka_producer = AIOKafkaProducer(
                bootstrap_servers=self.settings.KAFKA_BROKERS,
                acks="all",
                enable_idempotence=True,
            )
            await kafka_producer.start()
            self.producer = kafka_producer
            self._owns_producer = True

        self._running = True
        log_event(
            logger,
            logging.INFO,
            "reconciler_started",
            "Reconciler daemon started",
            service=SERVICE_NAME,
            max_retries=self.config.max_retries,
            stale_running_sec=self.config.stale_running_sec,
            stale_queued_sec=self.config.stale_queued_sec,
            ttl_grace_sec=self.config.ttl_grace_sec,
            enable_k8s_cleanup=self.config.enable_k8s_cleanup,
            enable_completion_repair=self.config.enable_completion_repair,
        )

    async def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        if self._owns_producer and self.producer is not None:
            stop_fn = getattr(self.producer, "stop", None)
            if stop_fn is not None:
                await stop_fn()
            self.producer = None
            self._owns_producer = False
        if self._owns_adapter and self.k8s_adapter is not None:
            await self.k8s_adapter.close()
            self.k8s_adapter = None
            self._owns_adapter = False
        self.stop_metrics_server()

    async def run_once(
        self, *, now: datetime | None = None
    ) -> tuple[ReapReport, JobCleanupReport, SlotRepairReport]:
        cycle_start = time.monotonic()
        try:
            reap_report = await reap_stale_attempts(
                self.session_factory,
                now=now,
                stale_running_sec=self.config.stale_running_sec,
                stale_queued_sec=self.config.stale_queued_sec,
                max_retries=self.config.max_retries,
                base_backoff_sec=self.config.base_backoff_sec,
                max_backoff_sec=self.config.max_backoff_sec,
                batch_limit=self.config.batch_limit,
                metrics=self.metrics,
            )

            cleanup_report = JobCleanupReport()
            if self.k8s_adapter is not None:
                cleanup_report = await cleanup_finished_jobs(
                    self.k8s_adapter,
                    self.session_factory,
                    now=now,
                    ttl_grace_sec=self.config.ttl_grace_sec,
                    metrics=self.metrics,
                )

            repair_report = SlotRepairReport()
            if self.producer is not None:
                reaped_ids = reap_report.retried_attempt_ids + reap_report.exhausted_attempt_ids
                # Immediately emit completion for freshly reaped attempts, then sweep lookback.
                if reaped_ids:
                    reaped_repair = await repair_unreleased_completions(
                        self.producer,
                        self.session_factory,
                        topic=self.settings.KAFKA_TOPIC_EXECUTION_COMPLETED,
                        now=now,
                        attempt_ids=reaped_ids,
                        already_emitted=self._emitted_set,
                        on_emitted=self._track_emitted,
                        metrics=self.metrics,
                    )
                    repair_report.scanned += reaped_repair.scanned
                    repair_report.emitted += reaped_repair.emitted
                    repair_report.skipped_already_emitted += reaped_repair.skipped_already_emitted
                    repair_report.errors += reaped_repair.errors
                    repair_report.emitted_attempt_ids.extend(reaped_repair.emitted_attempt_ids)

                sweep_repair = await repair_unreleased_completions(
                    self.producer,
                    self.session_factory,
                    topic=self.settings.KAFKA_TOPIC_EXECUTION_COMPLETED,
                    now=now,
                    lookback_sec=self.config.completion_lookback_sec,
                    batch_limit=self.config.batch_limit,
                    already_emitted=self._emitted_set,
                    on_emitted=self._track_emitted,
                    metrics=self.metrics,
                )
                repair_report.scanned += sweep_repair.scanned
                repair_report.emitted += sweep_repair.emitted
                repair_report.skipped_already_emitted += sweep_repair.skipped_already_emitted
                repair_report.errors += sweep_repair.errors
                repair_report.emitted_attempt_ids.extend(sweep_repair.emitted_attempt_ids)

            return reap_report, cleanup_report, repair_report
        finally:
            self.metrics.observe_histogram(
                "forgerun_reconciler_cycle_duration_seconds",
                time.monotonic() - cycle_start,
            )

    async def run_forever(self) -> None:
        self.start_metrics_server()
        await self.start()
        try:
            while self._running:
                try:
                    await self.run_once()
                except Exception as exc:
                    self.metrics.inc_counter("forgerun_reconciler_errors_total", stage="cycle")
                    log_event(
                        logger,
                        logging.ERROR,
                        "reconciler_cycle_failed",
                        f"Reconciler cycle error: {exc}",
                        service=SERVICE_NAME,
                        error=str(exc),
                    )
                if not self._running:
                    break
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.config.interval_sec,
                    )
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.stop()


async def _main() -> None:
    reconciler = Reconciler()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, reconciler.request_stop)
        except NotImplementedError:
            pass
    await reconciler.run_forever()


if __name__ == "__main__":
    asyncio.run(_main())
