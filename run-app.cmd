@echo off
setlocal
rem Run the checked-out source so the workspace always uses the current MCP implementation.
"%~dp0.venv\Scripts\python.exe" -B -u "%~dp0server.py" %*
exit /b %errorlevel%
