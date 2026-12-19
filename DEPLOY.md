# Deploying Personal Task Monitor AI Agent (24/7 Hosting)

This guide covers deploying **FastAPI + SQLite + APScheduler + Telegram Bot (`@MyTaskAgent_Narma_bot`)** to **Render** or **Railway**.

> **Important:** Run only **1** replica/instance so Telegram polling does not conflict (`Conflict: terminated by other getUpdates request`).

---

## 1. Environment Variables (Required)

Add these environment variables in your host's dashboard (do **not** upload `.env`):

| Variable | Value | Notes |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Your BotFather token | Required for `@MyTaskAgent_Narma_bot` |
| `TELEGRAM_CHAT_ID` | Your Telegram chat ID (e.g. `6396884985`) | Leave empty only if capturing on first `/start` |
| `GEMINI_API_KEY` | Your Google Gemini API key | Used for NL parsing, chat, summaries |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Default Gemini model |
| `ADMIN_PASSWORD` | Strong password | Protects web dashboard & REST API (`/health` stays public) |
| `TZ` | `Asia/Kolkata` | Default server timezone |
| `DATABASE_PATH` | `/var/data/tasks.db` (Render) or `/data/tasks.db` (Railway) | Must point to your mounted persistent disk/volume |

---

## 2. Option A: Deploy on Render

1. Push this repository to a **private** GitHub repository.
2. In the [Render Dashboard](https://dashboard.render.com/), click **New +** -> **Blueprint** (or **Web Service**):
   - Connect your private GitHub repo (`render.yaml` is already included).
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   - **Health Check Path**: `/health`
3. **Mount Persistent Disk** (required so SQLite tasks survive redeploys):
   - Under **Disks**, add a disk mounted at `/var/data` (1 GB).
   - Set `DATABASE_PATH=/var/data/tasks.db`.
   - *(Note: Render's free tier does not include persistent disks; if using free tier without a disk, tasks reset on redeploy.)*
4. Add `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID` under **Environment**.
5. Deploy and verify `https://<your-service>.onrender.com/health` returns `{"status":"ok"}`.

### Keep a Free Render Service Awake (UptimeRobot)
Render free web services spin down after 15 minutes of inactivity, which pauses APScheduler and Telegram polling.
1. Create a free account on [UptimeRobot](https://uptimerobot.com/).
2. Click **+ Add New Monitor**:
   - **Monitor Type**: `HTTP(s)`
   - **Friendly Name**: `Task Monitor Agent`
   - **URL**: `https://<your-service>.onrender.com/health`
   - **Monitoring Interval**: `5 minutes`
3. Save the monitor. UptimeRobot will ping `/health` every 5 minutes to keep the service awake.

---

## 3. Option B: Deploy on Railway

1. Push this repository to a **private** GitHub repository.
2. In [Railway](https://railway.app/), click **New Project** -> **Deploy from GitHub repo**.
3. Railway automatically detects `Procfile`:
   ```text
   web: uvicorn app.main:app --host 0.0.0.0 --port $PORT
   ```
4. **Mount Persistent Volume**:
   - Open your service -> **Volumes** -> **Add Volume**.
   - Set **Mount Path** to `/data`.
   - Set `DATABASE_PATH=/data/tasks.db` in **Variables**.
5. Add the remaining environment variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`, `GEMINI_MODEL=gemini-2.5-flash`, `TZ=Asia/Kolkata`).
6. Under **Settings -> Networking**, generate a public domain and verify `https://<your-app>.up.railway.app/health` returns `{"status":"ok"}`.

---

## 4. Test the Bot After Deploying

1. Check the host logs (stdout) and confirm you see:
   - `APScheduler started (timezone=Asia/Kolkata) with 1-minute monitor loop.`
   - `Telegram bot polling started (@MyTaskAgent_Narma_bot).`
2. Open Telegram, go to `@MyTaskAgent_Narma_bot`, and send `/start`.
3. Confirm the bot replies with the welcome message and command list.
4. Try `/list` or send a free-text task like `"remind me to submit the lab record tomorrow 5pm"`.
