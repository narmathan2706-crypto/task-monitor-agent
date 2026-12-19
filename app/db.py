"""SQLite database layer for multi-user Personal Task Monitor AI Agent."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_TZ = os.getenv("TZ", "Asia/Kolkata")
IST = ZoneInfo(DEFAULT_TZ)
VALID_PRIORITIES = ("low", "med", "high")
VALID_STATUSES = ("pending", "in-progress", "done")
DEFAULT_DB_PATH = Path("./tasks.db")

MAX_ACTIVE_TASKS_PER_USER = 200
MAX_TASK_CHARS = 500
MAX_GEMINI_CALLS_PER_DAY = 30


def get_zone(tz_name: Optional[str] = None) -> ZoneInfo:
    """Return a ZoneInfo for the given timezone name, defaulting to Asia/Kolkata."""
    name = (tz_name or "").strip() or DEFAULT_TZ
    return ZoneInfo(name)


def now_in_tz(tz_name: Optional[str] = None) -> datetime:
    """Return current datetime in the specified timezone without microseconds."""
    return datetime.now(get_zone(tz_name)).replace(microsecond=0)


def now_ist() -> datetime:
    """Return the current datetime in Asia/Kolkata without microseconds."""
    return datetime.now(IST).replace(microsecond=0)


def now_ist_iso() -> str:
    """Return the current Asia/Kolkata datetime as an ISO-8601 string."""
    return now_ist().isoformat()


def normalize_due_date(due_date: Optional[str], tz_name: Optional[str] = None) -> Optional[str]:
    """Normalize a due_date string into an ISO-8601 string in the target timezone."""
    if due_date is None or str(due_date).strip() == "":
        return None
    zone = get_zone(tz_name)
    raw = str(due_date).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    else:
        parsed = parsed.astimezone(zone)
    return parsed.replace(microsecond=0).isoformat()


def get_db_path() -> Path:
    """Resolve the SQLite database path from DATABASE_PATH, DB_PATH, or ./tasks.db."""
    env_path = os.getenv("DATABASE_PATH") or os.getenv("DB_PATH")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


@contextmanager
def get_connection(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Yield a SQLite connection with row_factory enabled and commit/close handling."""
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> None:
    """Initialize users and tasks tables, indexes, and safe migrations."""
    admin_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    now = now_ist_iso()

    with get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
                is_blocked INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_active_at TEXT NOT NULL,
                last_daily_summary_date TEXT,
                last_evening_summary_date TEXT,
                gemini_calls_date TEXT,
                gemini_calls_count INTEGER NOT NULL DEFAULT 0,
                daily_summary_enabled INTEGER NOT NULL DEFAULT 1,
                quiet_hours_start TEXT NOT NULL DEFAULT '',
                quiet_hours_end TEXT NOT NULL DEFAULT ''
            )
            """
        )

        # Safe migration for user preference columns
        user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "daily_summary_enabled" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN daily_summary_enabled INTEGER NOT NULL DEFAULT 1")
        if "quiet_hours_start" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN quiet_hours_start TEXT NOT NULL DEFAULT ''")
        if "quiet_hours_end" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN quiet_hours_end TEXT NOT NULL DEFAULT ''")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'med' CHECK(priority IN ('low', 'med', 'high')),
                due_date TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'in-progress', 'done')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_progress_at TEXT NOT NULL,
                notified_due_soon_at TEXT,
                notified_overdue_at TEXT,
                notified_stale_at TEXT,
                overdue_alert_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "overdue_alert_count" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN overdue_alert_count INTEGER NOT NULL DEFAULT 0")
        if "chat_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN chat_id TEXT NOT NULL DEFAULT ''")

        # Migrate legacy tasks without chat_id to admin TELEGRAM_CHAT_ID if configured
        if admin_chat_id:
            conn.execute(
                "UPDATE tasks SET chat_id = ? WHERE chat_id = '' OR chat_id IS NULL",
                (admin_chat_id,),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO users (chat_id, name, username, timezone, created_at, last_active_at)
                VALUES (?, 'Admin', '', 'Asia/Kolkata', ?, ?)
                """,
                (admin_chat_id, now, now),
            )

        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_chat_id ON tasks(chat_id)")
    logger.info("Database initialized at %s", db_path or get_db_path())


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite3.Row into a plain dictionary."""
    return dict(row)


# ---------------------------------------------------------------------------
# User management
# ---------------------------------------------------------------------------


def upsert_user(
    chat_id: str | int,
    name: str = "",
    username: str = "",
    timezone: str = "Asia/Kolkata",
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Register a user on /start or update their profile and last_active_at."""
    cid = str(chat_id).strip()
    now = now_ist_iso()
    with get_connection(db_path) as conn:
        existing = conn.execute("SELECT * FROM users WHERE chat_id = ?", (cid,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE users
                SET name = COALESCE(NULLIF(?, ''), name),
                    username = COALESCE(NULLIF(?, ''), username),
                    is_active = 1,
                    last_active_at = ?
                WHERE chat_id = ?
                """,
                (name.strip(), username.strip(), now, cid),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (chat_id, name, username, timezone, is_active, created_at, last_active_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (cid, name.strip(), username.strip(), timezone, now, now),
            )
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (cid,)).fetchone()
    return _row_to_dict(row)


def get_user(chat_id: str | int, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Fetch a user by chat_id."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (str(chat_id).strip(),)).fetchone()
    return _row_to_dict(row) if row else None


def touch_user_activity(chat_id: str | int, db_path: Optional[Path] = None) -> None:
    """Update last_active_at for an existing user."""
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE users SET last_active_at = ?, is_active = 1 WHERE chat_id = ?",
            (now_ist_iso(), str(chat_id).strip()),
        )


def set_user_timezone(chat_id: str | int, tz_name: str, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Validate and update a user's timezone."""
    ZoneInfo(tz_name)  # Raises ZoneInfoNotFoundError if invalid
    cid = str(chat_id).strip()
    with get_connection(db_path) as conn:
        conn.execute("UPDATE users SET timezone = ? WHERE chat_id = ?", (tz_name, cid))
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (cid,)).fetchone()
    return _row_to_dict(row) if row else None


def set_user_blocked(chat_id: str | int, blocked: bool, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Block or unblock a user by chat_id."""
    cid = str(chat_id).strip()
    with get_connection(db_path) as conn:
        conn.execute("UPDATE users SET is_blocked = ? WHERE chat_id = ?", (1 if blocked else 0, cid))
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (cid,)).fetchone()
    return _row_to_dict(row) if row else None


def toggle_daily_summary(chat_id: str | int, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Toggle a user's daily_summary_enabled setting."""
    cid = str(chat_id).strip()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE users SET daily_summary_enabled = CASE WHEN COALESCE(daily_summary_enabled, 1) = 1 THEN 0 ELSE 1 END WHERE chat_id = ?",
            (cid,),
        )
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (cid,)).fetchone()
    return _row_to_dict(row) if row else None


def set_quiet_hours(
    chat_id: str | int,
    start: str,
    end: str,
    db_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Set or clear a user's quiet hours (e.g. '22:00', '07:00', or '', '')."""
    cid = str(chat_id).strip()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE users SET quiet_hours_start = ?, quiet_hours_end = ? WHERE chat_id = ?",
            (start.strip(), end.strip(), cid),
        )
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (cid,)).fetchone()
    return _row_to_dict(row) if row else None


def mark_user_inactive(chat_id: str | int, db_path: Optional[Path] = None) -> None:
    """Mark a user inactive when Telegram returns Forbidden (bot blocked by user)."""
    with get_connection(db_path) as conn:
        conn.execute("UPDATE users SET is_active = 0 WHERE chat_id = ?", (str(chat_id).strip(),))


def delete_user_account(chat_id: str | int, db_path: Optional[Path] = None) -> bool:
    """Delete all tasks and user record for chat_id."""
    cid = str(chat_id).strip()
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM tasks WHERE chat_id = ?", (cid,))
        cursor = conn.execute("DELETE FROM users WHERE chat_id = ?", (cid,))
        return cursor.rowcount > 0


def list_active_users(db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Return all active, non-blocked users."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM users WHERE is_active = 1 AND is_blocked = 0 ORDER BY created_at ASC"
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def mark_user_summary_sent(
    chat_id: str | int,
    kind: str,
    local_date: str,
    db_path: Optional[Path] = None,
) -> None:
    """Record the local date for which daily or evening summary was sent."""
    col = "last_daily_summary_date" if kind == "daily" else "last_evening_summary_date"
    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE users SET {col} = ? WHERE chat_id = ?", (local_date, str(chat_id).strip()))


def consume_gemini_quota(
    chat_id: str | int,
    limit: int = MAX_GEMINI_CALLS_PER_DAY,
    db_path: Optional[Path] = None,
) -> bool:
    """Increment and check daily Gemini call quota for a user. Returns True if allowed."""
    cid = str(chat_id).strip()
    today_str = now_ist().strftime("%Y-%m-%d")
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT gemini_calls_date, gemini_calls_count FROM users WHERE chat_id = ?",
            (cid,),
        ).fetchone()
        if not row:
            return True
        if row["gemini_calls_date"] != today_str:
            conn.execute(
                "UPDATE users SET gemini_calls_date = ?, gemini_calls_count = 1 WHERE chat_id = ?",
                (today_str, cid),
            )
            return True
        if int(row["gemini_calls_count"] or 0) >= limit:
            return False
        conn.execute(
            "UPDATE users SET gemini_calls_count = gemini_calls_count + 1 WHERE chat_id = ?",
            (cid,),
        )
        return True


def get_admin_stats(db_path: Optional[Path] = None) -> dict[str, int]:
    """Return global user and task counts for the admin /stats command."""
    today_prefix = now_ist().strftime("%Y-%m-%d")
    with get_connection(db_path) as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE last_active_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()[0]
        total_tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        open_tasks = conn.execute("SELECT COUNT(*) FROM tasks WHERE status != 'done'").fetchone()[0]
    return {
        "total_users": int(total_users),
        "active_today": int(active_today),
        "total_tasks": int(total_tasks),
        "open_tasks": int(open_tasks),
    }


# ---------------------------------------------------------------------------
# Task CRUD & isolated queries
# ---------------------------------------------------------------------------


def count_active_tasks(chat_id: str | int, db_path: Optional[Path] = None) -> int:
    """Count non-done tasks belonging to a user."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE chat_id = ? AND status != 'done'",
            (str(chat_id).strip(),),
        ).fetchone()
    return int(row[0])


def create_task(
    title: str,
    description: str = "",
    priority: str = "med",
    due_date: Optional[str] = None,
    status: str = "pending",
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Insert a new task scoped to chat_id and return the created record."""
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"Invalid priority '{priority}'. Must be one of {VALID_PRIORITIES}.")
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{status}'. Must be one of {VALID_STATUSES}.")

    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Task title cannot be empty.")
    if len(clean_title) > MAX_TASK_CHARS:
        raise ValueError(f"Task title must be at most {MAX_TASK_CHARS} characters.")

    cid = str(chat_id).strip() if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if cid and status != "done" and count_active_tasks(cid, db_path=db_path) >= MAX_ACTIVE_TASKS_PER_USER:
        raise ValueError(f"Active task limit ({MAX_ACTIVE_TASKS_PER_USER}) reached. Complete or delete old tasks first.")

    normalized_due = normalize_due_date(due_date, tz_name=tz_name)
    now = now_ist_iso()

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO tasks (
                chat_id, title, description, priority, due_date, status,
                created_at, updated_at, last_progress_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, clean_title, description.strip()[:2000], priority, normalized_due, status, now, now, now),
        )
        task_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row)


def get_task(
    task_id: int,
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Fetch a single task by ID, optionally scoped to chat_id."""
    with get_connection(db_path) as conn:
        if chat_id is not None:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND chat_id = ?",
                (task_id, str(chat_id).strip()),
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row) if row else None


def list_tasks(
    tab: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """List tasks scoped to chat_id (when provided) with optional tab/status/priority filters."""
    clauses: list[str] = []
    params: list[Any] = []

    if chat_id is not None:
        clauses.append("chat_id = ?")
        params.append(str(chat_id).strip())

    if status:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'.")
        clauses.append("status = ?")
        params.append(status)

    if priority:
        if priority not in VALID_PRIORITIES:
            raise ValueError(f"Invalid priority '{priority}'.")
        clauses.append("priority = ?")
        params.append(priority)

    now = now_in_tz(tz_name)
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_today = start_of_today + timedelta(days=1) - timedelta(seconds=1)

    if tab == "today":
        clauses.append("status != 'done'")
        clauses.append("due_date IS NOT NULL AND due_date >= ? AND due_date <= ?")
        params.extend([start_of_today.isoformat(), end_of_today.isoformat()])
    elif tab == "upcoming":
        clauses.append("status != 'done'")
        clauses.append("(due_date IS NULL OR due_date > ?)")
        params.append(end_of_today.isoformat())
    elif tab == "overdue":
        clauses.append("status != 'done'")
        clauses.append("due_date IS NOT NULL AND due_date < ?")
        params.append(now.isoformat())
    elif tab == "completed":
        clauses.append("status = 'done'")
    elif tab not in (None, "", "all"):
        raise ValueError(f"Invalid tab '{tab}'. Must be today, upcoming, overdue, completed, or all.")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"""
        SELECT * FROM tasks
        {where_sql}
        ORDER BY
            CASE WHEN status = 'done' THEN 1 ELSE 0 END ASC,
            CASE WHEN due_date IS NULL THEN 1 ELSE 0 END ASC,
            due_date ASC,
            CASE priority WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END ASC,
            id DESC
    """

    with get_connection(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_dict(row) for row in rows]


def update_task(
    task_id: int,
    updates: dict[str, Any],
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Update allowed fields on a task (scoped to chat_id if provided)."""
    existing = get_task(task_id, chat_id=chat_id, db_path=db_path)
    if not existing:
        return None

    allowed_fields = {"title", "description", "priority", "due_date", "status"}
    clean_updates: dict[str, Any] = {}

    for key, value in updates.items():
        if key not in allowed_fields:
            continue
        if key == "title" and value is not None:
            t = str(value).strip()
            if len(t) > MAX_TASK_CHARS:
                raise ValueError(f"Task title must be at most {MAX_TASK_CHARS} characters.")
            clean_updates["title"] = t
        elif key == "description" and value is not None:
            clean_updates["description"] = str(value).strip()[:2000]
        elif key == "priority" and value is not None:
            if value not in VALID_PRIORITIES:
                raise ValueError(f"Invalid priority '{value}'.")
            clean_updates["priority"] = value
        elif key == "status" and value is not None:
            if value not in VALID_STATUSES:
                raise ValueError(f"Invalid status '{value}'.")
            clean_updates["status"] = value
        elif key == "due_date":
            clean_updates["due_date"] = normalize_due_date(value, tz_name=tz_name)

    if not clean_updates:
        return existing

    now = now_ist_iso()
    clean_updates["updated_at"] = now

    if "status" in clean_updates and clean_updates["status"] != existing["status"]:
        clean_updates["last_progress_at"] = now
        clean_updates["notified_stale_at"] = None

    if "due_date" in clean_updates and clean_updates["due_date"] != existing["due_date"]:
        clean_updates["notified_due_soon_at"] = None
        clean_updates["notified_overdue_at"] = None
        clean_updates["overdue_alert_count"] = 0

    set_clause = ", ".join(f"{col} = ?" for col in clean_updates)
    values = list(clean_updates.values()) + [task_id]

    with get_connection(db_path) as conn:
        if chat_id is not None:
            conn.execute(f"UPDATE tasks SET {set_clause} WHERE id = ? AND chat_id = ?", values + [str(chat_id).strip()])
        else:
            conn.execute(f"UPDATE tasks SET {set_clause} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row)


def delete_task(
    task_id: int,
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Delete a task by ID, scoped to chat_id when provided."""
    with get_connection(db_path) as conn:
        if chat_id is not None:
            cursor = conn.execute(
                "DELETE FROM tasks WHERE id = ? AND chat_id = ?",
                (task_id, str(chat_id).strip()),
            )
        else:
            cursor = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cursor.rowcount > 0


def find_due_within_minutes(
    minutes: int = 30,
    cooldown_minutes: int = 30,
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done tasks due within the next `minutes` minutes."""
    now = now_in_tz(tz_name)
    horizon = (now + timedelta(minutes=minutes)).isoformat()
    cooldown_cutoff = (now_ist() - timedelta(minutes=cooldown_minutes)).isoformat()

    chat_clause = "AND chat_id = ?" if chat_id is not None else ""
    params: list[Any] = [now.isoformat(), horizon, cooldown_cutoff]
    if chat_id is not None:
        params.append(str(chat_id).strip())

    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status != 'done'
              AND due_date IS NOT NULL
              AND due_date >= ?
              AND due_date <= ?
              AND (notified_due_soon_at IS NULL OR notified_due_soon_at < ?)
              {chat_clause}
            ORDER BY due_date ASC
            """,
            params,
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def find_due_soon_tasks(
    hours: int = 24,
    cooldown_hours: int = 12,
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done tasks due within the next `hours`."""
    now = now_in_tz(tz_name)
    horizon = (now + timedelta(hours=hours)).isoformat()
    cooldown_cutoff = (now_ist() - timedelta(hours=cooldown_hours)).isoformat()

    chat_clause = "AND chat_id = ?" if chat_id is not None else ""
    params: list[Any] = [now.isoformat(), horizon, cooldown_cutoff]
    if chat_id is not None:
        params.append(str(chat_id).strip())

    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status != 'done'
              AND due_date IS NOT NULL
              AND due_date >= ?
              AND due_date <= ?
              AND (notified_due_soon_at IS NULL OR notified_due_soon_at < ?)
              {chat_clause}
            ORDER BY due_date ASC
            """,
            params,
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def find_overdue_tasks(
    cooldown_hours: int = 2,
    max_alerts: int = 3,
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done overdue tasks eligible for re-alerting (every 2h, max 3 times)."""
    now = now_in_tz(tz_name)
    cooldown_cutoff = (now_ist() - timedelta(hours=cooldown_hours)).isoformat()

    chat_clause = "AND chat_id = ?" if chat_id is not None else ""
    params: list[Any] = [now.isoformat(), max_alerts, cooldown_cutoff]
    if chat_id is not None:
        params.append(str(chat_id).strip())

    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status != 'done'
              AND due_date IS NOT NULL
              AND due_date < ?
              AND COALESCE(overdue_alert_count, 0) < ?
              AND (notified_overdue_at IS NULL OR notified_overdue_at <= ?)
              {chat_clause}
            ORDER BY due_date ASC
            """,
            params,
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def find_stale_tasks(
    days: int = 3,
    cooldown_hours: int = 24,
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done tasks with no progress for at least `days` days."""
    now = now_ist()
    stale_cutoff = (now - timedelta(days=days)).isoformat()
    cooldown_cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()

    chat_clause = "AND chat_id = ?" if chat_id is not None else ""
    params: list[Any] = [stale_cutoff, cooldown_cutoff]
    if chat_id is not None:
        params.append(str(chat_id).strip())

    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status != 'done'
              AND last_progress_at <= ?
              AND (notified_stale_at IS NULL OR notified_stale_at < ?)
              {chat_clause}
            ORDER BY last_progress_at ASC
            """,
            params,
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def mark_notified(
    task_id: int,
    kind: str,
    db_path: Optional[Path] = None,
) -> None:
    """Record the notification timestamp for due_soon, overdue, or stale alerts."""
    column_map = {
        "due_soon": "notified_due_soon_at",
        "overdue": "notified_overdue_at",
        "stale": "notified_stale_at",
    }
    column = column_map.get(kind)
    if not column:
        raise ValueError(f"Unknown notification kind '{kind}'.")

    with get_connection(db_path) as conn:
        if kind == "overdue":
            conn.execute(
                """
                UPDATE tasks
                SET notified_overdue_at = ?,
                    overdue_alert_count = COALESCE(overdue_alert_count, 0) + 1
                WHERE id = ?
                """,
                (now_ist_iso(), task_id),
            )
        else:
            conn.execute(
                f"UPDATE tasks SET {column} = ? WHERE id = ?",
                (now_ist_iso(), task_id),
            )


def get_weekly_stats(
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return completed (last 7 days), missed (overdue), and open tasks for weekly reporting."""
    now = now_ist()
    week_ago = (now - timedelta(days=7)).isoformat()
    chat_clause = "AND chat_id = ?" if chat_id is not None else ""
    cid_param = [str(chat_id).strip()] if chat_id is not None else []

    with get_connection(db_path) as conn:
        completed = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status = 'done' AND updated_at >= ? {chat_clause}
            ORDER BY updated_at DESC
            """,
            [week_ago] + cid_param,
        ).fetchall()
        missed = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status != 'done' AND due_date IS NOT NULL AND due_date < ? {chat_clause}
            ORDER BY due_date ASC
            """,
            [now.isoformat()] + cid_param,
        ).fetchall()
        pending = conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE status != 'done' {chat_clause}
            ORDER BY
                CASE priority WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END ASC,
                due_date ASC
            """,
            cid_param,
        ).fetchall()

    return {
        "completed": [_row_to_dict(r) for r in completed],
        "missed": [_row_to_dict(r) for r in missed],
        "pending": [_row_to_dict(r) for r in pending],
    }
