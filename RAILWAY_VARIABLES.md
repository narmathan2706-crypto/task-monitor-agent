# Railway Environment Variables & Volume Checklist

Add these in **Railway Project -> Service -> Variables** (never commit secrets to Git):

```ini
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
GEMINI_API_KEY=
GEMINI_MODEL=gemini-2.5-flash
ADMIN_PASSWORD=
TZ=Asia/Kolkata
DATABASE_PATH=/data/tasks.db
```

## Mount Persistent Volume at `/data`

1. In your Railway service, open the **Volumes** tab (or right-click the service canvas -> **Add Volume**).
2. Set **Mount Path** to:
   ```text
   /data
   ```
3. Confirm `DATABASE_PATH=/data/tasks.db` is set in **Variables** so SQLite stores `tasks.db` on the persistent volume instead of ephemeral container storage.
4. Keep **Replicas** set to `1` (`numReplicas: 1` in `railway.json`) so only one Telegram polling instance runs.
