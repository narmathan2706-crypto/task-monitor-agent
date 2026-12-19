"""FastAPI application entry point for Personal Task Monitor AI Agent."""

from __future__ import annotations

import base64
import logging
import os
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import agent, db, notifier, scheduler, telegram_bot

load_dotenv()

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_DIR / "agent.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)


class TaskCreate(BaseModel):
    """Payload for creating a new task."""

    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    priority: Literal["low", "med", "high"] = "med"
    due_date: Optional[str] = None
    status: Literal["pending", "in-progress", "done"] = "pending"


class TaskUpdate(BaseModel):
    """Payload for updating an existing task."""

    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)
    priority: Optional[Literal["low", "med", "high"]] = None
    due_date: Optional[str] = None
    status: Optional[Literal["pending", "in-progress", "done"]] = None


class TaskOut(BaseModel):
    """Serialized task response."""

    id: int
    title: str
    description: str
    priority: str
    due_date: Optional[str]
    status: str
    created_at: str
    updated_at: str
    last_progress_at: str
    notified_due_soon_at: Optional[str] = None
    notified_overdue_at: Optional[str] = None
    notified_stale_at: Optional[str] = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Initialize database, start scheduler, and start Telegram bot in one process."""
    db.init_db()
    scheduler.start_scheduler()
    await telegram_bot.start_telegram_bot()
    try:
        yield
    finally:
        await telegram_bot.stop_telegram_bot()
        scheduler.stop_scheduler()


app = FastAPI(
    title="Personal Task Monitor AI Agent",
    version="0.2.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def admin_auth_middleware(request: Request, call_next):
    """Protect web dashboard and REST API with ADMIN_PASSWORD when configured."""
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    if not admin_password or request.url.path == "/health":
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            _, password = decoded.split(":", 1)
            if secrets.compare_digest(password, admin_password):
                return await call_next(request)
        except Exception:
            pass

    return JSONResponse(
        status_code=401,
        content={"detail": "Authentication required"},
        headers={"WWW-Authenticate": 'Basic realm="Personal Task Monitor Admin"'},
    )


class NaturalTaskRequest(BaseModel):
    """Payload for natural-language task parsing or creation."""

    text: str = Field(..., min_length=1, max_length=500)


class NaturalTaskResponse(BaseModel):
    """Response for natural-language task parsing."""

    parsed: TaskCreate
    source: Literal["gemini", "fallback"]


class ChatRequest(BaseModel):
    """Payload for the chat interface."""

    message: str = Field(..., min_length=1, max_length=1000)


@app.get("/health")
def root_health_check() -> dict[str, str]:
    """Lightweight health check endpoint for Render/Railway/UptimeRobot."""
    return {"status": "ok"}


@app.get("/api/health")
def health_check() -> dict[str, str]:
    """Health check endpoint returning current IST time."""
    return {"status": "ok", "timezone": "Asia/Kolkata", "time": db.now_ist_iso()}


@app.post("/api/monitor/run")
def trigger_monitor_endpoint() -> dict:
    """Manually trigger one monitoring cycle and return detected alerts."""
    result = scheduler.run_monitoring_cycle(notify_fn=notifier.send_notification)
    return {
        "due_soon_count": len(result["due_soon"]),
        "overdue_count": len(result["overdue"]),
        "stale_count": len(result["stale"]),
        "alerts": result,
    }


@app.get("/api/reports/daily")
def daily_report_endpoint(notify: bool = Query(default=False)) -> dict:
    """Generate the daily summary (optionally dispatching notifications)."""
    notify_fn = notifier.send_notification if notify else None
    return scheduler.run_daily_summary(notify_fn=notify_fn)


@app.get("/api/reports/weekly")
def weekly_report_endpoint(notify: bool = Query(default=False)) -> dict:
    """Generate the weekly productivity report (optionally dispatching notifications)."""
    notify_fn = notifier.send_notification if notify else None
    return scheduler.run_weekly_report(notify_fn=notify_fn)


@app.post("/api/chat")
def chat_endpoint(payload: ChatRequest) -> dict:
    """Handle natural-language task queries and commands."""
    return agent.handle_chat_message(payload.message)


@app.post("/api/tasks/parse", response_model=NaturalTaskResponse)
def parse_task_endpoint(payload: NaturalTaskRequest) -> dict:
    """Parse natural-language text into structured task JSON without saving."""
    return agent.parse_natural_task(payload.text)


@app.post("/api/tasks/natural", status_code=201)
def create_natural_task_endpoint(payload: NaturalTaskRequest) -> dict:
    """Parse natural-language text and save the resulting task."""
    result = agent.parse_natural_task(payload.text)
    parsed = result["parsed"]
    try:
        created = db.create_task(
            title=parsed["title"],
            description=parsed.get("description", ""),
            priority=parsed.get("priority", "med"),
            due_date=parsed.get("due_date"),
            status=parsed.get("status", "pending"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"task": created, "source": result["source"]}


@app.post("/api/tasks", response_model=TaskOut, status_code=201)
def create_task_endpoint(payload: TaskCreate) -> dict:
    """Create a new task."""
    try:
        return db.create_task(
            title=payload.title,
            description=payload.description,
            priority=payload.priority,
            due_date=payload.due_date,
            status=payload.status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/tasks", response_model=list[TaskOut])
def list_tasks_endpoint(
    tab: Optional[Literal["today", "upcoming", "overdue", "completed", "all"]] = Query(default=None),
    status: Optional[Literal["pending", "in-progress", "done"]] = Query(default=None),
    priority: Optional[Literal["low", "med", "high"]] = Query(default=None),
) -> list[dict]:
    """List tasks with optional tab, status, and priority filters."""
    try:
        return db.list_tasks(tab=tab, status=status, priority=priority)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/tasks/{task_id}", response_model=TaskOut)
def get_task_endpoint(task_id: int) -> dict:
    """Get a single task by ID."""
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.patch("/api/tasks/{task_id}", response_model=TaskOut)
def update_task_endpoint(task_id: int, payload: TaskUpdate) -> dict:
    """Update one or more fields on an existing task."""
    updates = payload.model_dump(exclude_unset=True)
    try:
        task = db.update_task(task_id, updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.delete("/api/tasks/{task_id}")
def delete_task_endpoint(task_id: int) -> dict[str, bool]:
    """Delete a task by ID."""
    deleted = db.delete_task(task_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"deleted": True}


WEB_DIR = Path(__file__).resolve().parent.parent / "web"
if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port)
