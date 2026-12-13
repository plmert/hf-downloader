@echo off
title HuggingFace 下载真实进度
cd /d "%~dp0"

set "PY="
where python.exe >nul 2>&1 && set "PY=python.exe"
if not defined PY (
  echo   未找到 Python。请安装 Python 3.8+ 并加入 PATH。
  pause
  exit /b 1
)

"%PY%" "下载进度.py" %*
if errorlevel 1 pause
