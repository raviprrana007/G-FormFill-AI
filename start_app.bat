@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Virtual environment not found. Please set up .venv first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m src.web_app
del /f /q ".env" "config\current_form.json" "data\persona_memory.json" "data\run_log.csv" "data\app_state.json" >nul 2>&1
if exist "data\errors" del /f /q "data\errors\*" >nul 2>&1
echo [CLEANUP] Session .env, scanned JSON, logs, and screenshots cleared.
pause
