"""Receipt confirmation, penalty allocation, unpaid balances, snapshots, CSV export."""
from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app import config
from app.et_calendar import EtDate, is_billable

ET_MONTHS = 13
ALLOC_ORDER = ("PENALTY", "MONTHLY_FEE", "EV_CHARGING")
REVIEW_STATUSES = {"NEEDS_REVIEW", "MISMATCH_CHECK"}
CONFIRMABLE = {"PENDING", "OK", "DUPLICATE_WARNING"} | REVIEW_STATUSES


class BillingError(ValueError):
    pass


# ---------- helpers ----------
def _rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    cur = conn.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _fmt(d: EtDate) -> str:
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def _parse(s: str) -> EtDate:
    try:
        y, m, d = (int(p) for p in str(s)[:10].split("-"))
        return EtDate(y, m, d)
    except Exception as e:  # noqa: BLE001
        raise BillingError(f"Invalid Ethiopian date: {s!r}") from e


def _months(as_of: EtDate):
    for y in range(config.BILLING_START[0], as_of.year + 1):
        for m in range(1, ET_MONTHS + 1):
            if (y, m) > (as_of.year, as_of.month):
                return
            if (y, m) >= tuple(config.BILLING_START) and is_billable(y, m):
                yield y, m


def _penalty_due(y: int, m: int, as_of: EtDate) -> int:
    """+PENALTY_STEP per overdue month: 0 through DUE_DAY_LAST of the due month,
    1 step from day 9, +1 step for every later month."""
    diff = (as_of.year - y) * ET_MONTHS + (as_of.month - m)
    if diff < 0:
        return 0
    steps = (1 if as_of.day > config.DUE_DAY_LAST else 0) if diff == 0 else diff + 1
    return steps * config.PENALTY_STEP


def _ev_fee(code) -> int:
    return config.EV_FEES.get((code or "NONE"), 0) if isinstance(code, (str, type(None))) else 0


def _fees(unit: dict) -> dict[str, int]:
    return {"MONTHLY_FEE": config.BASE_MONTHLY_FEE, "EV_CHARGING": _ev_fee(unit["ev_charging"])}


def allocate(amount: float, outstanding: list[tuple[str, float]]) -> tuple[dict[str, float], float]:
    """Pay outstanding items in ALLOC_ORDER; returns ({type: applied}, unallocated)."""
    left, applied = round(amount, 2), {}
    for ctype in ALLOC_ORDER:
        due = sum(o for t, o in outstanding if t == ctype)
        pay = round(min(left, max(due, 0)), 2)
        if pay > 0:
            applied[ctype] = pay
            left = round(left - pay, 2)
    return applied, left


# ---------- confirmation ----------
@dataclass
class ConfirmResult:
    receipt_id: int
    unit_no: str
    et_year: int
    et_month: int
    applied: dict[str, float]
    unallocated: float
    notes: list[str] = field(default_factory=list)


def confirm_receipt(
    conn: sqlite3.Connection,
    receipt_id: int,
    *,
    unit_no: str | None = None,
    paid_et_date: str | None = None,
    et_year: int | None = None,
    et_month: int | None = None,
    reviewer: str | None = None,
    note: str | None = None,
    override_duplicate: bool = False,
) -> ConfirmResult:
    recs = _rows(conn, "SELECT * FROM receipts WHERE id=?", (receipt_id,))
    if not recs:
        raise BillingError(f"Receipt {receipt_id} not found")
    r = recs[0]
    status = r["status"]
    if status == "CONFIRMED":
        raise BillingError(f"Receipt {receipt_id} already confirmed")
    if status not in CONFIRMABLE:
        raise BillingError(f"Receipt {receipt_id} has non-confirmable status {status}")

    notes: list[str] = []
    if status == "DUPLICATE_WARNING":
        if not (override_duplicate or r.get("duplicate_override")):
            raise BillingError("DUPLICATE_WARNING: pass override_duplicate=True to confirm")
        notes.append("duplicate override" + (f" by {reviewer}" if reviewer else ""))
    if status in REVIEW_STATUSES:
        if not (reviewer or "").strip():
            raise BillingError(f"{status}: accountant confirmation requires reviewer")
        notes.append(f"{status} confirmed by {reviewer}")
    if note:
        notes.append(note)

    unit = (unit_no or r.get("unit_no") or "").strip()
    urow = _rows(conn, "SELECT * FROM units WHERE unit_no=? AND is_active=1", (unit,)) if unit else []
    if not urow:
        raise BillingError(f"Unit {unit!r} missing or inactive")
    urow = urow[0]

    pdate = paid_et_date or r.get("paid_et_date")
    if not pdate:
        pdate = r.get("telegram_sent_et_date")
        if not pdate:
            raise BillingError("No paid_et_date or telegram_sent_et_date")
        notes.append("paid_et_date missing; used telegram_sent_et_date")
    paid = _parse(pdate)

    amount = float(r["amount"] or 0)
    if amount <= 0:
        raise BillingError("Receipt amount must be positive")

    y, m = (et_year or paid.year), (et_month or paid.month)
    if not is_billable(y, m) or (y, m) < tuple(config.BILLING_START):
        raise BillingError(f"{y}-{m:02d} is not a billable month")

    existing = {
        c["charge_type"]: c
        for c in _rows(conn, "SELECT * FROM charges WHERE unit_no=? AND et_year=? AND et_month=?", (unit, y, m))
    }
    dues = _fees(urow)
    pen = max(_penalty_due(y, m, paid), (existing.get("PENALTY") or {}).get("amount_due") or 0)
    if pen:
        dues["PENALTY"] = pen
    outstanding = [
        (t, d - ((existing.get(t) or {}).get("amount_paid") or 0)) for t, d in dues.items() if d > 0
    ]
    applied, left = allocate(amount, outstanding)
    if left:
        notes.append(f"unallocated {left:g} ETB")

    with conn:
        for t, due in dues.items():
            prev = (existing.get(t) or {}).get("amount_paid") or 0
            new_paid = round(prev + applied.get(t, 0), 2)
            if t not in existing and not applied.get(t):
                new_paid = 0
            conn.execute(
                """INSERT INTO charges (unit_no, et_year, et_month, charge_type, amount_due,
                       amount_paid, paid_et_date, receipt_id) VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT (unit_no, et_year, et_month, charge_type) DO UPDATE SET
                       amount_due=excluded.amount_due, amount_paid=excluded.amount_paid,
                       paid_et_date=CASE WHEN ? > 0 THEN excluded.paid_et_date ELSE paid_et_date END,
                       receipt_id=CASE WHEN ? > 0 THEN excluded.receipt_id ELSE receipt_id END""",
                (unit, y, m, t, due, new_paid, _fmt(paid) if applied.get(t) else None,
                 receipt_id if applied.get(t) else None, applied.get(t, 0), applied.get(t, 0)),
            )
        merged = "; ".join(filter(None, [r.get("review_notes"), *notes]))
        conn.execute(
            """UPDATE receipts SET status='CONFIRMED', unit_no=?, paid_et_date=?, review_notes=?,
                   duplicate_override=? WHERE id=?""",
            (unit, _fmt(paid), merged or None,
             1 if status == "DUPLICATE_WARNING" else (r.get("duplicate_override") or 0), receipt_id),
        )
    return ConfirmResult(receipt_id, unit, y, m, applied, left, notes)


# ---------- unpaid balances ----------
@dataclass
class UnitBalance:
    unit_no: str
    base_due: float = 0
    ev_due: float = 0
    penalty_due: float = 0
    months: list[tuple[int, int]] = field(default_factory=list)

    @property
    def total(self) -> float:
        return self.base_due + self.ev_due + self.penalty_due


def _unit_balance(unit: dict, charges: list[dict], as_of: EtDate) -> UnitBalance:
    by = {(c["et_year"], c["et_month"], c["charge_type"]): c for c in charges}
    bal = UnitBalance(unit["unit_no"])
    fees = _fees(unit)
    for y, m in _months(as_of):
        paid = lambda t: (by.get((y, m, t)) or {}).get("amount_paid") or 0  # noqa: E731
        base = max(fees["MONTHLY_FEE"] - paid("MONTHLY_FEE"), 0)
        ev = max(fees["EV_CHARGING"] - paid("EV_CHARGING"), 0)
        prow = by.get((y, m, "PENALTY"))
        # fees settled -> penalty frozen at what was charged; otherwise keeps growing
        pen_total = (prow["amount_due"] if prow and not (base or ev) else
                     max(_penalty_due(y, m, as_of), (prow or {}).get("amount_due") or 0))
        pen = max(pen_total - paid("PENALTY"), 0)
        if base or ev or pen:
            bal.base_due += base
            bal.ev_due += ev
            bal.penalty_due += pen
            bal.months.append((y, m))
    return bal


def compute_unpaid(conn: sqlite3.Connection, as_of: EtDate, unit_no: str | None = None) -> list[UnitBalance]:
    sql = "SELECT * FROM units WHERE is_active=1" + (" AND unit_no=?" if unit_no else "") + " ORDER BY unit_no"
    out = []
    for u in _rows(conn, sql, (unit_no,) if unit_no else ()):
        ch = _rows(conn, "SELECT * FROM charges WHERE unit_no=?", (u["unit_no"],))
        out.append(_unit_balance(u, ch, as_of))
    return out


def record_snapshot(conn: sqlite3.Connection, as_of: EtDate) -> int:
    """Replace the (as_of.year, as_of.month) snapshot with units owing > 0. Returns row count."""
    rows = [b for b in compute_unpaid(conn, as_of) if b.total > 0]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        conn.execute("DELETE FROM unpaid_snapshots WHERE et_year=? AND et_month=?", (as_of.year, as_of.month))
        conn.executemany(
            """INSERT INTO unpaid_snapshots (et_year, et_month, unit_no, base_due, ev_due, penalty_due, snapshot_at)
               VALUES (?,?,?,?,?,?,?)""",
            [(as_of.year, as_of.month, b.unit_no, b.base_due, b.ev_due, b.penalty_due, now) for b in rows],
        )
    return len(rows)


# ---------- exports ----------
def _out_dir() -> Path:
    p = Path(config.EXPORTS_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def export_unpaid_csv(conn: sqlite3.Connection, as_of: EtDate, path: Path | None = None) -> Path:
    path = Path(path) if path else _out_dir() / f"unpaid_{as_of.year}-{as_of.month:02d}-{as_of.day:02d}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["unit_no", "months_unpaid", "base_due", "ev_due", "penalty_due", "total_due"])
        for b in compute_unpaid(conn, as_of):
            if b.total > 0:
                w.writerow([b.unit_no, len(b.months), b.base_due, b.ev_due, b.penalty_due, b.total])
    return path


def export_unit_ledger_csv(conn: sqlite3.Connection, unit_no: str, as_of: EtDate, path: Path | None = None) -> Path:
    u = _rows(conn, "SELECT * FROM units WHERE unit_no=?", (unit_no,))
    if not u:
        raise BillingError(f"Unknown unit {unit_no}")
    fees = _fees(u[0])
    ch = {(c["et_year"], c["et_month"], c["charge_type"]): c
          for c in _rows(conn, "SELECT * FROM charges WHERE unit_no=?", (unit_no,))}
    path = Path(path) if path else _out_dir() / f"ledger_{unit_no}_{as_of.year}-{as_of.month:02d}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["et_year", "et_month", "charge_type", "amount_due", "amount_paid", "outstanding", "paid_et_date"])
        for y, m in _months(as_of):
            for t in ("MONTHLY_FEE", "EV_CHARGING", "PENALTY"):
                c = ch.get((y, m, t))
                due = c["amount_due"] if c else fees.get(t, 0)
                if t == "PENALTY":
                    due = max(due or 0, _penalty_due(y, m, as_of)) if not c else due
                if not due:
                    continue
                paid = (c or {}).get("amount_paid") or 0
                w.writerow([y, m, t, due, paid, max(due - paid, 0), (c or {}).get("paid_et_date") or ""])
    return path