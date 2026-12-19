"""Public multi-user Telegram bot (@MyTaskAgent_Narma_bot) with button-driven UI."""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfoNotFoundError

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import Conflict, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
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
# Per-user interactive state: chat_id -> {"mode": ..., "draft": ...}
_user_states: dict[str, dict[str, Any]] = {}

PAGE_SIZE = 5

MENU_BUTTON_TEXTS = {
    "➕ Add Task": "add_task",
    "Add Task": "add_task",
    "📅 Today": "list:today:0",
    "Today": "list:today:0",
    "🗓 Upcoming": "list:upcoming:0",
    "Upcoming": "list:upcoming:0",
    "⚠️ Overdue": "list:overdue:0",
    "Overdue": "list:overdue:0",
    "✅ Done Tasks": "list:completed:0",
    "Done Tasks": "list:completed:0",
    "⚙️ Settings": "settings",
    "Settings": "settings",
}


def build_main_menu_keyboard() -> InlineKeyboardMarkup:
    """Return the main inline menu keyboard."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add Task", callback_data="add_task"),
            InlineKeyboardButton("📅 Today", callback_data="list:today:0"),
        ],
        [
            InlineKeyboardButton("🗓 Upcoming", callback_data="list:upcoming:0"),
            InlineKeyboardButton("⚠️ Overdue", callback_data="list:overdue:0"),
        ],
        [
            InlineKeyboardButton("✅ Done Tasks", callback_data="list:completed:0"),
            InlineKeyboardButton("⚙️ Settings", callback_data="settings"),
        ],
    ])


def build_persistent_keyboard() -> ReplyKeyboardMarkup:
    """Return the persistent bottom reply keyboard mirroring the main menu."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("➕ Add Task"), KeyboardButton("📅 Today")],
            [KeyboardButton("🗓 Upcoming"), KeyboardButton("⚠️ Overdue")],
            [KeyboardButton("✅ Done Tasks"), KeyboardButton("⚙️ Settings")],
        ],
        resize_keyboard=True,
    )


def build_preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💾 Save", callback_data="draft:save"),
            InlineKeyboardButton("🕒 Edit time", callback_data="draft:edit_time"),
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data="draft:cancel")],
    ])


def build_pick_time_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🌆 Today evening", callback_data="time:today_evening"),
            InlineKeyboardButton("🌅 Tomorrow morning", callback_data="time:tomorrow_morning"),
        ],
        [
            InlineKeyboardButton("📆 Pick date", callback_data="time:pick_date"),
            InlineKeyboardButton("❌ Cancel", callback_data="draft:cancel"),
        ],
    ])


def build_settings_keyboard(user: dict) -> InlineKeyboardMarkup:
    summary_on = bool(user.get("daily_summary_enabled", 1))
    summary_label = "🔔 Daily summary: ON" if summary_on else "🔕 Daily summary: OFF"
    qh_start = user.get("quiet_hours_start", "")
    qh_end = user.get("quiet_hours_end", "")
    qh_label = f"🌙 Quiet hours: {qh_start}-{qh_end}" if qh_start and qh_end else "🌙 Quiet hours: OFF"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🌍 Timezone: {user['timezone']}", callback_data="set:timezone")],
        [InlineKeyboardButton(qh_label, callback_data="set:quiet_hours")],
        [InlineKeyboardButton(summary_label, callback_data="set:toggle_summary")],
        [InlineKeyboardButton("🗑 Delete my account", callback_data="set:delete_account")],
        [InlineKeyboardButton("⬅️ Main Menu", callback_data="menu")],
    ])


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
    return os.getenv("TELEGRAM_CHAT_ID", "").strip()


def is_admin(update: Update) -> bool:
    admin_id = get_admin_chat_id()
    return bool(admin_id and update.effective_chat and str(update.effective_chat.id) == admin_id)


def _check_rate_limit(chat_id: str) -> bool:
    now = time.monotonic()
    dq = _message_timestamps[chat_id]
    while dq and now - dq[0] > 60.0:
        dq.popleft()
    if len(dq) >= RATE_LIMIT_PER_MIN:
        return False
    dq.append(now)
    return True


def _ensure_user(update: Update) -> Optional[dict]:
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
    status_emoji = {"done": "✅", "in-progress": "🔄", "pending": "⏳"}.get(task["status"], "⏳")
    prio_emoji = {"high": "🔴", "med": "🟡", "low": "🟢"}.get(task["priority"], "🟡")
    due = task.get("due_date") or "No time"
    return f"{status_emoji} {prio_emoji} #{task['id']} {task['title']}\n    🕒 {due}"


def _format_draft_preview(draft: dict, tz_name: str) -> str:
    prio_emoji = {"high": "🔴", "med": "🟡", "low": "🟢"}.get(draft.get("priority", "med"), "🟡")
    due = draft.get("due_date") or "Not set"
    return (
        f"📝 Preview:\n"
        f"• {draft['title']}\n"
        f"• {prio_emoji} Priority: {draft.get('priority', 'med')}\n"
        f"• 🕒 Due ({tz_name}): {due}"
    )


def _help_text() -> str:
    return (
        "Commands (for power users):\n"
        "/start or /menu - Show buttons\n"
        "/add <task> | <date time> - Quick add\n"
        "/list - Pending tasks\n"
        "/today - Today's tasks\n"
        "/done <id> - Mark done\n"
        "/delete <id> - Delete task\n"
        "/timezone <zone> - Set timezone\n"
        "/myid - Show chat ID\n"
        "/deleteaccount - Delete your data"
    )


async def _guard_and_limit(update: Update) -> Optional[dict]:
    if not update.effective_chat or not update.message:
        return None
    cid = str(update.effective_chat.id)
    user = _ensure_user(update)
    if user is None:
        return None
    if not _check_rate_limit(cid):
        await update.message.reply_text("⏳ Too fast! Please wait a moment (limit: 20/min).")
        return None
    return user


async def _show_main_menu(message, text: str = "📌 What would you like to do?") -> None:
    await message.reply_text(text, reply_markup=build_persistent_keyboard())
    await message.reply_text("Choose an option:", reply_markup=build_main_menu_keyboard())


async def _render_task_page(message, user: dict, tab: str, page: int, edit: bool = False) -> None:
    """Render a paginated list (5 per page) with Done/Snooze/Delete buttons per task."""
    tz_name = user["timezone"]
    tasks = db.list_tasks(tab=tab, chat_id=user["chat_id"], tz_name=tz_name)
    label_map = {
        "today": "📅 Today",
        "upcoming": "🗓 Upcoming",
        "overdue": "⚠️ Overdue",
        "completed": "✅ Done Tasks",
    }
    heading = label_map.get(tab, "Tasks")

    if not tasks:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Add Task", callback_data="add_task"), InlineKeyboardButton("⬅️ Menu", callback_data="menu")]])
        text = f"{heading}\n\nNo tasks here right now. 🎉"
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.reply_text(text, reply_markup=kb)
        return

    total_pages = max(1, (len(tasks) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    slice_tasks = tasks[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    lines = [f"{heading} (page {page + 1}/{total_pages}):"]
    buttons: list[list[InlineKeyboardButton]] = []
    for t in slice_tasks:
        lines.append(_format_task_line(t))
        tid = t["id"]
        if tab != "completed":
            buttons.append([
                InlineKeyboardButton(f"✅ Done ({tid})", callback_data=f"task:done:{tid}:{tab}:{page}"),
                InlineKeyboardButton("💤 Snooze", callback_data=f"task:snooze:{tid}:{tab}:{page}"),
                InlineKeyboardButton("🗑 Delete", callback_data=f"task:del:{tid}:{tab}:{page}"),
            ])
        else:
            buttons.append([
                InlineKeyboardButton(f"🗑 Delete ({tid})", callback_data=f"task:del:{tid}:{tab}:{page}"),
            ])

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Back", callback_data=f"list:{tab}:{page - 1}"))
    if page + 1 < total_pages:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"list:{tab}:{page + 1}"))
    if nav_row:
        buttons.append(nav_row)
    buttons.append([InlineKeyboardButton("⬅️ Main Menu", callback_data="menu")])

    text = "\n".join(lines)
    kb = InlineKeyboardMarkup(buttons)
    if edit:
        await message.edit_text(text, reply_markup=kb)
    else:
        await message.reply_text(text, reply_markup=kb)


async def _send_draft_preview(message, cid: str, draft: dict, tz_name: str) -> None:
    _user_states[cid] = {"mode": "preview", "draft": draft}
    if not draft.get("due_date"):
        await message.reply_text(
            f"📝 {draft['title']}\n\nWhen is this due?",
            reply_markup=build_pick_time_keyboard(),
        )
    else:
        await message.reply_text(
            _format_draft_preview(draft, tz_name),
            reply_markup=build_preview_keyboard(),
        )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.message:
        return
    cid = str(update.effective_chat.id)
    tg_user = update.effective_user
    user = db.upsert_user(
        cid,
        name=(tg_user.full_name if tg_user else "") or "",
        username=(tg_user.username if tg_user else "") or "",
    )
    if user.get("is_blocked"):
        return
    if not _check_rate_limit(cid):
        await update.message.reply_text("⏳ Too fast! Please wait a moment (limit: 20/min).")
        return

    welcome = (
        "👋 Welcome to Personal Task Monitor!\n"
        f"🌍 Timezone: {user['timezone']}\n\n"
        "Use the buttons below — no commands needed.\n\n"
        "Privacy note: Tasks are stored to send reminders. "
        "Use Settings → Delete my account or /deleteaccount to remove everything."
    )
    await _show_main_menu(update.message, text=welcome)


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    await _show_main_menu(update.message)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    await update.message.reply_text(_help_text(), reply_markup=build_main_menu_keyboard())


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
            f"🌍 Current timezone: {user['timezone']}\nUsage: /timezone Asia/Kolkata"
        )
        return
    tz_name = context.args[0].strip()
    try:
        updated = db.set_user_timezone(user["chat_id"], tz_name)
        await update.message.reply_text(f"✅ Timezone set to {updated['timezone']}.")
    except ZoneInfoNotFoundError:
        await update.message.reply_text(f"Invalid timezone '{tz_name}'. Try Asia/Kolkata, UTC, or America/New_York.")


async def cmd_deleteaccount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    cid = user["chat_id"]
    if context.args and context.args[0].lower() == "confirm":
        if _pending_deletes.get(cid, 0) >= time.time():
            _pending_deletes.pop(cid, None)
            _user_states.pop(cid, None)
            db.delete_user_account(cid)
            await update.message.reply_text("🗑 Your account and all tasks are deleted.")
            return
        await update.message.reply_text("Confirmation expired. Send /deleteaccount first.")
        return

    _pending_deletes[cid] = time.time() + 120
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🗑 Yes, delete all", callback_data="confirm_delete_account"),
            InlineKeyboardButton("❌ Cancel", callback_data="settings"),
        ]
    ])
    await update.message.reply_text(
        "⚠️ This deletes your account and ALL your tasks.\nAre you sure?",
        reply_markup=kb,
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Power-user /add <task> | <date time> (plain parsing, zero AI quota)."""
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
        created = db.create_task(title=title_part, due_date=due_iso, chat_id=user["chat_id"], tz_name=tz_name)
        await update.message.reply_text(
            f"✅ Added #{created['id']}: {created['title']}\n🕒 {created.get('due_date') or 'No deadline'}"
        )
    except ValueError as exc:
        await update.message.reply_text(str(exc))


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    await _render_task_page(update.message, user, tab="upcoming", page=0)


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    await _render_task_page(update.message, user, tab="today", page=0)


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /done <task_id>")
        return
    updated = db.update_task(int(context.args[0]), {"status": "done"}, chat_id=user["chat_id"], tz_name=user["timezone"])
    if not updated:
        await update.message.reply_text("Task not found.")
        return
    await update.message.reply_text(f"✅ Done: #{updated['id']} {updated['title']}")


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /delete <task_id>")
        return
    if db.delete_task(int(context.args[0]), chat_id=user["chat_id"]):
        await update.message.reply_text(f"🗑 Deleted task #{context.args[0]}.")
    else:
        await update.message.reply_text("Task not found.")


# ---------------------------------------------------------------------------
# Callback button router
# ---------------------------------------------------------------------------


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    user = _ensure_user(update)
    if not user or not query.message:
        return
    cid = user["chat_id"]
    tz_name = user["timezone"]
    data = query.data

    if data == "menu":
        _user_states.pop(cid, None)
        await query.message.edit_text("📌 Choose an option:", reply_markup=build_main_menu_keyboard())
        return

    if data == "add_task":
        _user_states[cid] = {"mode": "awaiting_task"}
        await query.message.reply_text("➕ What do you want to do?\nExample: submit lab record tomorrow 5pm")
        return

    if data.startswith("list:"):
        _, tab, page_str = data.split(":", 2)
        await _render_task_page(query.message, user, tab=tab, page=int(page_str), edit=True)
        return

    if data.startswith("task:"):
        _, action, tid_str, tab, page_str = data.split(":", 4)
        tid = int(tid_str)
        if action == "done":
            db.update_task(tid, {"status": "done"}, chat_id=cid, tz_name=tz_name)
        elif action == "del":
            db.delete_task(tid, chat_id=cid)
        elif action == "snooze":
            existing = db.get_task(tid, chat_id=cid)
            if existing:
                new_due = (db.now_in_tz(tz_name) + timedelta(hours=1)).replace(minute=0, second=0).isoformat()
                db.update_task(tid, {"due_date": new_due}, chat_id=cid, tz_name=tz_name)
        await _render_task_page(query.message, user, tab=tab, page=int(page_str), edit=True)
        return

    if data == "draft:save":
        state = _user_states.pop(cid, None)
        if not state or "draft" not in state:
            await query.message.edit_text("No draft found. Tap Add Task to start.", reply_markup=build_main_menu_keyboard())
            return
        d = state["draft"]
        try:
            created = db.create_task(
                title=d["title"][: db.MAX_TASK_CHARS],
                description=d.get("description", ""),
                priority=d.get("priority", "med"),
                due_date=d.get("due_date"),
                status="pending",
                chat_id=cid,
                tz_name=tz_name,
            )
            await query.message.edit_text(
                f"✅ Saved: {created['title']}\n🕒 {created.get('due_date') or 'No time'}",
                reply_markup=build_main_menu_keyboard(),
            )
        except ValueError as exc:
            await query.message.edit_text(f"⚠️ {exc}", reply_markup=build_main_menu_keyboard())
        return

    if data == "draft:edit_time":
        state = _user_states.get(cid)
        if not state or "draft" not in state:
            await query.message.edit_text("No draft found.", reply_markup=build_main_menu_keyboard())
            return
        await query.message.edit_text("🕒 Pick a new time:", reply_markup=build_pick_time_keyboard())
        return

    if data == "draft:cancel":
        _user_states.pop(cid, None)
        await query.message.edit_text("❌ Cancelled.", reply_markup=build_main_menu_keyboard())
        return

    if data.startswith("time:"):
        choice = data.split(":", 1)[1]
        state = _user_states.get(cid)
        if not state or "draft" not in state:
            await query.message.edit_text("No draft found.", reply_markup=build_main_menu_keyboard())
            return
        now = db.now_in_tz(tz_name)
        if choice == "today_evening":
            state["draft"]["due_date"] = now.replace(hour=18, minute=0, second=0).isoformat()
            await query.message.edit_text(
                _format_draft_preview(state["draft"], tz_name),
                reply_markup=build_preview_keyboard(),
            )
        elif choice == "tomorrow_morning":
            state["draft"]["due_date"] = (now + timedelta(days=1)).replace(hour=9, minute=0, second=0).isoformat()
            await query.message.edit_text(
                _format_draft_preview(state["draft"], tz_name),
                reply_markup=build_preview_keyboard(),
            )
        elif choice == "pick_date":
            state["mode"] = "awaiting_time"
            await query.message.edit_text("📆 Type the date and time (e.g. Friday 5pm or 2026-12-25 10:00):")
        return

    if data == "settings":
        fresh = db.get_user(cid) or user
        await query.message.edit_text("⚙️ Settings:", reply_markup=build_settings_keyboard(fresh))
        return

    if data == "set:toggle_summary":
        fresh = db.toggle_daily_summary(cid) or user
        await query.message.edit_text("⚙️ Settings:", reply_markup=build_settings_keyboard(fresh))
        return

    if data == "set:timezone":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("Asia/Kolkata", callback_data="tz:Asia/Kolkata"),
                InlineKeyboardButton("UTC", callback_data="tz:UTC"),
            ],
            [
                InlineKeyboardButton("Europe/London", callback_data="tz:Europe/London"),
                InlineKeyboardButton("America/New_York", callback_data="tz:America/New_York"),
            ],
            [InlineKeyboardButton("⬅️ Back to Settings", callback_data="settings")],
        ])
        await query.message.edit_text("🌍 Choose your timezone:", reply_markup=kb)
        return

    if data.startswith("tz:"):
        tz_val = data.split(":", 1)[1]
        fresh = db.set_user_timezone(cid, tz_val) or user
        await query.message.edit_text(f"✅ Timezone: {tz_val}", reply_markup=build_settings_keyboard(fresh))
        return

    if data == "set:quiet_hours":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🌙 22:00 - 07:00", callback_data="qh:22:00:07:00"),
                InlineKeyboardButton("🌙 23:00 - 08:00", callback_data="qh:23:00:08:00"),
            ],
            [InlineKeyboardButton("🔔 Turn OFF quiet hours", callback_data="qh:off")],
            [InlineKeyboardButton("⬅️ Back to Settings", callback_data="settings")],
        ])
        await query.message.edit_text("🌙 Quiet hours pause alerts while you sleep:", reply_markup=kb)
        return

    if data.startswith("qh:"):
        if data == "qh:off":
            fresh = db.set_quiet_hours(cid, "", "") or user
        else:
            parts = data.split(":")
            fresh = db.set_quiet_hours(cid, f"{parts[1]}:{parts[2]}", f"{parts[3]}:{parts[4]}") or user
        await query.message.edit_text("⚙️ Settings updated:", reply_markup=build_settings_keyboard(fresh))
        return

    if data == "set:delete_account":
        _pending_deletes[cid] = time.time() + 120
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🗑 Yes, delete everything", callback_data="confirm_delete_account"),
                InlineKeyboardButton("❌ Cancel", callback_data="settings"),
            ]
        ])
        await query.message.edit_text("⚠️ Delete your account and ALL tasks permanently?", reply_markup=kb)
        return

    if data == "confirm_delete_account":
        if _pending_deletes.get(cid, 0) >= time.time():
            _pending_deletes.pop(cid, None)
            _user_states.pop(cid, None)
            db.delete_user_account(cid)
            await query.message.edit_text("🗑 Account and all tasks deleted. Send /start anytime to rejoin.")
        else:
            await query.message.edit_text("Confirmation expired.", reply_markup=build_main_menu_keyboard())
        return


# ---------------------------------------------------------------------------
# Free text & persistent keyboard handler
# ---------------------------------------------------------------------------


async def handle_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _guard_and_limit(update)
    if not user or not update.message or not update.message.text:
        return

    cid = user["chat_id"]
    tz_name = user["timezone"]
    text = update.message.text.strip()

    # Check persistent bottom keyboard buttons
    if text in MENU_BUTTON_TEXTS:
        action = MENU_BUTTON_TEXTS[text]
        if action == "add_task":
            _user_states[cid] = {"mode": "awaiting_task"}
            await update.message.reply_text("➕ What do you want to do?\nExample: submit lab record tomorrow 5pm")
        elif action == "settings":
            await update.message.reply_text("⚙️ Settings:", reply_markup=build_settings_keyboard(user))
        elif action.startswith("list:"):
            _, tab, page_str = action.split(":", 2)
            await _render_task_page(update.message, user, tab=tab, page=int(page_str))
        return

    state = _user_states.get(cid)
    if state and state.get("mode") == "awaiting_time" and "draft" in state:
        due_iso = None
        try:
            due_iso = db.normalize_due_date(text, tz_name=tz_name)
        except Exception:
            due_iso, _ = agent._resolve_relative_date(text, reference=db.now_in_tz(tz_name))
        if not due_iso:
            await update.message.reply_text("🤔 Couldn't read that time. Pick one:", reply_markup=build_pick_time_keyboard())
            return
        state["draft"]["due_date"] = due_iso
        await _send_draft_preview(update.message, cid, state["draft"], tz_name)
        return

    if len(text) > db.MAX_TASK_CHARS:
        await update.message.reply_text(f"⚠️ Too long (max {db.MAX_TASK_CHARS} chars).")
        return

    # If user is in Add Task flow or sends natural-language task text
    try:
        result = agent.parse_natural_task(text, tz_name=tz_name, chat_id=cid)
        if result["source"] == "quota_exceeded":
            await update.message.reply_text(
                "⏳ Daily AI limit reached (30/day). Use /add <task> | <date time> today!",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        parsed = result["parsed"]
        if state and state.get("mode") == "awaiting_task":
            await _send_draft_preview(update.message, cid, parsed, tz_name)
            return

        # Direct short unclear greeting -> show menu instead of error
        if len(text.split()) < 2 and not parsed.get("due_date"):
            await update.message.reply_text("👋 Here's your menu:", reply_markup=build_main_menu_keyboard())
            return

        await _send_draft_preview(update.message, cid, parsed, tz_name)
    except Exception as exc:
        logger.error("Failed handling free text for chat_id=%s: %s", cid, type(exc).__name__)
        await update.message.reply_text("👋 Here's your menu:", reply_markup=build_main_menu_keyboard())


# ---------------------------------------------------------------------------
# Admin commands (TELEGRAM_CHAT_ID only)
# ---------------------------------------------------------------------------


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    stats = db.get_admin_stats()
    await update.message.reply_text(
        "📊 Bot Stats:\n"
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
    updated = db.set_user_blocked(context.args[0].strip(), True)
    await update.message.reply_text(f"Blocked {context.args[0].strip()}." if updated else "User not found.")


async def cmd_unblock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("Usage: /unblock <chat_id>")
        return
    updated = db.set_user_blocked(context.args[0].strip(), False)
    await update.message.reply_text(f"Unblocked {context.args[0].strip()}." if updated else "User not found.")


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message:
        return
    msg = " ".join(context.args).strip()
    if not msg:
        await update.message.reply_text("Usage: /broadcast <message>")
        return
    sent = 0
    failed = 0
    for u in db.list_active_users():
        try:
            await context.bot.send_message(chat_id=u["chat_id"], text=msg)
            sent += 1
        except Forbidden:
            db.mark_user_inactive(u["chat_id"])
            failed += 1
        except TelegramError as exc:
            logger.warning("Broadcast failed for chat_id=%s: %s", u["chat_id"], type(exc).__name__)
            failed += 1
    await update.message.reply_text(f"Broadcast done: {sent} sent, {failed} failed.")


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        logger.error(
            "Telegram polling Conflict detected: another instance is already polling this bot token. "
            "Stop any local/duplicate copies and ensure numReplicas=1."
        )
        return
    logger.error("Telegram bot error: %s", type(context.error).__name__)


def build_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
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
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_free_text))
    app.add_error_handler(_on_error)
    return app


async def start_telegram_bot() -> Optional[Application]:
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
