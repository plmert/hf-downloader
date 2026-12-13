@echo off
title HuggingFace Real Download Progress
cd /d "%~dp0"

set "PY="
where python.exe >nul 2>&1 && set "PY=python.exe"
if not defined PY (
  echo   Python not found. Install Python 3.8+ and add it to PATH.
  pause
  exit /b 1
)

"%PY%" "download_progress.py" %*
if errorlevel 1 pause
