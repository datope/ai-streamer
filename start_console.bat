@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY_CMD=.venv\Scripts\python.exe"
if not exist "%PY_CMD%" set "PY_CMD=python"

"%PY_CMD%" cli.py run --no-browser %*
pause
