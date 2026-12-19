"""Tests for inline alert buttons, recurring tasks, tags/priority, stats, exam mode, and quiet hours."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import db, scheduler, telegram_bot


class DummyMessage:
    def __init__(self, text: str = ""):
        self.text = text
        self.replies: list[tuple[str, object]] = []
        self.edits: list[tuple[str, object]] = []

    async def reply_text(self, text: str, reply_markup=None) -> None:
        self.replies.append((text, reply_markup))

    async def edit_text(self, text: str, reply_markup=None) -> None:
        self.edits.append((text, reply_markup))


class DummyCallbackQuery:
    def __init__(self, data: str, message: DummyMessage):
        self.data = data
        self.message = message

    async def answer(self) -> None:
        pass


def _make_update(chat_id: int, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(full_name="Tester", username="tester"),
        message=DummyMessage(text=text),
        callback_query=None,
    )


def _make_cb_update(chat_id: int, data: str) -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(full_name="Tester", username="tester"),
        message=None,
        callback_query=DummyCallbackQuery(data=data, message=DummyMessage()),
    )


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    test_db = tmp_path / "adv.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "500")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    telegram_bot._message_timestamps.clear()
    telegram_bot._user_states.clear()
    db.init_db(test_db)
    db.upsert_user("500", name="Alice", username="alice")
    return test_db


def test_alert_buttons_done_and_snooze(isolated_db):
    task = db.create_task(title="Drink water", chat_id="500", db_path=isolated_db)
    markup = scheduler.build_alert_markup(task["id"])
    assert len(markup["inline_keyboard"]) == 2

    cb_snooze = _make_cb_update(500, f"alert:snooze10:{task['id']}")
    asyncio.run(telegram_bot.handle_callback(cb_snooze, SimpleNamespace(args=[])))
    assert "Snoozed 10m" in cb_snooze.callback_query.message.edits[0][0]

    cb_done = _make_cb_update(500, f"alert:done:{task['id']}")
    asyncio.run(telegram_bot.handle_callback(cb_done, SimpleNamespace(args=[])))
    assert "Done:" in cb_done.callback_query.message.edits[0][0]
    assert db.get_task(task["id"], chat_id="500", db_path=isolated_db)["status"] == "done"


def test_recurring_task_spawns_next_and_cancel(isolated_db):
    assert db.extract_recurrence("every Monday 9am submit lab record") == "weekly:mon"
    assert db.extract_recurrence("daily standup") == "daily"
    assert db.extract_recurrence("monthly rent") == "monthly"

    task = db.create_task(
        title="Submit lab record",
        recurrence="weekly:mon",
        due_date="2026-12-21T09:00:00+05:30",
        chat_id="500",
        db_path=isolated_db,
    )
    done, next_t = db.complete_task_and_spawn_next(task["id"], chat_id="500", db_path=isolated_db)
    assert done["status"] == "done"
    assert next_t is not None
    assert next_t["status"] == "pending"
    assert next_t["recurrence"] == "weekly:mon"
    assert next_t["due_date"] != task["due_date"]

    assert db.cancel_recurrence(next_t["id"], chat_id="500", db_path=isolated_db) is True
    assert db.list_recurring_tasks("500", db_path=isolated_db) == []


def test_tags_priority_and_filter(isolated_db):
    title, tags, prio = db.extract_tags_and_priority("urgent finish #math #exam")
    assert tags == "exam,math"
    assert prio == "high"
    assert "#" not in title

    db.create_task(title=title, tags=tags, priority=prio, chat_id="500", db_path=isolated_db)
    db.create_task(title="Buy groceries", tags="home", priority="low", chat_id="500", db_path=isolated_db)

    matched = db.list_tasks_by_tag("math", chat_id="500", db_path=isolated_db)
    assert len(matched) == 1
    assert matched[0]["priority"] == "high"


def test_exam_mode_creates_reminders(isolated_db):
    future_date = (db.now_ist() + timedelta(days=10)).strftime("%Y-%m-%d")
    upd = _make_update(500)
    asyncio.run(telegram_bot.cmd_exam(upd, SimpleNamespace(args=["Math", future_date])))
    assert "Created 4 reminder(s)" in upd.message.replies[0][0]
    exam_tasks = db.list_tasks_by_tag("exam", chat_id="500", db_path=isolated_db)
    assert len(exam_tasks) == 4


def test_quiet_hours_and_held_alerts(isolated_db):
    upd = _make_update(500)
    asyncio.run(telegram_bot.cmd_quiet(upd, SimpleNamespace(args=["23:00-07:00"])))
    u = db.get_user("500", db_path=isolated_db)
    assert u["quiet_hours_start"] == "23:00"
    assert u["quiet_hours_end"] == "07:00"

    db.queue_held_alert("500", "Held Title", "Held Body", task_id=1, db_path=isolated_db)
    popped = db.pop_held_alerts("500", db_path=isolated_db)
    assert len(popped) == 1
    assert popped[0]["title"] == "Held Title"
    assert db.pop_held_alerts("500", db_path=isolated_db) == []


def test_personal_stats_and_streak(isolated_db):
    t = db.create_task(title="Finished today", chat_id="500", db_path=isolated_db)
    db.update_task(t["id"], {"status": "done"}, chat_id="500", db_path=isolated_db)
    s = db.get_user_stats("500", db_path=isolated_db)
    assert s["done_this_week"] == 1
    assert s["streak_days"] >= 1
