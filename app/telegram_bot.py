"""Telegram bot integration (@MyTaskAgent_Narma_bot) using python-telegram-bot."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv, set_key
from telegram import Update
from telegram.error import Conflict
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app import agent, db

load_dotenv()

logger = logging.getLogger(__name__)

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
LOCK_PATH = Path(__file__).resolve().parent.parent / "logs" / "telegram_polling.lock"
_application: Optional[Application] = None
_lock_file = None


def _acquire_polling_lock() -> bool:
    """Acquire a non-blocking cross-platform file lock so only one polling instance runs."""
    global _lock_file
    if _lock_file is not None:
        return True
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = open(LOCK_PATH, "a+", encoding="utf-8")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        _lock_file = fh
        return True
    except OSError as exc:
        logger.warning("Could not acquire Telegram polling lock (%s); another instance may be active.", exc)
        return False


def _release_polling_lock() -> None:
    """Release the Telegram polling lock file if held by this process."""
    global _lock_file
    if _lock_file is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            _lock_file.seek(0)
            msvcrt.locking(_lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(_lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            _lock_file.close()
        except OSError:
            pass
        _lock_file = None


def get_saved_chat_id() -> str:
    """Return the configured TELEGRAM_CHAT_ID from environment."""
    return os.getenv("TELEGRAM_CHAT_ID", "").strip()


def save_chat_id(chat_id: int | str, env_path: Optional[Path] = None) -> str:
    """Persist TELEGRAM_CHAT_ID to .env and environment, printing it to console."""
    target_env = env_path or ENV_PATH
    chat_id_str = str(chat_id).strip()
    os.environ["TELEGRAM_CHAT_ID"] = chat_id_str
    try:
        if not target_env.exists():
            target_env.touch()
        set_key(str(target_env), "TELEGRAM_CHAT_ID", chat_id_str)
    except Exception as exc:
        logger.warning("Failed to persist TELEGRAM_CHAT_ID to %s: %s", target_env, exc)
    print(f"[Telegram] Saved TELEGRAM_CHAT_ID={chat_id_str}", flush=True)
    logger.info("Saved TELEGRAM_CHAT_ID=%s", chat_id_str)
    return chat_id_str


def is_authorized(update: Update) -> bool:
    """Allow only the saved TELEGRAM_CHAT_ID; ignore everyone else."""
    if not update.effective_chat:
        return False
    saved = get_saved_chat_id()
    if not saved:
        return False
    allowed = str(update.effective_chat.id) == saved
    if not allowed:
        logger.warning("Ignored unauthorized Telegram message from chat_id=%s", update.effective_chat.id)
    return allowed


def _format_task_line(task: dict) -> str:
    due = task.get("due_date") or "No deadline"
    return f"#{task['id']} [{task['priority'].upper()}] {task['title']} — {due} ({task['status']})"


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start: save first user's chat ID if empty, and send command list."""
    if not update.effective_chat or not update.message:
        return

    saved = get_saved_chat_id()
    incoming_id = str(update.effective_chat.id)

    if not saved:
        save_chat_id(incoming_id)
    elif incoming_id != saved:
        logger.warning("Ignored unauthorized /start from chat_id=%s", incoming_id)
        return

    welcome = (
        "Welcome to Personal Task Monitor (@MyTaskAgent_Narma_bot)!\n\n"
        "Commands:\n"
        "/start - Show this welcome & command list\n"
        "/add <task> | <date time> - Add a task (e.g. /add Lab record | Friday 5pm)\n"
        "/list - Show pending tasks with IDs\n"
        "/today - Show today's tasks\n"
        "/done <id> - Mark a task done\n"
        "/delete <id> - Delete a task\n\n"
        "Or send any free text (e.g. \"remind me to submit the lab record tomorrow 5pm\") "
        "and I will parse and save it with Gemini!"
    )
    await update.message.reply_text(welcome)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /add <task> | <date time>."""
    if not is_authorized(update) or not update.message:
        return

    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text("Usage: /add <task> | <date time>")
        return

    if "|" in raw:
        title_part, date_part = [p.strip() for p in raw.split("|", 1)]
    else:
        title_part, date_part = raw, ""

    due_iso: Optional[str] = None
    if date_part:
        try:
            due_iso = db.normalize_due_date(date_part)
        except Exception:
            due_iso, _ = agent._resolve_relative_date(date_part)
            if not due_iso:
                parsed = agent.parse_natural_task(f"{title_part} {date_part}")["parsed"]
                due_iso = parsed.get("due_date")

    try:
        created = db.create_task(title=title_part, due_date=due_iso)
        await update.message.reply_text(
            f"Added task #{created['id']}: {created['title']}\n"
            f"Due (IST): {created.get('due_date') or 'No deadline'}\n"
            f"Priority: {created['priority']}"
        )
    except Exception as exc:
        logger.exception("Error in /add: %s", exc)
        await update.message.reply_text(f"Could not add task: {exc}")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /list: show all non-done tasks with IDs."""
    if not is_authorized(update) or not update.message:
        return

    tasks = [t for t in db.list_tasks() if t["status"] != "done"]
    if not tasks:
        await update.message.reply_text("No pending tasks!")
        return
    lines = ["Pending Tasks:"] + [_format_task_line(t) for t in tasks[:25]]
    await update.message.reply_text("\n".join(lines))


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /today: show today's tasks."""
    if not is_authorized(update) or not update.message:
        return

    tasks = db.list_tasks(tab="today")
    if not tasks:
        await update.message.reply_text("No tasks due today.")
        return
    lines = ["Today's Tasks (IST):"] + [_format_task_line(t) for t in tasks]
    await update.message.reply_text("\n".join(lines))


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /done <id>."""
    if not is_authorized(update) or not update.message:
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /done <task_id>")
        return

    task_id = int(context.args[0])
    updated = db.update_task(task_id, {"status": "done"})
    if not updated:
        await update.message.reply_text(f"Task #{task_id} not found.")
        return
    await update.message.reply_text(f"Marked #{updated['id']} '{updated['title']}' as done.")


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete <id>."""
    if not is_authorized(update) or not update.message:
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /delete <task_id>")
        return

    task_id = int(context.args[0])
    if db.delete_task(task_id):
        await update.message.reply_text(f"Deleted task #{task_id}.")
    else:
        await update.message.reply_text(f"Task #{task_id} not found.")


async def handle_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Parse free-text task input via Gemini, save to SQLite, and confirm."""
    if not is_authorized(update) or not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    try:
        result = agent.parse_natural_task(text)
        parsed = result["parsed"]
        created = db.create_task(
            title=parsed["title"],
            description=parsed.get("description", ""),
            priority=parsed.get("priority", "med"),
            due_date=parsed.get("due_date"),
            status=parsed.get("status", "pending"),
        )
        await update.message.reply_text(
            f"Saved task #{created['id']} ({result['source']}):\n"
            f"Title: {created['title']}\n"
            f"Due (IST): {created.get('due_date') or 'No deadline'}\n"
            f"Priority: {created['priority']}"
        )
    except Exception as exc:
        logger.exception("Failed handling free text '%s': %s", text, exc)
        await update.message.reply_text("Sorry, I hit an error saving that task. Please try /add.")


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log Telegram bot handler errors without crashing polling."""
    if isinstance(context.error, Conflict):
        logger.error(
            "Telegram polling Conflict detected: another instance is already polling this bot token. "
            "Stop any local/duplicate copies and ensure numReplicas=1."
        )
        return
    logger.error("Telegram bot error: %s", context.error, exc_info=context.error)


def build_application(token: str) -> Application:
    """Construct the python-telegram-bot Application with all handlers."""
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_free_text))
    app.add_error_handler(_on_error)
    return app


async def start_telegram_bot() -> Optional[Application]:
    """Start Telegram bot polling inside the FastAPI asyncio event loop."""
    global _application
    if _application is not None:
        return _application

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        logger.info("TELEGRAM_BOT_TOKEN not set; Telegram polling disabled.")
        return None

    if not _acquire_polling_lock():
        logger.warning("Skipping Telegram polling start because polling lock is held by another instance.")
        return None

    try:
        _application = build_application(token)
        await _application.initialize()
        await _application.start()
        if _application.updater is not None:
            await _application.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling started (@MyTaskAgent_Narma_bot).")
        return _application
    except Conflict as exc:
        logger.error(
            "Telegram polling Conflict on startup (%s): another instance is already polling this bot token. "
            "Stop local/duplicate copies and ensure numReplicas=1.",
            exc,
        )
        _application = None
        _release_polling_lock()
        return None
    except Exception as exc:
        logger.error("Failed to start Telegram bot polling: %s", exc)
        _application = None
        _release_polling_lock()
        return None


async def stop_telegram_bot() -> None:
    """Stop Telegram bot polling cleanly."""
    global _application
    if _application is None:
        _release_polling_lock()
        return
    try:
        if _application.updater is not None and _application.updater.running:
            await _application.updater.stop()
        if _application.running:
            await _application.stop()
        await _application.shutdown()
        logger.info("Telegram bot stopped.")
    except Exception as exc:
        logger.warning("Error stopping Telegram bot: %s", exc)
    finally:
        _application = None
        _release_polling_lock()
