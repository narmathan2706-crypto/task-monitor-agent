# Personal Task Monitor AI Agent

A local-first AI task monitor built with **FastAPI**, **SQLite**, **APScheduler**, **python-telegram-bot** (`@MyTaskAgent_Narma_bot`), and **Google Gemini** (`google-genai`), operating in the `Asia/Kolkata` timezone.

## Features
- **Task CRUD**: Title, description, priority (`low`/`med`/`high`), due date (`Asia/Kolkata`), and status (`pending`/`in-progress`/`done`).
- **Natural Language Input**: Type `"Remind me to submit the lab record Friday 5pm"` in the dashboard or Telegram and Gemini parses it into structured JSON (with retry + deterministic fallback).
- **Public Multi-User Telegram Bot (`@MyTaskAgent_Narma_bot`)**:
  - Anyone who sends `/start` or `/menu` gets a button menu (**Add Task**, **Today**, **Upcoming**, **Overdue**, **Done Tasks**, **Settings**) plus a persistent bottom keyboard.
  - **Add Task flow**: Tap **Add Task**, type in normal language, preview with **Save / Edit time / Cancel** (or **Today evening / Tomorrow morning / Pick date** when no time is given).
  - **Task lists**: 5 tasks per page with **Next / Back**, and **Done / Snooze / Delete** buttons on every task (no task IDs needed).
  - **Settings**: **Timezone**, **Quiet hours** (`/quiet 23:00-07:00` holds alerts and sends them after), **Daily summary on/off**, and **Delete my account** (with confirmation).
  - **Alerts & Rich Input**: Alert messages include **Done / Snooze 10m / Snooze 1h / Tomorrow** buttons. Send a **voice note** (Gemini transcribes & saves) or a **photo** of a timetable/assignment list (Gemini extracts with **Confirm & Save**).
  - **Power Features**: Recurring tasks (`daily`, `weekly`, `monthly`, `/repeats`), `#tags` & priority sorting (`/tag <name>`), Exam Mode (`/exam <subject> <YYYY-MM-DD>` creates 7d/3d/1d/morning reminders), personal `/stats` (weekly done, overdue, streak), and Sunday 8 PM weekly report.
  - All power-user commands still work: `/start`, `/menu`, `/help`, `/myid`, `/timezone <zone>`, `/add <task> | <date time>`, `/list`, `/today`, `/done <id>`, `/delete <id>`, `/repeats`, `/tag <name>`, `/exam`, `/quiet`, `/stats`, `/deleteaccount`.
  - Admin commands (`TELEGRAM_CHAT_ID` only): `/adminstats`, `/block <chat_id>`, `/unblock <chat_id>`, `/broadcast <message>`.
- **Scheduled Alerts (per user's own timezone)**:
  - **Every minute**: plain-SQL check for tasks due within **30 minutes** and overdue tasks (re-alerted every **2 hours**, maximum **3 times**), plus 3-day stale task reminders.
  - **8:00 AM** (user local time): Daily summary with Gemini's suggested order of tasks.
  - **9:00 PM** (user local time): List of unfinished tasks.
  - **Sunday 9:00 AM**: Weekly completed vs. missed report.
- **Security**:
  - Set `ADMIN_PASSWORD` to protect the web dashboard and REST API with HTTP Basic Auth (`/health` remains public for uptime monitors).
  - Never logs message contents or API tokens.
  - `/start` includes a privacy note and `/deleteaccount` permanently removes all user data.
- **Web Dashboard**: Tabs for **Today**, **Upcoming**, **Overdue**, and **Completed**, plus AI Chat.

## Setup

1. **Create and activate a virtual environment**:
   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. **Configure environment variables**:
   Copy `.env.example` to `.env` and fill in your keys:
   ```ini
   GEMINI_API_KEY=your_gemini_api_key_here
   GEMINI_MODEL=gemini-2.5-flash
   TELEGRAM_BOT_TOKEN=your_bot_token_from_botfather
   TELEGRAM_CHAT_ID=
   ```
   Leave `TELEGRAM_CHAT_ID` empty if you want the bot to auto-save your chat ID on your first `/start` message to `@MyTaskAgent_Narma_bot`.

3. **Run FastAPI + Scheduler + Telegram Bot (single process)**:
   ```powershell
   .venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
   Or double-click `start_agent.bat` (visible console) or `start_background.bat` (runs silently in the background even after closing your terminal/IDE; stop with `stop_background.bat`).
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

4. **Test Telegram Alert**:
   ```powershell
   .venv\Scripts\python.exe test_telegram.py
   ```

## Hosting & Persistent Storage
- **24/7 Hosting**: See [DEPLOY.md](DEPLOY.md) for step-by-step **Render** (`render.yaml`) and **Railway** (`Procfile`) deployment instructions.
- **Persistent Disk / Volume**: Set `DATABASE_PATH` to a path on a mounted persistent disk or volume (e.g. `/var/data/tasks.db` on Render or `/data/tasks.db` on Railway). **If no persistent disk/volume is mounted at `DATABASE_PATH`, all SQLite tasks will be lost on every redeploy.**
- **Health Check**: `GET /health` returns `{"status": "ok"}`.

## Running Full Test Suite
```powershell
.venv\Scripts\python.exe -m pytest -v
```
