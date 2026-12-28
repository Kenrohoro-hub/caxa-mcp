@echo off
setlocal
cd /d "%~dp0"
set "PY=runtime\python.exe"
if not exist "%PY%" set "PY=build\desktop-env\Scripts\python.exe"
if not exist "%PY%" (
  echo Desktop runtime missing. See README.md.
  pause
  exit /b 1
)
"%PY%" -B -X utf8 desktop.py %*
if errorlevel 1 pause
