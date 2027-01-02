"""Centralized, typed runtime configuration for the RelayGrid API, worker, and database."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from dotenv import load_dotenv
from sqlalchemy.engine import URL, make_url

from app.delivery.network_policy import AllowlistEntry, NetworkPolicyError

VALID_LOG_LEVELS = frozenset({"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"})
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})
METRICS_ACCESS_VALUES = frozenset({"public", "api_key", "disabled"})


class SettingsError(ValueError):
    """Raised when required configuration is missing or a setting fails validation."""


def _redact_database_url(url: str) -> str:
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        return "***"

@dataclass(frozen=True)
class DatabaseSettings:
    """Database connection and SQLAlchemy pool settings."""

    url: str
    pool_size: int = 5
    max_overflow: int = 10
    pool_recycle_seconds: int = 1800

    def __repr__(self) -> str:
        safe_url = _redact_database_url(self.url)
        return (
            f"DatabaseSettings(url={safe_url!r}, pool_size={self.pool_size!r}, "
            f"max_overflow={self.max_overflow!r}, "
            f"pool_recycle_seconds={self.pool_recycle_seconds!r})"
        )

def test_cors_origins_accepts_valid_and_normalizes_case():
    origins = (
        "HTTPS://RelayGrid-Frontend.Vercel.APP,"
        "http://localhost:3000,"
        "http://127.0.0.1:3000,"
        "http://[::1]:3000"
    )
    settings = load_settings(env=_base_env(RELAYGRID_CORS_ORIGINS=origins))
    assert settings.api.cors_origins == (
        "https://relaygrid-frontend.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://[::1]:3000",
    )


@pytest.mark.parametrize(
    "raw_origins",
    [
        "*",
        "https://app.example.com/",
        "https://app.example.com/path",
        "ftp://app.example.com",
        "https://user:pass@app.example.com",
        "https://app.example.com?x=1",
        "https://app.example.com#section",
        "not-a-url",
        "",
        " , , ",
        "http://localhost:99999",
    ],
)
def test_cors_origins_rejects_invalid_values(raw_origins):
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=_base_env(RELAYGRID_CORS_ORIGINS=raw_origins))
    message = str(exc_info.value)
    assert "RELAYGRID_CORS_ORIGINS" in message
    assert "user:pass" not in message


@dataclass(frozen=True)
class ApiSettings:
    """HTTP API receiver settings."""

    # repr=False keeps the API key out of logged or printed settings.
    api_key: str | None = field(default=None, repr=False)
    metrics_access: Literal["public", "api_key", "disabled"] = "public"
    cors_origins: tuple[str, ...] = ("http://localhost:3000", "http://127.0.0.1:3000")
    max_event_payload_bytes: int = 1_048_576


@dataclass(frozen=True)
class WorkerSettings:
    """Webhook delivery worker settings."""

    delivery_url: str = "http://127.0.0.1:8001/webhooks/test"
    allow_insecure_http_destinations: bool = False
    delivery_allowed_hosts: tuple[str, ...] = ()
    delivery_timeout_seconds: float = 10.0
    shutdown_grace_seconds: float = 20.0
    delivery_max_response_bytes: int = 65_536
    processing_lease_seconds: float = 60.0
    max_delivery_attempts: int = 5
    batch_size: int = 10
    concurrency: int = 4
    poll_interval_seconds: float = 2.0
    retry_backoff_base_seconds: float = 2.0
    retry_backoff_max_seconds: float = 300.0
    retry_after_max_seconds: float = 86_400.0
    metrics_host: str = "127.0.0.1"
    metrics_port: int = 9000
    health_host: str = "0.0.0.0"
    health_port: int = 9001
    health_max_stall_seconds: float = 35.0
    queue_metrics_refresh_seconds: float = 15.0
    event_retention_days: int = 30
    event_retention_batch_size: int = 100
    event_retention_interval_seconds: float = 60.0
    # repr=False keeps the secret out of logged or printed settings.
    delivery_signing_secret: str | None = field(default=None, repr=False)
    delivery_ca_bundle_path: str | None = None
    delivery_client_cert_path: str | None = None
    delivery_client_key_path: str | None = None
    delivery_client_key_password: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings for all RelayGrid backend services."""

    database: DatabaseSettings
    api: ApiSettings
    worker: WorkerSettings
    log_level: str = "INFO"
    metrics_enabled: bool = True


def _parse_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    raw = env.get(name)
    if raw is None:
        value = default
    else:
        stripped = raw.strip()
        if not stripped:
            raise SettingsError(f"{name} must be an integer")
        try:
            value = int(stripped)
        except ValueError:
            raise SettingsError(f"{name} must be an integer") from None

    if min_value is not None and max_value is not None and not (min_value <= value <= max_value):
        raise SettingsError(f"{name} must be between {min_value} and {max_value}")
    if min_value is not None and value < min_value:
        raise SettingsError(f"{name} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise SettingsError(f"{name} must be <= {max_value}")
    return value


def _parse_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    raw = env.get(name)
    if raw is None:
        value = default
    else:
        stripped = raw.strip()
        if not stripped:
            raise SettingsError(f"{name} must be a number")
        try:
            value = float(stripped)
        except ValueError:
            raise SettingsError(f"{name} must be a number") from None

    if not math.isfinite(value):
        raise SettingsError(f"{name} must be a finite number")
    if min_value is not None and value < min_value:
        raise SettingsError(f"{name} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise SettingsError(f"{name} must be <= {max_value}")
    return value


def parse_bool_str(raw: str | None, *, name: str, default: bool) -> bool:
    """Parse a boolean environment variable value with explicit validation."""
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise SettingsError(f"{name} must be a boolean (true/false, 1/0, yes/no, on/off)")


def parse_metrics_access(raw: str | None, *, name: str = "METRICS_ACCESS", default: str = "public") -> str:
    """Parse the /metrics exposure policy with explicit validation."""
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized not in METRICS_ACCESS_VALUES:
        raise SettingsError(f"{name} must be one of api_key, disabled, public")
    return normalized


def _parse_http_url(env: Mapping[str, str], name: str, default: str) -> str:
    raw = env.get(name)
    value = default if raw is None else raw.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SettingsError(f"{name} must be a valid http:// or https:// URL")
    return value


def _parse_non_empty_str(env: Mapping[str, str], name: str, default: str) -> str:
    raw = env.get(name)
    value = default if raw is None else raw.strip()
    if not value:
        raise SettingsError(f"{name} must not be empty")
    return value


def _parse_log_level(env: Mapping[str, str], name: str = "LOG_LEVEL", default: str = "INFO") -> str:
    raw = env.get(name)
    value = default if raw is None else raw.strip().upper()
    if value not in VALID_LOG_LEVELS:
        allowed = ", ".join(sorted(VALID_LOG_LEVELS))
        raise SettingsError(f"{name} must be one of {allowed}")
    return value


def _parse_cors_origins(
    env: Mapping[str, str],
    name: str = "RELAYGRID_CORS_ORIGINS",
    default: str = "http://localhost:3000,http://127.0.0.1:3000",
) -> tuple[str, ...]:
    raw = env.get(name)
    source = default if raw is None else raw
    origins: list[str] = []
    for item in source.split(","):
        origin = item.strip()
        if not origin:
            continue
        if origin == "*":
            raise SettingsError(f"{name} must not contain wildcard '*' origin")
        parsed = urlsplit(origin)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            raise SettingsError(f"{name} contains an invalid origin: {origin!r}")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise SettingsError(f"{name} origin must not contain credentials")
        if parsed.path:
            raise SettingsError(
                f"{name} origin must not include a path or trailing slash: {origin!r}"
            )
        if parsed.query or parsed.fragment or "?" in origin or "#" in origin:
            raise SettingsError(
                f"{name} origin must not include query parameters or fragments: {origin!r}"
            )
        try:
            port = parsed.port
        except ValueError:
            raise SettingsError(f"{name} contains an invalid port: {origin!r}") from None
        hostname = parsed.hostname.lower()
        host = f"[{hostname}]" if ":" in hostname else hostname
        netloc = f"{host}:{port}" if port is not None else host
        origins.append(f"{scheme}://{netloc}")
    if not origins:
        raise SettingsError(f"{name} must contain at least one valid origin")
    return tuple(origins)


def _parse_allowed_hosts(
    env: Mapping[str, str],
    name: str = "DELIVERY_ALLOWED_HOSTS",
) -> tuple[str, ...]:
    raw = env.get(name)
    if raw is None:
        return ()
    entries: list[str] = []
    for item in raw.split(","):
        cleaned = item.strip()
        if not cleaned:
            continue
        try:
            AllowlistEntry.parse(cleaned)
        except NetworkPolicyError as exc:
            raise SettingsError(f"{name} contains an invalid entry: {exc}") from None
        entries.append(cleaned.lower())
    return tuple(entries)


def normalize_database_url(url: str) -> str:
    """Normalize PaaS postgres:// and postgresql:// URLs to use psycopg v3."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _parse_database_settings(env: Mapping[str, str]) -> DatabaseSettings:
    raw_url = (env.get("DATABASE_URL") or "").strip()
    if "DATABASE_PORT" in env:
        port = _parse_int(env, "DATABASE_PORT", 5432, min_value=1, max_value=65535)
    else:
        port = 5432

    if raw_url:
        url = normalize_database_url(raw_url)
    else:
        host = (env.get("DATABASE_HOST") or "").strip()
        password = env.get("DATABASE_PASSWORD")
        if not host or not password:
            raise SettingsError(
                "DATABASE_URL or both DATABASE_HOST and DATABASE_PASSWORD must be configured"
            )
        user = _parse_non_empty_str(env, "DATABASE_USER", "relaygrid")
        database_name = _parse_non_empty_str(env, "DATABASE_NAME", "relaygrid")
        url = URL.create(
            drivername="postgresql+psycopg",
            username=user,
            password=password,
            host=host,
            port=port,
            database=database_name,
        ).render_as_string(hide_password=False)

    return DatabaseSettings(
        url=url,
        pool_size=_parse_int(env, "DB_POOL_SIZE", 5, min_value=1),
        max_overflow=_parse_int(env, "DB_MAX_OVERFLOW", 10, min_value=0),
        pool_recycle_seconds=_parse_int(env, "DB_POOL_RECYCLE_SECONDS", 1800, min_value=0),
    )


def _parse_api_settings(env: Mapping[str, str]) -> ApiSettings:
    raw_key = env.get("RELAYGRID_API_KEY")
    api_key = raw_key if raw_key else None
    metrics_access = parse_metrics_access(env.get("METRICS_ACCESS"))
    if metrics_access == "api_key" and not (api_key and api_key.strip()):
        raise SettingsError("METRICS_ACCESS=api_key requires RELAYGRID_API_KEY to be configured")
    return ApiSettings(
        api_key=api_key,
        metrics_access=metrics_access,
        cors_origins=_parse_cors_origins(env),
        max_event_payload_bytes=_parse_int(env, "MAX_EVENT_PAYLOAD_BYTES", 1_048_576, min_value=1024),
    )


def _parse_optional_path(env: Mapping[str, str], name: str) -> str | None:
    raw = env.get(name)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def _parse_worker_settings(env: Mapping[str, str]) -> WorkerSettings:
    delivery_timeout = _parse_float(env, "DELIVERY_TIMEOUT_SECONDS", 10.0, min_value=0.1)

    poll_interval = _parse_float(env, "WORKER_POLL_INTERVAL", 2.0, min_value=0.1)
    health_port = _parse_int(env, "WORKER_HEALTH_PORT", 9001, min_value=1, max_value=65535)
    metrics_port = _parse_int(env, "WORKER_METRICS_PORT", 9000, min_value=0, max_value=65535)
    metrics_enabled = parse_bool_str(
        env.get("METRICS_ENABLED"), name="METRICS_ENABLED", default=True
    )
    if metrics_enabled and health_port > 0 and health_port == metrics_port:
        raise SettingsError("WORKER_HEALTH_PORT must differ from WORKER_METRICS_PORT")
    health_min_stall = delivery_timeout + poll_interval

    shutdown_grace = _parse_float(
        env, "WORKER_SHUTDOWN_GRACE_SECONDS", 20.0, min_value=delivery_timeout
    )

    min_lease = delivery_timeout + 1.0
    processing_lease = _parse_float(env, "PROCESSING_LEASE_SECONDS", 60.0, min_value=min_lease)

    retry_base = _parse_float(env, "RETRY_BACKOFF_BASE_SECONDS", 2.0, min_value=0.1)
    retry_max = _parse_float(env, "RETRY_BACKOFF_MAX_SECONDS", 300.0, min_value=retry_base)

    # Blank means unsigned (Compose passes an empty string for unset variables).
    # A non-blank secret is used exactly as given, so it matches the receiver's copy.
    signing_secret = env.get("DELIVERY_SIGNING_SECRET") or ""

    ca_bundle_path = _parse_optional_path(env, "DELIVERY_CA_BUNDLE_PATH")
    client_cert_path = _parse_optional_path(env, "DELIVERY_CLIENT_CERT_PATH")
    client_key_path = _parse_optional_path(env, "DELIVERY_CLIENT_KEY_PATH")
    raw_key_password = env.get("DELIVERY_CLIENT_KEY_PASSWORD") or ""
    client_key_password = raw_key_password if raw_key_password.strip() else None

    if bool(client_cert_path) != bool(client_key_path):
        raise SettingsError(
            "DELIVERY_CLIENT_CERT_PATH and DELIVERY_CLIENT_KEY_PATH "
            "must both be set together"
        )
    if client_key_password is not None and not (client_cert_path and client_key_path):
        raise SettingsError(
            "DELIVERY_CLIENT_KEY_PASSWORD requires both "
            "DELIVERY_CLIENT_CERT_PATH and DELIVERY_CLIENT_KEY_PATH"
        )

    return WorkerSettings(
        delivery_signing_secret=signing_secret if signing_secret.strip() else None,
        delivery_ca_bundle_path=ca_bundle_path,
        delivery_client_cert_path=client_cert_path,
        delivery_client_key_path=client_key_path,
        delivery_client_key_password=client_key_password,
        delivery_url=_parse_http_url(env, "DELIVERY_URL", "http://127.0.0.1:8001/webhooks/test"),
        allow_insecure_http_destinations=parse_bool_str(
            env.get("ALLOW_INSECURE_HTTP_DESTINATIONS"),
            name="ALLOW_INSECURE_HTTP_DESTINATIONS",
            default=False,
        ),
        delivery_allowed_hosts=_parse_allowed_hosts(env),
        delivery_timeout_seconds=delivery_timeout,
        shutdown_grace_seconds=shutdown_grace,
        delivery_max_response_bytes=_parse_int(env, "DELIVERY_MAX_RESPONSE_BYTES", 65_536, min_value=0),
        processing_lease_seconds=processing_lease,
        max_delivery_attempts=_parse_int(env, "MAX_DELIVERY_ATTEMPTS", 5, min_value=1),
        batch_size=_parse_int(env, "WORKER_BATCH_SIZE", 10, min_value=1),
        concurrency=_parse_int(env, "WORKER_CONCURRENCY", 4, min_value=1),
        poll_interval_seconds=poll_interval,
        retry_backoff_base_seconds=retry_base,
        retry_backoff_max_seconds=retry_max,
        retry_after_max_seconds=_parse_float(
            env, "RETRY_AFTER_MAX_SECONDS", 86_400.0, min_value=0.0
        ),
        metrics_host=_parse_non_empty_str(env, "WORKER_METRICS_HOST", "127.0.0.1"),
        metrics_port=metrics_port,
        health_host=_parse_non_empty_str(env, "WORKER_HEALTH_HOST", "0.0.0.0"),
        health_port=health_port,
        health_max_stall_seconds=_parse_float(
            env,
            "WORKER_HEALTH_MAX_STALL_SECONDS",
            max(35.0, health_min_stall),
            min_value=health_min_stall,
        ),
        queue_metrics_refresh_seconds=_parse_float(
            env, "QUEUE_METRICS_REFRESH_SECONDS", 15.0, min_value=0.1
        ),
        event_retention_days=_parse_int(
            env, "EVENT_RETENTION_DAYS", 30, min_value=0, max_value=36500
        ),
        event_retention_batch_size=_parse_int(
            env, "EVENT_RETENTION_BATCH_SIZE", 100, min_value=1, max_value=10_000
        ),
        event_retention_interval_seconds=_parse_float(
            env, "EVENT_RETENTION_INTERVAL_SECONDS", 60.0, min_value=1.0
        ),
    )


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    load_env_file: bool | None = None,
) -> Settings:
    """Load and validate all RelayGrid runtime settings from the environment."""
    if env is None:
        if load_env_file is not False:
            load_dotenv()
        source: Mapping[str, str] = os.environ
    else:
        if load_env_file is True:
            load_dotenv()
        source = env

    return Settings(
        database=_parse_database_settings(source),
        api=_parse_api_settings(source),
        worker=_parse_worker_settings(source),
        log_level=_parse_log_level(source),
        metrics_enabled=parse_bool_str(source.get("METRICS_ENABLED"), name="METRICS_ENABLED", default=True),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached, validated runtime settings."""
    return load_settings()
