"""Stage 7 tests: Web dashboard static serving."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import db
from app.main import app


def test_dashboard_served_at_root(tmp_path, monkeypatch):
    test_db = tmp_path / "test_stage7.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    db.init_db(test_db)

    with TestClient(app) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Personal Task Monitor AI" in resp.text
        assert client.get("/styles.css").status_code == 200
        assert client.get("/app.js").status_code == 200
