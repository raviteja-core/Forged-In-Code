import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.src.auth import (
    create_access_token,
    generate_refresh_token,
    get_current_user,
    hash_password_async,
    hash_refresh_token,
    verify_dummy_password_async,
    verify_password_async,
)
from services.api.src.config import get_api_settings
from services.api.src.db.models import RefreshToken, User
from services.api.src.db.session import get_async_db
from services.api.src.errors import AppError
from services.api.src.metrics import auth_events_total
from services.api.src.rate_limit import enforce_ip_rate_limit
from services.api.src.schemas.auth import (
    AuthTokenResponse,
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    UserInfo,
)

logger = logging.getLogger("forgerun.api.auth")

router = APIRouter(tags=["auth"])


def _user_info(user: User) -> UserInfo:
    return UserInfo(
        id=user.id,
        email=user.email,
        role=user.role,
        created_at=user.created_at,
    )


async def _issue_token_pair(
    db: AsyncSession,
    user: User,
    *,
    family_id=None,
) -> AuthTokenResponse:
    settings = get_api_settings()
    access_token, expires_in = create_access_token(user.id, user.role)
    raw_refresh, token_hash = generate_refresh_token()
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.jwt_refresh_token_expire_days)

    refresh_row = RefreshToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=token_hash,
        family_id=family_id or uuid4(),
        expires_at=expires_at,
    )
    db.add(refresh_row)
    await db.commit()

    return AuthTokenResponse(
        access_token=access_token,
        refresh_token=raw_refresh,
        token_type="bearer",
        expires_in=expires_in,
        user=_user_info(user),
    )


@router.post(
    "/auth/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    settings = get_api_settings()
    await enforce_ip_rate_limit(
        request,
        response,
        bucket="auth",
        limit=settings.rate_limit_auth_ip_max,
        window_sec=settings.rate_limit_auth_ip_window_sec,
    )

    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none():
        auth_events_total.inc(event="register", outcome="conflict")
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT_EMAIL_EXISTS",
            message="An account with this email already exists",
        )

    user = User(
        id=uuid4(),
        email=payload.email,
        password_hash=await hash_password_async(payload.password),
        role="user",
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        auth_events_total.inc(event="register", outcome="conflict")
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT_EMAIL_EXISTS",
            message="An account with this email already exists",
        ) from exc

    tokens = await _issue_token_pair(db, user)
    auth_events_total.inc(event="register", outcome="success")
    logger.info("User registered", extra={"event": "auth.register", "user_id": str(user.id)})
    return tokens


@router.post("/auth/login", response_model=AuthTokenResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    settings = get_api_settings()
    await enforce_ip_rate_limit(
        request,
        response,
        bucket="auth",
        limit=settings.rate_limit_auth_ip_max,
        window_sec=settings.rate_limit_auth_ip_window_sec,
    )

    res = await db.execute(select(User).where(User.email == payload.email))
    user = res.scalar_one_or_none()
    if not user:
        await verify_dummy_password_async(payload.password)
        auth_events_total.inc(event="login", outcome="invalid_credentials")
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="AUTH_INVALID_CREDENTIALS",
            message="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not await verify_password_async(payload.password, user.password_hash):
        auth_events_total.inc(event="login", outcome="invalid_credentials")
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="AUTH_INVALID_CREDENTIALS",
            message="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    tokens = await _issue_token_pair(db, user)
    auth_events_total.inc(event="login", outcome="success")
    logger.info("User logged in", extra={"event": "auth.login", "user_id": str(user.id)})
    return tokens


@router.post("/auth/refresh", response_model=AuthTokenResponse)
async def refresh_tokens(
    payload: RefreshRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    settings = get_api_settings()
    await enforce_ip_rate_limit(
        request,
        response,
        bucket="auth",
        limit=settings.rate_limit_auth_ip_max,
        window_sec=settings.rate_limit_auth_ip_window_sec,
    )

    token_hash = hash_refresh_token(payload.refresh_token)
    res = await db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
    )
    stored = res.scalar_one_or_none()
    if not stored:
        auth_events_total.inc(event="refresh", outcome="not_found")
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="AUTH_INVALID_REFRESH_TOKEN",
            message="Invalid refresh token",
        )

    now = datetime.now(timezone.utc)
    if stored.revoked_at is not None:
        # Replay detected: revoke the entire token family immediately.
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.family_id == stored.family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        await db.commit()
        auth_events_total.inc(event="refresh_replay", outcome="revoked_family")
        logger.warning(
            "Refresh token replay detected; revoked token family",
            extra={
                "event": "auth.refresh_replay_detected",
                "user_id": str(stored.user_id),
                "family_id": str(stored.family_id),
            },
        )
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="AUTH_TOKEN_REUSED",
            message="Refresh token has already been used; session family revoked",
        )

    if stored.expires_at <= now:
        stored.revoked_at = now
        await db.commit()
        auth_events_total.inc(event="refresh", outcome="expired")
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="AUTH_REFRESH_EXPIRED",
            message="Refresh token has expired",
        )

    user_res = await db.execute(select(User).where(User.id == stored.user_id))
    user = user_res.scalar_one_or_none()
    if not user:
        stored.revoked_at = now
        await db.commit()
        auth_events_total.inc(event="refresh", outcome="user_not_found")
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="AUTH_USER_NOT_FOUND",
            message="Account no longer exists",
        )

    stored.revoked_at = now
    tokens = await _issue_token_pair(db, user, family_id=stored.family_id)
    auth_events_total.inc(event="refresh", outcome="success")
    return tokens


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    payload: LogoutRequest,
    db: AsyncSession = Depends(get_async_db),
):
    token_hash = hash_refresh_token(payload.refresh_token)
    now = datetime.now(timezone.utc)
    await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.token_hash == token_hash,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    await db.commit()
    auth_events_total.inc(event="logout", outcome="success")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=UserInfo)
async def get_me(current_user: User = Depends(get_current_user)):
    return _user_info(current_user)
