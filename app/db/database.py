import os

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.db.pool_metrics import instrumented_pool_class
from app.settings import get_settings

_db_settings = get_settings().database
DATABASE_URL = _db_settings.url

_engine_kwargs: dict[str, object] = {"pool_pre_ping": True}
if make_url(DATABASE_URL).get_backend_name() != "sqlite":
    service_role = os.getenv("RELAYGRID_SERVICE_ROLE", "api")
    _engine_kwargs.update(
        poolclass=instrumented_pool_class(service_role),
        pool_size=_db_settings.pool_size,
        max_overflow=_db_settings.max_overflow,
        pool_recycle=_db_settings.pool_recycle_seconds,
    )


def build_engine_connect_args(database_url: str) -> dict[str, object]:
    """Return bounded PostgreSQL connection and query timeout options (empty for SQLite)."""
    url = make_url(database_url)
    if not url.drivername.startswith("postgresql"):
        return {}
    connect_timeout = max(1, int(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "5")))
    statement_timeout_ms = max(0, int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "30000")))
    lock_timeout_ms = max(0, int(os.getenv("DB_LOCK_TIMEOUT_MS", "5000")))
    options = str(url.query.get("options", "")).strip()
    timeout_options = (
        f"-c statement_timeout={statement_timeout_ms} -c lock_timeout={lock_timeout_ms}"
    )
    return {
        "connect_timeout": connect_timeout,
        "options": f"{options} {timeout_options}".strip(),
    }


engine = create_engine(
    DATABASE_URL,
    **_engine_kwargs,
    connect_args=build_engine_connect_args(DATABASE_URL),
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
