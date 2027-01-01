from pathlib import Path

import pytest

from app.settings import SettingsError, load_settings


def _base_env(**overrides: str) -> dict[str, str]:
    env = {"DATABASE_URL": "sqlite://"}
    env.update(overrides)
    return env


def test_defaults_with_database_url():
    settings = load_settings(env=_base_env())

    assert settings.database.url == "sqlite://"
    assert settings.database.pool_size == 5
    assert settings.database.max_overflow == 10
    assert settings.database.pool_recycle_seconds == 1800
    assert settings.database.connect_timeout_seconds == 5
    assert settings.database.statement_timeout_ms == 30_000
    assert settings.database.lock_timeout_ms == 5_000
    assert settings.database.idle_in_transaction_timeout_ms == 30_000

    assert settings.api.api_key is None
    assert settings.api.cors_origins == ("http://localhost:3000", "http://127.0.0.1:3000")
    assert settings.api.max_event_payload_bytes == 1_048_576

    assert settings.worker.delivery_url == "http://127.0.0.1:8001/webhooks/test"
    assert settings.worker.allow_insecure_http_destinations is False
    assert settings.worker.delivery_allowed_hosts == ()
    assert settings.worker.delivery_timeout_seconds == 10.0
    assert settings.worker.shutdown_grace_seconds == 20.0
    assert settings.worker.delivery_max_response_bytes == 65_536
    assert settings.worker.processing_lease_seconds == 60.0
    assert settings.worker.max_delivery_attempts == 5
    assert settings.worker.batch_size == 10
    assert settings.worker.concurrency == 4
    assert settings.worker.poll_interval_seconds == 2.0
    assert settings.worker.retry_backoff_base_seconds == 2.0
    assert settings.worker.retry_backoff_max_seconds == 300.0
    assert settings.worker.retry_after_max_seconds == 86_400.0
    assert settings.worker.metrics_host == "127.0.0.1"
    assert settings.worker.metrics_port == 9000
    assert settings.worker.health_host == "0.0.0.0"
    assert settings.worker.health_port == 9001
    assert settings.worker.health_max_stall_seconds == 35.0
    assert settings.worker.queue_metrics_refresh_seconds == 15.0
    assert settings.worker.event_retention_days == 30
    assert settings.worker.event_retention_batch_size == 100
    assert settings.worker.event_retention_interval_seconds == 60.0

    assert settings.worker.delivery_signing_secret is None
    assert settings.worker.delivery_ca_bundle_path is None
    assert settings.worker.delivery_client_cert_path is None
    assert settings.worker.delivery_client_key_path is None
    assert settings.worker.delivery_client_key_password is None

    assert settings.log_level == "INFO"
    assert settings.metrics_enabled is True


def test_metrics_access_defaults_to_public():
    assert load_settings(env=_base_env()).api.metrics_access == "public"


def test_metrics_access_disabled_and_api_key_modes():
    assert load_settings(env=_base_env(METRICS_ACCESS="disabled")).api.metrics_access == "disabled"
    settings = load_settings(
        env=_base_env(METRICS_ACCESS="api_key", RELAYGRID_API_KEY="metrics-secret")
    )
    assert settings.api.metrics_access == "api_key"


def test_metrics_access_api_key_mode_requires_a_key():
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=_base_env(METRICS_ACCESS="api_key"))
    assert "METRICS_ACCESS" in str(exc_info.value)


def test_metrics_access_rejects_unknown_values():
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=_base_env(METRICS_ACCESS="internal"))
    assert "METRICS_ACCESS" in str(exc_info.value)


def test_env_example_preserves_valid_defaults():
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    parsed: dict[str, str] = {}
    for line in env_example.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        parsed[key.strip()] = value.strip()

    settings = load_settings(env=parsed)
    assert settings.database.url == parsed["DATABASE_URL"]
    assert settings.api.api_key is None
    assert settings.api.cors_origins == ("http://localhost:3000", "http://127.0.0.1:3000")
    assert settings.api.max_event_payload_bytes == 1_048_576
    assert settings.worker.batch_size == 10
    assert settings.worker.concurrency == 4
    assert settings.worker.max_delivery_attempts == 5
    assert settings.worker.poll_interval_seconds == 2.0
    assert settings.worker.delivery_timeout_seconds == 10.0
    assert settings.worker.shutdown_grace_seconds == 20.0
    assert settings.worker.delivery_max_response_bytes == 65_536
    assert settings.worker.processing_lease_seconds == 60.0
    assert settings.worker.retry_backoff_base_seconds == 2.0
    assert settings.worker.retry_backoff_max_seconds == 300.0
    assert settings.worker.retry_after_max_seconds == 86_400.0
    assert settings.worker.metrics_host == "127.0.0.1"
    assert settings.worker.metrics_port == 9000
    assert settings.worker.health_host == "0.0.0.0"
    assert settings.worker.health_port == 9001
    assert settings.worker.health_max_stall_seconds == 35.0
    assert settings.worker.queue_metrics_refresh_seconds == 15.0
    assert settings.worker.event_retention_days == 30
    assert settings.worker.event_retention_batch_size == 100
    assert settings.worker.event_retention_interval_seconds == 60.0
    assert settings.worker.delivery_ca_bundle_path is None
    assert settings.worker.delivery_client_cert_path is None
    assert settings.worker.delivery_client_key_path is None
    assert settings.worker.delivery_client_key_password is None
    assert settings.database.connect_timeout_seconds == 5
    assert settings.database.statement_timeout_ms == 30_000
    assert settings.database.lock_timeout_ms == 5_000
    assert settings.database.idle_in_transaction_timeout_ms == 30_000
    assert settings.metrics_enabled is True


def test_valid_overrides_and_component_database_config():
    settings = load_settings(
        env={
            "DATABASE_HOST": "db.internal",
            "DATABASE_PORT": "5433",
            "DATABASE_NAME": "relaygrid_prod",
            "DATABASE_USER": "rg_user",
            "DATABASE_PASSWORD": "super-secret-password",
            "DB_POOL_SIZE": "12",
            "DB_MAX_OVERFLOW": "0",
            "DB_POOL_RECYCLE_SECONDS": "900",
            "DB_CONNECT_TIMEOUT_SECONDS": "7",
            "DB_STATEMENT_TIMEOUT_MS": "15000",
            "DB_LOCK_TIMEOUT_MS": "2500",
            "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS": "45000",
            "RELAYGRID_API_KEY": "api-secret",
            "RELAYGRID_CORS_ORIGINS": "https://app.example, http://localhost:3000 ",
            "MAX_EVENT_PAYLOAD_BYTES": "2048",
            "DELIVERY_URL": "https://hooks.example/ingest",
            "ALLOW_INSECURE_HTTP_DESTINATIONS": "true",
            "DELIVERY_ALLOWED_HOSTS": "api:8000, 127.0.0.1:8001 ",
            "DELIVERY_TIMEOUT_SECONDS": "5.5",
            "WORKER_SHUTDOWN_GRACE_SECONDS": "12",
            "DELIVERY_MAX_RESPONSE_BYTES": "0",
            "PROCESSING_LEASE_SECONDS": "6.5",
            "MAX_DELIVERY_ATTEMPTS": "8",
            "WORKER_BATCH_SIZE": "25",
            "WORKER_CONCURRENCY": "8",
            "WORKER_POLL_INTERVAL": "0.5",
            "RETRY_BACKOFF_BASE_SECONDS": "1.5",
            "RETRY_BACKOFF_MAX_SECONDS": "1.5",
            "RETRY_AFTER_MAX_SECONDS": "3600",
            "WORKER_METRICS_HOST": "0.0.0.0",
            "WORKER_METRICS_PORT": "0",
            "WORKER_HEALTH_HOST": "127.0.0.1",
            "WORKER_HEALTH_PORT": "9100",
            "WORKER_HEALTH_MAX_STALL_SECONDS": "16",
            "QUEUE_METRICS_REFRESH_SECONDS": "30",
            "EVENT_RETENTION_DAYS": "14",
            "EVENT_RETENTION_BATCH_SIZE": "250",
            "EVENT_RETENTION_INTERVAL_SECONDS": "120",
            "LOG_LEVEL": "debug",
            "METRICS_ENABLED": "off",
        }
    )

    assert settings.database.url == "postgresql+psycopg://rg_user:super-secret-password@db.internal:5433/relaygrid_prod"
    assert settings.database.pool_size == 12
    assert settings.database.max_overflow == 0
    assert settings.database.pool_recycle_seconds == 900
    assert settings.database.connect_timeout_seconds == 7
    assert settings.database.statement_timeout_ms == 15000
    assert settings.database.lock_timeout_ms == 2500
    assert settings.database.idle_in_transaction_timeout_ms == 45000
    assert settings.api.api_key == "api-secret"
    assert settings.api.cors_origins == ("https://app.example", "http://localhost:3000")
    assert settings.api.max_event_payload_bytes == 2048
    assert settings.worker.delivery_url == "https://hooks.example/ingest"
    assert settings.worker.allow_insecure_http_destinations is True
    assert settings.worker.delivery_allowed_hosts == ("api:8000", "127.0.0.1:8001")
    assert settings.worker.delivery_timeout_seconds == 5.5
    assert settings.worker.shutdown_grace_seconds == 12.0
    assert settings.worker.delivery_max_response_bytes == 0
    assert settings.worker.processing_lease_seconds == 6.5
    assert settings.worker.max_delivery_attempts == 8
    assert settings.worker.batch_size == 25
    assert settings.worker.concurrency == 8
    assert settings.worker.poll_interval_seconds == 0.5
    assert settings.worker.retry_backoff_base_seconds == 1.5
    assert settings.worker.retry_backoff_max_seconds == 1.5
    assert settings.worker.retry_after_max_seconds == 3600.0
    assert settings.worker.metrics_host == "0.0.0.0"
    assert settings.worker.metrics_port == 0
    assert settings.worker.health_host == "127.0.0.1"
    assert settings.worker.health_port == 9100
    assert settings.worker.health_max_stall_seconds == 16.0
    assert settings.worker.queue_metrics_refresh_seconds == 30.0
    assert settings.worker.event_retention_days == 14
    assert settings.worker.event_retention_batch_size == 250
    assert settings.worker.event_retention_interval_seconds == 120.0
    assert settings.log_level == "DEBUG"
    assert settings.metrics_enabled is False


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"DATABASE_HOST": "localhost"},
        {"DATABASE_PASSWORD": "do-not-leak-password"},
        {"DATABASE_URL": "   "},
    ],
)
def test_missing_database_configuration_fails_with_setting_names_and_no_secrets(env):
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=env)
    message = str(exc_info.value)
    assert "DATABASE_URL" in message
    assert "DATABASE_HOST" in message
    assert "DATABASE_PASSWORD" in message
    assert "do-not-leak-password" not in message


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("DATABASE_PORT", "abc"),
        ("DATABASE_PORT", ""),
        ("DB_POOL_SIZE", "1.5"),
        ("DB_MAX_OVERFLOW", "none"),
        ("DB_POOL_RECYCLE_SECONDS", "ten"),
        ("DB_CONNECT_TIMEOUT_SECONDS", "five"),
        ("DB_CONNECT_TIMEOUT_SECONDS", ""),
        ("DB_STATEMENT_TIMEOUT_MS", "30s"),
        ("DB_STATEMENT_TIMEOUT_MS", "   "),
        ("DB_LOCK_TIMEOUT_MS", "2.5"),
        ("DB_LOCK_TIMEOUT_MS", ""),
        ("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "forever"),
        ("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", ""),
        ("MAX_EVENT_PAYLOAD_BYTES", "1MB"),
        ("WORKER_BATCH_SIZE", "ten"),
        ("WORKER_CONCURRENCY", ""),
        ("MAX_DELIVERY_ATTEMPTS", "five"),
        ("WORKER_POLL_INTERVAL", "fast"),
        ("WORKER_POLL_INTERVAL", "nan"),
        ("DELIVERY_TIMEOUT_SECONDS", "inf"),
        ("DELIVERY_MAX_RESPONSE_BYTES", "64kb"),
        ("PROCESSING_LEASE_SECONDS", "one-minute"),
        ("RETRY_BACKOFF_BASE_SECONDS", "two"),
        ("RETRY_BACKOFF_MAX_SECONDS", "-inf"),
        ("RETRY_AFTER_MAX_SECONDS", "later"),
        ("WORKER_METRICS_PORT", "http"),
        ("WORKER_HEALTH_PORT", "http"),
        ("WORKER_HEALTH_MAX_STALL_SECONDS", "later"),
        ("QUEUE_METRICS_REFRESH_SECONDS", "often"),
        ("EVENT_RETENTION_DAYS", "forever"),
        ("EVENT_RETENTION_BATCH_SIZE", "many"),
        ("EVENT_RETENTION_INTERVAL_SECONDS", "soon"),
    ],
)
def test_invalid_numeric_types_fail_with_setting_name(key, value):
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=_base_env(**{key: value}))
    assert key in str(exc_info.value)


@pytest.mark.parametrize(
    ("overrides", "expected_setting"),
    [
        ({"DATABASE_PORT": "0"}, "DATABASE_PORT"),
        ({"DATABASE_PORT": "65536"}, "DATABASE_PORT"),
        ({"DB_POOL_SIZE": "0"}, "DB_POOL_SIZE"),
        ({"DB_MAX_OVERFLOW": "-1"}, "DB_MAX_OVERFLOW"),
        ({"DB_POOL_RECYCLE_SECONDS": "-1"}, "DB_POOL_RECYCLE_SECONDS"),
        ({"DB_CONNECT_TIMEOUT_SECONDS": "0"}, "DB_CONNECT_TIMEOUT_SECONDS"),
        ({"DB_CONNECT_TIMEOUT_SECONDS": "-1"}, "DB_CONNECT_TIMEOUT_SECONDS"),
        ({"DB_STATEMENT_TIMEOUT_MS": "-1"}, "DB_STATEMENT_TIMEOUT_MS"),
        ({"DB_LOCK_TIMEOUT_MS": "-1"}, "DB_LOCK_TIMEOUT_MS"),
        ({"DB_IDLE_IN_TRANSACTION_TIMEOUT_MS": "-1"}, "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS"),
        ({"MAX_EVENT_PAYLOAD_BYTES": "1023"}, "MAX_EVENT_PAYLOAD_BYTES"),
        ({"WORKER_BATCH_SIZE": "0"}, "WORKER_BATCH_SIZE"),
        ({"WORKER_CONCURRENCY": "0"}, "WORKER_CONCURRENCY"),
        ({"MAX_DELIVERY_ATTEMPTS": "0"}, "MAX_DELIVERY_ATTEMPTS"),
        ({"WORKER_POLL_INTERVAL": "0.05"}, "WORKER_POLL_INTERVAL"),
        ({"DELIVERY_TIMEOUT_SECONDS": "0"}, "DELIVERY_TIMEOUT_SECONDS"),
        ({"DELIVERY_TIMEOUT_SECONDS": "10", "WORKER_SHUTDOWN_GRACE_SECONDS": "9"}, "WORKER_SHUTDOWN_GRACE_SECONDS"),
        ({"DELIVERY_MAX_RESPONSE_BYTES": "-1"}, "DELIVERY_MAX_RESPONSE_BYTES"),
        (
            {"DELIVERY_TIMEOUT_SECONDS": "10", "PROCESSING_LEASE_SECONDS": "10"},
            "PROCESSING_LEASE_SECONDS",
        ),
        ({"RETRY_BACKOFF_BASE_SECONDS": "0.05"}, "RETRY_BACKOFF_BASE_SECONDS"),
        ({"RETRY_AFTER_MAX_SECONDS": "-1"}, "RETRY_AFTER_MAX_SECONDS"),
        (
            {"RETRY_BACKOFF_BASE_SECONDS": "10", "RETRY_BACKOFF_MAX_SECONDS": "5"},
            "RETRY_BACKOFF_MAX_SECONDS",
        ),
        ({"WORKER_METRICS_PORT": "-1"}, "WORKER_METRICS_PORT"),
        ({"WORKER_METRICS_PORT": "65536"}, "WORKER_METRICS_PORT"),
        ({"WORKER_HEALTH_PORT": "0"}, "WORKER_HEALTH_PORT"),
        ({"WORKER_HEALTH_PORT": "-1"}, "WORKER_HEALTH_PORT"),
        ({"WORKER_HEALTH_PORT": "65536"}, "WORKER_HEALTH_PORT"),
        (
            {"WORKER_HEALTH_PORT": "9000", "WORKER_METRICS_PORT": "9000"},
            "WORKER_HEALTH_PORT",
        ),
        (
            {"DELIVERY_TIMEOUT_SECONDS": "10", "WORKER_POLL_INTERVAL": "2", "WORKER_HEALTH_MAX_STALL_SECONDS": "11"},
            "WORKER_HEALTH_MAX_STALL_SECONDS",
        ),
        ({"QUEUE_METRICS_REFRESH_SECONDS": "0"}, "QUEUE_METRICS_REFRESH_SECONDS"),
        ({"EVENT_RETENTION_DAYS": "-1"}, "EVENT_RETENTION_DAYS"),
        ({"EVENT_RETENTION_DAYS": "36501"}, "EVENT_RETENTION_DAYS"),
        ({"EVENT_RETENTION_BATCH_SIZE": "0"}, "EVENT_RETENTION_BATCH_SIZE"),
        ({"EVENT_RETENTION_BATCH_SIZE": "10001"}, "EVENT_RETENTION_BATCH_SIZE"),
        ({"EVENT_RETENTION_INTERVAL_SECONDS": "0.5"}, "EVENT_RETENTION_INTERVAL_SECONDS"),
    ],
)
def test_out_of_range_values_fail_instead_of_clamping(overrides, expected_setting):
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=_base_env(**overrides))
    assert expected_setting in str(exc_info.value)


def test_invalid_url_host_log_level_and_bool_fail_without_leaking_secrets():
    with pytest.raises(SettingsError) as url_err:
        load_settings(env=_base_env(DELIVERY_URL="ftp://user:secret-token@example.com/hook"))
    assert "DELIVERY_URL" in str(url_err.value)
    assert "secret-token" not in str(url_err.value)

    with pytest.raises(SettingsError) as host_err:
        load_settings(env=_base_env(WORKER_METRICS_HOST="   "))
    assert "WORKER_METRICS_HOST" in str(host_err.value)

    with pytest.raises(SettingsError) as log_err:
        load_settings(env=_base_env(LOG_LEVEL="VERBOSE"))
    assert "LOG_LEVEL" in str(log_err.value)

    with pytest.raises(SettingsError) as bool_err:
        load_settings(env=_base_env(METRICS_ENABLED="maybe"))
    assert "METRICS_ENABLED" in str(bool_err.value)


@pytest.mark.parametrize(
    "key",
    [
        "DB_CONNECT_TIMEOUT_SECONDS",
        "DB_STATEMENT_TIMEOUT_MS",
        "DB_LOCK_TIMEOUT_MS",
        "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS",
    ],
)
@pytest.mark.parametrize("value", ["abc", "", "-5"])
def test_database_timeout_validation_does_not_leak_database_url_credentials(key, value):
    secret = "super-secret-db-password"
    database_url = f"postgresql+psycopg://relaygrid:{secret}@db.internal:5432/relaygrid"
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env={"DATABASE_URL": database_url, key: value})
    message = str(exc_info.value)
    assert key in message
    assert secret not in message
    assert database_url not in message


def test_load_settings_with_explicit_env_is_isolated_from_os_environ(monkeypatch):
    monkeypatch.setenv("WORKER_BATCH_SIZE", "not-an-int")
    monkeypatch.setenv("RELAYGRID_API_KEY", "leaked-key")

    settings = load_settings(env=_base_env())
    assert settings.worker.batch_size == 10
    assert settings.api.api_key is None


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "postgres://relaygrid:secret@db.internal:5432/relaygrid",
            "postgresql+psycopg://relaygrid:secret@db.internal:5432/relaygrid",
        ),
        (
            "postgresql://relaygrid:secret@db.internal:5432/relaygrid?sslmode=require",
            "postgresql+psycopg://relaygrid:secret@db.internal:5432/relaygrid?sslmode=require",
        ),
        (
            "postgresql+psycopg://relaygrid:secret@db.internal:5432/relaygrid",
            "postgresql+psycopg://relaygrid:secret@db.internal:5432/relaygrid",
        ),
        ("sqlite:///./local.db", "sqlite:///./local.db"),
    ],
)
def test_normalize_database_url_for_paas_providers(raw_url, expected):
    settings = load_settings(env={"DATABASE_URL": raw_url})
    assert settings.database.url == expected

def test_signing_secret_is_optional_and_hidden_from_repr():
    base = {"DATABASE_URL": "sqlite://"}
    assert load_settings(base).worker.delivery_signing_secret is None
    assert load_settings({**base, "DELIVERY_SIGNING_SECRET": "  "}).worker.delivery_signing_secret is None
    settings = load_settings({**base, "DELIVERY_SIGNING_SECRET": "hidden-value"})
    assert settings.worker.delivery_signing_secret == "hidden-value"
    assert "hidden-value" not in repr(settings)


def test_tls_settings_valid_pairing_blank_values_and_redaction():
    base = {"DATABASE_URL": "sqlite://"}
    blank = load_settings(
        {
            **base,
            "DELIVERY_CA_BUNDLE_PATH": "  ",
            "DELIVERY_CLIENT_CERT_PATH": "",
            "DELIVERY_CLIENT_KEY_PATH": "   ",
            "DELIVERY_CLIENT_KEY_PASSWORD": "  ",
        }
    )
    assert blank.worker.delivery_ca_bundle_path is None
    assert blank.worker.delivery_client_cert_path is None
    assert blank.worker.delivery_client_key_path is None
    assert blank.worker.delivery_client_key_password is None

    ca_only = load_settings({**base, "DELIVERY_CA_BUNDLE_PATH": " /etc/ssl/ca.pem "})
    assert ca_only.worker.delivery_ca_bundle_path == "/etc/ssl/ca.pem"
    assert ca_only.worker.delivery_client_cert_path is None
    assert ca_only.worker.delivery_client_key_path is None

    secret_pass = "super-secret-mtls-passphrase"
    configured = load_settings(
        {
            **base,
            "DELIVERY_CA_BUNDLE_PATH": "/etc/ssl/ca.pem",
            "DELIVERY_CLIENT_CERT_PATH": " /etc/ssl/client.crt ",
            "DELIVERY_CLIENT_KEY_PATH": " /etc/ssl/client.key ",
            "DELIVERY_CLIENT_KEY_PASSWORD": secret_pass,
        }
    )
    assert configured.worker.delivery_ca_bundle_path == "/etc/ssl/ca.pem"
    assert configured.worker.delivery_client_cert_path == "/etc/ssl/client.crt"
    assert configured.worker.delivery_client_key_path == "/etc/ssl/client.key"
    assert configured.worker.delivery_client_key_password == secret_pass
    assert secret_pass not in repr(configured)


@pytest.mark.parametrize(
    ("overrides", "expected_names"),
    [
        (
            {"DELIVERY_CLIENT_CERT_PATH": "/etc/ssl/client.crt"},
            ("DELIVERY_CLIENT_CERT_PATH", "DELIVERY_CLIENT_KEY_PATH"),
        ),
        (
            {"DELIVERY_CLIENT_KEY_PATH": "/etc/ssl/client.key"},
            ("DELIVERY_CLIENT_CERT_PATH", "DELIVERY_CLIENT_KEY_PATH"),
        ),
        (
            {"DELIVERY_CLIENT_KEY_PASSWORD": "must-not-leak-password"},
            (
                "DELIVERY_CLIENT_KEY_PASSWORD",
                "DELIVERY_CLIENT_CERT_PATH",
                "DELIVERY_CLIENT_KEY_PATH",
            ),
        ),
        (
            {
                "DELIVERY_CLIENT_CERT_PATH": "/etc/ssl/client.crt",
                "DELIVERY_CLIENT_KEY_PASSWORD": "must-not-leak-password",
            },
            ("DELIVERY_CLIENT_CERT_PATH", "DELIVERY_CLIENT_KEY_PATH"),
        ),
    ],
)
def test_tls_settings_reject_unpaired_values_without_leaking_password(
    overrides, expected_names
):
    with pytest.raises(SettingsError) as exc_info:
        load_settings(env=_base_env(**overrides))
    message = str(exc_info.value)
    for name in expected_names:
        assert name in message
    assert "must-not-leak-password" not in message