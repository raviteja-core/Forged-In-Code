import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from forgerun_contracts.events import SubmissionCreatedPayload
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from services.api.src.db.models import OutboxEvent, Problem, SubmissionAttempt, TestResult
from services.api.src.db.seed import DEFAULT_PROBLEM_ID, seed_initial_data
from services.api.src.db.session import AsyncSessionLocal
from services.api.src.main import app


async def _register_user(client: AsyncClient, prefix: str = "sub") -> dict:
    email = f"{prefix}-{uuid4().hex[:10]}@forgerun.test"
    password = "StrongPassword123!"
    resp = await client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _auth_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


@pytest.mark.asyncio
async def test_create_submission_idempotency_and_outbox_trace():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth = await _register_user(client, "idem")
        headers = {
            **_auth_headers(auth["access_token"]),
            "X-Correlation-Id": "corr-test-12345",
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        }
        client_request_id = str(uuid4())
        payload = {
            "problem_id": str(DEFAULT_PROBLEM_ID),
            "language": "python",
            "source_code": "print('0 1')",
            "client_request_id": client_request_id,
        }

        resp1 = await client.post("/api/v1/submissions", json=payload, headers=headers)
        assert resp1.status_code == 201, resp1.text
        data1 = resp1.json()
        assert data1["status"] == "QUEUED"
        assert data1["duplicate"] is False
        sub_id = data1["submission_id"]
        attempt_id = data1["attempt_id"]

        # Verify outbox row has correlation_id & traceparent AND payload strictly matches contract
        async with AsyncSessionLocal() as session:
            ob_res = await session.execute(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == UUID(sub_id))
            )
            ob = ob_res.scalar_one()
            assert ob.correlation_id == "corr-test-12345"
            assert ob.traceparent is not None
            assert ob.traceparent.startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")
            validated = SubmissionCreatedPayload.model_validate(ob.payload)
            assert str(validated.submission_id) == sub_id

        # Duplicate request with identical client_request_id
        resp2 = await client.post("/api/v1/submissions", json=payload, headers=headers)
        assert resp2.status_code == 200
        data2 = resp2.json()
        assert data2["submission_id"] == sub_id
        assert data2["attempt_id"] == attempt_id
        assert data2["duplicate"] is True

        # Query submission detail
        resp3 = await client.get(
            f"/api/v1/submissions/{sub_id}",
            headers=_auth_headers(auth["access_token"]),
        )
        assert resp3.status_code == 200
        detail = resp3.json()
        assert detail["submission_id"] == sub_id
        assert detail["source_code"] == "print('0 1')"
        assert detail["attempt_id"] == attempt_id
        assert detail["attempt_no"] == 1
        assert detail["status"] == "QUEUED"
        assert detail["problem_slug"] == "two-sum"


@pytest.mark.asyncio
async def test_submission_validation_errors():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth = await _register_user(client, "val")
        headers = _auth_headers(auth["access_token"])

        # Whitespace-only source code
        resp = await client.post(
            "/api/v1/submissions",
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": "   \n\t  ",
                "client_request_id": str(uuid4()),
            },
            headers=headers,
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "VALIDATION_EMPTY_SOURCE"

        # Oversized source code (>64 KiB)
        resp = await client.post(
            "/api/v1/submissions",
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": "x" * 70000,
                "client_request_id": str(uuid4()),
            },
            headers=headers,
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "VALIDATION_SOURCE_TOO_LARGE"

        # Non-existent problem
        resp = await client.post(
            "/api/v1/submissions",
            json={
                "problem_id": str(uuid4()),
                "language": "python",
                "source_code": "print(1)",
                "client_request_id": str(uuid4()),
            },
            headers=headers,
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "NOT_FOUND_PROBLEM"


@pytest.mark.asyncio
async def test_submission_history_pagination_and_filters():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)
        bs_id = (
            await session.execute(select(Problem.id).where(Problem.slug == "binary-search"))
        ).scalar_one()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        auth = await _register_user(client, "hist")
        headers = _auth_headers(auth["access_token"])

        for prob_id in (DEFAULT_PROBLEM_ID, bs_id, DEFAULT_PROBLEM_ID):
            r = await client.post(
                "/api/v1/submissions",
                json={
                    "problem_id": str(prob_id),
                    "language": "python",
                    "source_code": "print(0)",
                    "client_request_id": str(uuid4()),
                },
                headers=headers,
            )
            assert r.status_code == 201

        # Paginated list
        page1 = await client.get("/api/v1/submissions?limit=2&offset=0", headers=headers)
        assert page1.status_code == 200
        body1 = page1.json()
        assert body1["total"] == 3
        assert body1["limit"] == 2
        assert body1["offset"] == 0
        assert len(body1["items"]) == 2

        page2 = await client.get("/api/v1/submissions?limit=2&offset=2", headers=headers)
        assert page2.status_code == 200
        assert len(page2.json()["items"]) == 1

        # Filter by problem_id
        filtered = await client.get(f"/api/v1/submissions?problem_id={bs_id}", headers=headers)
        assert filtered.status_code == 200
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["problem_slug"] == "binary-search"


@pytest.mark.asyncio
async def test_submission_attempts_cancel_and_ownership():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        owner = await _register_user(client, "owner")
        other = await _register_user(client, "other")

        create = await client.post(
            "/api/v1/submissions",
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": "print(42)",
                "client_request_id": str(uuid4()),
            },
            headers=_auth_headers(owner["access_token"]),
        )
        assert create.status_code == 201
        sub_id = create.json()["submission_id"]
        attempt_id = create.json()["attempt_id"]

        # Other user cannot read, list attempts, cancel, or stream SSE
        for method, path in (
            ("GET", f"/api/v1/submissions/{sub_id}"),
            ("GET", f"/api/v1/submissions/{sub_id}/attempts"),
            ("POST", f"/api/v1/submissions/{sub_id}/cancel"),
            ("GET", f"/api/v1/submissions/{sub_id}/events"),
        ):
            r = await client.request(method, path, headers=_auth_headers(other["access_token"]))
            assert r.status_code == 403, (method, path, r.status_code, r.text)
            assert r.json()["error"]["code"] == "AUTH_FORBIDDEN"

        # Owner lists attempts
        attempts_resp = await client.get(
            f"/api/v1/submissions/{sub_id}/attempts",
            headers=_auth_headers(owner["access_token"]),
        )
        assert attempts_resp.status_code == 200
        attempts = attempts_resp.json()
        assert len(attempts) == 1
        assert attempts[0]["attempt_id"] == attempt_id

        # Owner cancels queued submission
        cancel1 = await client.post(
            f"/api/v1/submissions/{sub_id}/cancel",
            headers=_auth_headers(owner["access_token"]),
        )
        assert cancel1.status_code == 200
        assert cancel1.json()["status"] == "FAILED"
        assert cancel1.json()["verdict"] == "CANCELED"

        # Second cancel on terminal attempt -> 409 CONFLICT_INVALID_STATE
        cancel2 = await client.post(
            f"/api/v1/submissions/{sub_id}/cancel",
            headers=_auth_headers(owner["access_token"]),
        )
        assert cancel2.status_code == 409
        assert cancel2.json()["error"]["code"] == "CONFLICT_INVALID_STATE"

        # SSE stream emits terminal status event and closes cleanly
        sse_resp = await client.get(
            f"/api/v1/submissions/{sub_id}/events",
            headers=_auth_headers(owner["access_token"]),
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        assert "event: status" in sse_resp.text
        data_line = next(
            line.removeprefix("data: ")
            for line in sse_resp.text.splitlines()
            if line.startswith("data: ")
        )
        evt = json.loads(data_line)
        assert evt["submission_id"] == sub_id
        assert evt["verdict"] == "CANCELED"


@pytest.mark.asyncio
async def test_compiler_error_exposed_on_compile_error():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        owner = await _register_user(client, "ce")
        create = await client.post(
            "/api/v1/submissions",
            json={
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "cpp",
                "source_code": "int main() { return undeclared; }",
                "client_request_id": str(uuid4()),
            },
            headers=_auth_headers(owner["access_token"]),
        )
        assert create.status_code == 201
        sub_id = create.json()["submission_id"]
        attempt_id = UUID(create.json()["attempt_id"])

        async with AsyncSessionLocal() as session:
            att = (
                await session.execute(
                    select(SubmissionAttempt).where(SubmissionAttempt.id == attempt_id)
                )
            ).scalar_one()
            att.status = "COMPLETED"
            att.verdict = "COMPILE_ERROR"
            att.finished_at = datetime.now(timezone.utc)
            session.add(
                TestResult(
                    id=uuid4(),
                    attempt_id=attempt_id,
                    test_index=0,
                    verdict="COMPILE_ERROR",
                    execution_ms=0,
                    memory_bytes=0,
                    stderr_excerpt="error: 'undeclared' was not declared in this scope",
                )
            )
            await session.commit()

        detail = await client.get(
            f"/api/v1/submissions/{sub_id}",
            headers=_auth_headers(owner["access_token"]),
        )
        assert detail.status_code == 200
        body = detail.json()
        assert body["verdict"] == "COMPILE_ERROR"
        assert "undeclared" in (body["compiler_error"] or "")
