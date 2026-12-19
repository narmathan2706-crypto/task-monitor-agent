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


def build_alert_markup(task_id: int) -> dict[str, Any]:
    """Build Telegram inline keyboard JSON for task alert messages."""
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Done", "callback_data": f"alert:done:{task_id}"},
                {"text": "💤 Snooze 10m", "callback_data": f"alert:snooze10:{task_id}"},
            ],
            [
                {"text": "⏰ Snooze 1h", "callback_data": f"alert:snooze60:{task_id}"},
                {"text": "📅 Tomorrow", "callback_data": f"alert:tomorrow:{task_id}"},
            ],
        ]
    }


def format_due_alert(task: dict[str, Any], tz_name: Optional[str] = None, now=None) -> str:
    """Format a clear due-soon alert message showing 12-hour time and time left."""
    due_disp = db.format_due_display(task.get("due_date"), tz_name=tz_name)
    time_left = db.format_time_left(task.get("due_date"), tz_name=tz_name, now=now)
    return f"⏰ {task['title']}\nDue: {due_disp}\n{time_left}"


def format_overdue_alert(task: dict[str, Any], attempt: int, tz_name: Optional[str] = None, now=None) -> str:
    """Format a clear overdue alert message showing 12-hour time and how late it is."""
    due_disp = db.format_due_display(task.get("due_date"), tz_name=tz_name)
    late = db.format_time_left(task.get("due_date"), tz_name=tz_name, now=now)
    return f"⚠️ {task['title']} (alert {attempt}/3)\nDue: {due_disp}\n{late}"


def _dispatch_to_user(
    chat_id: str,
    title: str,
    message: str,
    reply_markup: Optional[dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> str:
    """Send a Telegram alert to one user; mark inactive on 403 Forbidden."""
    status = notifier.send_telegram_to_chat(chat_id, title, message, reply_markup=reply_markup)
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

            if quiet:
                # Hold alerts during quiet hours to send after the window ends
                for task in due_soon:
                    msg = format_due_alert(task, tz_name=tz_name, now=local_now)
                    db.queue_held_alert(cid, "Task Due Soon", msg, task_id=task["id"], db_path=db_path)
                    db.mark_notified(task["id"], "due_soon", db_path=db_path)
                for task in overdue:
                    attempt = int(task.get("overdue_alert_count") or 0) + 1
                    msg = format_overdue_alert(task, attempt, tz_name=tz_name, now=local_now)
                    db.queue_held_alert(cid, "Task Overdue", msg, task_id=task["id"], db_path=db_path)
                    db.mark_notified(task["id"], "overdue", db_path=db_path)
                for task in stale:
                    due_disp = db.format_due_display(task.get("due_date"), tz_name=tz_name)
                    msg = f"No progress for 3+ days: '{task['title']}'\nDue: {due_disp}"
                    db.queue_held_alert(cid, "Stale Task Reminder", msg, task_id=task["id"], db_path=db_path)
                    db.mark_notified(task["id"], "stale", db_path=db_path)
            else:
                # Flush any alerts held during quiet hours
                held = db.pop_held_alerts(cid, db_path=db_path)
                for item in held:
                    markup = build_alert_markup(item["task_id"]) if item.get("task_id") else None
                    status = _dispatch_to_user(cid, f"(Held) {item['title']}", item["message"], reply_markup=markup, db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                for task in due_soon:
                    msg = format_due_alert(task, tz_name=tz_name, now=local_now)
                    status = _dispatch_to_user(cid, "", msg, reply_markup=build_alert_markup(task["id"]), db_path=db_path)
                    db.mark_notified(task["id"], "due_soon", db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                for task in overdue:
                    attempt = int(task.get("overdue_alert_count") or 0) + 1
                    msg = format_overdue_alert(task, attempt, tz_name=tz_name, now=local_now)
                    status = _dispatch_to_user(cid, "", msg, reply_markup=build_alert_markup(task["id"]), db_path=db_path)
                    db.mark_notified(task["id"], "overdue", db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                for task in stale:
                    due_disp = db.format_due_display(task.get("due_date"), tz_name=tz_name)
                    msg = f"💤 No progress for 3+ days: {task['title']}\nDue: {due_disp}"
                    status = _dispatch_to_user(cid, "", msg, reply_markup=build_alert_markup(task["id"]), db_path=db_path)
                    db.mark_notified(task["id"], "stale", db_path=db_path)
                    if status == "forbidden":
                        raise StopIteration()

                all_due.extend(due_soon)
                all_overdue.extend(overdue)
                all_stale.extend(stale)

            # Per-user timezone 8:00 AM daily summary, 9:00 PM unfinished list, and Sunday 8:00 PM weekly report
            summary_enabled = bool(user.get("daily_summary_enabled", 1))
            now_disp = db.format_due_display(local_now.isoformat(), tz_name=tz_name)
            if summary_enabled and not quiet and local_now.hour == 8 and user.get("last_daily_summary_date") != local_date:
                today_tasks = db.list_tasks(tab="today", chat_id=cid, tz_name=tz_name, db_path=db_path)
                overdue_tasks = db.list_tasks(tab="overdue", chat_id=cid, tz_name=tz_name, db_path=db_path)
                summary = agent.generate_daily_summary(today_tasks, overdue_tasks, tz_name=tz_name)
                header = f"Good morning! {now_disp}"
                status = _dispatch_to_user(cid, header, summary["summary"], db_path=db_path)
                db.mark_user_summary_sent(cid, "daily", local_date, db_path=db_path)
                if status == "forbidden":
                    continue

            if not quiet and local_now.hour == 21 and user.get("last_evening_summary_date") != local_date:
                unfinished = [
                    t for t in db.list_tasks(chat_id=cid, tz_name=tz_name, db_path=db_path)
                    if t["status"] != "done"
                ]
                header = f"Good evening! {now_disp}"
                if unfinished:
                    lines = [f"Unfinished Tasks ({len(unfinished)}):"]
                    for t in unfinished[:20]:
                        due_disp = db.format_due_display(t.get("due_date"), tz_name=tz_name)
                        lines.append(f"• #{t['id']} {t['title']}\n  Due: {due_disp}")
                    text = "\n".join(lines)
                else:
                    text = "All tasks are completed for today! Great job. 🎉"
                _dispatch_to_user(cid, header, text, db_path=db_path)
                db.mark_user_summary_sent(cid, "evening", local_date, db_path=db_path)

            if not quiet and local_now.weekday() == 6 and local_now.hour == 20 and user.get("last_weekly_report_date") != local_date:
                stats = db.get_weekly_stats(chat_id=cid, db_path=db_path)
                done_c = len(stats["completed"])
                missed_c = len(stats["missed"])
                motivation = agent.generate_weekly_motivation(done_c, missed_c)
                report_text = (
                    f"Completed this week: {done_c}\n"
                    f"Missed / overdue: {missed_c}\n\n"
                    f"{motivation}"
                )
                _dispatch_to_user(cid, "Weekly Report (Sunday 8 PM)", report_text, db_path=db_path)
                db.mark_user_summary_sent(cid, "weekly", local_date, db_path=db_path)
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
