"""Stage 6 tests: Chat interface for querying and rescheduling tasks."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = tmp_path / "test_stage6.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("GEMINI_API_KEY", "")  # Deterministic fallback test
    db.init_db(test_db)
    with TestClient(app) as test_client:
        yield test_client


def test_chat_query_pending_today_and_reschedule(client):
    now = db.now_ist()
    today_due = now.replace(hour=23, minute=0, second=0).isoformat()

    created = client.post(
        "/api/tasks",
        json={"title": "Math assignment", "priority": "high", "due_date": today_due},
    ).json()

    # Query pending today
    q_resp = client.post("/api/chat", json={"message": "What's pending today?"})
    assert q_resp.status_code == 200
    q_data = q_resp.json()
    assert q_data["action"] == "query_today"
    assert len(q_data["tasks"]) == 1
    assert q_data["tasks"][0]["title"] == "Math assignment"

    # Reschedule to Monday
    r_resp = client.post("/api/chat", json={"message": "Reschedule my math assignment to Monday"})
    assert r_resp.status_code == 200
    r_data = r_resp.json()
    assert r_data["action"] == "reschedule"
    assert len(r_data["tasks"]) == 1
    assert r_data["tasks"][0]["id"] == created["id"]
    assert r_data["tasks"][0]["due_date"] != today_due
    assert r_data["tasks"][0]["due_date"].endswith("+05:30")
