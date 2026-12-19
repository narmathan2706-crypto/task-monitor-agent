"""APScheduler jobs and multi-user monitoring loop (plain Python + SQL for checks)."""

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


def _in_quiet_hours(local_now, start_str: str, end_str: str) -> bool:
    """Return True if local_now falls within quiet hours (supports overnight ranges like 22:00-07:00)."""
    if not start_str or not end_str or ":" not in start_str or ":" not in end_str:
        return False
    try:
        sh, sm = [int(x) for x in start_str.split(":", 1)]
        eh, em = [int(x) for x in end_str.split(":", 1)]
    except ValueError:
        return False
    cur = local_now.hour * 60 + local_now.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m <= end_m:
        return start_m <= cur < end_m
    return cur >= start_m or cur < end_m


def _dispatch_to_user(chat_id: str, title: str, message: str, db_path: Optional[Path] = None) -> str:
    """Send a Telegram alert to one user; mark inactive on 403 Forbidden."""
    status = notifier.send_telegram_to_chat(chat_id, title, message)
    if status == "forbidden":
        logger.warning("User chat_id=%s blocked the bot; marking inactive.", chat_id)
        db.mark_user_inactive(chat_id, db_path=db_path)
    return status


def run_monitoring_cycle(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    db_path: Optional[Path] = None,
) -> dict[str, list[dict[str, Any]]]:
    """Check 30-min due-soon, overdue (2h cooldown, max 3x), and 3-day-stale tasks.

    When notify_fn is provided (unit tests / manual endpoint), runs globally with notify_fn.
    When notify_fn is None (scheduled loop), runs per active user in each user's timezone.
    """
    if notify_fn is not None:
        due_soon = db.find_due_within_minutes(minutes=30, cooldown_minutes=30, db_path=db_path)
        overdue = db.find_overdue_tasks(cooldown_hours=2, max_alerts=3, db_path=db_path)
        stale = db.find_stale_tasks(days=3, db_path=db_path)

        for task in due_soon:
            msg = f"Due within 30 mins: '{task['title']}' (due {task['due_date']}, priority {task['priority']})"
            notify_fn("Task Due in 30 Minutes", msg)
            db.mark_notified(task["id"], "due_soon", db_path=db_path)

        for task in overdue:
            attempt = int(task.get("overdue_alert_count") or 0) + 1
            msg = (
                f"Overdue (alert {attempt}/3): '{task['title']}' "
                f"(was due {task['due_date']}, priority {task['priority']})"
            )
            notify_fn("Task Overdue", msg)
            db.mark_notified(task["id"], "overdue", db_path=db_path)

        for task in stale:
            msg = f"No progress for 3+ days: '{task['title']}' (last progress {task['last_progress_at']})"
            notify_fn("Stale Task Reminder", msg)
            db.mark_notified(task["id"], "stale", db_path=db_path)

        return {"due_soon": due_soon, "overdue": overdue, "stale": stale}

    all_due: list[dict[str, Any]] = []
    all_overdue: list[dict[str, Any]] = []
    all_stale: list[dict[str, Any]] = []

    for user in db.list_active_users(db_path=db_path):
        cid = user["chat_id"]
        tz_name = user.get("timezone") or db.DEFAULT_TZ
        try:
            local_now = db.now_in_tz(tz_name)
            local_date = local_now.strftime("%Y-%m-%d")
            quiet = _in_quiet_hours(
                local_now,
                user.get("quiet_hours_start", ""),
                user.get("quiet_hours_end", ""),
            )

            due_soon = db.find_due_within_minutes(
                minutes=30, cooldown_minutes=30, chat_id=cid, tz_name=tz_name, db_path=db_path
            )
            overdue = db.find_overdue_tasks(
                cooldown_hours=2, max_alerts=3, chat_id=cid, tz_name=tz_name, db_path=db_path
            )
            stale = db.find_stale_tasks(days=3, chat_id=cid, db_path=db_path)

            if not quiet:
                for task in due_soon:
                    msg = f"Due within 30 mins: '{task['title']}' (due {task['due_date']}, priority {task['priority']})"
                    status = _dispatch_to_user(cid, "Task Due in 30 Minutes", msg, db_path=db_path)
                    db.mark_notified(task["id"], "due_soon", db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                for task in overdue:
                    attempt = int(task.get("overdue_alert_count") or 0) + 1
                    msg = (
                        f"Overdue (alert {attempt}/3): '{task['title']}' "
                        f"(was due {task['due_date']}, priority {task['priority']})"
                    )
                    status = _dispatch_to_user(cid, "Task Overdue", msg, db_path=db_path)
                    db.mark_notified(task["id"], "overdue", db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                for task in stale:
                    msg = f"No progress for 3+ days: '{task['title']}' (last progress {task['last_progress_at']})"
                    status = _dispatch_to_user(cid, "Stale Task Reminder", msg, db_path=db_path)
                    db.mark_notified(task["id"], "stale", db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                all_due.extend(due_soon)
                all_overdue.extend(overdue)
                all_stale.extend(stale)

            # Per-user timezone 8:00 AM daily summary and 9:00 PM unfinished list
            summary_enabled = bool(user.get("daily_summary_enabled", 1))
            if summary_enabled and not quiet and local_now.hour == 8 and user.get("last_daily_summary_date") != local_date:
                today_tasks = db.list_tasks(tab="today", chat_id=cid, tz_name=tz_name, db_path=db_path)
                overdue_tasks = db.list_tasks(tab="overdue", chat_id=cid, tz_name=tz_name, db_path=db_path)
                summary = agent.generate_daily_summary(today_tasks, overdue_tasks, tz_name=tz_name)
                status = _dispatch_to_user(cid, "8 AM Daily Task Summary", summary["summary"], db_path=db_path)
                db.mark_user_summary_sent(cid, "daily", local_date, db_path=db_path)
                if status == "forbidden":
                    continue

            if local_now.hour == 21 and user.get("last_evening_summary_date") != local_date:
                unfinished = [
                    t for t in db.list_tasks(chat_id=cid, tz_name=tz_name, db_path=db_path)
                    if t["status"] != "done"
                ]
                if unfinished:
                    lines = [f"Unfinished Tasks ({len(unfinished)}):"]
                    for t in unfinished[:20]:
                        lines.append(f"- #{t['id']} {t['title']} [{t['priority']}] (due: {t.get('due_date') or 'No deadline'})")
                    text = "\n".join(lines)
                else:
                    text = "All tasks are completed for today! Great job."
                _dispatch_to_user(cid, "9 PM Unfinished Tasks", text, db_path=db_path)
                db.mark_user_summary_sent(cid, "evening", local_date, db_path=db_path)
        except StopIteration:
            continue
        except Exception as exc:
            logger.error("Monitoring error for chat_id=%s: %s", cid, type(exc).__name__)
            continue

    return {"due_soon": all_due, "overdue": all_overdue, "stale": all_stale}


def run_daily_summary(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Generate and optionally dispatch the 8 AM daily task summary."""
    today_tasks = db.list_tasks(tab="today", chat_id=chat_id, db_path=db_path)
    overdue_tasks = db.list_tasks(tab="overdue", chat_id=chat_id, db_path=db_path)
    result = agent.generate_daily_summary(today_tasks, overdue_tasks)
    if notify_fn:
        notify_fn("8 AM Daily Task Summary", result["summary"])
    return result


def run_evening_unfinished_summary(
    notify_fn: Optional[Callable[[str, str], Any]] = None,
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Generate and optionally dispatch the 9 PM list of unfinished tasks."""
    unfinished = [t for t in db.list_tasks(chat_id=chat_id, db_path=db_path) if t["status"] != "done"]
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
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Generate and optionally dispatch the weekly completed vs missed report."""
    stats = db.get_weekly_stats(chat_id=chat_id, db_path=db_path)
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
    """Register monitoring and report jobs and start APScheduler if not already running."""
    sched = get_scheduler()
    sched.add_job(
        run_monitoring_cycle,
        trigger=IntervalTrigger(minutes=1, timezone=db.IST),
        kwargs={"notify_fn": notify_fn},
        id="monitor_loop",
        replace_existing=True,
    )
    sched.add_job(
        run_daily_summary,
        trigger=CronTrigger(hour=8, minute=0, timezone=db.IST),
        kwargs={"notify_fn": notify_fn or notifier.send_notification},
        id="daily_summary",
        replace_existing=True,
    )
    sched.add_job(
        run_evening_unfinished_summary,
        trigger=CronTrigger(hour=21, minute=0, timezone=db.IST),
        kwargs={"notify_fn": notify_fn or notifier.send_notification},
        id="evening_unfinished",
        replace_existing=True,
    )
    sched.add_job(
        run_weekly_report,
        trigger=CronTrigger(day_of_week="sun", hour=9, minute=0, timezone=db.IST),
        kwargs={"notify_fn": notify_fn or notifier.send_notification},
        id="weekly_report",
        replace_existing=True,
    )
    if not sched.running:
        sched.start()
        logger.info("APScheduler started (timezone=Asia/Kolkata) with 1-minute multi-user monitor loop.")
    return sched


def stop_scheduler() -> None:
    """Shut down APScheduler cleanly."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("APScheduler stopped.")
    _scheduler = None
