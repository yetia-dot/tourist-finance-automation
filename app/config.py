"""Central configuration. Secrets/paths come from .env; business rules live here."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _path(key: str, default: str) -> Path:
    p = Path(os.getenv(key, default))
    return p if p.is_absolute() else ROOT / p


DB_PATH = _path("DB_PATH", "data/building.db")
RECEIPTS_DIR = _path("RECEIPTS_DIR", "data/receipts")
EXPORTS_DIR = _path("EXPORTS_DIR", "data/exports")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TESSERACT_LANGS = os.getenv("TESSERACT_LANGS", "eng+amh")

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
