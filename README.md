# Building Finance & Receipt Tracker

Local-first ($0/month) Python system for a 197-unit building: silent Telegram receipt ingestion, OCR (eng+amh), Ethiopian-calendar fees/penalties, review UI, Excel export.

## Quick start
```bash
./scripts/setup.sh          # Windows: powershell -ExecutionPolicy Bypass -File scripts/setup.ps1
python -m app.seed          # idempotent
pytest -q
```

## Rules (implemented in `app/`)
- 197 units: F1 101–112, F2 201–209, F3–F18 x11 (`config.py`, `units.py`); `13/10` -> `1310`, strict validation, no guessing.
- Fee 1,000 ETB due Ethiopian days 1–8 from Hidar 2019; day 9+ -> +100 ETB, +100 per extra overdue month (`et_calendar.py`). Actual payment date is authoritative.
- EV charging per unit: NONE / CODE2 (2,000) / CODE3 (3,000).

## Run locally
```bash
python -m app.telegram_listener   # archive receipts from the Telegram group (read-only)
python -m app.extractor           # one-off: OCR + parse all PENDING receipts
python -m app.web                 # review UI on http://127.0.0.1:8000 (no login, local only)
python -m app.serve               # all of the above in one process (what the cloud runs)
```
Cloud / beta deployment (Docker, Railway, Render, VPS): see [DEPLOYMENT.md](DEPLOYMENT.md).

## Roadmap
1. [done] Config, units, Ethiopian calendar, SQLite schema, seeder, CI
2. Telegram silent listener (python-telegram-bot, Group Privacy off)
3. OCR + parsing + receiver/account/duplicate checks
4. FastAPI review UI
5. Excel exporter (`Monthly_Ledger`, `Unpaid_&_Penalties`, `Payments_Audit_Log`, `Annual_Matrix`)
