import asyncio
import json
import logging
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.src.auth import hash_password
from services.api.src.config import get_api_settings
from services.api.src.db.models import Problem, ProblemVersion, User
from services.api.src.db.session import AsyncSessionLocal

logger = logging.getLogger("forgerun.api.seed")

DEFAULT_USER_ID = UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_PROBLEM_ID = UUID("11111111-1111-1111-1111-111111111111")
DEFAULT_PROBLEM_VERSION_ID = UUID("22222222-2222-2222-2222-222222222222")
DEMO_USER_EMAIL = "demo@forgerun.io"

_CATALOG_DIR = Path(__file__).resolve().parents[4] / "problems" / "catalog"


def _deterministic_problem_id(slug: str, raw_id: str | None) -> UUID:
    if raw_id:
        return UUID(raw_id)
    if slug == "two-sum":
        return DEFAULT_PROBLEM_ID
    return uuid5(NAMESPACE_URL, f"forgerun://problem/{slug}")


def _deterministic_version_id(slug: str, version: int, raw_id: str | None) -> UUID:
    if raw_id:
        return UUID(raw_id)
    if slug == "two-sum" and version == 1:
        return DEFAULT_PROBLEM_VERSION_ID
    return uuid5(NAMESPACE_URL, f"forgerun://problem/{slug}/v{version}")


async def seed_initial_data(session: AsyncSession) -> None:
    """Idempotently seeds demo user (non-prod bcrypt hash) and full problem catalog."""
    settings = get_api_settings()

    # 1. Seed demo user (only create/upgrade password hash when demo_password is configured)
    res = await session.execute(select(User).where(User.id == DEFAULT_USER_ID))
    user = res.scalar_one_or_none()
    if not user:
        if settings.demo_password:
            user = User(
                id=DEFAULT_USER_ID,
                email=DEMO_USER_EMAIL,
                password_hash=hash_password(settings.demo_password),
                role="user",
            )
            session.add(user)
            logger.info("Seeded demo user", extra={"event": "seed.user_created"})
    elif settings.demo_password and (
        user.password_hash == "mock_hash" or not user.password_hash.startswith("$2")
    ):
        user.password_hash = hash_password(settings.demo_password)
        if user.email == "testuser@forgerun.io":
            user.email = DEMO_USER_EMAIL
        logger.info(
            "Upgraded legacy demo user password hash", extra={"event": "seed.user_upgraded"}
        )

    # 2. Seed every JSON file in problems/catalog/
    if _CATALOG_DIR.is_dir():
        catalog_files = sorted(_CATALOG_DIR.glob("*.json"))
    else:
        catalog_files = []
        logger.warning("Catalog directory not found: %s", _CATALOG_DIR)

    for catalog_file in catalog_files:
        with catalog_file.open(encoding="utf-8") as f:
            catalog_data = json.load(f)

        slug = str(catalog_data["slug"])
        version_num = int(catalog_data["version"])
        problem_id = _deterministic_problem_id(slug, catalog_data.get("id"))
        version_id = _deterministic_version_id(slug, version_num, catalog_data.get("version_id"))

        existing_prob_res = await session.execute(select(Problem).where(Problem.slug == slug))
        problem = existing_prob_res.scalar_one_or_none()
        if not problem:
            problem = Problem(
                id=problem_id,
                slug=slug,
                title=catalog_data["title"],
                difficulty=catalog_data["difficulty"],
                status=catalog_data["status"],
            )
            session.add(problem)
            await session.flush()

        existing_ver_res = await session.execute(
            select(ProblemVersion).where(
                ProblemVersion.problem_id == problem.id,
                ProblemVersion.version == version_num,
            )
        )
        pv = existing_ver_res.scalar_one_or_none()
        if not pv:
            pv = ProblemVersion(
                id=version_id,
                problem_id=problem.id,
                version=version_num,
                runtime_manifest=catalog_data["runtime_manifest"],
            )
            session.add(pv)
        elif not pv.runtime_manifest.get("statement_md"):
            # Backfill enriched metadata onto legacy seeded problem versions
            pv.runtime_manifest = catalog_data["runtime_manifest"]

    await session.commit()


async def _main() -> None:
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)


if __name__ == "__main__":
    asyncio.run(_main())
