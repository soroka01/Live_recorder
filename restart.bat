@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title Restart Live Recorder

if not exist ".venv\Scripts\python.exe" (
    echo [RESTART] First launch: opening Live Recorder...
    start "Live Recorder" cmd /c ""%~dp0start.bat""
    exit /b 0
)

rem The running recorder closes its recordings, exits, and the window it lives in starts it again by itself:
rem no second window and nothing to close by hand.
".venv\Scripts\python.exe" -m live_recorder.control restart
set "EXIT_CODE=%ERRORLEVEL%"

rem 10: nothing was running (or the old window did not restart it): open the recorder in a new window.
if "%EXIT_CODE%"=="10" (
    start "Live Recorder" cmd /c ""%~dp0start.bat""
    set "EXIT_CODE=0"
)

if "%EXIT_CODE%"=="0" (
    timeout /t 2 >nul 2>&1
) else (
    echo.
    pause
)
exit /b %EXIT_CODE%
