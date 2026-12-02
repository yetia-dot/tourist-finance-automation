"""End-to-end: ingest -> extract -> confirm -> snapshot -> export -> backup."""
from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest

from app import billing, config, db, extractor, ops, units
from app.et_calendar import et_today

# ----------------------------- ADAPTER ------------------------------------
# Adjust these if your real names differ.
OCR_CANDIDATES = ("extract_text", "ocr_image", "ocr_text", "extract_pdf_text", "read_receipt_text")
OCR_TEXT = "Commercial Bank of Ethiopia\nTransfer successful\nAmount: 1,000.00 ETB\nTxn ID: FT26287ABC12\nDate: 13/10/2026"
CONFIRM_VALUES = {  # passed only if confirm_receipt accepts the parameter
    "unit_no": "101", "unit": "101", "amount": 1000, "amount_etb": 1000,
    "confirmed_by": "tester", "reviewer": "tester", "note": "e2e",
}
REVIEW_STATUSES = {"NEEDS_REVIEW", "MISMATCH_CHECK", "DUPLICATE_WARNING"}
# --------------------------------------------------------------------------


def _call(fn, *args, **candidates):
    """Call fn with positional args plus only those kwargs it accepts."""
    params = inspect.signature(fn).parameters
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return fn(*args, **candidates)
    return fn(*args, **{k: v for k, v in candidates.items() if k in params})


def _connect_db(db_path: Path) -> sqlite3.Connection:
    connect = _first(db, ("connect", "get_connection", "get_conn"))
    params = inspect.signature(connect).parameters
    has_var_pos = any(p.kind is p.VAR_POSITIONAL for p in params.values())
    pos_count = sum(
        1 for p in params.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    )
    req_count = sum(
        1 for p in params.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) and p.default is p.empty
    )
    conn = connect(db_path) if (has_var_pos or pos_count >= 1) and req_count >= 1 else connect()
    if not isinstance(conn, sqlite3.Connection):
        conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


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

    seed = _first(units, ("seed_units", "seed_roster", "seed"))
    _call(seed, conn)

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
    rid = _insert(
        conn, "receipts",
        file_path=str(img), image_path=str(img), path=str(img),
        sender_id=111, sender="111", chat_id=-100, message_id=1,
        status="PENDING", linked_text="13/10" if with_context else None,
        context_text="13/10" if with_context else None,
        unit_no="101",  # unconfirmed hint only
    )
    if with_context:
        _insert(conn, "messages", sender_id=111, chat_id=-100, message_id=2, text="13/10")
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

    _call(billing.export_unpaid_csv, conn, as_of, dest_dir=env["exports"], out_dir=env["exports"])
    _call(billing.export_unit_ledger_csv, conn, "101", as_of, unit_no="101", dest_dir=env["exports"], out_dir=env["exports"])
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