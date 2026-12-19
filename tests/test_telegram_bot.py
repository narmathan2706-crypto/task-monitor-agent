"""Unit tests for Telegram bot Chat ID helper, authorization, and commands."""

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


def _make_update(chat_id: int, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=DummyMessage(text=text),
    )


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    test_db = tmp_path / "tg_test.db"
    test_env = tmp_path / ".env"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setattr(telegram_bot, "ENV_PATH", test_env)
    db.init_db(test_db)
    return test_db, test_env


def test_chat_id_helper_saves_first_user_and_ignores_others(isolated_env):
    _, test_env = isolated_env
    first_update = _make_update(111222)
    ctx = SimpleNamespace(args=[])

    asyncio.run(telegram_bot.cmd_start(first_update, ctx))
    assert telegram_bot.get_saved_chat_id() == "111222"
    assert "TELEGRAM_CHAT_ID" in test_env.read_text()
    assert len(first_update.message.replies) == 1
    assert "@MyTaskAgent_Narma_bot" in first_update.message.replies[0]

    # Second user should be ignored
    other_update = _make_update(999888)
    asyncio.run(telegram_bot.cmd_list(other_update, ctx))
    assert other_update.message.replies == []


def test_telegram_commands_and_free_text(isolated_env):
    first_update = _make_update(111222)
    asyncio.run(telegram_bot.cmd_start(first_update, SimpleNamespace(args=[])))

    # /add
    add_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_add(add_upd, SimpleNamespace(args=["Math", "HW", "|", "tomorrow", "5pm"])))
    assert "Added task #1: Math HW" in add_upd.message.replies[0]

    # Free text
    free_upd = _make_update(111222, text="remind me to submit the lab record tomorrow 5pm")
    asyncio.run(telegram_bot.handle_free_text(free_upd, SimpleNamespace(args=[])))
    assert "Saved task #2" in free_upd.message.replies[0]

    # /list
    list_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_list(list_upd, SimpleNamespace(args=[])))
    assert "#1" in list_upd.message.replies[0]
    assert "#2" in list_upd.message.replies[0]

    # /done 1
    done_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_done(done_upd, SimpleNamespace(args=["1"])))
    assert "Marked #1" in done_upd.message.replies[0]

    # /delete 2
    del_upd = _make_update(111222)
    asyncio.run(telegram_bot.cmd_delete(del_upd, SimpleNamespace(args=["2"])))
    assert "Deleted task #2" in del_upd.message.replies[0]
