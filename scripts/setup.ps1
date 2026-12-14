$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -U pip -q
& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -q
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
& .\.venv\Scripts\python.exe -m app.seed
& .\.venv\Scripts\python.exe -m pytest -q
Write-Host "Setup complete. Edit .env, then: .\.venv\Scripts\Activate.ps1"
Write-Host "OCR uses RapidOCR (bundled models, no system Tesseract needed)"
