"""Desktop and optional Telegram notification dispatcher."""

from __future__ import annotations

import logging
import os

import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def send_desktop_notification(title: str, message: str) -> bool:
    """Send a local desktop notification using plyer, failing safely if unavailable."""
    try:
        from plyer import notification

        notification.notify(
            title=title[:64],
            message=message[:250],
            app_name="Task Monitor AI",
            timeout=8,
        )
        logger.info("Desktop notification sent: %s", title)
        return True
    except Exception as exc:
        logger.warning("Desktop notification unavailable/failed: %s", exc)
        return False


def send_telegram_notification(title: str, message: str) -> bool:
    """Send a Telegram alert if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are configured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": f"{title}\n\n{message}",
    }
    try:
        resp = httpx.post(url, json=payload, timeout=10.0)
        resp.raise_for_status()
        logger.info("Telegram notification sent: %s", title)
        return True
    except Exception as exc:
        logger.warning("Telegram notification failed: %s", exc)
        return False


def send_notification(title: str, message: str) -> dict[str, bool]:
    """Dispatch a notification to desktop and optional Telegram channels."""
    desktop_ok = send_desktop_notification(title, message)
    telegram_ok = send_telegram_notification(title, message)
    return {"desktop": desktop_ok, "telegram": telegram_ok}
