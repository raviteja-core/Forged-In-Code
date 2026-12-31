import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from services.api.src.db.seed import DEFAULT_PROBLEM_ID, seed_initial_data
from services.api.src.db.session import AsyncSessionLocal
from services.api.src.main import app


@pytest.mark.asyncio
async def test_cors_trace_propagation_and_error_envelope():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Allowed origin receives exact echo (never *)
        ok_cors = await client.options(
            "/api/v1/problems",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert ok_cors.status_code == 200
        assert ok_cors.headers.get("access-control-allow-origin") == "http://localhost:5173"
        assert ok_cors.headers.get("access-control-allow-origin") != "*"
        assert ok_cors.headers.get("access-control-allow-credentials") == "true"

        # Disallowed origin does not receive allow-origin header
        bad_cors = await client.options(
            "/api/v1/problems",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert bad_cors.headers.get("access-control-allow-origin") is None

        # W3C traceparent & X-Correlation-Id propagated on errors too
        err_resp = await client.get(
            "/api/v1/problems/does-not-exist-xyz",
            headers={
                "X-Correlation-Id": "corr-abc-999",
                "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            },
        )
        assert err_resp.status_code == 404
        assert err_resp.headers["x-correlation-id"] == "corr-abc-999"
        assert err_resp.headers["traceparent"].startswith("00-0af7651916cd43dd8448eb211c80319c-")
        err_body = err_resp.json()
        assert err_body["error"]["code"] == "NOT_FOUND_PROBLEM"
        assert err_body["error"]["correlation_id"] == "corr-abc-999"
        assert "Traceback" not in err_resp.text


@pytest.mark.asyncio
async def test_healthz_readyz_and_prometheus_metrics():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        h = await client.get("/healthz")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        r = await client.get("/readyz")
        assert r.status_code == 200
        assert r.json()["checks"]["database"] == "ok"
        assert r.json()["checks"]["redis"] == "ok"

        m = await client.get("/metrics")
        assert m.status_code == 200
        assert m.headers["content-type"].startswith("text/plain; version=0.0.4")
        text = m.text
        for metric_name in (
            "forgerun_http_requests_total",
            "forgerun_http_request_duration_seconds",
            "forgerun_http_active_requests",
            "forgerun_submissions_total",
            "forgerun_submissions_duplicate_total",
            "forgerun_submissions_canceled_total",
            "forgerun_rate_limit_rejected_total",
            "forgerun_auth_events_total",
            "forgerun_redis_errors_total",
        ):
            assert f"# HELP {metric_name}" in text
            assert f"# TYPE {metric_name}" in text
        assert 'le="+Inf"' in text


@pytest.mark.asyncio
async def test_readyz_returns_503_when_db_unreachable(monkeypatch):
    import services.api.src.main as main_mod

    class _FailingSession:
        async def __aenter__(self):
            raise ConnectionRefusedError("db down")

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(main_mod, "AsyncSessionLocal", lambda: _FailingSession())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/readyz")
        assert r.status_code == 503
        assert r.json()["status"] == "not_ready"
        assert r.json()["checks"]["database"] == "error"


@pytest.mark.asyncio
async def test_redis_rate_limiting_returns_429_and_retry_after(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_USER_MAX", "2")
    monkeypatch.setenv("RATE_LIMIT_USER_WINDOW_SEC", "30")
    monkeypatch.setenv("RATE_LIMIT_IP_MAX", "100")

    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        email = f"rl-{uuid4().hex[:10]}@forgerun.test"
        reg = await client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": "Password123!"},
        )
        assert reg.status_code == 201
        headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

        def _payload():
            return {
                "problem_id": str(DEFAULT_PROBLEM_ID),
                "language": "python",
                "source_code": "print('0 1')",
                "client_request_id": str(uuid4()),
            }

        r1 = await client.post("/api/v1/submissions", json=_payload(), headers=headers)
        assert r1.status_code == 201
        assert r1.headers["x-ratelimit-limit"] == "2"
        assert r1.headers["x-ratelimit-remaining"] == "1"

        r2 = await client.post("/api/v1/submissions", json=_payload(), headers=headers)
        assert r2.status_code == 201
        assert r2.headers["x-ratelimit-remaining"] == "0"

        r3 = await client.post("/api/v1/submissions", json=_payload(), headers=headers)
        assert r3.status_code == 429
        assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert int(r3.headers["retry-after"]) >= 1
        assert r3.headers["x-ratelimit-remaining"] == "0"

        metrics = (await client.get("/metrics")).text
        assert 'forgerun_rate_limit_rejected_total{scope="user"}' in metrics
        assert 'route="/api/v1/submissions"' in metrics


@pytest.mark.asyncio
async def test_spoofed_x_forwarded_for_ignored_when_untrusted(monkeypatch):
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    monkeypatch.setenv("RATE_LIMIT_AUTH_IP_MAX", "2")
    monkeypatch.setenv("RATE_LIMIT_AUTH_IP_WINDOW_SEC", "30")

    import hashlib

    from services.api.src.rate_limit import get_redis_client

    # Clear testclient IP bucket so test is isolated across reruns
    client_ip_hash = hashlib.sha256(b"127.0.0.1").hexdigest()[:16]
    redis_client = get_redis_client()
    await redis_client.delete(f"rate:ip:auth:{client_ip_hash}")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for idx in range(2):
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": f"xff-{idx}@forgerun.test", "password": "Password123!"},
                headers={"X-Forwarded-For": f"203.0.113.{idx + 1}"},
            )
            assert resp.status_code == 401

        # Spoofing a brand new X-Forwarded-For must NOT bypass IP rate limit
        blocked = await client.post(
            "/api/v1/auth/login",
            json={"email": "xff-blocked@forgerun.test", "password": "Password123!"},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"

    # Cleanup
    await redis_client.delete(f"rate:ip:auth:{client_ip_hash}")


def test_trusted_proxy_uses_rightmost_hop(monkeypatch):
    from starlette.requests import Request

    from services.api.src.rate_limit import hash_client_ip

    def _make_req(xff: str) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"x-forwarded-for", xff.encode("latin-1"))],
            "client": ("10.0.0.1", 12345),
        }
        return Request(scope)

    import hashlib

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    # Spoofed left hop ignored; rightmost hop (203.0.113.50) used
    expected = hashlib.sha256(b"203.0.113.50").hexdigest()[:16]
    assert hash_client_ip(_make_req("1.2.3.4, 203.0.113.50")) == expected


@pytest.mark.asyncio
async def test_rate_limit_fail_closed_returns_503(monkeypatch):
    import services.api.src.rate_limit as rl_mod
    from services.api.src.errors import AppError

    monkeypatch.setenv("RATE_LIMIT_FAIL_CLOSED", "true")

    class _BrokenRedis:
        async def eval(self, *args, **kwargs):
            raise ConnectionError("redis down")

    monkeypatch.setattr(rl_mod, "get_redis_client", lambda: _BrokenRedis())

    with pytest.raises(AppError) as exc_info:
        await rl_mod.check_rate_limit(
            key="rate:test:failclosed", scope="user", limit=5, window_sec=60
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "DEPENDENCY_REDIS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_system_overview_returns_real_aggregates():
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/v1/system/overview")
        assert resp.status_code == 200
        body = resp.json()
        assert body["published_problems"] >= 6
        assert isinstance(body["total_submissions"], int)
        assert isinstance(body["submissions_by_language"], dict)
        assert isinstance(body["attempts_by_status"], dict)
        assert isinstance(body["verdict_counts"], dict)
        assert isinstance(body["active_attempts"], int)
        assert isinstance(body["unpublished_outbox_events"], int)
        assert "source_code" not in resp.text


def test_catalog_python_starter_solutions_pass_all_test_cases():
    catalog_dir = Path(__file__).resolve().parents[3] / "problems" / "catalog"
    files = sorted(catalog_dir.glob("*.json"))
    assert len(files) == 6
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        manifest = data["runtime_manifest"]
        py_code = manifest["starter_code"]["python"]
        assert set(manifest["supported_languages"]) == {"python", "cpp", "java", "rust"}
        assert set(manifest["starter_code"].keys()) == {"python", "cpp", "java", "rust"}
        assert 4 <= len(manifest["test_cases"]) <= 6
        for idx, tc in enumerate(manifest["test_cases"]):
            proc = subprocess.run(
                [sys.executable, "-c", py_code],
                input=tc["input"],
                text=True,
                capture_output=True,
                timeout=5,
                check=True,
            )
            assert proc.stdout.strip() == tc["expected_output"].strip(), (
                f"{path.name} case {idx}: got {proc.stdout!r}, expected {tc['expected_output']!r}"
            )
