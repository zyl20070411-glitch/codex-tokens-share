import sqlite3

from fastapi.testclient import TestClient
import pytest


@pytest.fixture
def db_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.sqlite3"
    monkeypatch.setenv("QC_DATABASE_PATH", str(db_path))
    from quota_coordinator.server import create_app

    app = create_app(str(db_path))
    return TestClient(app)
