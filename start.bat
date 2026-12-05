@echo off
REM web-ai-local-mcp one-click launcher for Windows 11
REM This file must stay pure ASCII. All localized messages are printed by launcher.py.
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if exist "%VENV_PY%" goto run

echo [setup] Creating Python virtual environment (.venv) ...
where python >nul 2>nul
if errorlevel 1 (
    echo [error] python was not found in PATH. Please install Python 3.10+ first.
    pause
    exit /b 1
)
python -m venv "%~dp0.venv"
if errorlevel 1 (
    echo [error] Failed to create virtual environment.
    pause
    exit /b 1
)
"%VENV_PY%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo [error] Failed to install dependencies. Please check your network connection.
    pause
    exit /b 1
)

:run
"%VENV_PY%" "%~dp0launcher.py" %*
set "RC=%ERRORLEVEL%"
endlocal & exit /b %RC%
