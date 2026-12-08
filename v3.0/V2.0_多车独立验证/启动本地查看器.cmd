@echo off
setlocal
cd /d "%~dp0"
echo Opening the local viewer...
"%~dp0.venv\Scripts\python.exe" -B -X utf8 "%~dp0viewer_start.py"
if errorlevel 1 (
    echo.
    echo Viewer could not start. Take a screenshot of the message above.
    pause
    exit /b 1
)
exit /b 0
