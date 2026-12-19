"""Stage 3 tests: APScheduler and 1-minute plain-SQL monitoring loop."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import db, scheduler
from app.main import app


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    test_db = tmp_path / "test_stage3.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    db.init_db(test_db)
    return test_db


def test_monitoring_cycle_detects_and_deduplicates(isolated_db):
    now = db.now_ist()
    due_soon_task = db.create_task(
        title="Due soon task",
        due_date=(now + timedelta(minutes=20)).isoformat(),
        priority="high",
        db_path=isolated_db,
    )
    overdue_task = db.create_task(
        title="Overdue task",
        due_date=(now - timedelta(hours=2)).isoformat(),
        priority="med",
        db_path=isolated_db,
    )
    stale_task = db.create_task(
        title="Stale task",
        due_date=(now + timedelta(days=5)).isoformat(),
        priority="low",
        db_path=isolated_db,
    )
    # Age stale_task's last_progress_at by 4 days directly in SQLite
    four_days_ago = (now - timedelta(days=4)).isoformat()
    with db.get_connection(isolated_db) as conn:
        conn.execute("UPDATE tasks SET last_progress_at = ? WHERE id = ?", (four_days_ago, stale_task["id"]))

    # Done task should never trigger alerts
    db.create_task(
        title="Completed task",
        due_date=(now - timedelta(hours=5)).isoformat(),
        status="done",
        db_path=isolated_db,
    )

    notifications: list[tuple[str, str]] = []
    first = scheduler.run_monitoring_cycle(
        notify_fn=lambda title, msg: notifications.append((title, msg)),
        db_path=isolated_db,
    )
    assert [t["id"] for t in first["due_soon"]] == [due_soon_task["id"]]
    assert [t["id"] for t in first["overdue"]] == [overdue_task["id"]]
    assert [t["id"] for t in first["stale"]] == [stale_task["id"]]
    assert len(notifications) == 3

    # Second run within cooldown should not re-notify
    second = scheduler.run_monitoring_cycle(
        notify_fn=lambda title, msg: notifications.append((title, msg)),
        db_path=isolated_db,
    )
    assert second["due_soon"] == []
    assert second["overdue"] == []
    assert second["stale"] == []
    assert len(notifications) == 3


def test_overdue_realert_every_2h_max_3_times(isolated_db):
    now = db.now_ist()
    task = db.create_task(
        title="Repeated overdue",
        due_date=(now - timedelta(hours=1)).isoformat(),
        priority="high",
        db_path=isolated_db,
    )

    for expected_count in (1, 2, 3):
        res = scheduler.run_monitoring_cycle(db_path=isolated_db)
        assert [t["id"] for t in res["overdue"]] == [task["id"]]
        updated = db.get_task(task["id"], db_path=isolated_db)
        assert updated["overdue_alert_count"] == expected_count

        # Simulate 2h1m passing
        old_ts = (now - timedelta(hours=2, minutes=1)).isoformat()
        with db.get_connection(isolated_db) as conn:
            conn.execute("UPDATE tasks SET notified_overdue_at = ? WHERE id = ?", (old_ts, task["id"]))

    # 4th time must NOT alert (max 3 times reached)
    res4 = scheduler.run_monitoring_cycle(db_path=isolated_db)
    assert res4["overdue"] == []


def test_scheduler_lifespan_and_manual_endpoint(isolated_db):
    with TestClient(app) as client:
        sched = scheduler.get_scheduler()
        assert sched.running
        assert sched.get_job("monitor_loop") is not None
        assert sched.get_job("evening_unfinished") is not None
        assert str(sched.timezone) == "Asia/Kolkata"

        resp = client.post("/api/monitor/run")
        assert resp.status_code == 200
        assert resp.json()["due_soon_count"] == 0
