"""SQLite database layer for Personal Task Monitor AI Agent."""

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

IST = ZoneInfo(os.getenv("TZ", "Asia/Kolkata"))
VALID_PRIORITIES = ("low", "med", "high")
VALID_STATUSES = ("pending", "in-progress", "done")
DEFAULT_DB_PATH = Path("./tasks.db")


def now_ist() -> datetime:
    """Return the current datetime in Asia/Kolkata without microseconds."""
    return datetime.now(IST).replace(microsecond=0)


def now_ist_iso() -> str:
    """Return the current Asia/Kolkata datetime as an ISO-8601 string."""
    return now_ist().isoformat()


def normalize_due_date(due_date: Optional[str]) -> Optional[str]:
    """Normalize a due_date string into an Asia/Kolkata ISO-8601 string."""
    if due_date is None or str(due_date).strip() == "":
        return None
    raw = str(due_date).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    else:
        parsed = parsed.astimezone(IST)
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
    """Initialize the tasks table and indexes if they do not exist."""
    with get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
        # Safe migration for existing databases created before overdue_alert_count
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "overdue_alert_count" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN overdue_alert_count INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date)")
    logger.info("Database initialized at %s", db_path or get_db_path())


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite3.Row into a plain dictionary."""
    return dict(row)


def create_task(
    title: str,
    description: str = "",
    priority: str = "med",
    due_date: Optional[str] = None,
    status: str = "pending",
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Insert a new task and return the created record."""
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"Invalid priority '{priority}'. Must be one of {VALID_PRIORITIES}.")
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{status}'. Must be one of {VALID_STATUSES}.")

    normalized_due = normalize_due_date(due_date)
    now = now_ist_iso()

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO tasks (
                title, description, priority, due_date, status,
                created_at, updated_at, last_progress_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (title.strip(), description.strip(), priority, normalized_due, status, now, now, now),
        )
        task_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row)


def get_task(task_id: int, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Fetch a single task by ID."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row) if row else None


def list_tasks(
    tab: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """List tasks with optional tab (today, upcoming, overdue, completed) and field filters."""
    clauses: list[str] = []
    params: list[Any] = []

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

    now = now_ist()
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
    db_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Update allowed fields on a task and return the updated record, or None if not found."""
    existing = get_task(task_id, db_path=db_path)
    if not existing:
        return None

    allowed_fields = {"title", "description", "priority", "due_date", "status"}
    clean_updates: dict[str, Any] = {}

    for key, value in updates.items():
        if key not in allowed_fields:
            continue
        if key == "title" and value is not None:
            clean_updates["title"] = str(value).strip()
        elif key == "description" and value is not None:
            clean_updates["description"] = str(value).strip()
        elif key == "priority" and value is not None:
            if value not in VALID_PRIORITIES:
                raise ValueError(f"Invalid priority '{value}'.")
            clean_updates["priority"] = value
        elif key == "status" and value is not None:
            if value not in VALID_STATUSES:
                raise ValueError(f"Invalid status '{value}'.")
            clean_updates["status"] = value
        elif key == "due_date":
            clean_updates["due_date"] = normalize_due_date(value)

    if not clean_updates:
        return existing

    now = now_ist_iso()
    clean_updates["updated_at"] = now

    # Track progress whenever status changes or task is actively worked on
    if "status" in clean_updates and clean_updates["status"] != existing["status"]:
        clean_updates["last_progress_at"] = now
        clean_updates["notified_stale_at"] = None

    # Reset deadline alert flags if due_date is rescheduled
    if "due_date" in clean_updates and clean_updates["due_date"] != existing["due_date"]:
        clean_updates["notified_due_soon_at"] = None
        clean_updates["notified_overdue_at"] = None
        clean_updates["overdue_alert_count"] = 0

    set_clause = ", ".join(f"{col} = ?" for col in clean_updates)
    values = list(clean_updates.values()) + [task_id]

    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE tasks SET {set_clause} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row)


def delete_task(task_id: int, db_path: Optional[Path] = None) -> bool:
    """Delete a task by ID. Returns True if a row was deleted."""
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cursor.rowcount > 0


def find_due_within_minutes(
    minutes: int = 30,
    cooldown_minutes: int = 30,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done tasks due within the next `minutes` minutes."""
    now = now_ist()
    horizon = (now + timedelta(minutes=minutes)).isoformat()
    cooldown_cutoff = (now - timedelta(minutes=cooldown_minutes)).isoformat()

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status != 'done'
              AND due_date IS NOT NULL
              AND due_date >= ?
              AND due_date <= ?
              AND (notified_due_soon_at IS NULL OR notified_due_soon_at < ?)
            ORDER BY due_date ASC
            """,
            (now.isoformat(), horizon, cooldown_cutoff),
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def find_due_soon_tasks(
    hours: int = 24,
    cooldown_hours: int = 12,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done tasks due within the next `hours` that haven't been recently notified."""
    now = now_ist()
    horizon = (now + timedelta(hours=hours)).isoformat()
    cooldown_cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status != 'done'
              AND due_date IS NOT NULL
              AND due_date >= ?
              AND due_date <= ?
              AND (notified_due_soon_at IS NULL OR notified_due_soon_at < ?)
            ORDER BY due_date ASC
            """,
            (now.isoformat(), horizon, cooldown_cutoff),
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def find_overdue_tasks(
    cooldown_hours: int = 2,
    max_alerts: int = 3,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done overdue tasks eligible for re-alerting (every 2h, max 3 times)."""
    now = now_ist()
    cooldown_cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status != 'done'
              AND due_date IS NOT NULL
              AND due_date < ?
              AND COALESCE(overdue_alert_count, 0) < ?
              AND (notified_overdue_at IS NULL OR notified_overdue_at <= ?)
            ORDER BY due_date ASC
            """,
            (now.isoformat(), max_alerts, cooldown_cutoff),
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def find_stale_tasks(
    days: int = 3,
    cooldown_hours: int = 24,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Find non-done tasks with no progress for at least `days` days."""
    now = now_ist()
    stale_cutoff = (now - timedelta(days=days)).isoformat()
    cooldown_cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status != 'done'
              AND last_progress_at <= ?
              AND (notified_stale_at IS NULL OR notified_stale_at < ?)
            ORDER BY last_progress_at ASC
            """,
            (stale_cutoff, cooldown_cutoff),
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


def get_weekly_stats(db_path: Optional[Path] = None) -> dict[str, list[dict[str, Any]]]:
    """Return completed (last 7 days), missed (overdue), and open tasks for weekly reporting."""
    now = now_ist()
    week_ago = (now - timedelta(days=7)).isoformat()

    with get_connection(db_path) as conn:
        completed = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status = 'done' AND updated_at >= ?
            ORDER BY updated_at DESC
            """,
            (week_ago,),
        ).fetchall()
        missed = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status != 'done' AND due_date IS NOT NULL AND due_date < ?
            ORDER BY due_date ASC
            """,
            (now.isoformat(),),
        ).fetchall()
        pending = conn.execute(
            """
            SELECT * FROM tasks
            WHERE status != 'done'
            ORDER BY
                CASE priority WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END ASC,
                due_date ASC
            """,
        ).fetchall()

    return {
        "completed": [_row_to_dict(r) for r in completed],
        "missed": [_row_to_dict(r) for r in missed],
        "pending": [_row_to_dict(r) for r in pending],
    }

