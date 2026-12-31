import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from forgerun_contracts.enums import Language, SubmissionStatus, Verdict
from forgerun_contracts.events import SubmissionCreatedPayload
from sqlalchemy import and_, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from services.api.src.auth import get_current_user
from services.api.src.config import get_api_settings
from services.api.src.db.models import (
    OutboxEvent,
    Problem,
    ProblemVersion,
    Submission,
    SubmissionAttempt,
    User,
)
from services.api.src.db.session import AsyncSessionLocal, get_async_db
from services.api.src.errors import AppError
from services.api.src.logging_utils import (
    attempt_id_var,
    get_correlation_id,
    get_traceparent,
    submission_id_var,
)
from services.api.src.metrics import (
    submissions_canceled_total,
    submissions_duplicate_total,
    submissions_total,
)
from services.api.src.rate_limit import enforce_submission_rate_limits
from services.api.src.schemas.submission import (
    CancelSubmissionResponse,
    CreateSubmissionRequest,
    CreateSubmissionResponse,
    SingleTestResultResponse,
    SubmissionAttemptResponse,
    SubmissionDetailResponse,
    SubmissionHistoryItem,
    SubmissionListResponse,
)

logger = logging.getLogger("forgerun.api.submissions")

router = APIRouter(prefix="/submissions", tags=["submissions"])

_TERMINAL_STATUSES = (SubmissionStatus.COMPLETED.value, SubmissionStatus.FAILED.value)
_MAX_EXCERPT_CHARS = 4096
_SSE_MAX_POLLS = 180
_SSE_POLL_INTERVAL_SEC = 0.5
_SSE_KEEPALIVE_EVERY_POLLS = 20


def _truncate_excerpt(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) <= _MAX_EXCERPT_CHARS:
        return value
    return value[:_MAX_EXCERPT_CHARS] + "\n...[truncated]"


def _assert_ownership(submission: Submission, current_user: User) -> None:
    if submission.user_id != current_user.id and current_user.role != "admin":
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="AUTH_FORBIDDEN",
            message="You do not have permission to access this submission",
        )


def _attempt_to_response(attempt: SubmissionAttempt) -> SubmissionAttemptResponse:
    return SubmissionAttemptResponse(
        attempt_id=attempt.id,
        submission_id=attempt.submission_id,
        attempt_no=attempt.attempt_no,
        status=SubmissionStatus(attempt.status),
        verdict=Verdict(attempt.verdict) if attempt.verdict else None,
        execution_ms=attempt.execution_ms,
        cpu_ms=attempt.cpu_ms,
        peak_memory_bytes=attempt.peak_memory_bytes,
        retry_count=attempt.retry_count,
        pod_name=attempt.pod_name,
        scheduled_at=attempt.scheduled_at,
        started_at=attempt.started_at,
        finished_at=attempt.finished_at,
    )


async def _find_existing_submission(
    db: AsyncSession,
    user_id: UUID,
    client_request_id: UUID,
) -> Submission | None:
    existing_stmt = (
        select(Submission)
        .where(
            Submission.user_id == user_id,
            Submission.client_request_id == client_request_id,
        )
        .options(selectinload(Submission.attempts))
    )
    res = await db.execute(existing_stmt)
    return res.scalar_one_or_none()


@router.post("", response_model=CreateSubmissionResponse, status_code=status.HTTP_201_CREATED)
async def create_submission(
    payload_req: CreateSubmissionRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_current_user),
):
    """Transactionally ingests code submission, initial attempt, and outbox event with idempotency."""
    settings = get_api_settings()
    user_id = current_user.id

    await enforce_submission_rate_limits(request, response, user_id)

    # 1. Validate source code size and non-whitespace content
    if not payload_req.source_code.strip():
        raise AppError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_EMPTY_SOURCE",
            message="source_code must not be empty",
        )
    source_bytes = payload_req.source_code.encode("utf-8")
    if len(source_bytes) > settings.max_source_code_bytes:
        raise AppError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_SOURCE_TOO_LARGE",
            message=f"source_code exceeds maximum allowed size of {settings.max_source_code_bytes} bytes",
        )

    # 2. Idempotency check: (user_id, client_request_id)
    existing = await _find_existing_submission(db, user_id, payload_req.client_request_id)
    if existing:
        latest_attempt = max(existing.attempts, key=lambda a: a.attempt_no)
        submissions_duplicate_total.inc()
        submission_id_var.set(str(existing.id))
        attempt_id_var.set(str(latest_attempt.id))
        response.status_code = status.HTTP_200_OK
        return CreateSubmissionResponse(
            submission_id=existing.id,
            attempt_id=latest_attempt.id,
            status=SubmissionStatus(latest_attempt.status),
            created_at=existing.created_at,
            duplicate=True,
        )

    # 3. Validate problem & latest version exist
    pv_res = await db.execute(
        select(ProblemVersion)
        .join(Problem, Problem.id == ProblemVersion.problem_id)
        .where(
            ProblemVersion.problem_id == payload_req.problem_id,
            Problem.status == "PUBLISHED",
        )
        .order_by(ProblemVersion.version.desc())
        .limit(1)
    )
    problem_version = pv_res.scalar_one_or_none()
    if not problem_version:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_PROBLEM",
            message=f"Problem {payload_req.problem_id} does not exist or has no published versions",
        )

    supported = problem_version.runtime_manifest.get("supported_languages")
    if isinstance(supported, list) and supported and payload_req.language.value not in supported:
        raise AppError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_UNSUPPORTED_LANGUAGE",
            message=f"Language '{payload_req.language.value}' is not supported for this problem",
        )

    submission_id = uuid4()
    attempt_id = uuid4()
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    correlation_id = get_correlation_id()
    traceparent = get_traceparent()

    # 4. Transactional Outbox insertion (single ACID transaction)
    submission = Submission(
        id=submission_id,
        user_id=user_id,
        problem_version_id=problem_version.id,
        language=payload_req.language.value,
        source_code=payload_req.source_code,
        source_sha256=source_sha256,
        client_request_id=payload_req.client_request_id,
    )
    db.add(submission)

    attempt = SubmissionAttempt(
        id=attempt_id,
        submission_id=submission_id,
        attempt_no=1,
        status=SubmissionStatus.QUEUED.value,
    )
    db.add(attempt)

    # Keep payload strictly matching SubmissionCreatedPayload (extra="forbid")
    event_payload = SubmissionCreatedPayload(
        submission_id=submission_id,
        attempt_id=attempt_id,
        user_id=user_id,
        problem_version_id=problem_version.id,
        language=payload_req.language,
        base_priority=50,
    )
    outbox_event = OutboxEvent(
        id=uuid4(),
        aggregate_type="submission",
        aggregate_id=submission_id,
        event_type="submission.created",
        payload=event_payload.model_dump(mode="json"),
        correlation_id=correlation_id,
        traceparent=traceparent,
    )
    db.add(outbox_event)

    try:
        await db.commit()
    except IntegrityError:
        # Handle concurrent duplicate client_request_id race cleanly
        await db.rollback()
        existing = await _find_existing_submission(db, user_id, payload_req.client_request_id)
        if existing:
            latest_attempt = max(existing.attempts, key=lambda a: a.attempt_no)
            submissions_duplicate_total.inc()
            response.status_code = status.HTTP_200_OK
            return CreateSubmissionResponse(
                submission_id=existing.id,
                attempt_id=latest_attempt.id,
                status=SubmissionStatus(latest_attempt.status),
                created_at=existing.created_at,
                duplicate=True,
            )
        raise

    submissions_total.inc(language=payload_req.language.value)
    submission_id_var.set(str(submission.id))
    attempt_id_var.set(str(attempt.id))
    logger.info(
        "Submission queued",
        extra={
            "event": "submission.created",
            "user_id": str(user_id),
            "problem_id": str(payload_req.problem_id),
            "language": payload_req.language.value,
        },
    )

    return CreateSubmissionResponse(
        submission_id=submission.id,
        attempt_id=attempt.id,
        status=SubmissionStatus.QUEUED,
        created_at=submission.created_at,
        duplicate=False,
    )


@router.get("", response_model=SubmissionListResponse)
async def list_submissions(
    problem_id: UUID | None = Query(default=None),
    status_filter: SubmissionStatus | None = Query(default=None, alias="status"),
    verdict: Verdict | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_current_user),
):
    """Returns paginated submission history for the authenticated user."""
    latest_attempt_subq = (
        select(
            SubmissionAttempt.submission_id.label("submission_id"),
            func.max(SubmissionAttempt.attempt_no).label("max_attempt_no"),
        )
        .group_by(SubmissionAttempt.submission_id)
        .subquery()
    )

    base_filters = [Submission.user_id == current_user.id]
    if problem_id is not None:
        base_filters.append(ProblemVersion.problem_id == problem_id)
    if status_filter is not None:
        base_filters.append(SubmissionAttempt.status == status_filter.value)
    if verdict is not None:
        base_filters.append(SubmissionAttempt.verdict == verdict.value)

    count_stmt = (
        select(func.count(Submission.id))
        .join(ProblemVersion, ProblemVersion.id == Submission.problem_version_id)
        .join(latest_attempt_subq, latest_attempt_subq.c.submission_id == Submission.id)
        .join(
            SubmissionAttempt,
            and_(
                SubmissionAttempt.submission_id == Submission.id,
                SubmissionAttempt.attempt_no == latest_attempt_subq.c.max_attempt_no,
            ),
        )
        .where(*base_filters)
    )
    total = int(await db.scalar(count_stmt) or 0)

    query_stmt = (
        select(Submission, SubmissionAttempt, Problem)
        .join(ProblemVersion, ProblemVersion.id == Submission.problem_version_id)
        .join(Problem, Problem.id == ProblemVersion.problem_id)
        .join(latest_attempt_subq, latest_attempt_subq.c.submission_id == Submission.id)
        .join(
            SubmissionAttempt,
            and_(
                SubmissionAttempt.submission_id == Submission.id,
                SubmissionAttempt.attempt_no == latest_attempt_subq.c.max_attempt_no,
            ),
        )
        .where(*base_filters)
        .order_by(Submission.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(query_stmt)).all()

    items = [
        SubmissionHistoryItem(
            submission_id=sub.id,
            problem_id=prob.id,
            problem_slug=prob.slug,
            problem_title=prob.title,
            language=Language(sub.language),
            attempt_id=att.id,
            attempt_no=att.attempt_no,
            status=SubmissionStatus(att.status),
            verdict=Verdict(att.verdict) if att.verdict else None,
            execution_ms=att.execution_ms,
            peak_memory_bytes=att.peak_memory_bytes,
            created_at=sub.created_at,
            finished_at=att.finished_at,
        )
        for sub, att, prob in rows
    ]

    return SubmissionListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/{submission_id}", response_model=SubmissionDetailResponse)
async def get_submission(
    submission_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieves current submission status, source code, and latest attempt verdicts."""
    stmt = (
        select(Submission)
        .where(Submission.id == submission_id)
        .options(
            selectinload(Submission.attempts).selectinload(SubmissionAttempt.test_results),
            selectinload(Submission.problem_version).selectinload(ProblemVersion.problem),
        )
    )
    res = await db.execute(stmt)
    submission = res.scalar_one_or_none()
    if not submission:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_SUBMISSION",
            message=f"Submission {submission_id} not found",
        )

    _assert_ownership(submission, current_user)
    submission_id_var.set(str(submission.id))

    latest_attempt = max(submission.attempts, key=lambda a: a.attempt_no)
    attempt_id_var.set(str(latest_attempt.id))

    sorted_results = sorted(latest_attempt.test_results, key=lambda r: r.test_index)
    test_results = [
        SingleTestResultResponse(
            test_index=tr.test_index,
            verdict=Verdict(tr.verdict),
            execution_ms=tr.execution_ms,
            memory_bytes=tr.memory_bytes,
            stdout_excerpt=_truncate_excerpt(tr.stdout_excerpt),
            stderr_excerpt=_truncate_excerpt(tr.stderr_excerpt),
        )
        for tr in sorted_results
    ]

    compiler_error: str | None = None
    if latest_attempt.verdict == Verdict.COMPILE_ERROR.value:
        for tr in test_results:
            if tr.stderr_excerpt:
                compiler_error = tr.stderr_excerpt
                break

    problem = submission.problem_version.problem

    return SubmissionDetailResponse(
        submission_id=submission.id,
        user_id=submission.user_id,
        problem_id=submission.problem_version.problem_id,
        problem_slug=problem.slug if problem else None,
        problem_title=problem.title if problem else None,
        language=Language(submission.language),
        source_code=submission.source_code,
        attempt_id=latest_attempt.id,
        attempt_no=latest_attempt.attempt_no,
        status=SubmissionStatus(latest_attempt.status),
        verdict=Verdict(latest_attempt.verdict) if latest_attempt.verdict else None,
        execution_ms=latest_attempt.execution_ms,
        cpu_ms=latest_attempt.cpu_ms,
        peak_memory_bytes=latest_attempt.peak_memory_bytes,
        retry_count=latest_attempt.retry_count,
        pod_name=latest_attempt.pod_name,
        compiler_error=compiler_error,
        test_results=test_results,
        created_at=submission.created_at,
        scheduled_at=latest_attempt.scheduled_at,
        started_at=latest_attempt.started_at,
        finished_at=latest_attempt.finished_at,
    )


@router.get("/{submission_id}/attempts", response_model=list[SubmissionAttemptResponse])
async def list_submission_attempts(
    submission_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_current_user),
):
    stmt = (
        select(Submission)
        .where(Submission.id == submission_id)
        .options(selectinload(Submission.attempts))
    )
    res = await db.execute(stmt)
    submission = res.scalar_one_or_none()
    if not submission:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_SUBMISSION",
            message=f"Submission {submission_id} not found",
        )
    _assert_ownership(submission, current_user)
    attempts = sorted(submission.attempts, key=lambda a: a.attempt_no, reverse=True)
    return [_attempt_to_response(a) for a in attempts]


@router.post("/{submission_id}/cancel", response_model=CancelSubmissionResponse)
async def cancel_submission(
    submission_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_current_user),
):
    stmt = (
        select(Submission)
        .where(Submission.id == submission_id)
        .options(selectinload(Submission.attempts))
    )
    res = await db.execute(stmt)
    submission = res.scalar_one_or_none()
    if not submission:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_SUBMISSION",
            message=f"Submission {submission_id} not found",
        )
    _assert_ownership(submission, current_user)

    latest_attempt = max(submission.attempts, key=lambda a: a.attempt_no)
    now = datetime.now(timezone.utc)

    # Atomic guarded update: only cancel non-terminal attempts with no verdict
    upd = (
        update(SubmissionAttempt)
        .where(
            SubmissionAttempt.id == latest_attempt.id,
            SubmissionAttempt.status.not_in(_TERMINAL_STATUSES),
            SubmissionAttempt.verdict.is_(None),
        )
        .values(
            status=SubmissionStatus.FAILED.value,
            verdict=Verdict.CANCELED.value,
            finished_at=now,
        )
    )
    result = cast(CursorResult[Any], await db.execute(upd))
    if result.rowcount == 0:
        await db.rollback()
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT_INVALID_STATE",
            message="Submission attempt is already in a terminal state and cannot be canceled",
        )

    await db.commit()
    submissions_canceled_total.inc()
    logger.info(
        "Submission canceled",
        extra={
            "event": "submission.canceled",
            "user_id": str(current_user.id),
        },
    )

    return CancelSubmissionResponse(
        submission_id=submission.id,
        attempt_id=latest_attempt.id,
        status=SubmissionStatus.FAILED,
        verdict=Verdict.CANCELED,
        finished_at=now,
    )


@router.get("/{submission_id}/events")
async def stream_submission_events(
    submission_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_current_user),
):
    """Streams submission execution lifecycle events via Server-Sent Events (SSE)."""
    res = await db.execute(select(Submission).where(Submission.id == submission_id))
    submission = res.scalar_one_or_none()
    if not submission:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_SUBMISSION",
            message=f"Submission {submission_id} not found",
        )
    _assert_ownership(submission, current_user)

    async def event_generator():
        last_signature: tuple[str, str | None, int | None] | None = None
        for poll_idx in range(_SSE_MAX_POLLS):
            if await request.is_disconnected():
                break

            async with AsyncSessionLocal() as poll_session:
                stmt = (
                    select(SubmissionAttempt)
                    .where(SubmissionAttempt.submission_id == submission_id)
                    .order_by(SubmissionAttempt.attempt_no.desc())
                    .limit(1)
                )
                poll_res = await poll_session.execute(stmt)
                attempt = poll_res.scalar_one_or_none()

            if attempt:
                signature = (attempt.status, attempt.verdict, attempt.execution_ms)
                if signature != last_signature:
                    last_signature = signature
                    data = json.dumps(
                        {
                            "submission_id": str(submission_id),
                            "attempt_id": str(attempt.id),
                            "status": attempt.status,
                            "verdict": attempt.verdict,
                            "execution_ms": attempt.execution_ms,
                            "updated_at": (
                                attempt.finished_at
                                or attempt.started_at
                                or attempt.scheduled_at
                                or datetime.now(timezone.utc)
                            ).isoformat(),
                        }
                    )
                    yield f"event: status\ndata: {data}\n\n"
                elif poll_idx > 0 and poll_idx % _SSE_KEEPALIVE_EVERY_POLLS == 0:
                    yield ": ping\n\n"

                if attempt.status in _TERMINAL_STATUSES or attempt.verdict is not None:
                    break
            elif poll_idx > 0 and poll_idx % _SSE_KEEPALIVE_EVERY_POLLS == 0:
                yield ": ping\n\n"

            await asyncio.sleep(_SSE_POLL_INTERVAL_SEC)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
