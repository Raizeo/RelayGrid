import pytest

from app.db.database import build_engine_connect_args
from app.settings import DatabaseSettings, SettingsError, load_settings


def _database_settings(**overrides: str) -> DatabaseSettings:
    env = {"DATABASE_URL": "postgresql+psycopg://relaygrid:secret@localhost:5432/relaygrid"}
    env.update(overrides)
    return load_settings(env=env).database


def test_sqlite_url_omits_postgres_timeout_args():
    assert build_engine_connect_args("sqlite:///./local.db") == {}
    assert build_engine_connect_args("sqlite://", _database_settings()) == {}


def test_postgres_url_sets_bounded_timeout_args():
    settings = _database_settings(
        DB_CONNECT_TIMEOUT_SECONDS="7",
        DB_STATEMENT_TIMEOUT_MS="15000",
        DB_LOCK_TIMEOUT_MS="2500",
        DB_IDLE_IN_TRANSACTION_TIMEOUT_MS="45000",
    )

    args = build_engine_connect_args(
        "postgresql+psycopg://relaygrid:secret@localhost:5432/relaygrid",
        settings=settings,
    )
    assert args == {
        "connect_timeout": 7,
        "options": (
            "-c statement_timeout=15000 -c lock_timeout=2500 "
            "-c idle_in_transaction_session_timeout=45000"
        ),
    }


def test_postgres_timeout_env_is_read_through_validated_settings(monkeypatch):
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_SECONDS", "7")
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_MS", "15000")
    monkeypatch.setenv("DB_LOCK_TIMEOUT_MS", "2500")
    monkeypatch.setenv("DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "45000")

    args = build_engine_connect_args(
        "postgresql+psycopg://relaygrid:secret@localhost:5432/relaygrid"
    )
    assert args == {
        "connect_timeout": 7,
        "options": (
            "-c statement_timeout=15000 -c lock_timeout=2500 "
            "-c idle_in_transaction_session_timeout=45000"
        ),
    }


def test_postgres_url_options_are_preserved_with_timeout_args():
    args = build_engine_connect_args(
        "postgresql+psycopg://relaygrid:secret@localhost:5432/relaygrid"
        "?options=-csearch_path%3Drelaygrid_test",
        settings=_database_settings(),
    )
    assert args["options"] == (
        "-csearch_path=relaygrid_test -c statement_timeout=30000 "
        "-c lock_timeout=5000 -c idle_in_transaction_session_timeout=30000"
    )


@pytest.mark.parametrize(
    "name",
    [
        "DB_CONNECT_TIMEOUT_SECONDS",
        "DB_STATEMENT_TIMEOUT_MS",
        "DB_LOCK_TIMEOUT_MS",
        "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS",
    ],
)
@pytest.mark.parametrize("value", ["abc", "", "-1"])
def test_invalid_postgres_timeout_env_raises_settings_error(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(SettingsError) as exc_info:
        build_engine_connect_args(
            "postgresql+psycopg://relaygrid:secret@localhost:5432/relaygrid"
        )
    assert name in str(exc_info.value)


def test_invalid_database_url_error_does_not_leak_credentials():
    secret = "do-not-leak-password"
    malformed_url = f"postgresql+psycopg://relaygrid:{secret}@host:notaport/db"

    with pytest.raises(SettingsError) as exc_info:
        build_engine_connect_args(malformed_url, settings=_database_settings())
    message = str(exc_info.value)
    assert secret not in message
    assert malformed_url not in message
