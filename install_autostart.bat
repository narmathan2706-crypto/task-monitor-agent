@echo off
setlocal
cd /d "%~dp0"

set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "SHORTCUT_PATH=%STARTUP_DIR%\PersonalTaskMonitorAgent.lnk"
set "TARGET_BAT=%~dp0start_background.bat"

powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%SHORTCUT_PATH%'); $s.TargetPath = '%TARGET_BAT%'; $s.WorkingDirectory = '%~dp0'; $s.WindowStyle = 7; $s.Description = 'Personal Task Monitor AI Agent'; $s.Save()"

if exist "%SHORTCUT_PATH%" (
    echo Autostart installed: "%SHORTCUT_PATH%" -> "%TARGET_BAT%"
) else (
    echo Failed to create Startup shortcut.
    exit /b 1
)
