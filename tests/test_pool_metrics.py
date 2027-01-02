import pytest
from prometheus_client import REGISTRY
from sqlalchemy import create_engine
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.db.pool_metrics import instrumented_pool_class


def sample_value(name: str, labels: dict[str, str]) -> float:
    value = REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else float(value)


def test_pool_metrics_track_checkout_checkin_and_overflow(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pool-metrics.db'}",
        poolclass=instrumented_pool_class("api"),
        pool_size=1,
        max_overflow=1,
        pool_timeout=0.1,
    )
    try:
        with engine.connect() as first:
            assert sample_value(
                "relaygrid_db_pool_connections", {"service": "api", "state": "checked_out"}
            ) == 1
            with engine.connect():
                assert sample_value(
                    "relaygrid_db_pool_connections", {"service": "api", "state": "overflow"}
                ) == 1
            assert sample_value(
                "relaygrid_db_pool_connections", {"service": "api", "state": "overflow"}
            ) == 1
        assert sample_value(
            "relaygrid_db_pool_connections", {"service": "api", "state": "checked_out"}
        ) == 0
        assert sample_value(
            "relaygrid_db_pool_connections", {"service": "api", "state": "overflow"}
        ) == 0
        assert first.closed
        assert sample_value("relaygrid_db_pool_checkout_wait_seconds_count", {"service": "api"}) >= 2
    finally:
        engine.dispose()


def test_pool_metrics_count_checkout_timeout_and_record_wait(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pool-timeout.db'}",
        poolclass=instrumented_pool_class("worker"),
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.02,
    )
    try:
        before_timeouts = sample_value(
            "relaygrid_db_pool_checkout_timeouts_total", {"service": "worker"}
        )
        with engine.connect():
            with pytest.raises(SQLAlchemyTimeoutError):
                engine.connect()
        assert sample_value(
            "relaygrid_db_pool_checkout_timeouts_total", {"service": "worker"}
        ) == before_timeouts + 1
        assert sample_value(
            "relaygrid_db_pool_checkout_wait_seconds_count", {"service": "worker"}
        ) >= 2
        assert sample_value(
            "relaygrid_db_pool_connections", {"service": "worker", "state": "checked_out"}
        ) == 0
    finally:
        engine.dispose()


def test_pool_metrics_reject_unbounded_service_labels():
    with pytest.raises(ValueError, match="Database pool metrics service must be api or worker"):
        instrumented_pool_class("database-user-secret")
