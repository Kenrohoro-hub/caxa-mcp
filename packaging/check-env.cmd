@echo off
setlocal
chcp 65001 >nul
call "%~dp0run-app.cmd" --check
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
