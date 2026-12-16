@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv (
  echo [*] creating venv...
  python -m venv .venv
)
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
.venv\Scripts\python.exe app.py
pause
