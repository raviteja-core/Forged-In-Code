from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, status
from forgerun_contracts.enums import Language, ProblemDifficulty, ProblemStatus
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from services.api.src.auth import require_admin
from services.api.src.db.models import Problem, ProblemVersion, User
from services.api.src.db.session import get_async_db
from services.api.src.errors import AppError

router = APIRouter(tags=["problems"])

_DEFAULT_SUPPORTED_LANGUAGES = [lang.value for lang in Language]


class ProblemExample(BaseModel):
    input: str
    output: str
    explanation: str | None = None


class ProblemSummary(BaseModel):
    id: UUID
    slug: str
    title: str
    difficulty: str
    status: str
    supported_languages: list[str] = Field(default_factory=list)
    time_limit_ms: int = 2000
    memory_limit_mb: int = 256
    test_case_count: int = 0


class ProblemDetail(ProblemSummary):
    version: int
    statement_md: str = ""
    constraints: list[str] = Field(default_factory=list)
    examples: list[ProblemExample] = Field(default_factory=list)
    starter_code: dict[str, str] = Field(default_factory=dict)
    max_output_bytes: int = 65536


class CreateProblemRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=128, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    title: str = Field(min_length=2, max_length=256)
    difficulty: ProblemDifficulty
    status: ProblemStatus = ProblemStatus.PUBLISHED
    runtime_manifest: dict[str, Any]


class CreateProblemVersionRequest(BaseModel):
    runtime_manifest: dict[str, Any]


class AdminProblemResponse(BaseModel):
    id: UUID
    slug: str
    title: str
    difficulty: str
    status: str
    version: int
    version_id: UUID


def _extract_public_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Extracts strictly public problem metadata; NEVER leaks hidden test_cases."""
    raw_examples = manifest.get("examples") or []
    examples: list[ProblemExample] = []
    for ex in raw_examples:
        if isinstance(ex, dict) and "input" in ex and "output" in ex:
            examples.append(
                ProblemExample(
                    input=str(ex["input"]),
                    output=str(ex["output"]),
                    explanation=str(ex["explanation"]) if ex.get("explanation") else None,
                )
            )

    supported_languages = manifest.get("supported_languages")
    if not isinstance(supported_languages, list) or not supported_languages:
        legacy_lang = manifest.get("language")
        supported_languages = (
            [str(legacy_lang)] if legacy_lang else list(_DEFAULT_SUPPORTED_LANGUAGES)
        )

    starter_code = manifest.get("starter_code")
    if not isinstance(starter_code, dict):
        starter_code = {}

    constraints = manifest.get("constraints")
    if not isinstance(constraints, list):
        constraints = []

    test_cases = manifest.get("test_cases")
    test_case_count = len(test_cases) if isinstance(test_cases, list) else 0

    return {
        "statement_md": str(manifest.get("statement_md", "")),
        "constraints": [str(c) for c in constraints],
        "examples": examples,
        "starter_code": {str(k): str(v) for k, v in starter_code.items()},
        "supported_languages": [str(lang) for lang in supported_languages],
        "time_limit_ms": int(manifest.get("time_limit_ms", 2000)),
        "memory_limit_mb": int(manifest.get("memory_limit_mb", 256)),
        "max_output_bytes": int(manifest.get("max_output_bytes", 65536)),
        "test_case_count": test_case_count,
    }


def _validate_bounded_int(
    manifest: dict[str, Any],
    key: str,
    min_val: int,
    max_val: int,
) -> None:
    if key not in manifest:
        return
    val = manifest[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise AppError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_MANIFEST_INVALID",
            message=f"runtime_manifest.{key} must be an integer",
        )
    if val < min_val or val > max_val:
        raise AppError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_MANIFEST_INVALID",
            message=f"runtime_manifest.{key} must be between {min_val} and {max_val}",
        )


def _validate_manifest_basic(manifest: dict[str, Any]) -> None:
    _validate_bounded_int(manifest, "time_limit_ms", 100, 60000)
    _validate_bounded_int(manifest, "memory_limit_mb", 16, 2048)
    _validate_bounded_int(manifest, "max_output_bytes", 1024, 10485760)

    test_cases = manifest.get("test_cases")
    if not isinstance(test_cases, list) or len(test_cases) == 0:
        raise AppError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_MANIFEST_INVALID",
            message="runtime_manifest.test_cases must be a non-empty list",
        )
    for idx, tc in enumerate(test_cases):
        if not isinstance(tc, dict) or "input" not in tc or "expected_output" not in tc:
            raise AppError(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="VALIDATION_MANIFEST_INVALID",
                message=f"test_cases[{idx}] must contain 'input' and 'expected_output'",
            )


@router.get("/problems", response_model=list[ProblemSummary])
async def list_problems(db: AsyncSession = Depends(get_async_db)):
    stmt = (
        select(Problem)
        .where(Problem.status == ProblemStatus.PUBLISHED.value)
        .options(selectinload(Problem.versions))
        .order_by(Problem.created_at.asc(), Problem.slug.asc())
    )
    res = await db.execute(stmt)
    problems = res.scalars().all()
    summaries: list[ProblemSummary] = []
    for p in problems:
        if not p.versions:
            continue
        latest_ver = max(p.versions, key=lambda v: v.version)
        pub = _extract_public_manifest(latest_ver.runtime_manifest)
        summaries.append(
            ProblemSummary(
                id=p.id,
                slug=p.slug,
                title=p.title,
                difficulty=p.difficulty,
                status=p.status,
                supported_languages=pub["supported_languages"],
                time_limit_ms=pub["time_limit_ms"],
                memory_limit_mb=pub["memory_limit_mb"],
                test_case_count=pub["test_case_count"],
            )
        )
    return summaries


@router.get("/problems/{slug}", response_model=ProblemDetail)
async def get_problem(slug: str, db: AsyncSession = Depends(get_async_db)):
    stmt = (
        select(Problem)
        .where(Problem.slug == slug, Problem.status == ProblemStatus.PUBLISHED.value)
        .options(selectinload(Problem.versions))
    )
    res = await db.execute(stmt)
    problem = res.scalar_one_or_none()
    if not problem or not problem.versions:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_PROBLEM",
            message=f"Problem '{slug}' not found",
        )

    latest_ver = max(problem.versions, key=lambda v: v.version)
    pub = _extract_public_manifest(latest_ver.runtime_manifest)
    return ProblemDetail(
        id=problem.id,
        slug=problem.slug,
        title=problem.title,
        difficulty=problem.difficulty,
        status=problem.status,
        version=latest_ver.version,
        statement_md=pub["statement_md"],
        constraints=pub["constraints"],
        examples=pub["examples"],
        starter_code=pub["starter_code"],
        supported_languages=pub["supported_languages"],
        time_limit_ms=pub["time_limit_ms"],
        memory_limit_mb=pub["memory_limit_mb"],
        max_output_bytes=pub["max_output_bytes"],
        test_case_count=pub["test_case_count"],
    )


@router.post(
    "/admin/problems",
    response_model=AdminProblemResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_problem(
    payload: CreateProblemRequest,
    db: AsyncSession = Depends(get_async_db),
    _admin: User = Depends(require_admin),
):
    _validate_manifest_basic(payload.runtime_manifest)

    existing = await db.execute(select(Problem).where(Problem.slug == payload.slug))
    if existing.scalar_one_or_none():
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT_DUPLICATE_SLUG",
            message=f"Problem with slug '{payload.slug}' already exists",
        )

    problem = Problem(
        id=uuid4(),
        slug=payload.slug,
        title=payload.title,
        difficulty=payload.difficulty.value,
        status=payload.status.value,
    )
    version = ProblemVersion(
        id=uuid4(),
        problem_id=problem.id,
        version=1,
        runtime_manifest=payload.runtime_manifest,
    )
    db.add(problem)
    db.add(version)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT_DUPLICATE_SLUG",
            message=f"Problem with slug '{payload.slug}' already exists",
        ) from exc

    return AdminProblemResponse(
        id=problem.id,
        slug=problem.slug,
        title=problem.title,
        difficulty=problem.difficulty,
        status=problem.status,
        version=version.version,
        version_id=version.id,
    )


@router.post(
    "/admin/problems/{problem_id}/versions",
    response_model=AdminProblemResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_problem_version(
    problem_id: UUID,
    payload: CreateProblemVersionRequest,
    db: AsyncSession = Depends(get_async_db),
    _admin: User = Depends(require_admin),
):
    _validate_manifest_basic(payload.runtime_manifest)

    res = await db.execute(select(Problem).where(Problem.id == problem_id).with_for_update())
    problem = res.scalar_one_or_none()
    if not problem:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND_PROBLEM",
            message=f"Problem {problem_id} not found",
        )

    max_ver = await db.scalar(
        select(func.max(ProblemVersion.version)).where(ProblemVersion.problem_id == problem_id)
    )
    next_version = int(max_ver or 0) + 1

    version = ProblemVersion(
        id=uuid4(),
        problem_id=problem.id,
        version=next_version,
        runtime_manifest=payload.runtime_manifest,
    )
    db.add(version)
    await db.commit()

    return AdminProblemResponse(
        id=problem.id,
        slug=problem.slug,
        title=problem.title,
        difficulty=problem.difficulty,
        status=problem.status,
        version=version.version,
        version_id=version.id,
    )
