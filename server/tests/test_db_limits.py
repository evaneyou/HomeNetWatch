"""Postgres limits on the server's connections, and error logging that does not wait on a full pool."""

import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.config import Settings
from app.db import engine, session_limits
from app.main import create_app


def test_session_limits_are_passed_as_libpq_options():
    cfg = Settings(
        _env_file=None,
        db_statement_timeout_ms=1000,
        db_lock_timeout_ms=200,
        db_idle_in_transaction_timeout_ms=-5,
    )
    assert session_limits(cfg) == (
        "-c statement_timeout=1000 -c lock_timeout=200 -c idle_in_transaction_session_timeout=0"
    )


def test_server_connections_carry_the_limits():
    with engine.connect() as conn:
        assert conn.execute(text("SHOW statement_timeout")).scalar() == "5min"
        assert conn.execute(text("SHOW lock_timeout")).scalar() == "30s"
        assert conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar() == "10min"


def test_a_pool_timeout_is_not_written_to_the_database(db):
    from app.models import SystemLog

    app = create_app()
    path = f"/api/v1/test-pool-{uuid.uuid4().hex[:8]}"

    def starved():
        raise PoolTimeout("QueuePool limit of size 5 overflow 10 reached")

    app.add_api_route(path, starved)
    response = TestClient(app, base_url="https://testserver", raise_server_exceptions=False).get(path)
    assert response.status_code == 500
    assert db.scalars(select(SystemLog).where(SystemLog.message.like(f"GET {path}%"))).first() is None


def test_errors_are_not_logged_while_the_pool_is_full(db, monkeypatch):
    from app import alerts
    from app.models import SystemLog

    monkeypatch.setattr(alerts, "_pool_use", lambda: (15, 15))
    app = create_app()
    path = f"/api/v1/test-full-{uuid.uuid4().hex[:8]}"

    def boom():
        raise RuntimeError("boom")

    app.add_api_route(path, boom)
    response = TestClient(app, base_url="https://testserver", raise_server_exceptions=False).get(path)
    assert response.status_code == 500
    assert db.scalars(select(SystemLog).where(SystemLog.message.like(f"GET {path}%"))).first() is None
