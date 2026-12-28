@echo off
setlocal DisableDelayedExpansion
set "BUNDLE=%~dp0"
if not exist "%BUNDLE%caxa_mcp\plugin_manager.py" set "BUNDLE=%~dp0..\"
if not exist "%BUNDLE%caxa_mcp\plugin_manager.py" (
    echo Cannot find caxa_mcp\plugin_manager.py. Extract the entire package first. 1>&2
    exit /b 1
)
set "PYTHON=%BUNDLE%runtime\python.exe"
if not exist "%PYTHON%" set "PYTHON=%BUNDLE%.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Cannot find the bundled Python or the project virtual environment. 1>&2
    exit /b 1
)
"%PYTHON%" -I -B -X utf8 "%BUNDLE%caxa_mcp\plugin_manager.py" %*
exit /b %ERRORLEVEL%
