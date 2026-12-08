@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Create .venv and install requirements.txt first. See README.md.
  pause
  exit /b 1
)
set PYTHONUTF8=1
".venv\Scripts\python.exe" -B desktop_app.py %*
if errorlevel 1 (
  echo Desktop failed to start. See the error above.
  pause
  exit /b 1
)
