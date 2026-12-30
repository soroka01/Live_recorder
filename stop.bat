@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title Stop Live Recorder

if not exist ".venv\Scripts\python.exe" (
    echo Live Recorder is not installed here yet: nothing to stop.
    timeout /t 2 >nul 2>&1
    exit /b 0
)

".venv\Scripts\python.exe" -m live_recorder.control stop
set "EXIT_CODE=%ERRORLEVEL%"

rem Both windows (this one and the recorder's) close by themselves. Only a real problem waits for a key.
if "%EXIT_CODE%"=="0" (
    timeout /t 2 >nul 2>&1
) else (
    echo.
    pause
)
exit /b %EXIT_CODE%
