@echo off
setlocal
if not exist "%~dp0runtime\python.exe" (
    echo Extract the entire ZIP before running this tool. 1>&2
    if "%~1"=="" pause
    exit /b 1
)
if "%~1"=="" goto show_config
"%~dp0runtime\python.exe" -B -u "%~dp0server.py" %*
exit /b %errorlevel%

:show_config
chcp 65001 >nul
"%~dp0runtime\python.exe" -B -u "%~dp0server.py" --config codex
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
