"""Unit tests for public multi-user Telegram bot commands and privacy note."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import db, telegram_bot


class DummyMessage:
    def __init__(self, text: str = ""):
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


def _make_update(chat_id: int, text: str = "", name: str = "User", username: str = "user") -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(full_name=name, username=username),
        message=DummyMessage(text=text),
    )


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    test_db = tmp_path / "tg_test.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111222")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    telegram_bot._message_timestamps.clear()
    telegram_bot._pending_deletes.clear()
    db.init_db(test_db)
    return test_db


def test_public_start_registers_users_with_privacy_note(isolated_env):
    u1 = _make_update(111222, name="Admin", username="admin")
    u2 = _make_update(999888, name="Guest", username="guest")
    ctx = SimpleNamespace(args=[])

    asyncio.run(telegram_bot.cmd_start(u1, ctx))
    asyncio.run(telegram_bot.cmd_start(u2, ctx))

    assert db.get_user("111222") is not None
    assert db.get_user("999888") is not None
    assert "/deleteaccount" in u2.message.replies[0]
    assert "Privacy note" in u2.message.replies[0]


def test_telegram_commands_and_free_text(isolated_env):
    u1 = _make_update(111222)
    asyncio.run(telegram_bot.cmd_start(u1, SimpleNamespace(args=[])))

    add_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_add(add_upd, SimpleNamespace(args=["Math", "HW", "|", "tomorrow", "5pm"])))
    assert "Added task #1: Math HW" in add_upd.message.replies[0]

    free_upd = _make_update(111222, text="remind me to submit the lab record tomorrow 5pm")
    asyncio.run(telegram_bot.handle_free_text(free_upd, SimpleNamespace(args=[])))
    assert "Saved task #2" in free_upd.message.replies[0]

    list_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_list(list_upd, SimpleNamespace(args=[])))
    assert "#1" in list_upd.message.replies[0]
    assert "#2" in list_upd.message.replies[0]

    done_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_done(done_upd, SimpleNamespace(args=["1"])))
    assert "Marked #1" in done_upd.message.replies[0]

    del_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_delete(del_upd, SimpleNamespace(args=["2"])))
    assert "Deleted task #2" in del_upd.message.replies[0]
