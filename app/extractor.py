"""Phase 3: PDF/image text extraction, Ethiopian bank-receipt parsing and rule checks."""
from __future__ import annotations

import logging
import re
import sqlite3
import sys
import threading
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
import pdfplumber
from PIL import Image, ImageOps
from rapidocr_onnxruntime import RapidOCR

from app import config
from app.et_calendar import to_et_date
from app.units import find_units, normalize_unit

log = logging.getLogger(__name__)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

_OCR_ENGINE: RapidOCR | None = None
# Serialises batch runs inside one process (background worker vs. the UI's
# "Run extractor" button) so two threads never process the same receipts.
_BATCH_LOCK = threading.Lock()

# ---------------------------------------------------------------- extraction


def _get_ocr_engine() -> RapidOCR:
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _preprocess_for_ocr(img: Image.Image) -> np.ndarray:
    im = ImageOps.exif_transpose(img).convert("RGB")
    if max(im.size) < 1200:  # small screenshots OCR better upscaled
        im = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
    return np.asarray(im)


def _ocr(path: Path) -> tuple[str, list[str]]:
    with Image.open(path) as im:
        arr = _preprocess_for_ocr(im)

    engine = _get_ocr_engine()
    result, _ = engine(arr)
    if not result:
        return "", ["RapidOCR detected no text in the image."]

    lines = [
        str(item[1]).strip()
        for item in result
        if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[1]).strip()
    ]
    return "\n".join(lines), []


def extract_text(path: Path) -> tuple[str | None, list[str]]:
    """Return (text or None, notes). Never raises."""
    ext = path.suffix.lower()
    notes: list[str] = []
    try:
        if ext == ".pdf":
            with pdfplumber.open(path) as pdf:
                text = "\n".join((p.extract_text() or "") for p in pdf.pages)
        elif ext in IMAGE_EXTS:
            text, notes = _ocr(path)
        else:
            return None, [f"Unsupported file type '{ext}'; manual review needed."]
    except OSError as exc:
        return None, [f"Could not read receipt file {path.name}: {exc}"]
    except Exception as exc:  # corrupt PDF/image, missing runtime, etc.
        return None, [f"Text extraction failed for {path.name}: {exc}"]
    text = (text or "").strip()
    if not text:
        return None, notes + ["No text could be extracted from the receipt."]
    return text, notes


# ------------------------------------------------------------------- parsing

# CBE transaction IDs start with FT and have a total length of 12 characters (FT + 10 chars).
_CBE_FT_12 = re.compile(r"(?<![A-Z0-9])(FT[A-Z0-9]{10})(?![A-Z0-9])", re.I)
# Fallback for longer/TT transfer codes if ever encountered.
_FT_TT_FALLBACK = re.compile(r"(?<![A-Z0-9])((?:FT|TT)[A-Z0-9]{8,18})(?![A-Z0-9])", re.I)

_TXN_LABEL_SAME_LINE = re.compile(
    r"(?:transaction\s*(?:id|no\.?|number|ref(?:erence)?)|reference\s*(?:no\.?|number|id)?"
    r"|ref\.?\s*(?:no\.?|number)?|receipt\s*(?:no\.?|number)|invoice\s*(?:no\.?|number)"
    r"|የግብይት\s*ቁጥር|የክፍያ\s*ቁጥር|ደረሰኝ\s*ቁጥር)\s*[:#\-]?\s*([A-Z0-9]{6,24})",
    re.I,
)
_TXN_LABEL_ONLY = re.compile(
    r"^\s*(?:transaction\s*(?:id|no\.?|number|ref(?:erence)?)|reference\s*(?:no\.?|number|id)?"
    r"|receipt\s*(?:no\.?|number)|invoice\s*(?:no\.?|number)|የግብይት\s*ቁጥር|የክፍያ\s*ቁጥር)\s*[:#\-]?\s*$",
    re.I,
)
_TXN_VALUE_LINE = re.compile(r"^\s*([A-Z0-9]{6,24})\s*$", re.I)

_N = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
_AMOUNT_RXS = [
    re.compile(p, re.I)
    for p in (
        r"(?:transferred|transaction|paid|sent|credited)\s+amount[^\d\n]{0,25}" + _N,
        r"\bamount\b[^\d\n]{0,25}" + _N,
        r"(?:የተላከ\w*\s*)?(?:የብር\s*)?መጠን[^\d\n]{0,25}" + _N,
        r"(?:ETB|Birr|ብር)\s*" + _N,
        _N + r"\s*(?:ETB|Birr|ብር)",
    )
]
_FEE_WORDS = re.compile(r"charge|fee|vat|tax|commission|balance", re.I)

_MONTHS = {}
for _i, _name in enumerate(
    ("january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"), 1):
    _MONTHS[_name] = _MONTHS[_name[:3]] = _i
_MONTHS["sept"] = 9

_T = r"(?:[\s,T]*(?:at)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?)?"
_VAT_REG_CONTEXT = re.compile(r"vat\s*registration(?:\s*date)?", re.I)
_TXN_TIME_PREFIX = r"(?:transaction\s*time\s*[:\-]?\s*)?"
_DATE_RXS = [
    ("ymd", re.compile(_TXN_TIME_PREFIX + r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})" + _T, re.I)),
    ("dmy", re.compile(_TXN_TIME_PREFIX + r"(?<!\d)(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})" + _T, re.I)),
    ("dMy", re.compile(_TXN_TIME_PREFIX + r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?[-\s,]+([A-Za-z]{3,9})\.?[-\s,]+(\d{4})" + _T, re.I)),
    ("Mdy", re.compile(_TXN_TIME_PREFIX + r"(?:(?:on|at|date\s*[:\-]?)\s*)?([A-Za-z]{3,9})\.?\s*(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})" + _T, re.I)),
]

_REMARK = re.compile(
    r"(?:reason|remarks?|narrative|note|purpose|description|details|ምክንያት|ማስታወሻ|መግለጫ)\s*[:\-]\s*(.+)",
    re.I,
)
_ACCT_LABEL = re.compile(
    r"(?:\b(?:receiver|beneficiary|credit(?:ed)?|recipient|to)\s*(?:account|acc\.?)\s*(?:no\.?|number)?"
    r"|ተቀባይ\s*(?:ሂሳብ|አካውንት)\s*(?:ቁጥር)?)\s*[:\-]?\s*([0-9Xx*][0-9Xx*\- ]{5,28}[0-9Xx*])",
    re.I,
)
_NAME_LABEL = re.compile(
    r"(?:\b(?:receiver|beneficiary|recipient|account\s*holder|to|credit(?:ed)?\s*account)(?:\s*name)?"
    r"|\bcredited\s*(?:to|party)(?:\s*name)?|ተቀባይ(?:\s*ስም)?|የተቀባይ\s*ስም)\s*[:\-]\s*(.+)",
    re.I,
)


def parse_transaction_id(text: str) -> str | None:
    # 1. Exact 12-character CBE FT code (FT + 10 alphanumeric characters).
    m = _CBE_FT_12.search(text.upper())
    if m:
        return m.group(1).upper()

    # 2. Explicit label such as "Transaction number: ..." (Telebirr / bank slips).
    for m in _TXN_LABEL_SAME_LINE.finditer(text):
        val = m.group(1).strip().upper()
        if any(c.isdigit() for c in val):
            return val

    # 3. Label on one line ("Transaction number") and value on the next line.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for idx, ln in enumerate(lines[:-1]):
        if _TXN_LABEL_ONLY.match(ln):
            nxt_m = _TXN_VALUE_LINE.match(lines[idx + 1])
            if nxt_m:
                val = nxt_m.group(1).strip().upper()
                if any(c.isdigit() for c in val):
                    return val

    # 4. Fallback for non-12 FT/TT transfer codes.
    fb = _FT_TT_FALLBACK.search(text.upper())
    if fb:
        return fb.group(1).upper()

    return None


def parse_amount(text: str) -> float | None:
    for rx in _AMOUNT_RXS:
        for m in rx.finditer(text):
            line_start = text.rfind("\n", 0, m.start()) + 1
            if _FEE_WORDS.search(text[line_start:m.start(1)]):
                continue
            try:
                val = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if val > 0:
                return val
    return None


# ------------------------------------------------------------ Telebirr amount
# Telebirr slips show a prominent signed header total (e.g. "-3,009.00 (ETB)") that already
# includes the service fee. The amount we record is header_total - service_fee.

_CENTS = Decimal("0.01")
_TELEBIRR_MARK = re.compile(r"tele\s*birr|ቴሌብር", re.I)
_SIGN = r"[-+\u2212\u2013\u2014]"
_CUR = r"(?:ETB|Birr|ብር)"
_HEADER_LINE = re.compile(
    r"^\s*(?P<sign>" + _SIGN + r")?\s*(?P<num>" + _N + r")\s*"
    r"(?P<cur>\(\s*" + _CUR + r"\s*\)|" + _CUR + r")?\s*$",
    re.I,
)
_HEADER_SCAN_LINES = 10
_FEE_LABEL = re.compile(
    r"service\s*(?:fee|charge)|(?<![a-z])fee(?![a-z])|የአገልግሎት\s*ክፍያ|አገልግሎት\s*ክፍያ", re.I
)
_FEE_TAX_WORDS = re.compile(r"vat|tax|ቫት|ታክስ", re.I)
_VALUE_AFTER = re.compile(r"[:\-]?\s*(?:" + _CUR + r"\s*)?" + _N + r"\s*(?:\(?\s*" + _CUR + r"\s*\)?)?\s*$", re.I)
_VALUE_ONLY = re.compile(r"^\s*(?:" + _CUR + r"\s*)?" + _N + r"\s*(?:\(?\s*" + _CUR + r"\s*\)?)?\s*$", re.I)


def _dec(s: str) -> Decimal | None:
    try:
        return Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None


def _find_header_total(lines: list[str]) -> Decimal | None:
    """First signed/currency-marked standalone amount near the top of the slip (sign stripped)."""
    for ln in lines[:_HEADER_SCAN_LINES]:
        m = _HEADER_LINE.match(ln)
        if m and (m.group("sign") or m.group("cur")):
            val = _dec(m.group("num"))
            if val is not None:
                return val
    return None


def _find_service_fees(lines: list[str]) -> tuple[list[Decimal], bool]:
    """Return (fee values found, whether any fee label had no readable value)."""
    fees: list[Decimal] = []
    unreadable = False
    for idx, ln in enumerate(lines):
        lm = _FEE_LABEL.search(ln)
        if not lm or _FEE_TAX_WORDS.search(ln):
            continue
        val_txt = None
        same = _VALUE_AFTER.match(ln[lm.end():])
        if same:
            val_txt = same.group(1)
        elif idx + 1 < len(lines) and not _FEE_LABEL.search(lines[idx + 1]):
            nxt = _VALUE_ONLY.match(lines[idx + 1])
            if nxt:
                val_txt = nxt.group(1)
        val = _dec(val_txt) if val_txt else None
        if val is None:
            unreadable = True
        else:
            fees.append(val)
    return fees, unreadable


def parse_telebirr_amount(text: str) -> tuple[Decimal | None, list[str]]:
    """Net Telebirr payment = header total - service fee, in exact Decimal.

    Returns (amount or None, notes). None + a note means "send to NEEDS_REVIEW": we never
    store a fee (or a guess) as the payment amount.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    header = _find_header_total(lines)
    fees, fee_unreadable = _find_service_fees(lines)

    if header is None:
        if fees or fee_unreadable:
            return None, ["Telebirr header total not found next to a service fee; amount needs manual review."]
        return None, []  # nothing Telebirr-specific here; caller falls back to generic parsing
    if fee_unreadable or len(set(fees)) > 1:
        return None, [
            f"Telebirr service fee unclear (found {[str(f) for f in fees] or 'unreadable value'}); "
            f"header total {header.quantize(_CENTS)} not auto-deducted, amount needs manual review."
        ]
    fee = fees[0] if fees else Decimal("0.00")
    net = (header - fee).quantize(_CENTS)
    if net <= 0:
        return None, [
            f"Telebirr amount after fee is not positive (header {header.quantize(_CENTS)} - "
            f"fee {fee.quantize(_CENTS)} = {net}); amount needs manual review."
        ]
    return net, []


def _is_telebirr(text: str) -> bool:
    if _TELEBIRR_MARK.search(text):
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    fees, _ = _find_service_fees(lines)
    return bool(fees) and _find_header_total(lines) is not None


def parse_receipt_amount(text: str) -> tuple[float | None, list[str]]:
    """Amount (as float for the REAL column) plus review notes. Telebirr uses header - fee."""
    if _is_telebirr(text):
        net, notes = parse_telebirr_amount(text)
        if net is not None:
            return float(net), notes
        if notes:
            return None, notes
    return parse_amount(text), []


def _to_dt(kind: str, g: tuple) -> datetime | None:
    try:
        if kind == "ymd":
            y, mo, d = int(g[0]), int(g[1]), int(g[2])
        elif kind == "dmy":
            d, mo, y = int(g[0]), int(g[1]), int(g[2])
        elif kind == "dMy":
            d, mo, y = int(g[0]), _MONTHS.get(g[1].lower()), int(g[2])
        else:
            mo, d, y = _MONTHS.get(g[0].lower()), int(g[1]), int(g[2])
        if not mo or not 2000 <= y <= 2100:
            return None
        hh, mm, ss, ap = g[3:7]
        hour, minute, sec = int(hh or 0), int(mm or 0), int(ss or 0)
        if ap:
            hour %= 12
            if ap.lower() == "pm":
                hour += 12
        return datetime(y, mo, d, hour, minute, sec)
    except ValueError:
        return None


def parse_paid_at(text: str) -> datetime | None:
    """Earliest parseable Gregorian (GC) payment date in the text (skips VAT registration dates)."""
    hits: list[tuple[int, datetime]] = []
    for kind, rx in _DATE_RXS:
        for m in rx.finditer(text):
            ctx = text[max(0, m.start() - 45) : min(len(text), m.end() + 20)]
            if _VAT_REG_CONTEXT.search(ctx):
                continue
            dt = _to_dt(kind, m.groups())
            if dt:
                hits.append((m.start(), dt))
    return min(hits, key=lambda h: h[0])[1] if hits else None


def resolve_receipt_unit(
    text: str | None, caption: str | None, linked_text: str | None, hint: str | None
) -> tuple[str | None, list[str]]:
    """Remark/reason/note on the receipt wins, then caption/linked_text. Never guesses."""
    notes: list[str] = []
    remark_units: dict[str, None] = {}
    for m in _REMARK.finditer(text or ""):
        for u in find_units(m.group(1)):
            remark_units.setdefault(u)
    ctx_units: dict[str, None] = {}
    for t in (caption, linked_text):
        for u in find_units(t):
            ctx_units.setdefault(u)

    cands = list(remark_units) or list(ctx_units)
    hint_n = normalize_unit(hint) if hint else None
    if len(cands) == 1:
        unit = cands[0]
        if remark_units and ctx_units and set(ctx_units) != {unit}:
            notes.append(f"Caption/linked text mention other unit(s) {list(ctx_units)}; used receipt remark {unit}.")
        if hint_n and hint_n != unit:
            notes.append(f"Existing unit hint {hint_n} differs from detected unit {unit}.")
        return unit, notes
    if len(cands) > 1:
        notes.append(f"Multiple units found {cands}; not guessing.")
        if hint_n in cands:
            return hint_n, notes
        return None, notes
    if hint_n:
        return hint_n, notes
    notes.append("No valid unit number found.")
    return None, notes


# -------------------------------------------------------------- verification


def _fold(s: str) -> str:
    return re.sub(r"\s+", " ", s).casefold().strip()


def _norm_acct(s: str) -> str:
    return re.sub(r"[^0-9Xx*]", "", s).upper().replace("*", "X")


def _acct_matches(found: str, expected: str) -> bool:
    f, e = _norm_acct(found), _norm_acct(expected)
    if not f or not e:
        return False
    if len(f) == len(e):
        return all(a == b or a == "X" for a, b in zip(f, e))
    tail = re.search(r"(\d{3,})$", f)
    return bool(tail) and "X" in f and e.endswith(tail.group(1))


def check_receiver_account(text: str) -> tuple[str | None, str | None]:
    """Return (receiver_account, mismatch_note)."""
    expected = re.sub(r"[\s\-]", "", str(config.RECEIVING_ACCOUNT or ""))
    explicit = [m.group(1).strip() for m in _ACCT_LABEL.finditer(text)]
    if not expected:
        return (explicit[0] if explicit else None), None
    if explicit:
        if any(_acct_matches(a, expected) for a in explicit):
            return expected, None
        return explicit[0], f"Receiver account '{explicit[0]}' does not match expected account."
    if expected in re.sub(r"[\s\-]", "", text):
        return expected, None
    return None, None


def check_receiver_name(text: str) -> tuple[str | None, str | None]:
    """Return (receiver_name, mismatch_note). Matches English + Amharic variants."""
    names = config.RECEIVER_NAMES or {}
    if not names:
        return None, None

    def key_for(s: str) -> str | None:
        folded = _fold(s)
        for key, variants in names.items():
            if any(_fold(v) in folded for v in (key, *variants) if v):
                return key
        return None

    explicit = [m.group(1).strip() for m in _NAME_LABEL.finditer(text)]
    for val in explicit:
        key = key_for(val)
        if key:
            return key, None
    if explicit:
        return explicit[0][:100], f"Receiver name '{explicit[0][:100]}' is not an expected receiver."
    return key_for(text), None


# ---------------------------------------------------------------- processing

_COLS = (
    "extracted_text", "transaction_id", "amount", "paid_at", "paid_et_date",
    "receiver_account", "receiver_name", "unit_no", "status", "review_notes",
)


def _join_notes(existing: str | None, notes: list[str]) -> str | None:
    parts = ([existing] if existing else []) + notes
    return "\n".join(parts) if parts else None


def process_receipt(conn: sqlite3.Connection, row: dict) -> str:
    notes: list[str] = []
    fp = row.get("file_path")
    if fp:
        text, ex_notes = extract_text(Path(config.RECEIPTS_DIR) / fp)
    else:
        text, ex_notes = None, ["Receipt has no file_path."]
    notes += ex_notes

    f: dict = {c: None for c in _COLS}
    f["extracted_text"] = text
    mismatches: list[str] = []

    if text:
        f["transaction_id"] = parse_transaction_id(text)
        f["amount"], amount_notes = parse_receipt_amount(text)
        notes += amount_notes
        if not f["transaction_id"]:
            notes.append("Transaction ID not found.")
        if f["amount"] is None and not amount_notes:
            notes.append("Amount not found.")

        dt = parse_paid_at(text)
        if dt:
            f["paid_at"] = dt.isoformat(timespec="seconds")
            try:
                f["paid_et_date"] = to_et_date(dt).iso
            except Exception as exc:
                notes.append(f"Could not convert receipt date to Ethiopian calendar: {exc}")
        if not f["paid_et_date"]:
            notes.append(
                "Receipt date unreadable; paid_et_date left empty "
                f"(fall back to telegram_sent_et_date={row.get('telegram_sent_et_date')})."
            )

        f["receiver_account"], acct_issue = check_receiver_account(text)
        f["receiver_name"], name_issue = check_receiver_name(text)
        mismatches = [m for m in (acct_issue, name_issue) if m]

    f["unit_no"], unit_notes = resolve_receipt_unit(
        text, row.get("caption"), row.get("linked_text"), row.get("unit_no")
    )
    notes += unit_notes

    status = "NEEDS_REVIEW"
    if mismatches:
        notes += mismatches
        status = "MISMATCH_CHECK"
    if f["transaction_id"]:
        dup = conn.execute(
            "SELECT id FROM receipts WHERE transaction_id = ? AND id <> ? AND status <> 'REJECTED'",
            (f["transaction_id"], row["id"]),
        ).fetchall()
        if dup:
            notes.append(f"Duplicate transaction_id {f['transaction_id']} (receipt id(s) {[d[0] for d in dup]}).")
            if status != "MISMATCH_CHECK":  # mismatch is the higher-risk flag; both notes are kept
                status = "DUPLICATE_WARNING"

    f["status"] = status
    f["review_notes"] = _join_notes(row.get("review_notes"), notes)
    conn.execute(
        f"UPDATE receipts SET {', '.join(f'{c} = :{c}' for c in _COLS)} WHERE id = :id",
        {**f, "id": row["id"]},
    )
    conn.commit()
    return status


def process_pending_receipts(conn: sqlite3.Connection) -> Counter:
    """Process every PENDING receipt; returns Counter of resulting statuses."""
    with _BATCH_LOCK:
        return _process_pending(conn)


def _process_pending(conn: sqlite3.Connection) -> Counter:
    cur = conn.execute("SELECT * FROM receipts WHERE status = 'PENDING' ORDER BY id")
    names = [d[0] for d in cur.description]
    rows = [dict(zip(names, r)) for r in cur.fetchall()]
    stats: Counter = Counter()
    for row in rows:
        try:
            stats[process_receipt(conn, row)] += 1
        except Exception as exc:  # never let one receipt stop the batch
            log.exception("Receipt %s failed", row.get("id"))
            conn.rollback()
            conn.execute(
                "UPDATE receipts SET status = 'NEEDS_REVIEW', review_notes = ? WHERE id = ?",
                (_join_notes(row.get("review_notes"), [f"Processing error: {exc}"]), row["id"]),
            )
            conn.commit()
            stats["NEEDS_REVIEW"] += 1
    return stats


def _open_connection() -> sqlite3.Connection:
    from app import db

    for name in ("get_connection", "connect", "get_conn"):
        fn = getattr(db, name, None)
        if callable(fn):
            return fn()
    return sqlite3.connect(config.DB_PATH)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config.ensure_dirs()
    conn = _open_connection()
    try:
        stats = process_pending_receipts(conn)
    finally:
        conn.close()
    total = sum(stats.values())
    print(f"Processed {total} receipt(s): " + (", ".join(f"{k}={v}" for k, v in sorted(stats.items())) or "none pending"))
    return 0


if __name__ == "__main__":
    sys.exit(main())