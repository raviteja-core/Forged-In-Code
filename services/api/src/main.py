import logging
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text

from services.api.src.config import get_api_settings
from services.api.src.db.seed import seed_initial_data
from services.api.src.db.session import AsyncSessionLocal
from services.api.src.errors import register_exception_handlers
from services.api.src.logging_utils import (
    attempt_id_var,
    configure_logging,
    correlation_id_var,
    parse_or_create_traceparent,
    span_id_var,
    submission_id_var,
    trace_id_var,
)
from services.api.src.metrics import (
    CONTENT_TYPE_LATEST,
    http_active_requests,
    http_request_duration_seconds,
    http_requests_total,
    render_metrics,
)
from services.api.src.rate_limit import close_redis_client, ping_redis
from services.api.src.routes.auth import router as auth_router
from services.api.src.routes.problems import router as problems_router
from services.api.src.routes.submissions import router as submissions_router
from services.api.src.routes.system import router as system_router

logger = logging.getLogger("forgerun.api.http")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_api_settings()
    configure_logging(settings.log_level)
    async with AsyncSessionLocal() as session:
        await seed_initial_data(session)
    yield
    await close_redis_client()


def _route_label(request: Request) -> str:
    route = request.scope.get("route")
    if route is not None and hasattr(route, "path"):
        route_path = str(route.path)
        url_path = request.url.path.rstrip("/") or "/"
        # FastAPI 0.16x _IncludedRouter stores the unprefixed route.path; recover mount prefix.
        route_segs = [s for s in route_path.split("/") if s]
        url_segs = [s for s in url_path.split("/") if s]
        if len(url_segs) > len(route_segs):
            prefix = "/" + "/".join(url_segs[: len(url_segs) - len(route_segs)])
            return f"{prefix}{route_path}"
        return route_path
    return "unmatched"


def create_app() -> FastAPI:
    settings = get_api_settings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title="ForgeRun API",
        version="1.0.0",
        description="Distributed Code Execution and Judging Control Plane",
        lifespan=lifespan,
    )

    register_exception_handlers(application)

    # Telemetry middleware runs inside CORS so responses always carry trace/correlation headers
    @application.middleware("http")
    async def telemetry_middleware(request: Request, call_next):
        trace_id, span_id, out_traceparent = parse_or_create_traceparent(
            request.headers.get("traceparent")
        )
        raw_corr = request.headers.get("x-correlation-id")
        corr_id = raw_corr.strip()[:64] if raw_corr and raw_corr.strip() else str(uuid4())

        tok_trace = trace_id_var.set(trace_id)
        tok_span = span_id_var.set(span_id)
        tok_corr = correlation_id_var.set(corr_id)
        tok_sub = submission_id_var.set("")
        tok_att = attempt_id_var.set("")

        http_active_requests.inc()
        start = time.perf_counter()
        status_code = 500
        try:
            response: Response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Correlation-Id"] = corr_id
            response.headers["traceparent"] = out_traceparent
            return response
        finally:
            duration = time.perf_counter() - start
            route_tmpl = _route_label(request)
            http_active_requests.dec()
            http_requests_total.inc(
                method=request.method,
                route=route_tmpl,
                status=str(status_code),
            )
            http_request_duration_seconds.observe(
                duration,
                method=request.method,
                route=route_tmpl,
            )
            logger.info(
                "HTTP request completed",
                extra={
                    "event": "http.request",
                    "method": request.method,
                    "route": route_tmpl,
                    "status_code": status_code,
                    "duration_ms": round(duration * 1000, 2),
                },
            )
            trace_id_var.reset(tok_trace)
            span_id_var.reset(tok_span)
            correlation_id_var.reset(tok_corr)
            submission_id_var.reset(tok_sub)
            attempt_id_var.reset(tok_att)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Correlation-Id",
            "traceparent",
        ],
        expose_headers=[
            "X-Correlation-Id",
            "traceparent",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "Retry-After",
        ],
    )

    application.include_router(auth_router, prefix="/api/v1")
    application.include_router(problems_router, prefix="/api/v1")
    application.include_router(submissions_router, prefix="/api/v1")
    application.include_router(system_router, prefix="/api/v1")

    @application.get("/healthz")
    async def health_check():
        return {"status": "ok", "service": "forgerun-api"}

    @application.get("/readyz")
    async def readiness_check():
        db_ok = False
        try:
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))
            db_ok = True
        except Exception as exc:
            logger.error(
                "Database readiness check failed",
                extra={"event": "readyz.db_failed", "error_type": type(exc).__name__},
            )

        redis_ok = await ping_redis()
        payload = {
            "status": "ready" if db_ok else "not_ready",
            "service": "forgerun-api",
            "checks": {
                "database": "ok" if db_ok else "error",
                "redis": "ok" if redis_ok else "degraded",
            },
        }
        code = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=code, content=payload)

    @application.get("/metrics")
    async def metrics():
        return PlainTextResponse(content=render_metrics(), media_type=CONTENT_TYPE_LATEST)

    return application


app = create_app()
