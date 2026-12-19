"""Stage 5 tests: Daily summary (8 AM IST) and weekly report."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import db, scheduler
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = tmp_path / "test_stage5.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("GEMINI_API_KEY", "")  # Fast deterministic test
    db.init_db(test_db)
    with TestClient(app) as test_client:
        yield test_client


def test_daily_and_weekly_jobs_registered(client):
    sched = scheduler.get_scheduler()
    assert sched.get_job("daily_summary") is not None
    assert sched.get_job("weekly_report") is not None


def test_daily_summary_and_weekly_report_endpoints(client):
    now = db.now_ist()
    today_due = now.replace(hour=23, minute=0, second=0).isoformat()
    overdue_due = (now - timedelta(days=1)).isoformat()

    client.post("/api/tasks", json={"title": "Finish report", "priority": "high", "due_date": today_due})
    client.post("/api/tasks", json={"title": "Missed quiz", "priority": "med", "due_date": overdue_due})
    client.post("/api/tasks", json={"title": "Completed lab", "priority": "low", "status": "done"})

    daily_resp = client.get("/api/reports/daily")
    assert daily_resp.status_code == 200
    daily = daily_resp.json()
    assert daily["today_count"] == 1
    assert daily["overdue_count"] == 1
    assert len(daily["top_priorities"]) == 2
    assert "summary" in daily

    weekly_resp = client.get("/api/reports/weekly")
    assert weekly_resp.status_code == 200
    weekly = weekly_resp.json()
    assert weekly["completed_count"] == 1
    assert weekly["missed_count"] == 1
    assert weekly["completion_rate"] == 50.0
    assert len(weekly["suggestions"]) >= 1
