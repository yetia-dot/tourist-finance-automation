$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -U pip -q
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt -q
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
& .\.venv\Scripts\python.exe -m app.seed
& .\.venv\Scripts\python.exe -m pytest -q
Write-Host "Setup complete. Edit .env, then: .\.venv\Scripts\Activate.ps1"
Write-Host "Tesseract (needed from Phase 3): install the UB-Mannheim Windows build + amh traineddata"
