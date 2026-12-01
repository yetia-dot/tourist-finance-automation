#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip -q
pip install -r requirements.txt -q
[ -f .env ] || cp .env.example .env
python -m app.seed
python -m pytest -q
echo "Setup complete. Edit .env, then: source .venv/bin/activate"
echo "Tesseract (needed from Phase 3): sudo apt install tesseract-ocr tesseract-ocr-amh"
