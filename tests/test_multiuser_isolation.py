"""Tests for multi-user data isolation, quotas, admin commands, and ADMIN_PASSWORD auth."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import db, telegram_bot
from app.main import app


class DummyMessage:
    def __init__(self, text: str = ""):
        self.text = text
        self.replies: list[tuple[str, object]] = []

    async def reply_text(self, text: str, reply_markup=None) -> None:
        self.replies.append((text, reply_markup))


def _make_update(chat_id: int, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(full_name=f"User{chat_id}", username=f"u{chat_id}"),
        message=DummyMessage(text=text),
    )


@pytest.fixture()
def multiuser_db(tmp_path, monkeypatch):
    test_db = tmp_path / "multiuser.db"
    monkeypatch.setenv("DB_PATH", str(test_db))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "100")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    telegram_bot._message_timestamps.clear()
    telegram_bot._pending_deletes.clear()
    db.init_db(test_db)
    db.upsert_user("100", name="Alice", username="alice")
    db.upsert_user("200", name="Bob", username="bob")
    return test_db


def test_user_a_cannot_read_edit_or_delete_user_b_tasks(multiuser_db):
    task_a = db.create_task(title="Alice secret", chat_id="100", db_path=multiuser_db)
    task_b = db.create_task(title="Bob secret", chat_id="200", db_path=multiuser_db)

    # DB isolation
    assert db.get_task(task_b["id"], chat_id="100", db_path=multiuser_db) is None
    assert db.update_task(task_b["id"], {"title": "Hacked"}, chat_id="100", db_path=multiuser_db) is None
    assert db.delete_task(task_b["id"], chat_id="100", db_path=multiuser_db) is False
    assert [t["title"] for t in db.list_tasks(chat_id="100", db_path=multiuser_db)] == ["Alice secret"]
    assert [t["title"] for t in db.list_tasks(chat_id="200", db_path=multiuser_db)] == ["Bob secret"]

    # Telegram command isolation
    bob_done = _make_update(200)
    asyncio.run(telegram_bot.cmd_done(bob_done, SimpleNamespace(args=[str(task_a["id"])])))
    assert "not found" in bob_done.message.replies[0][0].lower()

    bob_del = _make_update(200)
    asyncio.run(telegram_bot.cmd_delete(bob_del, SimpleNamespace(args=[str(task_a["id"])])))
    assert "not found" in bob_del.message.replies[0][0].lower()

    assert db.get_task(task_a["id"], chat_id="100", db_path=multiuser_db)["status"] == "pending"


def test_timezone_and_deleteaccount_confirmation(multiuser_db):
    u = _make_update(200)
    asyncio.run(telegram_bot.cmd_timezone(u, SimpleNamespace(args=["UTC"])))
    assert db.get_user("200", db_path=multiuser_db)["timezone"] == "UTC"

    db.create_task(title="Bob temp", chat_id="200", db_path=multiuser_db)
    d1 = _make_update(200)
    asyncio.run(telegram_bot.cmd_deleteaccount(d1, SimpleNamespace(args=[])))
    assert "sure" in d1.message.replies[0][0].lower()
    assert db.get_user("200", db_path=multiuser_db) is not None

    d2 = _make_update(200)
    asyncio.run(telegram_bot.cmd_deleteaccount(d2, SimpleNamespace(args=["confirm"])))
    assert db.get_user("200", db_path=multiuser_db) is None
    assert db.list_tasks(chat_id="200", db_path=multiuser_db) == []


def test_admin_commands_restricted_to_admin(multiuser_db):
    non_admin = _make_update(200)
    asyncio.run(telegram_bot.cmd_adminstats(non_admin, SimpleNamespace(args=[])))
    assert non_admin.message.replies == []

    admin = _make_update(100)
    asyncio.run(telegram_bot.cmd_adminstats(admin, SimpleNamespace(args=[])))
    assert "Total users: 2" in admin.message.replies[0][0]


def test_admin_password_protects_dashboard_and_api(multiuser_db, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "supersecret")
    with TestClient(app) as client:
        # /health stays public
        assert client.get("/health").status_code == 200
        # Dashboard and API require auth
        assert client.get("/").status_code == 401
        assert client.get("/api/tasks").status_code == 401
        # Valid Basic auth succeeds
        assert client.get("/", auth=("admin", "supersecret")).status_code == 200
        assert client.get("/api/tasks", auth=("admin", "supersecret")).status_code == 200
