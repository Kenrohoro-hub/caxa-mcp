@echo off
setlocal
pushd "%~dp0" || exit /b 1
"%~dp0.venv\Scripts\python.exe" -B -u -m caxa_mcp.native %*
set "RC=%ERRORLEVEL%"
popd
exit /b %RC%
