from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.settings import (
    DatabaseSettings,
    Settings,
    SettingsError,
    get_settings,
    load_settings,
)

_db_settings = get_settings().database
DATABASE_URL = _db_settings.url

_engine_kwargs: dict[str, object] = {"pool_pre_ping": True}
if make_url(DATABASE_URL).get_backend_name() != "sqlite":
    _engine_kwargs.update(
        pool_size=_db_settings.pool_size,
        max_overflow=_db_settings.max_overflow,
        pool_recycle=_db_settings.pool_recycle_seconds,
    )


def build_engine_connect_args(
    database_url: str,
    settings: DatabaseSettings | Settings | None = None,
) -> dict[str, object]:
    """Return bounded PostgreSQL connection and query timeout options (empty for SQLite)."""
    try:
        url = make_url(database_url)
    except Exception:
        raise SettingsError("DATABASE_URL is not a valid database URL") from None
    if not url.drivername.startswith("postgresql"):
        return {}
    if settings is None:
        database_settings = load_settings().database
    elif isinstance(settings, Settings):
        database_settings = settings.database
    else:
        database_settings = settings
    raw_options = url.query.get("options", "")
    if isinstance(raw_options, (tuple, list)):
        options = " ".join(str(option) for option in raw_options).strip()
    else:
        options = str(raw_options).strip()
    timeout_options = (
        f"-c statement_timeout={database_settings.statement_timeout_ms} "
        f"-c lock_timeout={database_settings.lock_timeout_ms} "
        "-c idle_in_transaction_session_timeout="
        f"{database_settings.idle_in_transaction_timeout_ms}"
    )
    return {
        "connect_timeout": database_settings.connect_timeout_seconds,
        "options": f"{options} {timeout_options}".strip(),
    }


engine = create_engine(
    DATABASE_URL,
    **_engine_kwargs,
    connect_args=build_engine_connect_args(DATABASE_URL, _db_settings),
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
