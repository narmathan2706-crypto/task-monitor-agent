"""Unit tests for public multi-user Telegram bot buttons, flows, pagination, and commands."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import db, telegram_bot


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
        self.answered = False

    async def answer(self) -> None:
        self.answered = True


def _make_update(chat_id: int, text: str = "", name: str = "User", username: str = "user") -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(full_name=name, username=username),
        message=DummyMessage(text=text),
        callback_query=None,
    )


def _make_cb_update(chat_id: int, data: str) -> SimpleNamespace:
    msg = DummyMessage()
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(full_name=f"User{chat_id}", username=f"u{chat_id}"),
        message=None,
        callback_query=DummyCallbackQuery(data=data, message=msg),
    )


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    test_db = tmp_path / "tg_test.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111222")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    telegram_bot._message_timestamps.clear()
    telegram_bot._pending_deletes.clear()
    telegram_bot._user_states.clear()
    db.init_db(test_db)
    return test_db


def test_public_start_shows_menu_and_privacy_note(isolated_env):
    u1 = _make_update(111222, name="Admin", username="admin")
    u2 = _make_update(999888, name="Guest", username="guest")
    ctx = SimpleNamespace(args=[])

    asyncio.run(telegram_bot.cmd_start(u1, ctx))
    asyncio.run(telegram_bot.cmd_start(u2, ctx))

    assert db.get_user("111222") is not None
    assert db.get_user("999888") is not None
    assert "Privacy note" in u2.message.replies[0][0]
    assert u2.message.replies[0][1] is not None  # Persistent reply keyboard
    assert u2.message.replies[1][1] is not None  # Inline menu keyboard


def test_add_task_button_preview_and_save_flow(isolated_env):
    db.upsert_user("111222")

    # Click Add Task
    cb_add = _make_cb_update(111222, "add_task")
    asyncio.run(telegram_bot.handle_callback(cb_add, SimpleNamespace(args=[])))
    assert "What do you want to do?" in cb_add.callback_query.message.replies[0][0]

    # Type task with time
    free_upd = _make_update(111222, text="submit lab record tomorrow 5pm")
    asyncio.run(telegram_bot.handle_free_text(free_upd, SimpleNamespace(args=[])))
    assert "Preview" in free_upd.message.replies[0][0]

    # Click Save
    cb_save = _make_cb_update(111222, "draft:save")
    asyncio.run(telegram_bot.handle_callback(cb_save, SimpleNamespace(args=[])))
    assert "Saved:" in cb_save.callback_query.message.edits[0][0]
    tasks = db.list_tasks(chat_id="111222")
    assert len(tasks) == 1
    assert "lab record" in tasks[0]["title"].lower()


def test_task_pagination_and_settings_buttons(isolated_env):
    db.upsert_user("111222")
    for i in range(7):
        db.create_task(title=f"Task {i + 1}", chat_id="111222")

    cb_p0 = _make_cb_update(111222, "list:upcoming:0")
    asyncio.run(telegram_bot.handle_callback(cb_p0, SimpleNamespace(args=[])))
    text_p0 = cb_p0.callback_query.message.edits[0][0]
    assert "page 1/2" in text_p0

    cb_p1 = _make_cb_update(111222, "list:upcoming:1")
    asyncio.run(telegram_bot.handle_callback(cb_p1, SimpleNamespace(args=[])))
    text_p1 = cb_p1.callback_query.message.edits[0][0]
    assert "page 2/2" in text_p1

    # Toggle daily summary in Settings
    cb_set = _make_cb_update(111222, "set:toggle_summary")
    asyncio.run(telegram_bot.handle_callback(cb_set, SimpleNamespace(args=[])))
    assert db.get_user("111222")["daily_summary_enabled"] == 0


def test_power_user_commands_still_work(isolated_env):
    u1 = _make_update(111222)
    asyncio.run(telegram_bot.cmd_start(u1, SimpleNamespace(args=[])))

    add_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_add(add_upd, SimpleNamespace(args=["Math", "HW", "|", "tomorrow", "5pm"])))
    assert "Added #1: Math HW" in add_upd.message.replies[0][0]

    done_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_done(done_upd, SimpleNamespace(args=["1"])))
    assert "Done: #1" in done_upd.message.replies[0][0]

    del_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_delete(del_upd, SimpleNamespace(args=["1"])))
    assert "Deleted task #1" in del_upd.message.replies[0][0]
