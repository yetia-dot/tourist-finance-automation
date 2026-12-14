"""SQLite connection + schema."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS units (
    unit_no       TEXT PRIMARY KEY,
    floor         INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    ev_charging   TEXT NOT NULL DEFAULT 'NONE' CHECK (ev_charging IN ('NONE','CODE2','CODE3')),
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS residents (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name        TEXT NOT NULL,
    phone            TEXT,
    telegram_user_id INTEGER,
    notes            TEXT,
    created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS residencies (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_no           TEXT NOT NULL REFERENCES units(unit_no),
    resident_id       INTEGER NOT NULL REFERENCES residents(id),
    move_in_et_date   TEXT,            -- 'YYYY-MM-DD' Ethiopian
    move_out_et_date  TEXT,
    is_active         INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_residencies_unit ON residencies(unit_no, is_active);
CREATE UNIQUE INDEX IF NOT EXISTS uq_residencies_one_active
    ON residencies(unit_no) WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS telegram_messages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id             INTEGER NOT NULL,
    message_id          INTEGER NOT NULL,
    sender_id           INTEGER,
    sender_name         TEXT,
    text                TEXT,
    reply_to_message_id INTEGER,
    sent_at             TEXT NOT NULL,   -- ISO UTC
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_tgmsg_sender_time ON telegram_messages(sender_id, sent_at);

CREATE TABLE IF NOT EXISTS receipts (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id                INTEGER NOT NULL,
    message_id             INTEGER NOT NULL,
    sender_id              INTEGER,
    sender_name            TEXT,
    batch_key              TEXT,          -- groups same-sender screenshots in UI
    file_path              TEXT NOT NULL,
    file_sha256            TEXT,
    caption                TEXT,
    reply_to_message_id    INTEGER,
    linked_text            TEXT,          -- same-sender texts within +/-5 min
    telegram_sent_at       TEXT NOT NULL, -- ISO UTC
    telegram_sent_et_date  TEXT NOT NULL,
    extracted_text         TEXT,
    transaction_id         TEXT,
    amount                 REAL,
    paid_at                TEXT,
    paid_et_date           TEXT,          -- authoritative for deadlines/penalties
    receiver_account       TEXT,
    receiver_name          TEXT,
    unit_no                TEXT REFERENCES units(unit_no),
    status                 TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN
        ('PENDING','NEEDS_REVIEW','MISMATCH_CHECK','DUPLICATE_WARNING','CONFIRMED','REJECTED')),
    duplicate_override     INTEGER NOT NULL DEFAULT 0,
    review_notes           TEXT,
    created_at             TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (chat_id, message_id, file_path)
);
CREATE INDEX IF NOT EXISTS idx_receipts_txn ON receipts(transaction_id);
CREATE INDEX IF NOT EXISTS idx_receipts_status ON receipts(status);

CREATE TABLE IF NOT EXISTS charges (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_no        TEXT NOT NULL REFERENCES units(unit_no),
    et_year        INTEGER NOT NULL,
    et_month       INTEGER NOT NULL,
    charge_type    TEXT NOT NULL CHECK (charge_type IN
        ('MONTHLY_FEE','EV_CHARGING','PENALTY','RENT')),
    amount_due     REAL NOT NULL,
    amount_paid    REAL NOT NULL DEFAULT 0,
    paid_et_date   TEXT,
    receipt_id     INTEGER REFERENCES receipts(id),
    UNIQUE (unit_no, et_year, et_month, charge_type)
);

CREATE TABLE IF NOT EXISTS unpaid_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    et_year       INTEGER NOT NULL,
    et_month      INTEGER NOT NULL,
    unit_no       TEXT NOT NULL REFERENCES units(unit_no),
    base_due      REAL NOT NULL,
    ev_due        REAL NOT NULL DEFAULT 0,
    penalty_due   REAL NOT NULL DEFAULT 0,
    snapshot_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (et_year, et_month, unit_no)
);
"""


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open a connection. File databases use WAL + busy_timeout so the listener,
    extractor worker and web UI can share one DB without 'database is locked'.
    """
    target = str(path if path is not None else config.DB_PATH)
    timeout_ms = config.SQLITE_BUSY_TIMEOUT_MS
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=timeout_ms / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")  # safe with WAL, far fewer fsyncs
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
