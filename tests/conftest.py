import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.db import migrate as migrations
from app.db.database import Base
from app.receiver import main as receiver


@pytest.fixture
def postgres_url():
    """An empty schema of its own, so a test never sees or touches other tables."""
    configured = os.getenv("TEST_DATABASE_URL")
    if not configured:
        pytest.skip("TEST_DATABASE_URL is not set")
    server = create_engine(make_url(configured).set(drivername="postgresql+psycopg"))
    schema = f"relaygrid_test_{uuid4().hex}"
    with server.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        yield server.url.update_query_dict({"options": f"-csearch_path={schema}"})
    finally:
        with server.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        server.dispose()


@pytest.fixture
def migrate(postgres_url, monkeypatch):
    """Applies the migrations, the way `python -m app.db.migrate` does."""
    monkeypatch.setattr(migrations, "DATABASE_URL", postgres_url)
    return migrations.migrate


@pytest.fixture
def postgres(postgres_url, migrate, monkeypatch):
    migrate()
    # A query that waits for a row lock of another worker fails after two seconds.
    options = postgres_url.query["options"] + " -clock_timeout=2s"
    engine = create_engine(postgres_url, connect_args={"options": options})
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr("app.worker.main.SessionLocal", factory)
    yield factory
    engine.dispose()


def enable_sqlite_foreign_keys(connection, _record):
    # SQLite ignores foreign keys unless each connection asks for them.
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.fixture
def sqlite(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    event.listen(engine, "connect", enable_sqlite_foreign_keys)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    monkeypatch.setattr("app.worker.main.SessionLocal", factory)
    yield factory
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def database(request):
    """Every test with a database runs on both, with the migrated tables on PostgreSQL."""
    return request.getfixturevalue(request.param)


@pytest.fixture
def client(database, monkeypatch):
    def get_test_db():
        with database() as db:
            yield db

    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    monkeypatch.setitem(receiver.app.dependency_overrides, receiver.get_db, get_test_db)
    with TestClient(receiver.app) as test_client:
        yield test_client
