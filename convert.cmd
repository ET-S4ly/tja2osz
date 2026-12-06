@echo off
setlocal DisableDelayedExpansion
where py.exe >nul 2>nul
if errorlevel 1 (
    python.exe -B -X utf8 "%~dp0tja2osz.py" %*
) else (
    py.exe -3 -B -X utf8 "%~dp0tja2osz.py" %*
)
set "result=%errorlevel%"
pause
exit /b %result%
