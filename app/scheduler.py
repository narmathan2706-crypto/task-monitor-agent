"""APScheduler jobs and plain-Python/SQL monitoring loop (no LLM calls)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app import agent, db, notifier

logger = logging.getLogger(__name__)

_scheduler: Optional[AsyncIOScheduler] = None


def run_monitoring_cycle(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    db_path: Optional[Path] = None,
) -> dict[str, list[dict[str, Any]]]:
    """Check 30-min due-soon, overdue (2h cooldown, max 3x), and 3-day-stale tasks using plain SQL."""
    due_soon = db.find_due_within_minutes(minutes=30, cooldown_minutes=30, db_path=db_path)
    overdue = db.find_overdue_tasks(cooldown_hours=2, max_alerts=3, db_path=db_path)
    stale = db.find_stale_tasks(days=3, db_path=db_path)

    for task in due_soon:
        msg = f"Due within 30 mins: '{task['title']}' (due {task['due_date']}, priority {task['priority']})"
        logger.info("[MONITOR][DUE_30M] %s", msg)
        if notify_fn:
            notify_fn("Task Due in 30 Minutes", msg)
        db.mark_notified(task["id"], "due_soon", db_path=db_path)

    for task in overdue:
        attempt = int(task.get("overdue_alert_count") or 0) + 1
        msg = (
            f"Overdue (alert {attempt}/3): '{task['title']}' "
            f"(was due {task['due_date']}, priority {task['priority']})"
        )
        logger.info("[MONITOR][OVERDUE] %s", msg)
        if notify_fn:
            notify_fn("Task Overdue", msg)
        db.mark_notified(task["id"], "overdue", db_path=db_path)

    for task in stale:
        msg = f"No progress for 3+ days: '{task['title']}' (last progress {task['last_progress_at']})"
        logger.info("[MONITOR][STALE] %s", msg)
        if notify_fn:
            notify_fn("Stale Task Reminder", msg)
        db.mark_notified(task["id"], "stale", db_path=db_path)

    return {"due_soon": due_soon, "overdue": overdue, "stale": stale}


def run_daily_summary(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Generate and optionally dispatch the 8 AM IST daily task summary."""
    today_tasks = db.list_tasks(tab="today", db_path=db_path)
    overdue_tasks = db.list_tasks(tab="overdue", db_path=db_path)
    result = agent.generate_daily_summary(today_tasks, overdue_tasks)
    if notify_fn:
        notify_fn("8 AM Daily Task Summary", result["summary"])
    return result


def run_evening_unfinished_summary(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Generate and optionally dispatch the 9 PM IST list of unfinished tasks."""
    unfinished = [t for t in db.list_tasks(db_path=db_path) if t["status"] != "done"]
    if unfinished:
        lines = [f"Unfinished Tasks ({len(unfinished)}):"]
        for t in unfinished[:20]:
            due = t.get("due_date") or "No deadline"
            lines.append(f"- #{t['id']} {t['title']} [{t['priority']}] (due: {due})")
        text = "\n".join(lines)
    else:
        text = "All tasks are completed for today! Great job."

    if notify_fn:
        notify_fn("9 PM Unfinished Tasks", text)
    return {"unfinished_count": len(unfinished), "tasks": unfinished, "summary": text}


def run_weekly_report(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Generate and optionally dispatch the weekly completed vs missed report."""
    stats = db.get_weekly_stats(db_path=db_path)
    result = agent.generate_weekly_report(
        completed_tasks=stats["completed"],
        missed_tasks=stats["missed"],
        pending_tasks=stats["pending"],
    )
    if notify_fn:
        notify_fn("Weekly Task Report", result["report"])
    return result


def get_scheduler() -> AsyncIOScheduler:
    """Return the singleton AsyncIOScheduler configured for Asia/Kolkata."""
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler(timezone=db.IST)
    return _scheduler


def start_scheduler(notify_fn: Optional[Callable[[str, str], Any]] = None) -> AsyncIOScheduler:
    """Register monitoring jobs and start APScheduler if not already running."""
    sched = get_scheduler()
    active_notifier = notify_fn or notifier.send_notification
    sched.add_job(
        run_monitoring_cycle,
        trigger=IntervalTrigger(minutes=1, timezone=db.IST),
        kwargs={"notify_fn": active_notifier},
        id="monitor_loop",
        replace_existing=True,
    )
    sched.add_job(
        run_daily_summary,
        trigger=CronTrigger(hour=8, minute=0, timezone=db.IST),
        kwargs={"notify_fn": active_notifier},
        id="daily_summary",
        replace_existing=True,
    )
    sched.add_job(
        run_evening_unfinished_summary,
        trigger=CronTrigger(hour=21, minute=0, timezone=db.IST),
        kwargs={"notify_fn": active_notifier},
        id="evening_unfinished",
        replace_existing=True,
    )
    sched.add_job(
        run_weekly_report,
        trigger=CronTrigger(day_of_week="sun", hour=9, minute=0, timezone=db.IST),
        kwargs={"notify_fn": active_notifier},
        id="weekly_report",
        replace_existing=True,
    )
    if not sched.running:
        sched.start()
        logger.info("APScheduler started (timezone=Asia/Kolkata) with 1-minute monitor loop.")
    return sched


def stop_scheduler() -> None:
    """Shut down APScheduler cleanly."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("APScheduler stopped.")
    _scheduler = None
