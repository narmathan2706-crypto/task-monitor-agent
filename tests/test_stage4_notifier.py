"""Stage 4 tests: Desktop and optional Telegram notifications."""

from __future__ import annotations

from app import notifier


def test_telegram_skipped_when_unconfigured(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    assert notifier.send_telegram_notification("Test", "Hello") is False


def test_telegram_sends_when_configured(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")

    captured = {}

    class DummyResp:
        def raise_for_status(self):
            return None

    def fake_post(url, json, timeout):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return DummyResp()

    monkeypatch.setattr(notifier.httpx, "post", fake_post)
    assert notifier.send_telegram_notification("Task Due", "Submit lab record") is True
    assert "botfake-token/sendMessage" in captured["url"]
    assert captured["json"]["chat_id"] == "12345"
    assert "Submit lab record" in captured["json"]["text"]


def test_send_notification_combines_channels(monkeypatch):
    monkeypatch.setattr(notifier, "send_desktop_notification", lambda t, m: True)
    monkeypatch.setattr(notifier, "send_telegram_notification", lambda t, m: False)
    result = notifier.send_notification("Title", "Body")
    assert result == {"desktop": True, "telegram": False}
