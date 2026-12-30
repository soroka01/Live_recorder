@echo off
setlocal EnableExtensions

cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title Live Recorder

rem The system Python is needed only to create .venv; the supported versions are tried newest first.
if exist ".venv\Scripts\python.exe" goto venv_ready
call :find_python
if not defined BOOTSTRAP_PY (
    echo [ERROR] Python 3.12, 3.13 or 3.14 was not found.
    echo         Install one of them from https://www.python.org/downloads/ and run start.bat again.
    pause
    exit /b 1
)
echo [SETUP] Creating local virtual environment with %BOOTSTRAP_PY%...
%BOOTSTRAP_PY% -m venv ".venv"
if errorlevel 1 (
    echo [ERROR] Failed to create .venv.
    pause
    exit /b 1
)
:venv_ready

set "PYTHON_CMD=%~dp0.venv\Scripts\python.exe"

if not exist ".venv\.live-tui-v1" (
    echo.
    echo [SETUP] Preparing Live Recorder for the first launch...
    set "PIP_DISABLE_PIP_VERSION_CHECK=1"
    "%PYTHON_CMD%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed.
        pause
        exit /b 1
    )
    > ".venv\.live-tui-v1" echo ready
)

rem restart loop:

:run
"%PYTHON_CMD%" "%~dp0main.py"
set "EXIT_CODE=%ERRORLEVEL%"

rem Exit code 3: another recorder is already running. The intent file belongs to that one, not to this window.
if "%EXIT_CODE%"=="3" goto finish

rem stop.bat / restart.bat leave their intent in data\exit.intent; pressing Q inside the program leaves nothing.
set "INTENT="
if exist "%~dp0data\exit.intent" (
    set /p INTENT=<"%~dp0data\exit.intent"
    del /q "%~dp0data\exit.intent" >nul 2>&1
)
rem Exit code 75 is the program asking to be started again, unless a stop was asked for in the meantime.
if "%EXIT_CODE%"=="75" if not defined INTENT set "INTENT=restart"

if /i "%INTENT%"=="restart" (
    echo.
    echo [RESTART] Starting Live Recorder again...
    goto run
)
rem Stopped from outside: close this window by itself, no key press.
if /i "%INTENT%"=="stop" exit /b 0

:finish
if not "%EXIT_CODE%"=="0" (
    echo.
    echo Finished with exit code %EXIT_CODE%.
    pause
) else (
    timeout /t 3 >nul
)
exit /b %EXIT_CODE%

rem Sets BOOTSTRAP_PY to a command that starts a supported Python, or leaves it empty.
:find_python
set "BOOTSTRAP_PY="
where py >nul 2>&1
if errorlevel 1 goto find_python_plain
for %%V in (3.14 3.13 3.12) do (
    if not defined BOOTSTRAP_PY (
        py -%%V -c "import sys" >nul 2>&1
        if not errorlevel 1 set "BOOTSTRAP_PY=py -%%V"
    )
)
if defined BOOTSTRAP_PY exit /b 0
:find_python_plain
where python >nul 2>&1
if errorlevel 1 exit /b 0
python -c "import sys; sys.exit(0 if (3, 12) <= sys.version_info[:2] <= (3, 14) else 1)" >nul 2>&1
if not errorlevel 1 set "BOOTSTRAP_PY=python"
exit /b 0
