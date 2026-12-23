# One-click launcher for Form Persona Runner Web UI (auto-cleans session data on stop)
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Error "Virtual environment not found. Run: python -m venv .venv; .\.venv\Scripts\pip.exe install -r requirements.txt"
}

try {
    Write-Host "Starting G-FormFill AI (AI Form Filler)..." -ForegroundColor Cyan
    & ".\.venv\Scripts\python.exe" -m src.web_app
}
finally {
    Remove-Item -Force -ErrorAction SilentlyContinue ".env", "config\current_form.json", "data\persona_memory.json", "data\run_log.csv", "data\app_state.json"
    if (Test-Path "data\errors") {
        Get-ChildItem "data\errors" -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
    }
    Write-Host "[CLEANUP] Session .env, scanned JSON, logs, and screenshots cleared." -ForegroundColor DarkGray
}
