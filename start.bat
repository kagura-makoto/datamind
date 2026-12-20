@echo off
setlocal
cd /d "%~dp0"

rem Prefer the bundled portable runtime, then the local virtual environment.
set "PY="
if exist "runtime\python.exe" set "PY=runtime\python.exe"
if not defined PY if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)

if not defined PY (
  echo No Python found: expected runtime\python.exe or .venv\Scripts\python.exe.
  echo See README.md for setup steps.
  pause
  exit /b 1
)

"%PY%" run.py
if errorlevel 1 pause
