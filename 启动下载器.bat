@echo off
title HuggingFace 并发下载器
cd /d "%~dp0"

set "PY="
where pythonw.exe >nul 2>&1 && set "PY=pythonw.exe"
if not defined PY where python.exe >nul 2>&1 && set "PY=python.exe"
if not defined PY (
  echo.
  echo   未找到 Python。请安装 Python 3.8+ 并勾选 "Add python.exe to PATH"。
  echo   或右键本文件 - 编辑，把 PY= 改成你本机 Python 的完整路径。
  echo.
  pause
  exit /b 1
)

start "" "%PY%" "hf_dl.py"
