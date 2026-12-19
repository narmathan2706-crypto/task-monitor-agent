"""Standalone test script to send 'Task Monitor is online' to Telegram."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from dotenv import load_dotenv
from telegram import Bot
from telegram.error import TelegramError


async def send_online_message() -> dict[str, str]:
    """Send 'Task Monitor is online' to TELEGRAM_CHAT_ID using TELEGRAM_BOT_TOKEN."""
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is empty in .env")
    if not chat_id:
        raise RuntimeError(
            "TELEGRAM_CHAT_ID is empty in .env. Start the app and send /start to @MyTaskAgent_Narma_bot first."
        )

    bot = Bot(token=token)
    msg = await bot.send_message(chat_id=chat_id, text="Task Monitor is online")
    return {"status": "sent", "chat_id": str(msg.chat_id), "message_id": str(msg.message_id)}


def test_telegram_online_message() -> None:
    """Pytest wrapper: sends live message when credentials are configured, otherwise skips."""
    load_dotenv()
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not os.getenv("TELEGRAM_CHAT_ID", "").strip():
        pytest.skip("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured in .env")
    result = asyncio.run(send_online_message())
    assert result["status"] == "sent"


if __name__ == "__main__":
    try:
        res = asyncio.run(send_online_message())
        print(f"SUCCESS: Sent 'Task Monitor is online' -> chat_id={res['chat_id']}, message_id={res['message_id']}")
    except (RuntimeError, TelegramError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
