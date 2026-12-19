"""Stage 1 tests: SQLite database and FastAPI task CRUD endpoints."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Provide a FastAPI TestClient backed by an isolated temporary SQLite DB."""
    test_db = tmp_path / "test_tasks.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    db.init_db(test_db)
    with TestClient(app) as test_client:
        yield test_client


def test_health_check(client):
    root_resp = client.get("/health")
    assert root_resp.status_code == 200
    assert root_resp.json() == {"status": "ok"}

    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["timezone"] == "Asia/Kolkata"


def test_task_crud_lifecycle(client):
    due_today = (db.now_ist() + timedelta(hours=2)).isoformat()
    create_resp = client.post(
        "/api/tasks",
        json={
            "title": "Submit lab record",
            "description": "Physics practical file",
            "priority": "high",
            "due_date": due_today,
            "status": "pending",
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    task_id = created["id"]
    assert created["title"] == "Submit lab record"
    assert created["priority"] == "high"
    assert created["due_date"].endswith("+05:30")

    # Get
    get_resp = client.get(f"/api/tasks/{task_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == task_id

    # Update status
    patch_resp = client.patch(f"/api/tasks/{task_id}", json={"status": "in-progress"})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "in-progress"

    # Delete
    del_resp = client.delete(f"/api/tasks/{task_id}")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": True}

    # Verify deleted
    assert client.get(f"/api/tasks/{task_id}").status_code == 404


def test_task_tabs_filtering(client):
    now = db.now_ist()
    today_due = now.replace(hour=23, minute=0, second=0).isoformat()
    upcoming_due = (now + timedelta(days=3)).isoformat()
    overdue_due = (now - timedelta(hours=3)).isoformat()

    client.post("/api/tasks", json={"title": "Today task", "due_date": today_due, "priority": "med"})
    client.post("/api/tasks", json={"title": "Upcoming task", "due_date": upcoming_due, "priority": "low"})
    client.post("/api/tasks", json={"title": "Overdue task", "due_date": overdue_due, "priority": "high"})
    client.post("/api/tasks", json={"title": "Done task", "status": "done"})

    today_titles = [t["title"] for t in client.get("/api/tasks?tab=today").json()]
    upcoming_titles = [t["title"] for t in client.get("/api/tasks?tab=upcoming").json()]
    overdue_titles = [t["title"] for t in client.get("/api/tasks?tab=overdue").json()]
    completed_titles = [t["title"] for t in client.get("/api/tasks?tab=completed").json()]

    assert "Today task" in today_titles
    assert "Upcoming task" in upcoming_titles
    assert "Overdue task" in overdue_titles
    assert "Done task" in completed_titles


def test_database_path_creates_parent_folder(tmp_path, monkeypatch):
    nested_db = tmp_path / "data" / "tasks.db"
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(nested_db))
    assert not nested_db.parent.exists()
    db.init_db()
    assert nested_db.exists()
    created = db.create_task(title="Volume persistence check")
    assert created["id"] == 1
