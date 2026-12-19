"""Gemini AI integration with retry, structured JSON output, and deterministic fallback."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Literal, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app import db

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-2.5-flash"

WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}


class ParsedTask(BaseModel):
    """Structured task output expected from Gemini."""

    title: str = Field(..., description="Short, actionable task title without date/time filler.")
    description: str = Field(default="", description="Optional extra context or details.")
    priority: Literal["low", "med", "high"] = Field(default="med")
    due_date: Optional[str] = Field(
        default=None,
        description="ISO-8601 datetime in the user's timezone, or null if no deadline mentioned.",
    )
    status: Literal["pending", "in-progress", "done"] = Field(default="pending")
    recurrence: str = Field(default="", description="Optional: daily, weekly:mon,wed, monthly, or empty.")
    tags: str = Field(default="", description="Optional comma-separated lowercase tags without #.")


class PhotoTaskList(BaseModel):
    """Structured list of tasks extracted from a photo."""

    tasks: list[ParsedTask] = Field(default_factory=list)


class ChatAction(BaseModel):
    """Structured intent/action output for the task chat interface."""

    action: Literal["query_today", "query_overdue", "query_all", "reschedule", "update_status", "create", "answer"]
    task_id: Optional[int] = Field(default=None, description="ID of the target task if updating/rescheduling.")
    new_due_date: Optional[str] = Field(
        default=None,
        description="New ISO-8601 due_date in Asia/Kolkata (+05:30) for reschedule.",
    )
    new_status: Optional[Literal["pending", "in-progress", "done"]] = None
    new_task: Optional[ParsedTask] = None
    reply: str = Field(..., description="Helpful natural-language reply to the user.")


def _get_model_name() -> str:
    return os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def _get_client() -> Optional[genai.Client]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        return None
    return genai.Client(api_key=api_key)


def _call_gemini_structured(
    prompt: str,
    schema: type[BaseModel],
    max_retries: int = 2,
) -> Optional[dict[str, Any]]:
    """Call Gemini with structured JSON output, exponential backoff retry, and safe failure."""
    client = _get_client()
    if client is None:
        logger.warning("GEMINI_API_KEY not configured; using fallback.")
        return None

    model_name = _get_model_name()
    delay = 1.0

    for attempt in range(max_retries + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=0.1,
                ),
            )
            raw_text = (response.text or "").strip()
            if not raw_text:
                raise ValueError("Empty response from Gemini")
            return json.loads(raw_text)
        except Exception as exc:
            logger.warning(
                "Gemini call failed (attempt %d/%d, model=%s): %s",
                attempt + 1,
                max_retries + 1,
                model_name,
                exc,
            )
            if attempt < max_retries:
                time.sleep(delay)
                delay *= 2
    return None


def _call_gemini_text(prompt: str, max_retries: int = 2) -> Optional[str]:
    """Call Gemini for plain text output with exponential backoff retry and safe failure."""
    client = _get_client()
    if client is None:
        return None

    model_name = _get_model_name()
    delay = 1.0

    for attempt in range(max_retries + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.3),
            )
            raw_text = (response.text or "").strip()
            if not raw_text:
                raise ValueError("Empty response from Gemini")
            return raw_text
        except Exception as exc:
            logger.warning(
                "Gemini text call failed (attempt %d/%d, model=%s): %s",
                attempt + 1,
                max_retries + 1,
                model_name,
                exc,
            )
            if attempt < max_retries:
                time.sleep(delay)
                delay *= 2
    return None


def _extract_time(text: str) -> tuple[int, int, str]:
    """Extract time like '5pm', '5:30 pm', or '17:00' from text, returning (hour, minute, cleaned)."""
    pattern_12h = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", re.IGNORECASE)
    match = pattern_12h.search(text)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        meridiem = match.group(3).lower()
        if meridiem == "pm" and hour != 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        cleaned = (text[: match.start()] + text[match.end() :]).strip()
        return hour, minute, cleaned

    pattern_24h = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
    match_24 = pattern_24h.search(text)
    if match_24:
        hour = int(match_24.group(1))
        minute = int(match_24.group(2))
        cleaned = (text[: match_24.start()] + text[match_24.end() :]).strip()
        return hour, minute, cleaned

    return 17, 0, text


def _resolve_relative_date(text: str, reference: Optional[datetime] = None) -> tuple[Optional[str], str]:
    """Resolve simple date phrases ('today', 'tomorrow', weekday names) into Asia/Kolkata ISO."""
    now = reference or db.now_ist()
    hour, minute, working = _extract_time(text)
    target_date: Optional[datetime] = None

    if re.search(r"\btoday\b", working, re.IGNORECASE):
        target_date = now
        working = re.sub(r"\btoday\b", "", working, flags=re.IGNORECASE).strip()
    elif re.search(r"\btomorrow\b", working, re.IGNORECASE):
        target_date = now + timedelta(days=1)
        working = re.sub(r"\btomorrow\b", "", working, flags=re.IGNORECASE).strip()
    else:
        day_pattern = re.compile(
            r"\b(?:on\s+|next\s+|this\s+)?(" + "|".join(WEEKDAYS.keys()) + r")\b",
            re.IGNORECASE,
        )
        match = day_pattern.search(working)
        if match:
            target_wd = WEEKDAYS[match.group(1).lower()]
            days_ahead = (target_wd - now.weekday()) % 7
            if days_ahead == 0:
                candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if candidate <= now:
                    days_ahead = 7
            target_date = now + timedelta(days=days_ahead)
            working = (working[: match.start()] + working[match.end() :]).strip()

    if target_date is None:
        return None, text.strip()

    resolved = target_date.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return resolved.isoformat(), re.sub(r"\s{2,}", " ", working).strip(" ,.-")


def _fallback_parse_task(text: str, reference: Optional[datetime] = None) -> dict[str, Any]:
    """Deterministic fallback parser when Gemini is unavailable."""
    cleaned = re.sub(
        r"^(?:please\s+)?(?:remind\s+me\s+to|remember\s+to|add\s+task:?|task:?)\s+",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    )

    priority = "med"
    if re.search(r"\b(urgent|asap|high\s*priority|important|critical)\b", cleaned, re.IGNORECASE):
        priority = "high"
    elif re.search(r"\b(low\s*priority|whenever|optional)\b", cleaned, re.IGNORECASE):
        priority = "low"

    due_iso, title = _resolve_relative_date(cleaned, reference=reference)
    title = re.sub(r"\s+(?:by|at|on|before)$", "", title, flags=re.IGNORECASE).strip()
    if not title:
        title = text.strip()[:120]

    return {
        "title": title[0].upper() + title[1:] if title else "Untitled task",
        "description": "",
        "priority": priority,
        "due_date": due_iso,
        "status": "pending",
    }


def parse_natural_task(
    text: str,
    tz_name: Optional[str] = None,
    chat_id: Optional[str | int] = None,
    db_path=None,
) -> dict[str, Any]:
    """Parse a natural language task description into structured JSON using Gemini + fallback."""
    now = db.now_in_tz(tz_name)
    effective_tz = (tz_name or "").strip() or db.DEFAULT_TZ

    if chat_id is not None and not db.consume_gemini_quota(chat_id, db_path=db_path):
        parsed = _fallback_parse_task(text, reference=now)
        return {"parsed": parsed, "source": "quota_exceeded"}

    prompt = (
        "You are a task parser. Convert the user's natural-language request into a structured task JSON.\n"
        f"Current date and time in {effective_tz}: {now.isoformat()} ({now.strftime('%A')}).\n"
        "Rules:\n"
        "- Extract a concise actionable 'title' without date/time filler words.\n"
        "- 'priority' must be one of: low, med, high (default 'med').\n"
        "- 'status' must be one of: pending, in-progress, done (default 'pending').\n"
        f"- Resolve relative dates (e.g. 'Friday 5pm', 'tomorrow', 'next Monday') into an ISO-8601 "
        f"string in timezone {effective_tz}. If no time is given, default to 17:00.\n"
        "- If no date is mentioned, set due_date to null.\n\n"
        f"User input: {text}"
    )

    parsed = _call_gemini_structured(prompt, ParsedTask)
    source = "gemini"
    if parsed is None:
        parsed = _fallback_parse_task(text, reference=now)
        source = "fallback"
    else:
        try:
            parsed["due_date"] = db.normalize_due_date(parsed.get("due_date"), tz_name=effective_tz)
        except Exception:
            parsed["due_date"] = _fallback_parse_task(text, reference=now)["due_date"]

    return {"parsed": parsed, "source": source}


def _pick_top_priorities(today_tasks: list[dict[str, Any]], overdue_tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Select top 3 priority tasks (overdue + high priority first)."""
    priority_rank = {"high": 0, "med": 1, "low": 2}
    combined = {t["id"]: t for t in overdue_tasks + today_tasks}
    ordered = sorted(
        combined.values(),
        key=lambda t: (
            0 if t in overdue_tasks else 1,
            priority_rank.get(t.get("priority", "med"), 1),
            t.get("due_date") or "9999",
        ),
    )
    return ordered[:3]


def generate_daily_summary(
    today_tasks: list[dict[str, Any]],
    overdue_tasks: list[dict[str, Any]],
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Generate an 8 AM daily briefing covering today's tasks, overdue items, and suggested order."""
    top_3 = _pick_top_priorities(today_tasks, overdue_tasks)
    effective_tz = (tz_name or "").strip() or db.DEFAULT_TZ
    now = db.now_in_tz(effective_tz)

    fallback_lines = [
        f"Daily Task Summary ({now.strftime('%a, %d %b %Y')} {effective_tz})",
        f"- Due today: {len(today_tasks)}",
        f"- Overdue: {len(overdue_tasks)}",
        "Suggested Order (Top Priorities):",
    ]
    if top_3:
        for idx, t in enumerate(top_3, 1):
            fallback_lines.append(f"  {idx}. {t['title']} [{t['priority']}] (due: {t.get('due_date') or 'no deadline'})")
    else:
        fallback_lines.append("  No urgent tasks today. Great time to get ahead!")
    fallback_text = "\n".join(fallback_lines)

    if not today_tasks and not overdue_tasks:
        return {
            "summary": fallback_text,
            "today_count": 0,
            "overdue_count": 0,
            "top_priorities": [],
            "source": "fallback",
        }

    prompt = (
        f"Create a crisp, encouraging morning task briefing for {now.strftime('%A, %d %b %Y')} ({effective_tz}).\n"
        f"Today's tasks ({len(today_tasks)}): {json.dumps(today_tasks, ensure_ascii=False)}\n"
        f"Overdue tasks ({len(overdue_tasks)}): {json.dumps(overdue_tasks, ensure_ascii=False)}\n"
        f"Top 3 priorities: {json.dumps(top_3, ensure_ascii=False)}\n"
        "Include: 1) Today's count, 2) Overdue items, 3) Your suggested order of tasks for today. Keep it under 150 words."
    )
    ai_text = _call_gemini_text(prompt)
    return {
        "summary": ai_text or fallback_text,
        "today_count": len(today_tasks),
        "overdue_count": len(overdue_tasks),
        "top_priorities": top_3,
        "source": "gemini" if ai_text else "fallback",
    }


def generate_weekly_report(
    completed_tasks: list[dict[str, Any]],
    missed_tasks: list[dict[str, Any]],
    pending_tasks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Generate a weekly completed vs. missed report with practical suggestions."""
    completed_count = len(completed_tasks)
    missed_count = len(missed_tasks)
    total = completed_count + missed_count
    completion_rate = round((completed_count / total) * 100, 1) if total > 0 else 100.0

    suggestions: list[str] = []
    if missed_count > 0:
        suggestions.append("Reschedule or break down overdue tasks into smaller 30-minute blocks.")
    if len(pending_tasks) > 5:
        suggestions.append("Focus on your top 3 high-priority tasks first to reduce backlog.")
    if not suggestions:
        suggestions.append("Great consistency this week! Keep setting clear deadlines.")

    fallback_text = (
        f"Weekly Report (Asia/Kolkata)\n"
        f"- Completed (last 7 days): {completed_count}\n"
        f"- Missed / Overdue: {missed_count}\n"
        f"- Completion Rate: {completion_rate}%\n"
        f"Suggestions:\n" + "\n".join(f"  - {s}" for s in suggestions)
    )

    prompt = (
        "Write a concise weekly task productivity report (under 150 words).\n"
        f"Completed this week ({completed_count}): {json.dumps([t['title'] for t in completed_tasks])}\n"
        f"Missed/Overdue ({missed_count}): {json.dumps([t['title'] for t in missed_tasks])}\n"
        f"Open tasks ({len(pending_tasks)}): {json.dumps([t['title'] for t in pending_tasks[:10]])}\n"
        "Include completed vs missed counts and 2-3 simple, actionable suggestions."
    )
    ai_text = _call_gemini_text(prompt)
    return {
        "report": ai_text or fallback_text,
        "completed_count": completed_count,
        "missed_count": missed_count,
        "completion_rate": completion_rate,
        "suggestions": suggestions,
        "source": "gemini" if ai_text else "fallback",
    }


def _find_matching_task(message: str, tasks: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Find the best matching task by title token overlap."""
    msg_lower = message.lower()
    best_task = None
    best_score = 0
    for task in tasks:
        tokens = [w for w in re.findall(r"[a-z0-9]+", task["title"].lower()) if len(w) > 2]
        score = sum(1 for tok in tokens if tok in msg_lower)
        if task["title"].lower() in msg_lower:
            score += 5
        if score > best_score:
            best_score = score
            best_task = task
    return best_task if best_score > 0 else None


def _fallback_chat_action(message: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic fallback intent handler for common chat queries and commands."""
    msg_lower = message.lower()
    now = db.now_ist()

    if any(k in msg_lower for k in ("reschedule", "move", "postpone", "push")):
        target = _find_matching_task(message, tasks)
        due_iso, _ = _resolve_relative_date(message, reference=now)
        if target and due_iso:
            return {
                "action": "reschedule",
                "task_id": target["id"],
                "new_due_date": due_iso,
                "reply": f"Rescheduled '{target['title']}' to {due_iso}.",
            }
        return {
            "action": "answer",
            "reply": "I couldn't identify both the task and new date. Try: 'Reschedule math assignment to Monday'.",
        }

    if any(k in msg_lower for k in ("mark", "complete", "done", "finish")) and _find_matching_task(message, tasks):
        target = _find_matching_task(message, tasks)
        return {
            "action": "update_status",
            "task_id": target["id"],
            "new_status": "done",
            "reply": f"Marked '{target['title']}' as done.",
        }

    if "overdue" in msg_lower:
        return {"action": "query_overdue", "reply": "Here are your overdue tasks."}

    if "today" in msg_lower or "pending" in msg_lower:
        return {"action": "query_today", "reply": "Here is what's pending for today."}

    return {"action": "query_all", "reply": "Here are your current tasks."}


def handle_chat_message(
    message: str,
    chat_id: Optional[str | int] = None,
    tz_name: Optional[str] = None,
    db_path=None,
) -> dict[str, Any]:
    """Process a user chat message scoped strictly to chat_id, returning structured response."""
    all_tasks = db.list_tasks(chat_id=chat_id, tz_name=tz_name, db_path=db_path)
    effective_tz = (tz_name or "").strip() or db.DEFAULT_TZ
    now = db.now_in_tz(effective_tz)

    compact_tasks = [
        {
            "id": t["id"],
            "title": t["title"],
            "priority": t["priority"],
            "status": t["status"],
            "due_date": t["due_date"],
        }
        for t in all_tasks[:40]
    ]

    prompt = (
        "You are a personal task assistant. Interpret the user's message against their task list.\n"
        f"Current time in {effective_tz}: {now.isoformat()} ({now.strftime('%A')}).\n"
        f"Tasks: {json.dumps(compact_tasks, ensure_ascii=False)}\n\n"
        "Choose one action:\n"
        "- query_today: user asks what's pending/due today\n"
        "- query_overdue: user asks about overdue/missed tasks\n"
        "- query_all: user asks to list all tasks\n"
        f"- reschedule: user wants to change a task's due_date (set task_id and new_due_date in {effective_tz})\n"
        "- update_status: user wants to mark a task pending/in-progress/done (set task_id and new_status)\n"
        "- create: user wants to add a new task (populate new_task)\n"
        "- answer: general response\n\n"
        f"User message: {message}"
    )

    intent = _call_gemini_structured(prompt, ChatAction)
    source = "gemini"
    if intent is None:
        intent = _fallback_chat_action(message, all_tasks)
        source = "fallback"

    action = intent.get("action", "answer")
    affected_tasks: list[dict[str, Any]] = []
    reply = intent.get("reply", "")

    if action == "reschedule" and intent.get("task_id") and intent.get("new_due_date"):
        try:
            updated = db.update_task(
                int(intent["task_id"]),
                {"due_date": intent["new_due_date"]},
                chat_id=chat_id,
                tz_name=effective_tz,
                db_path=db_path,
            )
            if updated:
                affected_tasks = [updated]
                reply = f"Rescheduled '{updated['title']}' to {updated['due_date']}."
        except ValueError as exc:
            reply = f"Could not reschedule task: {exc}"
    elif action == "update_status" and intent.get("task_id") and intent.get("new_status"):
        updated = db.update_task(
            int(intent["task_id"]),
            {"status": intent["new_status"]},
            chat_id=chat_id,
            tz_name=effective_tz,
            db_path=db_path,
        )
        if updated:
            affected_tasks = [updated]
            reply = f"Updated '{updated['title']}' status to {updated['status']}."
    elif action == "create" and intent.get("new_task"):
        nt = intent["new_task"]
        created = db.create_task(
            title=nt["title"],
            description=nt.get("description", ""),
            priority=nt.get("priority", "med"),
            due_date=nt.get("due_date"),
            status=nt.get("status", "pending"),
            chat_id=chat_id,
            tz_name=effective_tz,
            db_path=db_path,
        )
        affected_tasks = [created]
        reply = f"Added task '{created['title']}'."
    elif action == "query_today":
        affected_tasks = db.list_tasks(tab="today", chat_id=chat_id, tz_name=effective_tz, db_path=db_path)
        if not affected_tasks:
            reply = "You have no pending tasks due today."
        else:
            titles = ", ".join(t["title"] for t in affected_tasks[:5])
            reply = f"You have {len(affected_tasks)} task(s) due today: {titles}."
    elif action == "query_overdue":
        affected_tasks = db.list_tasks(tab="overdue", chat_id=chat_id, tz_name=effective_tz, db_path=db_path)
        reply = (
            f"You have {len(affected_tasks)} overdue task(s)."
            if affected_tasks
            else "No overdue tasks!"
        )
    elif action == "query_all":
        affected_tasks = [t for t in all_tasks if t["status"] != "done"]
        reply = f"You have {len(affected_tasks)} open task(s)."

    return {
        "reply": reply,
        "action": action,
        "tasks": affected_tasks,
        "source": source,
    }


def transcribe_voice_to_task(
    audio_bytes: bytes,
    mime_type: str = "audio/ogg",
    tz_name: Optional[str] = None,
    chat_id: Optional[str | int] = None,
    db_path=None,
) -> dict[str, Any]:
    """Transcribe a voice message using Gemini multimodal and return structured task JSON."""
    if chat_id is not None and not db.consume_gemini_quota(chat_id, db_path=db_path):
        return {"parsed": None, "source": "quota_exceeded"}

    client = _get_client()
    if client is None:
        return {"parsed": None, "source": "unavailable"}

    effective_tz = (tz_name or "").strip() or db.DEFAULT_TZ
    now = db.now_in_tz(effective_tz)
    prompt = (
        "Listen to this voice message and extract the task the user wants to remember.\n"
        f"Current date and time in {effective_tz}: {now.isoformat()} ({now.strftime('%A')}).\n"
        "Return JSON with title, description, priority (low/med/high), due_date (ISO-8601 or null), "
        "recurrence (daily/weekly:mon,wed/monthly or empty), tags (comma-separated lowercase without #)."
    )
    try:
        response = client.models.generate_content(
            model=_get_model_name(),
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ParsedTask,
                temperature=0.1,
            ),
        )
        parsed = json.loads((response.text or "").strip())
        if parsed.get("due_date"):
            parsed["due_date"] = db.normalize_due_date(parsed["due_date"], tz_name=effective_tz)
        return {"parsed": parsed, "source": "gemini"}
    except Exception as exc:
        logger.warning("Gemini voice transcription failed: %s", type(exc).__name__)
        return {"parsed": None, "source": "error"}


def extract_tasks_from_photo(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    tz_name: Optional[str] = None,
    chat_id: Optional[str | int] = None,
    db_path=None,
) -> dict[str, Any]:
    """Extract tasks from a photo (timetable, notice, assignment list) using Gemini Vision."""
    if chat_id is not None and not db.consume_gemini_quota(chat_id, db_path=db_path):
        return {"tasks": [], "source": "quota_exceeded"}

    client = _get_client()
    if client is None:
        return {"tasks": [], "source": "unavailable"}

    effective_tz = (tz_name or "").strip() or db.DEFAULT_TZ
    now = db.now_in_tz(effective_tz)
    prompt = (
        "Read this image (timetable, notice, or assignment list) and extract all actionable tasks/deadlines.\n"
        f"Current date and time in {effective_tz}: {now.isoformat()} ({now.strftime('%A')}).\n"
        "Return JSON with a 'tasks' list. Each item has title, description, priority (low/med/high), "
        "due_date (ISO-8601 or null), status ('pending'), recurrence (optional), tags (comma-separated lowercase)."
    )
    try:
        response = client.models.generate_content(
            model=_get_model_name(),
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=PhotoTaskList,
                temperature=0.1,
            ),
        )
        data = json.loads((response.text or "").strip())
        tasks = data.get("tasks", [])
        for t in tasks:
            if t.get("due_date"):
                try:
                    t["due_date"] = db.normalize_due_date(t["due_date"], tz_name=effective_tz)
                except Exception:
                    t["due_date"] = None
        return {"tasks": tasks, "source": "gemini"}
    except Exception as exc:
        logger.warning("Gemini photo extraction failed: %s", type(exc).__name__)
        return {"tasks": [], "source": "error"}


def generate_weekly_motivation(completed_count: int, missed_count: int) -> str:
    """Return a short Gemini motivation note for the Sunday 8 PM weekly report."""
    fallback = (
        "Great work staying on top of your tasks! "
        if completed_count >= missed_count
        else "New week, fresh start — break down missed tasks into small wins!"
    )
    prompt = (
        f"Write ONE short, encouraging sentence (max 25 words) for a weekly task report: "
        f"{completed_count} completed, {missed_count} missed."
    )
    return _call_gemini_text(prompt, max_retries=1) or fallback
