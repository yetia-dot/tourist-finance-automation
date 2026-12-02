import csv
import sqlite3

import pytest

from app import billing, config
from app.billing import BillingError
from app.et_calendar import EtDate

SCHEMA = """
CREATE TABLE units(unit_no TEXT PRIMARY KEY, floor INT, seq INT, ev_charging TEXT DEFAULT 'NONE',
                   is_active INT DEFAULT 1, created_at TEXT);
CREATE TABLE receipts(id INTEGER PRIMARY KEY, unit_no TEXT, amount REAL, paid_at TEXT, paid_et_date TEXT,
    telegram_sent_at TEXT, telegram_sent_et_date TEXT, status TEXT, duplicate_override INT DEFAULT 0, review_notes TEXT);
CREATE TABLE charges(id INTEGER PRIMARY KEY, unit_no TEXT, et_year INT, et_month INT, charge_type TEXT,
    amount_due REAL, amount_paid REAL DEFAULT 0, paid_et_date TEXT, receipt_id INT,
    UNIQUE(unit_no, et_year, et_month, charge_type));
CREATE TABLE unpaid_snapshots(id INTEGER PRIMARY KEY, et_year INT, et_month INT, unit_no TEXT,
    base_due REAL, ev_due REAL, penalty_due REAL, snapshot_at TEXT, UNIQUE(et_year, et_month, unit_no));
"""


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    c.executemany("INSERT INTO units(unit_no,floor,seq,ev_charging,is_active) VALUES (?,?,?,?,?)",
                  [("101", 1, 1, "NONE", 1), ("102", 1, 2, "CODE2", 1),
                   ("103", 1, 3, "CODE3", 1), ("104", 1, 4, "NONE", 0)])
    return c


def rcpt(conn, id_=1, unit="101", amount=1000, paid="2019-03-05", status="PENDING", sent=None, override=0):
    conn.execute("INSERT INTO receipts(id,unit_no,amount,paid_et_date,telegram_sent_et_date,status,duplicate_override)"
                 " VALUES (?,?,?,?,?,?,?)", (id_, unit, amount, paid, sent, status, override))


def charges(conn, unit="101"):
    return {(r[0], r[1], r[2]): (r[3], r[4]) for r in conn.execute(
        "SELECT et_year, et_month, charge_type, amount_due, amount_paid FROM charges WHERE unit_no=?", (unit,))}


def test_on_time_no_penalty(conn):
    rcpt(conn, paid="2019-03-08")
    res = billing.confirm_receipt(conn, 1)
    assert res.applied == {"MONTHLY_FEE": 1000} and res.unallocated == 0
    assert (2019, 3, "PENALTY") not in charges(conn)
    assert conn.execute("SELECT status FROM receipts").fetchone()[0] == "CONFIRMED"


def test_late_day9_penalty_first(conn):
    rcpt(conn, amount=1100, paid="2019-03-09")
    res = billing.confirm_receipt(conn, 1)
    assert res.applied == {"PENALTY": 100, "MONTHLY_FEE": 1000}


def test_multi_month_penalty_steps(conn):
    rcpt(conn, amount=1300, paid="2019-05-02")
    billing.confirm_receipt(conn, 1, et_year=2019, et_month=3)
    assert charges(conn)[(2019, 3, "PENALTY")] == (300, 300)


def test_ev_fees(conn):
    rcpt(conn, 1, "102", 3000, "2019-03-01")
    rcpt(conn, 2, "103", 4000, "2019-03-01")
    assert billing.confirm_receipt(conn, 1).applied == {"MONTHLY_FEE": 1000, "EV_CHARGING": 2000}
    assert billing.confirm_receipt(conn, 2).applied == {"MONTHLY_FEE": 1000, "EV_CHARGING": 3000}


def test_partial_then_remainder(conn):
    rcpt(conn, 1, amount=600)
    rcpt(conn, 2, amount=400)
    billing.confirm_receipt(conn, 1)
    billing.confirm_receipt(conn, 2)
    assert charges(conn)[(2019, 3, "MONTHLY_FEE")] == (1000, 1000)


def test_pre_hidar_not_billable(conn):
    rcpt(conn, paid="2019-02-05")
    with pytest.raises(BillingError):
        billing.confirm_receipt(conn, 1)
    assert billing.compute_unpaid(conn, EtDate(2019, 2, 5))[0].total == 0


def test_duplicate_blocked_then_override(conn):
    rcpt(conn, status="DUPLICATE_WARNING")
    with pytest.raises(BillingError):
        billing.confirm_receipt(conn, 1)
    billing.confirm_receipt(conn, 1, override_duplicate=True)
    assert conn.execute("SELECT duplicate_override FROM receipts").fetchone()[0] == 1


def test_needs_review_requires_reviewer(conn):
    rcpt(conn, status="NEEDS_REVIEW")
    with pytest.raises(BillingError):
        billing.confirm_receipt(conn, 1)
    billing.confirm_receipt(conn, 1, reviewer="acct", note="checked bank")
    notes = conn.execute("SELECT review_notes FROM receipts").fetchone()[0]
    assert "acct" in notes and "checked bank" in notes


def test_fallback_to_telegram_date_and_unit_validation(conn):
    rcpt(conn, paid=None, sent="2019-03-04")
    billing.confirm_receipt(conn, 1)
    assert "used telegram_sent_et_date" in conn.execute("SELECT review_notes FROM receipts").fetchone()[0]
    rcpt(conn, 2, unit="104")
    with pytest.raises(BillingError):
        billing.confirm_receipt(conn, 2)
    rcpt(conn, 3, unit=None)
    with pytest.raises(BillingError):
        billing.confirm_receipt(conn, 3)


def test_overpayment_unallocated(conn):
    rcpt(conn, amount=1500)
    assert billing.confirm_receipt(conn, 1).unallocated == 500


def test_unpaid_balances_grow(conn):
    b = {x.unit_no: x for x in billing.compute_unpaid(conn, EtDate(2019, 4, 9))}
    assert b["101"].base_due == 2000 and b["101"].penalty_due == 300  # Hidar 2 steps + Tahsas 1 step
    assert b["103"].ev_due == 6000 and "104" not in b


def test_paid_late_penalty_frozen(conn):
    rcpt(conn, amount=1100, paid="2019-03-09")
    billing.confirm_receipt(conn, 1)
    b = billing.compute_unpaid(conn, EtDate(2019, 3, 20))[0]
    assert b.total == 0


def test_snapshot_replace_and_export(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path)
    as_of = EtDate(2019, 3, 10)
    assert billing.record_snapshot(conn, as_of) == 3
    rcpt(conn, amount=1100, paid="2019-03-09")
    billing.confirm_receipt(conn, 1)
    assert billing.record_snapshot(conn, as_of) == 2
    assert conn.execute("SELECT COUNT(*) FROM unpaid_snapshots").fetchone()[0] == 2
    p = billing.export_unpaid_csv(conn, as_of)
    rows = list(csv.DictReader(p.open(encoding="utf-8-sig")))
    assert p.parent == tmp_path and {r["unit_no"] for r in rows} == {"102", "103"}
    led = billing.export_unit_ledger_csv(conn, "101", as_of)
    assert any(r["charge_type"] == "PENALTY" and r["outstanding"] == "0.0"
               for r in csv.DictReader(led.open(encoding="utf-8-sig")))