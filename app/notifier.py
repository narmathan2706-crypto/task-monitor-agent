"""Desktop and multi-user Telegram notification dispatcher (never logs message content or tokens)."""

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
        logger.info("Desktop notification dispatched.")
        return True
    except Exception as exc:
        logger.debug("Desktop notification unavailable: %s", type(exc).__name__)
        return False


def send_telegram_to_chat(
    chat_id: str | int,
    title: str,
    message: str,
    reply_markup: dict | None = None,
) -> str:
    """Send a Telegram alert to a specific chat_id. Returns 'sent', 'forbidden', 'unconfigured', or 'error'."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    cid = str(chat_id).strip()
    if not token or not cid:
        return "unconfigured"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict = {
        "chat_id": cid,
        "text": f"{title}\n\n{message}" if title else message,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        resp = httpx.post(url, json=payload, timeout=10.0)
        if getattr(resp, "status_code", 200) == 403:
            logger.warning("Telegram returned 403 Forbidden for chat_id=%s", cid)
            return "forbidden"
        resp.raise_for_status()
        logger.info("Telegram notification sent to chat_id=%s", cid)
        return "sent"
    except httpx.HTTPStatusError as exc:
        if exc.response is not None and exc.response.status_code == 403:
            logger.warning("Telegram returned 403 Forbidden for chat_id=%s", cid)
            return "forbidden"
        logger.warning("Telegram HTTP error for chat_id=%s: status=%s", cid, exc.response.status_code if exc.response else "unknown")
        return "error"
    except Exception as exc:
        logger.warning("Telegram notification failed for chat_id=%s: %s", cid, type(exc).__name__)
        return "error"


def send_telegram_notification(title: str, message: str) -> bool:
    """Send a Telegram alert to the configured admin TELEGRAM_CHAT_ID."""
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not chat_id:
        return False
    return send_telegram_to_chat(chat_id, title, message) == "sent"


def send_notification(title: str, message: str) -> dict[str, bool]:
    """Dispatch a notification to desktop and admin Telegram channels."""
    desktop_ok = send_desktop_notification(title, message)
    telegram_ok = send_telegram_notification(title, message)
    return {"desktop": desktop_ok, "telegram": telegram_ok}
