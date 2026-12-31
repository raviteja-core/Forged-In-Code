import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.api.src.logging_utils import get_correlation_id

logger = logging.getLogger("forgerun.api.errors")


class AppError(Exception):
    """Structured domain/API exception rendered using the canonical error envelope."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers


def error_envelope(code: str, message: str, correlation_id: str | None = None) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": correlation_id or get_correlation_id(),
        }
    }


def _map_http_status_to_code(status_code: int) -> str:
    if status_code == status.HTTP_401_UNAUTHORIZED:
        return "AUTH_UNAUTHORIZED"
    if status_code == status.HTTP_403_FORBIDDEN:
        return "AUTH_FORBIDDEN"
    if status_code == status.HTTP_404_NOT_FOUND:
        return "NOT_FOUND_RESOURCE"
    if status_code == status.HTTP_409_CONFLICT:
        return "CONFLICT_STATE"
    if status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        return "RATE_LIMIT_EXCEEDED"
    if status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_422_UNPROCESSABLE_CONTENT):
        return "VALIDATION_ERROR"
    if status_code in (status.HTTP_502_BAD_GATEWAY, status.HTTP_503_SERVICE_UNAVAILABLE):
        return "DEPENDENCY_UNAVAILABLE"
    if 400 <= status_code < 500:
        return "VALIDATION_REQUEST_ERROR"
    return "INTERNAL_SERVER_ERROR"


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(exc.code, exc.message),
            headers=exc.headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _map_http_status_to_code(exc.status_code)
        message = str(exc.detail) if exc.detail else "Request failed"
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(code, message),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        parts: list[str] = []
        for err in exc.errors()[:5]:
            loc = ".".join(str(p) for p in err.get("loc", []) if p != "body")
            msg = str(err.get("msg", "Invalid value"))
            parts.append(f"{loc}: {msg}" if loc else msg)
        summary = "; ".join(parts) if parts else "Invalid request payload"
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=error_envelope("VALIDATION_ERROR", summary),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Unhandled API exception",
            extra={
                "event": "http.unhandled_exception",
                "error_type": type(exc).__name__,
                "path": request.url.path,
            },
            exc_info=False,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=error_envelope(
                "INTERNAL_SERVER_ERROR",
                "An unexpected internal error occurred",
            ),
        )
