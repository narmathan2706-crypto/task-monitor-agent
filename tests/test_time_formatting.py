"""Tests for 12-hour IST/user-timezone formatting, time-left, overdue, and no-time displays."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app import db, scheduler


def test_due_in_30_minutes_format():
    now = datetime(2026, 12, 19, 16, 30, 0, tzinfo=db.get_zone("Asia/Kolkata"))
    due = (now + timedelta(minutes=30)).isoformat()
    task = {"id": 1, "title": "Submit lab record", "due_date": due, "priority": "high"}

    disp = db.format_due_display(due, tz_name="Asia/Kolkata")
    assert disp == "Sat, 19 Dec, 5:00 PM IST"
    assert db.format_time_left(due, tz_name="Asia/Kolkata", now=now) == "Time left: 30 minutes"

    alert = scheduler.format_due_alert(task, tz_name="Asia/Kolkata", now=now)
    assert "⏰ Submit lab record" in alert
    assert "Due: Sat, 19 Dec, 5:00 PM IST" in alert
    assert "Time left: 30 minutes" in alert


def test_overdue_by_2_hours_format():
    now = datetime(2026, 12, 19, 17, 0, 0, tzinfo=db.get_zone("Asia/Kolkata"))
    due = (now - timedelta(hours=2)).isoformat()
    task = {"id": 2, "title": "Submit math HW", "due_date": due, "priority": "med"}

    assert db.format_time_left(due, tz_name="Asia/Kolkata", now=now) == "Overdue by 2 hours"
    alert = scheduler.format_overdue_alert(task, attempt=1, tz_name="Asia/Kolkata", now=now)
    assert "Due: Sat, 19 Dec, 3:00 PM IST" in alert
    assert "Overdue by 2 hours" in alert


def test_no_time_set_format():
    assert db.format_due_display(None, tz_name="Asia/Kolkata") == "No time set"
    assert db.format_time_left(None, tz_name="Asia/Kolkata") == "No time set"


def test_utc_to_ist_no_offset_bug():
    # 11:30 UTC == 5:00 PM IST (17:00+05:30)
    utc_iso = datetime(2026, 12, 19, 11, 30, 0, tzinfo=timezone.utc).isoformat()
    assert db.format_due_display(utc_iso, tz_name="Asia/Kolkata") == "Sat, 19 Dec, 5:00 PM IST"
    assert db.format_due_display(utc_iso, tz_name="UTC") == "Sat, 19 Dec, 11:30 AM UTC"
