@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -Command "$procs = Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*uvicorn*app.main:app*' }; if (-not $procs) { Write-Host 'Task Monitor AI Agent is not running.' } else { $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host ('Stopped agent process PID ' + $_.ProcessId) } }"

if exist "logs\agent.pid" del /f /q "logs\agent.pid" >nul 2>&1
