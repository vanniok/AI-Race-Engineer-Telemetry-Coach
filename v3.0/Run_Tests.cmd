@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONDONTWRITEBYTECODE=1
set OMP_NUM_THREADS=1
set OPENBLAS_NUM_THREADS=1
set MKL_NUM_THREADS=1
".venv\Scripts\python.exe" -B -X utf8 tools\run_ac_regression.py %*
set "test_status=%errorlevel%"
pause
exit /b %test_status%
