@echo off
title HuggingFace Concurrent Downloader
cd /d "%~dp0"

set "PY="
where pythonw.exe >nul 2>&1 && set "PY=pythonw.exe"
if not defined PY where python.exe >nul 2>&1 && set "PY=python.exe"
if not defined PY (
  echo.
  echo   Python not found.
  echo   Install Python 3.8+ and tick "Add python.exe to PATH",
  echo   or edit this file and set PY= to your python.exe full path.
  echo.
  pause
  exit /b 1
)

start "" "%PY%" "hf_dl.py"
