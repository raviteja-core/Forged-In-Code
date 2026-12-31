import asyncio
import hashlib
import logging
import math
import time
import weakref
from dataclasses import dataclass
from uuid import UUID, uuid4

import redis.asyncio as aioredis
from fastapi import Request, Response, status

from services.api.src.config import get_api_settings
from services.api.src.errors import AppError
from services.api.src.metrics import rate_limit_rejected_total, redis_errors_total

logger = logging.getLogger("forgerun.api.rate_limit")

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after_ms = window_ms
    if oldest and #oldest >= 2 then
        retry_after_ms = math.max(1000, math.floor(tonumber(oldest[2]) + window_ms - now_ms))
    end
    return {0, 0, retry_after_ms}
end

redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
local remaining = math.max(0, limit - count - 1)
return {1, remaining, window_ms}
"""

# Cache Redis clients per running event loop so function-scoped pytest loops stay isolated.
_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aioredis.Redis] = (
    weakref.WeakKeyDictionary()
)


def get_redis_client() -> aioredis.Redis:
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None:
        settings = get_api_settings()
        client = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
        _clients[loop] = client
    return client


async def close_redis_client() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    client = _clients.pop(loop, None)
    if client is not None:
        await client.aclose()


async def ping_redis() -> bool:
    try:
        client = get_redis_client()
        return bool(await client.ping())
    except Exception as exc:
        redis_errors_total.inc(operation="ping")
        logger.warning(
            "Redis ping failed",
            extra={"event": "redis.ping_failed", "error_type": type(exc).__name__},
        )
        return False


def hash_client_ip(request: Request) -> str:
    settings = get_api_settings()
    raw_ip = request.client.host if request.client and request.client.host else "unknown"
    if settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
            if hops:
                idx = len(hops) - settings.trusted_proxy_count
                raw_ip = hops[idx] if idx >= 0 else hops[0]
    return hashlib.sha256(raw_ip.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_sec: int


async def check_rate_limit(
    *,
    key: str,
    scope: str,
    limit: int,
    window_sec: int,
) -> RateLimitDecision:
    settings = get_api_settings()
    now_ms = int(time.time() * 1000)
    window_ms = window_sec * 1000
    member = f"{now_ms}-{uuid4().hex}"

    try:
        client = get_redis_client()
        result = await client.eval(
            _SLIDING_WINDOW_LUA,
            1,
            key,
            str(now_ms),
            str(window_ms),
            str(limit),
            member,
        )
        allowed = int(result[0]) == 1
        remaining = int(result[1])
        retry_after_ms = int(result[2])
        retry_after_sec = max(1, math.ceil(retry_after_ms / 1000))
        return RateLimitDecision(
            allowed=allowed,
            limit=limit,
            remaining=remaining,
            retry_after_sec=retry_after_sec,
        )
    except Exception as exc:
        redis_errors_total.inc(operation="rate_limit")
        logger.warning(
            "Redis rate limiter unavailable",
            extra={
                "event": "rate_limit.redis_error",
                "scope": scope,
                "fail_closed": settings.rate_limit_fail_closed,
                "error_type": type(exc).__name__,
            },
        )
        if settings.rate_limit_fail_closed:
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="DEPENDENCY_REDIS_UNAVAILABLE",
                message="Rate limiting service is temporarily unavailable",
            ) from exc
        return RateLimitDecision(
            allowed=True,
            limit=limit,
            remaining=limit,
            retry_after_sec=0,
        )


def _enforce_decision(decision: RateLimitDecision, scope: str, response: Response) -> None:
    response.headers["X-RateLimit-Limit"] = str(decision.limit)
    response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
    if not decision.allowed:
        rate_limit_rejected_total.inc(scope=scope)
        raise AppError(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="RATE_LIMIT_EXCEEDED",
            message=f"Rate limit exceeded for scope '{scope}'",
            headers={
                "Retry-After": str(decision.retry_after_sec),
                "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0",
            },
        )


async def enforce_ip_rate_limit(
    request: Request,
    response: Response,
    *,
    bucket: str = "general",
    limit: int | None = None,
    window_sec: int | None = None,
) -> None:
    settings = get_api_settings()
    ip_hash = hash_client_ip(request)
    effective_limit = limit if limit is not None else settings.rate_limit_ip_max
    effective_window = window_sec if window_sec is not None else settings.rate_limit_ip_window_sec
    key = f"rate:ip:{bucket}:{ip_hash}" if bucket != "general" else f"rate:ip:{ip_hash}"
    decision = await check_rate_limit(
        key=key,
        scope="ip",
        limit=effective_limit,
        window_sec=effective_window,
    )
    _enforce_decision(decision, "ip", response)


async def enforce_submission_rate_limits(
    request: Request,
    response: Response,
    user_id: UUID,
) -> None:
    settings = get_api_settings()
    ip_hash = hash_client_ip(request)

    ip_decision = await check_rate_limit(
        key=f"rate:ip:{ip_hash}",
        scope="ip",
        limit=settings.rate_limit_ip_max,
        window_sec=settings.rate_limit_ip_window_sec,
    )
    _enforce_decision(ip_decision, "ip", response)

    user_decision = await check_rate_limit(
        key=f"rate:user:{user_id}",
        scope="user",
        limit=settings.rate_limit_user_max,
        window_sec=settings.rate_limit_user_window_sec,
    )
    _enforce_decision(user_decision, "user", response)
