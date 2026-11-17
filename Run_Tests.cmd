@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
".venv\Scripts\python.exe" -B tools/run_tests.py %*
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
