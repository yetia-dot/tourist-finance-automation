"""End-to-end: ingest -> extract -> confirm -> snapshot -> export -> backup."""
from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import billing, config, db, extractor, ops, seed as seed_module, units
from app.et_calendar import et_today

# ----------------------------- ADAPTER ------------------------------------
# Adjust these if your real names differ.
OCR_CANDIDATES = ("extract_text", "ocr_image", "ocr_text", "extract_pdf_text", "read_receipt_text")
# 15 Nov 2026 GC == 2019-03-06 ET (Hidar 2019): first billable month, inside the no-penalty window.
OCR_TEXT = "Commercial Bank of Ethiopia\nTransfer successful\nAmount: 1,000.00 ETB\nTxn ID: FT26287ABC12\nDate: 15/11/2026"
CONFIRM_VALUES = {  # passed only if confirm_receipt accepts the parameter
    "unit_no": "101", "unit": "101", "amount": 1000, "amount_etb": 1000,
    "confirmed_by": "tester", "reviewer": "tester", "note": "e2e",
}
REVIEW_STATUSES = {"NEEDS_REVIEW", "MISMATCH_CHECK", "DUPLICATE_WARNING"}
SEED_CANDIDATES = ("seed_units", "seed_roster", "seed")
# --------------------------------------------------------------------------


def _call(fn, *args, **candidates):
    """Call fn with positional args plus only those kwargs it accepts."""
    params = inspect.signature(fn).parameters
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return fn(*args, **candidates)
    return fn(*args, **{k: v for k, v in candidates.items() if k in params})


def _connect_db(db_path: Path) -> sqlite3.Connection:
    """Open the temp database through the real app.db.connect(path) (WAL, row_factory)."""
    return db.connect(db_path)


def _mock_ocr_value(fn, text: str):
    sig = inspect.signature(fn)
    if sig.return_annotation is not inspect.Signature.empty:
        ann = str(sig.return_annotation)
        if "tuple" in ann:
            return (text, [])
    if fn.__name__ == "extract_text":
        return (text, [])
    return text


def _first(mod, names):
    for n in names:
        if callable(getattr(mod, n, None)):
            return getattr(mod, n)
    raise AttributeError(f"{mod.__name__}: none of {names}")


def _find_seed():
    """Seeding lives in app.seed (seed_units); app.units is only a legacy fallback."""
    for mod in (seed_module, units):
        for n in SEED_CANDIDATES:
            fn = getattr(mod, n, None)
            if callable(fn):
                return fn
    raise AttributeError(
        f"No seed helper {SEED_CANDIDATES} in {seed_module.__name__} or {units.__name__}"
    )


def _insert(conn, table, **fields):
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    data = {k: v for k, v in fields.items() if k in cols}
    cur = conn.execute(
        f"INSERT INTO {table} ({','.join(data)}) VALUES ({','.join('?' * len(data))})",
        tuple(data.values()),
    )
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def env(tmp_path, monkeypatch):
    receipts_dir = tmp_path / "receipts"
    exports_dir = tmp_path / "exports"
    backups_dir = tmp_path / "backups"
    for d in (receipts_dir, exports_dir, backups_dir):
        d.mkdir()
    db_path = tmp_path / "test.db"

    for name, val in (
        ("DB_PATH", db_path), ("RECEIPTS_DIR", receipts_dir),
        ("EXPORTS_DIR", exports_dir), ("BACKUP_DIR", backups_dir),
    ):
        monkeypatch.setattr(config, name, val, raising=False)

    conn = _connect_db(db_path)
    init = _first(db, ("init_db", "init_schema", "create_schema", "initialize"))
    _call(init, conn)

    _call(_find_seed(), conn)

    # Mock OCR / PDF text everywhere the extractor might read it.
    patched = 0
    for n in OCR_CANDIDATES:
        orig = getattr(extractor, n, None)
        if callable(orig):
            monkeypatch.setattr(extractor, n, lambda *a, _orig=orig, **k: _mock_ocr_value(_orig, OCR_TEXT))
            patched += 1
    assert patched, "No OCR hook found in app.extractor; add the real name to OCR_CANDIDATES"

    yield {"conn": conn, "receipts": receipts_dir, "exports": exports_dir, "backups": backups_dir}
    conn.close()


def _ingest(env, *, with_context=True):
    conn = env["conn"]
    img = env["receipts"] / "r1.jpg"
    img.write_bytes(b"\xff\xd8fake-jpeg")
    sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rid = _insert(
        conn, "receipts",
        chat_id=-100, message_id=1, sender_id=111, sender_name="tester",
        file_path=str(img),
        telegram_sent_at=sent_at, telegram_sent_et_date=et_today().iso,
        status="PENDING", linked_text="13/10" if with_context else None,
        unit_no="101",  # unconfirmed hint only
    )
    if with_context:
        _insert(
            conn, "telegram_messages",
            chat_id=-100, message_id=2, sender_id=111, text="13/10", sent_at=sent_at,
        )
    return rid


def test_units_seeded(env):
    n = env["conn"].execute("SELECT COUNT(*) FROM units").fetchone()[0]
    assert n >= 197


def test_full_pipeline(env):
    conn = env["conn"]
    as_of = et_today()
    rid = _ingest(env)
    assert conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0] == "PENDING"

    # Extractor
    _call(extractor.process_pending_receipts, conn)
    row = conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    assert row["status"] in REVIEW_STATUSES, row["status"]
    assert row["status"] != "PENDING"
    assert row["transaction_id"] == "FT26287ABC12" and row["amount"] == 1000.0
    assert row["paid_et_date"] == "2019-03-06"

    # Confirm
    before = conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
    _call(billing.confirm_receipt, conn, rid, **CONFIRM_VALUES)
    conn.commit()
    status = conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0]
    assert status == "CONFIRMED"
    after = conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
    assert after > before, "confirm_receipt should allocate at least one charge"

    # Snapshot + exports
    snap = _first(billing, ("record_snapshot",))
    _call(snap, conn, as_of)
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM unpaid_snapshots").fetchone()[0] > 0

    # Exports default to config.EXPORTS_DIR, which the fixture points at tmp_path/exports.
    unpaid_csv = billing.export_unpaid_csv(conn, as_of)
    ledger_csv = billing.export_unit_ledger_csv(conn, "101", as_of)
    assert unpaid_csv.parent == env["exports"] and ledger_csv.parent == env["exports"]
    produced = list(env["exports"].rglob("*.csv"))
    assert len(produced) >= 2, produced
    for p in produced:
        assert p.stat().st_size > 0

    # Backup readable and consistent
    bak = ops.backup_db(conn, env["backups"])
    assert bak.exists() and bak.parent == env["backups"]
    b = sqlite3.connect(bak)
    try:
        assert b.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert b.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0] == "CONFIRMED"
        assert b.execute("SELECT COUNT(*) FROM units").fetchone()[0] >= 197
    finally:
        b.close()


def test_backup_unique_names_and_cli(env, monkeypatch, capsys):
    a = ops.backup_db(env["conn"], env["backups"])
    b = ops.backup_db(env["conn"], env["backups"])
    assert a != b and a.exists() and b.exists()

    monkeypatch.setattr(ops, "_open_conn", lambda: sqlite3.connect(config.DB_PATH))
    assert ops.main(["backup", "--dest", str(env["backups"]), "--keep", "2"]) == 0
    assert "Backup written" in capsys.readouterr().out
    assert len(list(env["backups"].glob("*.sqlite3"))) == 2