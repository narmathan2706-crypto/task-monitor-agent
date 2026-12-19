@echo off
setlocal
cd /d "%~dp0"

if not exist "logs" mkdir "logs"

:: Prevent duplicate instance (avoids Telegram polling conflicts)
powershell -NoProfile -Command "if (Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*uvicorn*app.main:app*' }) { exit 1 } else { exit 0 }"
if errorlevel 1 (
    echo Personal Task Monitor AI Agent is already running.
    exit /b 0
)

:: Start hidden, detached background process with valid stdout/stderr handles for pythonw.exe
powershell -NoProfile -WindowStyle Hidden -Command "$p = Start-Process -FilePath '%CD%\.venv\Scripts\pythonw.exe' -ArgumentList '-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8000' -WorkingDirectory '%CD%' -WindowStyle Hidden -RedirectStandardOutput '%CD%\logs\agent.log' -RedirectStandardError '%CD%\logs\agent_err.log' -PassThru; $p.Id | Out-File -FilePath '%CD%\logs\agent.pid' -Encoding ascii"

powershell -NoProfile -Command "Start-Sleep -Seconds 3; if (Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*uvicorn*app.main:app*' }) { Write-Host 'Started Task Monitor AI Agent in background (logs\agent.log).' } else { Write-Host 'Failed to start agent. Check logs\agent.log and logs\agent_err.log.' ; exit 1 }"
