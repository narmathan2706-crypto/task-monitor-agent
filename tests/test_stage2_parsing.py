"""Stage 2 tests: Gemini natural language parsing + fallback."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import agent, db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = tmp_path / "test_stage2.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    db.init_db(test_db)
    with TestClient(app) as test_client:
        yield test_client


def test_parse_lab_record_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    result = agent.parse_natural_task("Remind me to submit the lab record Friday 5pm")
    assert result["source"] == "fallback"
    parsed = result["parsed"]
    assert "lab record" in parsed["title"].lower()
    assert parsed["priority"] in ("low", "med", "high")
    assert parsed["due_date"] is not None
    assert parsed["due_date"].endswith("+05:30")
    assert "T17:00:00" in parsed["due_date"]
    assert parsed["status"] == "pending"


def test_parse_endpoint_and_natural_create(client):
    parse_resp = client.post("/api/tasks/parse", json={"text": "Submit lab record Friday 5pm"})
    assert parse_resp.status_code == 200
    body = parse_resp.json()
    assert body["source"] in ("gemini", "fallback")
    assert "lab record" in body["parsed"]["title"].lower()
    assert body["parsed"]["due_date"].endswith("+05:30")

    create_resp = client.post("/api/tasks/natural", json={"text": "Submit lab record Friday 5pm"})
    assert create_resp.status_code == 201
    created = create_resp.json()["task"]
    assert created["id"] >= 1
    assert "lab record" in created["title"].lower()
