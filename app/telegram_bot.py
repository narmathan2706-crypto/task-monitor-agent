"""Public multi-user Telegram bot (@MyTaskAgent_Narma_bot) using python-telegram-bot."""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfoNotFoundError

from dotenv import load_dotenv
from telegram import Update
from telegram.error import Conflict, Forbidden, TelegramError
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

LOCK_PATH = Path(__file__).resolve().parent.parent / "logs" / "telegram_polling.lock"
_application: Optional[Application] = None
_lock_file = None

# In-memory rate limiter: max 20 messages per 60 seconds per chat_id
RATE_LIMIT_PER_MIN = 20
_message_timestamps: dict[str, deque[float]] = defaultdict(deque)
# Pending /deleteaccount confirmations: chat_id -> expiry epoch
_pending_deletes: dict[str, float] = {}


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
        logger.warning("Could not acquire Telegram polling lock (%s); another instance may be active.", type(exc).__name__)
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


def get_admin_chat_id() -> str:
    """Return the configured admin TELEGRAM_CHAT_ID from environment."""
    return os.getenv("TELEGRAM_CHAT_ID", "").strip()


def is_admin(update: Update) -> bool:
    """Return True if the sender matches TELEGRAM_CHAT_ID."""
    admin_id = get_admin_chat_id()
    return bool(admin_id and update.effective_chat and str(update.effective_chat.id) == admin_id)


def _check_rate_limit(chat_id: str) -> bool:
    """Return True if user is within 20 messages/minute, False if rate-limited."""
    now = time.monotonic()
    dq = _message_timestamps[chat_id]
    while dq and now - dq[0] > 60.0:
        dq.popleft()
    if len(dq) >= RATE_LIMIT_PER_MIN:
        return False
    dq.append(now)
    return True


def _ensure_user(update: Update) -> Optional[dict]:
    """Ensure user exists, is not blocked, and is within rate limit."""
    if not update.effective_chat:
        return None
    cid = str(update.effective_chat.id)
    tg_user = update.effective_user
    name = (tg_user.full_name if tg_user else "") or ""
    username = (tg_user.username if tg_user else "") or ""

    user = db.get_user(cid)
    if user is None:
        user = db.upsert_user(cid, name=name, username=username)
    else:
        db.touch_user_activity(cid)

    if user.get("is_blocked"):
        logger.info("Blocked user ignored: chat_id=%s", cid)
        return None

    return user


def _format_task_line(task: dict) -> str:
    due = task.get("due_date") or "No deadline"
    return f"#{task['id']} [{task['priority'].upper()}] {task['title']} — {due} ({task['status']})"


def _help_text() -> str:
    return (
        "Commands:\n"
        "/start - Register & show welcome message\n"
        "/help - Show this command list\n"
        "/myid - Show your Telegram chat ID\n"
        "/timezone <zone> - Set timezone (e.g. Asia/Kolkata, UTC, America/New_York)\n"
        "/add <task> | <date time> - Add a task (plain parsing, no AI quota used)\n"
        "/list - Show your pending tasks with IDs\n"
        "/today - Show your tasks due today\n"
        "/done <id> - Mark your task done\n"
        "/delete <id> - Delete your task\n"
        "/deleteaccount - Permanently delete your account & all tasks\n\n"
        "Or send free text (e.g. \"remind me to submit lab record tomorrow 5pm\") "
        "to add a task using Gemini AI (max 30 AI calls/day)."
    )


async def _guard_and_limit(update: Update) -> Optional[dict]:
    """Validate user registration, block status, and rate limit before handling a command."""
    if not update.effective_chat or not update.message:
        return None
    cid = str(update.effective_chat.id)
    user = _ensure_user(update)
    if user is None:
        return None
    if not _check_rate_limit(cid):
        await update.message.reply_text("You're sending messages too fast (limit: 20/minute). Please wait a moment.")
        return None
    return user


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start: register the user and send welcome message + privacy note."""
    if not update.effective_chat or not update.message:
        return
    cid = str(update.effective_chat.id)
    tg_user = update.effective_user
    name = (tg_user.full_name if tg_user else "") or ""
    username = (tg_user.username if tg_user else "") or ""

    user = db.upsert_user(cid, name=name, username=username)
    if user.get("is_blocked"):
        return
    if not _check_rate_limit(cid):
        await update.message.reply_text("You're sending messages too fast (limit: 20/minute). Please wait a moment.")
        return

    welcome = (
        f"Welcome to Personal Task Monitor (@MyTaskAgent_Narma_bot)!\n"
        f"Your timezone is set to {user['timezone']}.\n\n"
        f"{_help_text()}\n\n"
        "Privacy note: Your tasks are stored securely to send reminders. "
        "Use /deleteaccount anytime to permanently delete your data."
    )
    await update.message.reply_text(welcome)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    await update.message.reply_text(_help_text())


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    await update.message.reply_text(f"Your chat ID: {user['chat_id']}")


async def cmd_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            f"Current timezone: {user['timezone']}\n"
            "Usage: /timezone <zone> (e.g. /timezone Asia/Kolkata or /timezone UTC)"
        )
        return
    tz_name = context.args[0].strip()
    try:
        updated = db.set_user_timezone(user["chat_id"], tz_name)
        await update.message.reply_text(f"Timezone updated to {updated['timezone']}.")
    except ZoneInfoNotFoundError:
        await update.message.reply_text(
            f"Invalid timezone '{tz_name}'. Examples: Asia/Kolkata, UTC, Europe/London, America/New_York."
        )


async def cmd_deleteaccount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    cid = user["chat_id"]
    if context.args and context.args[0].lower() == "confirm":
        if _pending_deletes.get(cid, 0) >= time.time():
            _pending_deletes.pop(cid, None)
            db.delete_user_account(cid)
            await update.message.reply_text("Your account and all tasks have been permanently deleted.")
            return
        await update.message.reply_text("Confirmation expired. Send /deleteaccount first.")
        return

    _pending_deletes[cid] = time.time() + 120
    await update.message.reply_text(
        "This will permanently delete your account and ALL your tasks.\n"
        "To confirm, send: /deleteaccount confirm (within 2 minutes)."
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /add <task> | <date time> using plain parsing (zero Gemini calls)."""
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return

    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text("Usage: /add <task> | <date time>")
        return

    if "|" in raw:
        title_part, date_part = [p.strip() for p in raw.split("|", 1)]
    else:
        title_part, date_part = raw, ""

    tz_name = user["timezone"]
    due_iso: Optional[str] = None
    if date_part:
        try:
            due_iso = db.normalize_due_date(date_part, tz_name=tz_name)
        except Exception:
            due_iso, _ = agent._resolve_relative_date(date_part, reference=db.now_in_tz(tz_name))

    try:
        created = db.create_task(
            title=title_part,
            due_date=due_iso,
            chat_id=user["chat_id"],
            tz_name=tz_name,
        )
        await update.message.reply_text(
            f"Added task #{created['id']}: {created['title']}\n"
            f"Due ({tz_name}): {created.get('due_date') or 'No deadline'}\n"
            f"Priority: {created['priority']}"
        )
    except ValueError as exc:
        await update.message.reply_text(str(exc))
    except Exception as exc:
        logger.error("Error in /add for chat_id=%s: %s", user["chat_id"], type(exc).__name__)
        await update.message.reply_text("Could not add task. Please check the format: /add <task> | <date time>")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /list: show only the sender's pending tasks with IDs."""
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return

    tasks = [
        t for t in db.list_tasks(chat_id=user["chat_id"], tz_name=user["timezone"])
        if t["status"] != "done"
    ]
    if not tasks:
        await update.message.reply_text("You have no pending tasks!")
        return
    lines = ["Your Pending Tasks:"] + [_format_task_line(t) for t in tasks[:25]]
    await update.message.reply_text("\n".join(lines))


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /today: show only the sender's tasks due today in their timezone."""
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return

    tz_name = user["timezone"]
    tasks = db.list_tasks(tab="today", chat_id=user["chat_id"], tz_name=tz_name)
    if not tasks:
        await update.message.reply_text(f"No tasks due today ({tz_name}).")
        return
    lines = [f"Today's Tasks ({tz_name}):"] + [_format_task_line(t) for t in tasks]
    await update.message.reply_text("\n".join(lines))


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /done <id> scoped strictly to sender's tasks."""
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /done <task_id>")
        return

    task_id = int(context.args[0])
    updated = db.update_task(task_id, {"status": "done"}, chat_id=user["chat_id"], tz_name=user["timezone"])
    if not updated:
        await update.message.reply_text(f"Task #{task_id} not found.")
        return
    await update.message.reply_text(f"Marked #{updated['id']} '{updated['title']}' as done.")


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete <id> scoped strictly to sender's tasks."""
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /delete <task_id>")
        return

    task_id = int(context.args[0])
    if db.delete_task(task_id, chat_id=user["chat_id"]):
        await update.message.reply_text(f"Deleted task #{task_id}.")
    else:
        await update.message.reply_text(f"Task #{task_id} not found.")


async def handle_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Parse free-text task input via Gemini (rate-limited to 30/day), save to SQLite, and confirm."""
    user = await _guard_and_limit(update)
    if not user or not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if len(text) > db.MAX_TASK_CHARS:
        await update.message.reply_text(f"Task text is too long (max {db.MAX_TASK_CHARS} characters).")
        return

    tz_name = user["timezone"]
    try:
        result = agent.parse_natural_task(text, tz_name=tz_name, chat_id=user["chat_id"])
        source = result["source"]
        if source == "quota_exceeded":
            await update.message.reply_text(
                "You've reached your daily AI limit (30/day). "
                "Please use /add <task> | <date time> for the rest of today!"
            )
            return

        parsed = result["parsed"]
        created = db.create_task(
            title=parsed["title"][: db.MAX_TASK_CHARS],
            description=parsed.get("description", ""),
            priority=parsed.get("priority", "med"),
            due_date=parsed.get("due_date"),
            status=parsed.get("status", "pending"),
            chat_id=user["chat_id"],
            tz_name=tz_name,
        )
        note = " (AI unavailable, saved using quick parser)" if source == "fallback" else ""
        await update.message.reply_text(
            f"Saved task #{created['id']}{note}:\n"
            f"Title: {created['title']}\n"
            f"Due ({tz_name}): {created.get('due_date') or 'No deadline'}\n"
            f"Priority: {created['priority']}"
        )
    except ValueError as exc:
        await update.message.reply_text(str(exc))
    except Exception as exc:
        logger.error("Failed handling free text for chat_id=%s: %s", user["chat_id"], type(exc).__name__)
        await update.message.reply_text("Sorry, I hit an error saving that task. Please try /add <task> | <date time>.")


# ---------------------------------------------------------------------------
# Admin commands (TELEGRAM_CHAT_ID only)
# ---------------------------------------------------------------------------


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    stats = db.get_admin_stats()
    await update.message.reply_text(
        "Bot Stats:\n"
        f"- Total users: {stats['total_users']}\n"
        f"- Active today: {stats['active_today']}\n"
        f"- Total tasks: {stats['total_tasks']}\n"
        f"- Open tasks: {stats['open_tasks']}"
    )


async def cmd_block(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("Usage: /block <chat_id>")
        return
    target_id = context.args[0].strip()
    updated = db.set_user_blocked(target_id, True)
    if not updated:
        await update.message.reply_text(f"User {target_id} not found.")
        return
    await update.message.reply_text(f"Blocked user {target_id}.")


async def cmd_unblock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("Usage: /unblock <chat_id>")
        return
    target_id = context.args[0].strip()
    updated = db.set_user_blocked(target_id, False)
    if not updated:
        await update.message.reply_text(f"User {target_id} not found.")
        return
    await update.message.reply_text(f"Unblocked user {target_id}.")


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    msg = " ".join(context.args).strip()
    if not msg:
        await update.message.reply_text("Usage: /broadcast <message>")
        return

    users = db.list_active_users()
    sent = 0
    failed = 0
    for u in users:
        try:
            await context.bot.send_message(chat_id=u["chat_id"], text=msg)
            sent += 1
        except Forbidden:
            db.mark_user_inactive(u["chat_id"])
            failed += 1
        except TelegramError as exc:
            logger.warning("Broadcast failed for chat_id=%s: %s", u["chat_id"], type(exc).__name__)
            failed += 1
    await update.message.reply_text(f"Broadcast complete: {sent} sent, {failed} failed.")


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log Telegram bot handler errors without crashing polling or leaking tokens/content."""
    if isinstance(context.error, Conflict):
        logger.error(
            "Telegram polling Conflict detected: another instance is already polling this bot token. "
            "Stop any local/duplicate copies and ensure numReplicas=1."
        )
        return
    logger.error("Telegram bot error: %s", type(context.error).__name__)


def build_application(token: str) -> Application:
    """Construct the python-telegram-bot Application with all handlers."""
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("timezone", cmd_timezone))
    app.add_handler(CommandHandler("deleteaccount", cmd_deleteaccount))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("block", cmd_block))
    app.add_handler(CommandHandler("unblock", cmd_unblock))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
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
        logger.error("Failed to start Telegram bot polling: %s", type(exc).__name__)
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
        logger.warning("Error stopping Telegram bot: %s", type(exc).__name__)
    finally:
        _application = None
        _release_polling_lock()
