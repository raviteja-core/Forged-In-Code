from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.src.db.models import OutboxEvent, Problem, Submission, SubmissionAttempt
from services.api.src.db.session import get_async_db

router = APIRouter(prefix="/system", tags=["system"])


class SystemOverviewResponse(BaseModel):
    total_submissions: int
    submissions_by_language: dict[str, int]
    attempts_by_status: dict[str, int]
    verdict_counts: dict[str, int]
    active_attempts: int
    published_problems: int
    unpublished_outbox_events: int
    timestamp: datetime


@router.get("/overview", response_model=SystemOverviewResponse)
async def get_system_overview(db: AsyncSession = Depends(get_async_db)):
    total_submissions = int(await db.scalar(select(func.count(Submission.id))) or 0)

    lang_rows = await db.execute(
        select(Submission.language, func.count(Submission.id)).group_by(Submission.language)
    )
    submissions_by_language = {str(lang): int(cnt) for lang, cnt in lang_rows.all()}

    status_rows = await db.execute(
        select(SubmissionAttempt.status, func.count(SubmissionAttempt.id)).group_by(
            SubmissionAttempt.status
        )
    )
    attempts_by_status = {str(st): int(cnt) for st, cnt in status_rows.all()}

    verdict_rows = await db.execute(
        select(SubmissionAttempt.verdict, func.count(SubmissionAttempt.id))
        .where(SubmissionAttempt.verdict.is_not(None))
        .group_by(SubmissionAttempt.verdict)
    )
    verdict_counts = {str(v): int(cnt) for v, cnt in verdict_rows.all()}

    active_attempts = int(
        await db.scalar(
            select(func.count(SubmissionAttempt.id)).where(
                SubmissionAttempt.status.not_in(("COMPLETED", "FAILED"))
            )
        )
        or 0
    )

    published_problems = int(
        await db.scalar(select(func.count(Problem.id)).where(Problem.status == "PUBLISHED")) or 0
    )

    unpublished_outbox_events = int(
        await db.scalar(
            select(func.count(OutboxEvent.id)).where(OutboxEvent.published_at.is_(None))
        )
        or 0
    )

    return SystemOverviewResponse(
        total_submissions=total_submissions,
        submissions_by_language=submissions_by_language,
        attempts_by_status=attempts_by_status,
        verdict_counts=verdict_counts,
        active_attempts=active_attempts,
        published_problems=published_problems,
        unpublished_outbox_events=unpublished_outbox_events,
        timestamp=datetime.now(timezone.utc),
    )
