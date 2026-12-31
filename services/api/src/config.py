import hashlib
import logging
import os
import secrets
from dataclasses import dataclass

from forgerun_contracts.config import get_settings as get_contract_settings

logger = logging.getLogger("forgerun.api.config")

_DEFAULT_DEV_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"
_DEV_FALLBACK_SECRET: str | None = None

ALLOWED_JWT_ALGORITHMS = frozenset({"HS256", "HS384", "HS512"})
_KNOWN_PLACEHOLDER_SECRETS = frozenset(
    {
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "changeme",
        "secret",
        "development-secret",
        "replace-me-with-a-real-secret-key",
    }
)


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _parse_origins(raw: str | None, *, is_production: bool) -> list[str]:
    text = raw if raw is not None else _DEFAULT_DEV_ORIGINS
    origins = [origin.strip().rstrip("/") for origin in text.split(",") if origin.strip()]
    if "*" in origins:
        if is_production:
            raise ValueError(
                "CORS_ALLOW_ORIGINS must not contain '*' when allow_credentials=True in production"
            )
        logger.warning(
            "Removing wildcard '*' from CORS_ALLOW_ORIGINS because allow_credentials=True"
        )
        origins = [o for o in origins if o != "*"]
    if not origins:
        origins = [o.strip() for o in _DEFAULT_DEV_ORIGINS.split(",")]
    return origins


def _validate_jwt_algorithm(raw_alg: str) -> str:
    alg = raw_alg.strip().upper()
    if alg not in ALLOWED_JWT_ALGORITHMS:
        raise ValueError(
            f"Unsupported JWT_ALGORITHM '{raw_alg}'. Allowed: {sorted(ALLOWED_JWT_ALGORITHMS)}"
        )
    return alg


def _is_placeholder_secret(secret: str) -> bool:
    lowered = secret.strip().lower()
    if lowered in _KNOWN_PLACEHOLDER_SECRETS:
        return True
    if lowered.startswith("0123456789abcdef"):
        return True
    if len(set(lowered)) < 8:
        return True
    for marker in ("changeme", "placeholder", "example-secret", "your-secret"):
        if marker in lowered:
            return True
    return False


def _validate_production_secret(secret: str, var_name: str) -> str:
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError(f"{var_name} must be at least 32 bytes in production")
    if _is_placeholder_secret(secret):
        raise RuntimeError(f"{var_name} must not be a placeholder/sample secret in production")
    return secret


def _resolve_jwt_secret(*, is_production: bool) -> str:
    global _DEV_FALLBACK_SECRET

    env_key = os.getenv("JWT_SECRET_KEY")
    if env_key:
        if is_production:
            return _validate_production_secret(env_key, "JWT_SECRET_KEY")
        if len(env_key.encode("utf-8")) < 32:
            logger.warning("JWT_SECRET_KEY is shorter than 32 bytes (dev mode only)")
        return env_key

    contract_secret = os.getenv("JWT_SECRET")
    if contract_secret:
        if is_production:
            return _validate_production_secret(contract_secret, "JWT_SECRET")
        return contract_secret

    if is_production:
        raise RuntimeError(
            "JWT_SECRET_KEY environment variable is required in production (>=32 bytes)"
        )

    if _DEV_FALLBACK_SECRET is None:
        seed = os.getenv("FORGERUN_DEV_JWT_SEED")
        if seed:
            _DEV_FALLBACK_SECRET = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        else:
            contract_settings = get_contract_settings()
            _DEV_FALLBACK_SECRET = contract_settings.JWT_SECRET or secrets.token_hex(32)
        logger.warning(
            "JWT_SECRET_KEY is not set; using development-only signing secret. "
            "Set JWT_SECRET_KEY in production."
        )
    return _DEV_FALLBACK_SECRET


@dataclass(frozen=True)
class ApiSettings:
    environment: str
    is_production: bool
    jwt_secret_key: str
    jwt_algorithm: str
    jwt_access_token_expire_minutes: int
    jwt_refresh_token_expire_days: int
    jwt_issuer: str
    jwt_audience: str
    cors_allow_origins: list[str]
    redis_url: str
    rate_limit_user_max: int
    rate_limit_user_window_sec: int
    rate_limit_ip_max: int
    rate_limit_ip_window_sec: int
    rate_limit_auth_ip_max: int
    rate_limit_auth_ip_window_sec: int
    rate_limit_fail_closed: bool
    trust_proxy_headers: bool
    trusted_proxy_count: int
    max_source_code_bytes: int
    log_level: str
    demo_password: str | None


def get_api_settings() -> ApiSettings:
    contract_settings = get_contract_settings()
    environment = os.getenv("ENVIRONMENT", "development").strip().lower()
    is_production = environment in ("production", "prod")

    raw_alg = os.getenv("JWT_ALGORITHM", contract_settings.JWT_ALGORITHM)
    jwt_algorithm = _validate_jwt_algorithm(raw_alg)

    demo_password: str | None = os.getenv("FORGERUN_DEMO_PASSWORD")
    if not demo_password and not is_production:
        demo_password = "forgerun-demo-123"

    trusted_proxy_count = max(1, int(os.getenv("TRUSTED_PROXY_COUNT", "1")))

    return ApiSettings(
        environment=environment,
        is_production=is_production,
        jwt_secret_key=_resolve_jwt_secret(is_production=is_production),
        jwt_algorithm=jwt_algorithm,
        jwt_access_token_expire_minutes=int(os.getenv("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "15")),
        jwt_refresh_token_expire_days=int(os.getenv("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "7")),
        jwt_issuer=os.getenv("JWT_ISSUER", contract_settings.JWT_ISSUER),
        jwt_audience=os.getenv("JWT_AUDIENCE", contract_settings.JWT_AUDIENCE),
        cors_allow_origins=_parse_origins(
            os.getenv("CORS_ALLOW_ORIGINS"), is_production=is_production
        ),
        redis_url=os.getenv("REDIS_URL", contract_settings.REDIS_URL),
        rate_limit_user_max=int(os.getenv("RATE_LIMIT_USER_MAX", "30")),
        rate_limit_user_window_sec=int(os.getenv("RATE_LIMIT_USER_WINDOW_SEC", "60")),
        rate_limit_ip_max=int(os.getenv("RATE_LIMIT_IP_MAX", "60")),
        rate_limit_ip_window_sec=int(os.getenv("RATE_LIMIT_IP_WINDOW_SEC", "60")),
        rate_limit_auth_ip_max=int(os.getenv("RATE_LIMIT_AUTH_IP_MAX", "20")),
        rate_limit_auth_ip_window_sec=int(os.getenv("RATE_LIMIT_AUTH_IP_WINDOW_SEC", "60")),
        rate_limit_fail_closed=_parse_bool(
            os.getenv("RATE_LIMIT_FAIL_CLOSED"), default=is_production
        ),
        trust_proxy_headers=_parse_bool(os.getenv("TRUST_PROXY_HEADERS"), default=False),
        trusted_proxy_count=trusted_proxy_count,
        max_source_code_bytes=int(os.getenv("MAX_SOURCE_CODE_BYTES", "65536")),
        log_level=os.getenv("LOG_LEVEL", contract_settings.LOG_LEVEL).upper(),
        demo_password=demo_password,
    )
