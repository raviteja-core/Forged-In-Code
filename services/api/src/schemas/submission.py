from datetime import datetime
from uuid import UUID

from forgerun_contracts.enums import Language, SubmissionStatus, Verdict
from pydantic import BaseModel, Field


class CreateSubmissionRequest(BaseModel):
    problem_id: UUID
    language: Language
    source_code: str = Field(min_length=1, max_length=131072)
    client_request_id: UUID


class CreateSubmissionResponse(BaseModel):
    submission_id: UUID
    attempt_id: UUID
    status: SubmissionStatus
    created_at: datetime
    duplicate: bool = False


class SingleTestResultResponse(BaseModel):
    test_index: int
    verdict: Verdict
    execution_ms: int
    memory_bytes: int
    stdout_excerpt: str | None = None
    stderr_excerpt: str | None = None


class SubmissionAttemptResponse(BaseModel):
    attempt_id: UUID
    submission_id: UUID
    attempt_no: int
    status: SubmissionStatus
    verdict: Verdict | None = None
    execution_ms: int | None = None
    cpu_ms: int | None = None
    peak_memory_bytes: int | None = None
    retry_count: int = 0
    pod_name: str | None = None
    scheduled_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class SubmissionDetailResponse(BaseModel):
    submission_id: UUID
    user_id: UUID
    problem_id: UUID
    problem_slug: str | None = None
    problem_title: str | None = None
    language: Language
    source_code: str
    attempt_id: UUID
    attempt_no: int
    status: SubmissionStatus
    verdict: Verdict | None = None
    execution_ms: int | None = None
    cpu_ms: int | None = None
    peak_memory_bytes: int | None = None
    retry_count: int = 0
    pod_name: str | None = None
    compiler_error: str | None = None
    test_results: list[SingleTestResultResponse] = Field(default_factory=list)
    created_at: datetime
    scheduled_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class SubmissionHistoryItem(BaseModel):
    submission_id: UUID
    problem_id: UUID
    problem_slug: str
    problem_title: str
    language: Language
    attempt_id: UUID
    attempt_no: int
    status: SubmissionStatus
    verdict: Verdict | None = None
    execution_ms: int | None = None
    peak_memory_bytes: int | None = None
    created_at: datetime
    finished_at: datetime | None = None


class SubmissionListResponse(BaseModel):
    items: list[SubmissionHistoryItem]
    total: int
    limit: int
    offset: int


class CancelSubmissionResponse(BaseModel):
    submission_id: UUID
    attempt_id: UUID
    status: SubmissionStatus
    verdict: Verdict
    finished_at: datetime
