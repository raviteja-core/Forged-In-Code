from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from services.api.src.db.models import User
from services.api.src.db.seed import DEFAULT_USER_ID, seed_initial_data
from services.api.src.db.session import AsyncSessionLocal
from services.api.src.main import app


@pytest.mark.asyncio
async def test_auth_lifecycle_and_refresh_replay_revocation():
    email = f"auth-{uuid4().hex[:10]}@forgerun.test"
    password = "SecurePassword123!"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Register
        reg = await client.post(
            "/api/v1/auth/register",
            json={"email": email.upper(), "password": password},
        )
        assert reg.status_code == 201, reg.text
        reg_data = reg.json()
        assert reg_data["user"]["email"] == email
        assert reg_data["user"]["role"] == "user"
        assert reg_data["token_type"] == "bearer"
        access1 = reg_data["access_token"]
        refresh1 = reg_data["refresh_token"]

        # 2. Duplicate registration rejected with 409
        dup = await client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": password},
        )
        assert dup.status_code == 409
        assert dup.json()["error"]["code"] == "CONFLICT_EMAIL_EXISTS"

        # 3. Short password rejected with 422
        short = await client.post(
            "/api/v1/auth/register",
            json={"email": f"short-{uuid4().hex[:6]}@forgerun.test", "password": "abc"},
        )
        assert short.status_code == 422
        assert short.json()["error"]["code"] == "VALIDATION_ERROR"

        # 4. /me with valid access token
        me = await client.get("/api/v1/me", headers={"Authorization": f"Bearer {access1}"})
        assert me.status_code == 200
        assert me.json()["email"] == email

        # 5. Wrong password rejected with 401
        bad_login = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "WrongPassword999!"},
        )
        assert bad_login.status_code == 401
        assert bad_login.json()["error"]["code"] == "AUTH_INVALID_CREDENTIALS"

        # 6. Rotate refresh token
        rot1 = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh1})
        assert rot1.status_code == 200, rot1.text
        refresh2 = rot1.json()["refresh_token"]
        assert refresh2 != refresh1

        # 7. Replay revoked refresh1 -> 401 AUTH_TOKEN_REUSED AND revokes refresh2!
        replay = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh1})
        assert replay.status_code == 401
        assert replay.json()["error"]["code"] == "AUTH_TOKEN_REUSED"

        after_replay = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh2})
        assert after_replay.status_code == 401
        assert after_replay.json()["error"]["code"] == "AUTH_TOKEN_REUSED"

        # 8. Login fresh and logout -> refresh token revoked
        login = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert login.status_code == 200
        refresh3 = login.json()["refresh_token"]

        logout = await client.post("/api/v1/auth/logout", json={"refresh_token": refresh3})
        assert logout.status_code == 204

        use_logged_out = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh3})
        assert use_logged_out.status_code == 401


@pytest.mark.asyncio
async def test_raw_x_user_id_rejected_and_invalid_jwt_rejected():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Missing Authorization header even with X-User-Id header MUST return 401
        r1 = await client.get(
            "/api/v1/submissions",
            headers={"X-User-Id": str(DEFAULT_USER_ID)},
        )
        assert r1.status_code == 401
        assert r1.json()["error"]["code"] == "AUTH_MISSING_TOKEN"

        r2 = await client.get("/api/v1/me", headers={"Authorization": "Bearer not-a-real-jwt"})
        assert r2.status_code == 401
        assert r2.json()["error"]["code"] == "AUTH_INVALID_TOKEN"


@pytest.mark.asyncio
async def test_problems_strip_hidden_test_cases_and_admin_authorization():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Public list returns all 6 catalog problems
        listing = await client.get("/api/v1/problems")
        assert listing.status_code == 200
        slugs = {p["slug"] for p in listing.json()}
        assert {
            "two-sum",
            "valid-parentheses",
            "maximum-subarray",
            "merge-intervals",
            "binary-search",
            "longest-substring",
        }.issubset(slugs)

        # 2. Public detail MUST NOT leak test_cases or runtime_manifest
        detail = await client.get("/api/v1/problems/two-sum")
        assert detail.status_code == 200
        body = detail.json()
        assert "test_cases" not in body
        assert "runtime_manifest" not in body
        assert "expected_output" not in detail.text
        # Secret hidden test case input should not appear
        assert "-1 -2 -3 -4 -5" not in detail.text
        assert body["test_case_count"] == 5
        assert set(body["supported_languages"]) == {"python", "cpp", "java", "rust"}
        assert set(body["starter_code"].keys()) == {"python", "cpp", "java", "rust"}
        assert body["statement_md"]
        assert len(body["examples"]) >= 2

        # 3. Non-admin user cannot call admin endpoints
        user_email = f"nonadmin-{uuid4().hex[:8]}@forgerun.test"
        user_reg = await client.post(
            "/api/v1/auth/register",
            json={"email": user_email, "password": "Password123!"},
        )
        assert user_reg.status_code == 201
        user_token = user_reg.json()["access_token"]
        user_id = UUID(user_reg.json()["user"]["id"])

        new_slug = f"admin-test-{uuid4().hex[:8]}"
        problem_payload = {
            "slug": new_slug,
            "title": "Admin Test Problem",
            "difficulty": "EASY",
            "status": "PUBLISHED",
            "runtime_manifest": {
                "supported_languages": ["python"],
                "time_limit_ms": 1000,
                "memory_limit_mb": 128,
                "max_output_bytes": 4096,
                "statement_md": "Echo input.",
                "examples": [{"input": "hi\n", "output": "hi"}],
                "test_cases": [{"input": "secret\n", "expected_output": "secret"}],
            },
        }
        denied = await client.post(
            "/api/v1/admin/problems",
            json=problem_payload,
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "AUTH_FORBIDDEN"

        # 4. Promote user to admin and verify create problem + version
        async with AsyncSessionLocal() as session:
            await session.execute(update(User).where(User.id == user_id).values(role="admin"))
            await session.commit()

        created = await client.post(
            "/api/v1/admin/problems",
            json=problem_payload,
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert created.status_code == 201, created.text
        created_id = created.json()["id"]
        assert created.json()["version"] == 1

        v2 = await client.post(
            f"/api/v1/admin/problems/{created_id}/versions",
            json={"runtime_manifest": problem_payload["runtime_manifest"]},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert v2.status_code == 201
        assert v2.json()["version"] == 2

        # 5. Invalid manifest field types/bounds return 422 (not 500)
        for bad_patch in (
            {"time_limit_ms": "fast"},
            {"memory_limit_mb": True},
            {"max_output_bytes": 128},
        ):
            bad_manifest = {**problem_payload["runtime_manifest"], **bad_patch}
            bad_resp = await client.post(
                f"/api/v1/admin/problems/{created_id}/versions",
                json={"runtime_manifest": bad_manifest},
                headers={"Authorization": f"Bearer {user_token}"},
            )
            assert bad_resp.status_code == 422, (bad_patch, bad_resp.status_code, bad_resp.text)
            assert bad_resp.json()["error"]["code"] == "VALIDATION_MANIFEST_INVALID"


def test_jwt_strict_claims_validation():
    from datetime import datetime, timedelta, timezone

    from jose import jwt

    from services.api.src.auth import decode_access_token
    from services.api.src.config import get_api_settings
    from services.api.src.errors import AppError

    settings = get_api_settings()
    now = datetime.now(timezone.utc)
    base_claims = {
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "sub": str(uuid4()),
        "role": "user",
        "jti": uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
        "typ": "access",
    }

    bad_claim_sets = [
        {k: v for k, v in base_claims.items() if k != "exp"},  # missing exp
        {k: v for k, v in base_claims.items() if k != "iat"},  # missing iat
        {**base_claims, "iss": "wrong-issuer.example"},  # wrong iss
        {**base_claims, "aud": "wrong-audience"},  # wrong aud
        {**base_claims, "typ": "refresh"},  # wrong typ
    ]

    for claims in bad_claim_sets:
        tok = jwt.encode(claims, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
        with pytest.raises(AppError) as exc_info:
            decode_access_token(tok)
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == "AUTH_INVALID_TOKEN"


def test_production_config_rejects_placeholder_secret_and_bad_algorithm(monkeypatch):
    from services.api.src.config import get_api_settings

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv(
        "JWT_SECRET_KEY",
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    )
    monkeypatch.delenv("RATE_LIMIT_FAIL_CLOSED", raising=False)
    monkeypatch.delenv("JWT_ALGORITHM", raising=False)

    with pytest.raises(RuntimeError, match="placeholder"):
        get_api_settings()

    monkeypatch.setenv("JWT_SECRET_KEY", "xK9pM2qR7vT4wZ8nB6cF3hJ5mL1sD0yA_real_prod_key!")
    monkeypatch.setenv("JWT_ALGORITHM", "none")
    with pytest.raises(ValueError, match="Unsupported JWT_ALGORITHM"):
        get_api_settings()

    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    prod_settings = get_api_settings()
    assert prod_settings.is_production is True
    assert prod_settings.rate_limit_fail_closed is True


@pytest.mark.asyncio
async def test_login_unknown_user_runs_dummy_bcrypt(monkeypatch):
    import services.api.src.routes.auth as auth_routes

    called = False
    orig = auth_routes.verify_dummy_password_async

    async def spy(password: str) -> None:
        nonlocal called
        called = True
        await orig(password)

    monkeypatch.setattr(auth_routes, "verify_dummy_password_async", spy)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"email": f"nobody-{uuid4().hex[:8]}@forgerun.test", "password": "Password123!"},
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "AUTH_INVALID_CREDENTIALS"
        assert called is True
