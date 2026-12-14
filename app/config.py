"""Central configuration. Secrets/paths come from the environment (.env locally);
business rules live here.

Every value below can be overridden with an environment variable. Defaults keep
the original local behaviour (everything under ./data, UI on 127.0.0.1:8000).
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _path(key: str, default: str | Path) -> Path:
    raw = os.getenv(key)
    p = Path(raw.strip() if raw and raw.strip() else default)
    return p if p.is_absolute() else ROOT / p


def _int(key: str, default: int) -> int:
    raw = (os.getenv(key) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    raw = (os.getenv(key) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _bool(key: str, default: bool) -> bool:
    raw = (os.getenv(key) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _csv(key: str) -> frozenset[str]:
    return frozenset(x.strip().lower() for x in (os.getenv(key) or "").split(",") if x.strip())


# --- Storage (set DATA_DIR=/data on a cloud host with a persistent volume) ---
DATA_DIR = _path("DATA_DIR", "data")
DB_PATH = _path("DB_PATH", DATA_DIR / "building.db")
RECEIPTS_DIR = _path("RECEIPTS_DIR", DATA_DIR / "receipts")
EXPORTS_DIR = _path("EXPORTS_DIR", DATA_DIR / "exports")
BACKUP_DIR = _path("BACKUP_DIR", DATA_DIR / "backups")

# --- SQLite ---------------------------------------------------------------
SQLITE_BUSY_TIMEOUT_MS = _int("SQLITE_BUSY_TIMEOUT_MS", 5000)

# --- Web review UI --------------------------------------------------------
# Loopback by default (local use, no login). Binding any other address (e.g.
# 0.0.0.0 in a container) REQUIRES WEB_PASSWORD; the server refuses to start
# otherwise. Hosting platforms inject PORT, which is honoured as a fallback.
WEB_HOST = (os.getenv("WEB_HOST") or "127.0.0.1").strip()
WEB_PORT = _int("WEB_PORT", _int("PORT", 8000))
WEB_USERNAME = os.getenv("WEB_USERNAME") or "admin"
WEB_PASSWORD = os.getenv("WEB_PASSWORD") or ""
# Comma-separated Host-header allow-list. Empty = loopback names only when bound
# to loopback, any host when bound elsewhere (password auth still applies).
WEB_ALLOWED_HOSTS = _csv("WEB_ALLOWED_HOSTS")

# --- Background worker (python -m app.serve / python -m app.worker) ---------
RUN_WEB = _bool("RUN_WEB", True)
EXTRACT_INTERVAL_SECONDS = max(1.0, _float("EXTRACT_INTERVAL_SECONDS", 30.0))
BACKUP_INTERVAL_HOURS = _float("BACKUP_INTERVAL_HOURS", 0.0)  # 0 = automatic backups off
BACKUP_KEEP = _int("BACKUP_KEEP", 14)
LOG_LEVEL = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()


def ensure_dirs() -> None:
    """Create data directories (idempotent). Call at process startup."""
    for d in (DB_PATH.parent, RECEIPTS_DIR, EXPORTS_DIR):
        d.mkdir(parents=True, exist_ok=True)


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TESSERACT_LANGS = os.getenv("TESSERACT_LANGS", "eng+amh")  # legacy, unused (OCR is RapidOCR)

# --- Payment verification -------------------------------------------------
RECEIVING_ACCOUNT = os.getenv("RECEIVING_ACCOUNT", "")
RECEIVER_NAMES: dict[str, tuple[str, ...]] = {
    "Zehara": ("zehara", "zehra", "zahara", "ዘሀራ", "ዘሐራ"),
    "Biniyam": ("biniyam", "binyam", "bini", "ቢኒያም", "ብንያም"),
    "Asnakech": ("asnakech", "asnake", "አስናቀች"),
}

# --- Fees (ETB) -----------------------------------------------------------
BASE_MONTHLY_FEE = 1000
PENALTY_PCT = 10  # % of base fee, added per overdue step
PENALTY_STEP = BASE_MONTHLY_FEE * PENALTY_PCT // 100  # 100 ETB
DUE_DAY_FIRST, DUE_DAY_LAST = 1, 8  # Ethiopian-month days; day 9+ is late
BILLING_START = (2019, 3)  # (Ethiopian year, month) -> Hidar 2019

EV_FEES = {"NONE": 0, "CODE2": 2000, "CODE3": 3000}
CHARGE_TYPES = ("MONTHLY_FEE", "EV_CHARGING", "PENALTY", "RENT")  # RENT reserved

RECEIPT_LINK_WINDOW_SECONDS = 5 * 60
