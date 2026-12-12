@echo off
REM RBRA Billing launcher for Windows. Double-click to start.
cd /d "%~dp0"
if not exist .venv (
  echo First run: setting up, this takes a minute...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if not exist .venv\Scripts\python.exe (
    echo.
    echo Python was not found. Install Python 3.10+ from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH", then run this again.
    pause
    exit /b 1
  )
  .venv\Scripts\python -m pip install -r requirements.txt
)
start "" /min cmd /c "timeout /t 3 >nul & start http://localhost:5000"
.venv\Scripts\python app.py
pause
