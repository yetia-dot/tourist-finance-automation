import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from app import config, extractor
from app.et_calendar import to_et_date
from datetime import datetime

ACCOUNT = "1000123456789"

SCHEMA = """
CREATE TABLE receipts (
  id INTEGER PRIMARY KEY, file_path TEXT, caption TEXT, linked_text TEXT,
  telegram_sent_at TEXT, telegram_sent_et_date TEXT, extracted_text TEXT,
  transaction_id TEXT, amount REAL, paid_at TEXT, paid_et_date TEXT,
  receiver_account TEXT, receiver_name TEXT, unit_no TEXT,
  status TEXT DEFAULT 'PENDING', review_notes TEXT)
"""

CBE = """Commercial Bank of Ethiopia
Transaction Date: 12/03/2025 14:33
Reference No: FT25071ABCDE
Receiver Account: 1000123456789
Receiver Name: ZEHARA ALEMU
Transferred Amount: ETB 1,000.00
Service Charge: ETB 0.50
Reason: House 13/10 monthly fee
"""

TELEBIRR = """telebirr
Transaction Number: DCB1X2Y3Z4
Transaction Time: 2025-03-14 09:15:42
Credited Party name: Biniyam Tesfaye
Total Paid Amount: 2,000.00 Birr
Payment Reason: 305
"""

TELEBIRR_FEE = """telebirr
-3,009.00 (ETB)
Transaction Number: DCB9K8L7M6
Transaction Time: 2025-03-14 09:15:42
Credited Party name: Biniyam Tesfaye
Transferred Amount 3,009.00 Birr
Service Fee 9.00
Payment Reason: 305
"""

AMHARIC = """Reference No: FT25072QWERT
Receiver Account: 1000123456789
ተቀባይ ስም: ዘሀራ አለሙ
Amount: 1,000.00 ETB
"""


@pytest.fixture
def conn(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECEIPTS_DIR", tmp_path)
    monkeypatch.setattr(config, "RECEIVING_ACCOUNT", ACCOUNT)
    monkeypatch.setattr(config, "RECEIVER_NAMES", {
        "Zehara": ("Zehara", "ዘሀራ"),
        "Biniyam": ("Biniyam", "ቢንያም"),
        "Asnakech": ("Asnakech", "አስናቀች"),
    })
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(SCHEMA)
    return c


def add(conn, tmp_path, name="r.png", **kw):
    p = tmp_path / name
    if name.endswith(".pdf"):
        p.write_bytes(b"%PDF-1.4")
    else:
        Image.new("RGB", (200, 100), "white").save(p)
    cols = {"file_path": name, "telegram_sent_et_date": "2018-07-04", **kw}
    cur = conn.execute(
        f"INSERT INTO receipts ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        tuple(cols.values()),
    )
    conn.commit()
    return cur.lastrowid


def get(conn, rid):
    return dict(conn.execute("SELECT * FROM receipts WHERE id = ?", (rid,)).fetchone())


def fake_pdf(monkeypatch, *pages):
    page_texts = pages

    class _Pdf:
        pages = [SimpleNamespace(extract_text=lambda t=t: t) for t in page_texts]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(extractor.pdfplumber, "open", lambda p: _Pdf())

class _FakeRapidOCR:
    """Stands in for rapidocr_onnxruntime.RapidOCR.

    app.extractor calls ``engine(np_array)`` and expects ``(result, elapse)`` where
    ``result`` is a list of ``[box, text, score]`` items, or ``None`` if no text found.
    """

    def __init__(self, text=None, error=None, calls=None):
        self.text, self.error, self.calls = text, error, calls

    def __call__(self, img, *args, **kwargs):
        if self.calls is not None:
            self.calls.append(img)
        if self.error is not None:
            raise self.error
        if self.text is None:
            return None, None
        box = [[0, 0], [10, 0], [10, 10], [0, 10]]
        result = [[box, line, 0.99] for line in self.text.splitlines()]
        return result, [0.0, 0.0, 0.0]


def fake_ocr(monkeypatch, text=None, calls=None, error=None):
    engine = _FakeRapidOCR(text=text, error=error, calls=calls)
    monkeypatch.setattr(extractor, "_get_ocr_engine", lambda: engine)
    return engine


def test_cbe_pdf_full_parse(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, CBE)
    rid = add(conn, tmp_path, "cbe.pdf")
    stats = extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert stats["NEEDS_REVIEW"] == 1 and r["status"] == "NEEDS_REVIEW"
    assert r["transaction_id"] == "FT25071ABCDE"
    assert r["amount"] == 1000.0
    assert r["paid_et_date"] == to_et_date(datetime(2025, 3, 12, 14, 33)).iso
    assert r["receiver_account"] == ACCOUNT and r["receiver_name"] == "Zehara"
    assert r["unit_no"] == "1310"
    assert r["extracted_text"].startswith("Commercial Bank")


def test_telebirr_image_uses_rapidocr(conn, tmp_path, monkeypatch):
    calls = []
    fake_ocr(monkeypatch, TELEBIRR, calls)
    rid = add(conn, tmp_path, "t.png")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    # RapidOCR is invoked exactly once with a preprocessed RGB numpy image
    assert len(calls) == 1
    assert isinstance(calls[0], np.ndarray) and calls[0].ndim == 3 and calls[0].shape[2] == 3
    assert r["extracted_text"].startswith("telebirr")
    assert r["transaction_id"] == "DCB1X2Y3Z4"
    assert r["amount"] == 2000.0
    assert r["paid_et_date"] == to_et_date(datetime(2025, 3, 14, 9, 15, 42)).iso
    assert r["receiver_name"] == "Biniyam"
    assert r["unit_no"] == "305"
    assert r["status"] == "NEEDS_REVIEW"


def test_amharic_receiver_and_caption_unit_normalization(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, AMHARIC)
    rid = add(conn, tmp_path, "am.pdf", caption="13/10")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert r["receiver_name"] == "Zehara"
    assert r["unit_no"] == "1310"
    assert r["paid_et_date"] is None
    assert "telegram_sent_et_date=2018-07-04" in r["review_notes"]
    assert r["status"] == "NEEDS_REVIEW"


def test_account_mismatch(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, CBE.replace(ACCOUNT, "1000999999999"))
    rid = add(conn, tmp_path, "a.pdf")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert r["status"] == "MISMATCH_CHECK"
    assert r["receiver_account"] == "1000999999999"
    assert "account" in r["review_notes"].lower()


def test_receiver_name_mismatch(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, CBE.replace("ZEHARA ALEMU", "ABEBE KEBEDE"))
    rid = add(conn, tmp_path, "n.pdf")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert r["status"] == "MISMATCH_CHECK"
    assert "ABEBE" in r["receiver_name"]


def test_duplicate_transaction_id(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, CBE)
    first = add(conn, tmp_path, "one.pdf", status="CONFIRMED", transaction_id="FT25071ABCDE")
    rid = add(conn, tmp_path, "two.pdf")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert r["status"] == "DUPLICATE_WARNING"
    assert str(first) in r["review_notes"]


def test_rejected_duplicate_is_ignored(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, CBE)
    add(conn, tmp_path, "one.pdf", status="REJECTED", transaction_id="FT25071ABCDE")
    rid = add(conn, tmp_path, "two.pdf")
    extractor.process_pending_receipts(conn)
    assert get(conn, rid)["status"] == "NEEDS_REVIEW"


def test_ocr_engine_failure_falls_back_to_review(conn, tmp_path, monkeypatch):
    # RapidOCR raising at call time (e.g. broken onnxruntime / corrupt model)
    fake_ocr(monkeypatch, error=RuntimeError("onnxruntime session failed"))
    rid = add(conn, tmp_path, "x.jpg", caption="#305")
    stats = extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert stats["NEEDS_REVIEW"] == 1
    assert r["status"] == "NEEDS_REVIEW" and r["extracted_text"] is None
    assert "text extraction failed" in r["review_notes"].lower()
    assert "onnxruntime session failed" in r["review_notes"]
    assert r["unit_no"] == "305"  # caption hint still resolved


def test_ocr_engine_unavailable_falls_back_to_review(conn, tmp_path, monkeypatch):
    # RapidOCR() cannot even be constructed (missing runtime / model files)
    def boom():
        raise ImportError("rapidocr_onnxruntime is not installed")

    monkeypatch.setattr(extractor, "_get_ocr_engine", boom)
    rid = add(conn, tmp_path, "x.jpg", caption="#305")
    stats = extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert stats["NEEDS_REVIEW"] == 1
    assert r["status"] == "NEEDS_REVIEW" and r["extracted_text"] is None
    assert "text extraction failed" in r["review_notes"].lower()
    assert "rapidocr" in r["review_notes"].lower()
    assert r["unit_no"] == "305"


def test_ocr_no_text_detected_falls_back_to_review(conn, tmp_path, monkeypatch):
    fake_ocr(monkeypatch, text=None)  # RapidOCR returns (None, None) for a blank image
    rid = add(conn, tmp_path, "blank.png", caption="#305")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert r["status"] == "NEEDS_REVIEW" and r["extracted_text"] is None
    assert "rapidocr detected no text" in r["review_notes"].lower()
    assert "no text could be extracted" in r["review_notes"].lower()
    assert r["unit_no"] == "305"


def test_multiple_units_not_guessed(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, "Reference No: FT25073ZZZZZ\nReason: 1310 and 305\nAmount: 500.00 ETB")
    rid = add(conn, tmp_path, "m.pdf")
    extractor.process_pending_receipts(conn)
    r = get(conn, rid)
    assert r["unit_no"] is None
    assert "Multiple units" in r["review_notes"]


def test_existing_unit_hint_kept_when_no_match(conn, tmp_path, monkeypatch):
    fake_pdf(monkeypatch, "Reference No: FT25074YYYYY\nAmount: 500.00 ETB")
    rid = add(conn, tmp_path, "h.pdf", unit_no="1310")
    extractor.process_pending_receipts(conn)
    assert get(conn, rid)["unit_no"] == "1310"


def test_only_pending_processed_and_missing_file(conn, tmp_path):
    add(conn, tmp_path, "done.pdf", status="CONFIRMED")
    rid = conn.execute("INSERT INTO receipts (file_path) VALUES ('nope.pdf')").lastrowid
    conn.commit()
    stats = extractor.process_pending_receipts(conn)
    assert sum(stats.values()) == 1
    r = get(conn, rid)
    assert r["status"] == "NEEDS_REVIEW" and r["review_notes"]


# ------------------------------------------------- Telebirr: header total - service fee


def _run_telebirr(conn, tmp_path, monkeypatch, text, name="tf.png"):
    fake_ocr(monkeypatch, text)
    rid = add(conn, tmp_path, name)
    extractor.process_pending_receipts(conn)
    return get(conn, rid)


def test_telebirr_header_minus_service_fee(conn, tmp_path, monkeypatch):
    r = _run_telebirr(conn, tmp_path, monkeypatch, TELEBIRR_FEE)
    assert r["amount"] == 3000.0  # was 9.0 (the fee) before the fix
    assert r["transaction_id"] == "DCB9K8L7M6"
    assert r["paid_et_date"] == to_et_date(datetime(2025, 3, 14, 9, 15, 42)).iso
    assert r["receiver_name"] == "Biniyam" and r["unit_no"] == "305"
    assert r["status"] == "NEEDS_REVIEW"
    assert "Amount not found" not in (r["review_notes"] or "")


def test_telebirr_header_without_service_fee(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("Service Fee 9.00\n", "").replace("Transferred Amount 3,009.00 Birr\n", "")
    r = _run_telebirr(conn, tmp_path, monkeypatch, text)
    assert r["amount"] == 3009.0  # fee defaults to 0.00
    assert r["transaction_id"] == "DCB9K8L7M6"


def test_telebirr_fee_value_on_next_line(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("Service Fee 9.00", "Service Fee\n9.00")
    assert _run_telebirr(conn, tmp_path, monkeypatch, text)["amount"] == 3000.0


def test_telebirr_amharic_fee_label_and_plus_header(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("-3,009.00 (ETB)", "+3,009.00 (ETB)").replace(
        "Service Fee 9.00", "የአገልግሎት ክፍያ 9.00")
    assert _run_telebirr(conn, tmp_path, monkeypatch, text)["amount"] == 3000.0


def test_telebirr_fee_vat_row_is_not_taken_as_the_fee(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("Service Fee 9.00", "Service Fee 9.00\nService Fee VAT 1.35")
    assert _run_telebirr(conn, tmp_path, monkeypatch, text)["amount"] == 3000.0


def test_telebirr_fee_not_less_than_header_goes_to_review(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("-3,009.00 (ETB)", "-9.00 (ETB)")
    r = _run_telebirr(conn, tmp_path, monkeypatch, text)
    assert r["amount"] is None  # the fee is never stored as the payment
    assert r["status"] == "NEEDS_REVIEW"
    assert "not positive" in r["review_notes"]
    assert r["transaction_id"] == "DCB9K8L7M6" and r["receiver_name"] == "Biniyam"


def test_telebirr_fee_without_header_goes_to_review(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("-3,009.00 (ETB)\n", "")
    r = _run_telebirr(conn, tmp_path, monkeypatch, text)
    assert r["amount"] is None and r["status"] == "NEEDS_REVIEW"
    assert "header total not found" in r["review_notes"]


def test_telebirr_unreadable_fee_goes_to_review(conn, tmp_path, monkeypatch):
    text = TELEBIRR_FEE.replace("Service Fee 9.00", "Service Fee")
    r = _run_telebirr(conn, tmp_path, monkeypatch, text)
    assert r["amount"] is None and "service fee unclear" in r["review_notes"]


def test_parse_telebirr_amount_is_exact_decimal():
    # binary floats would give 100.19999999999999 for 100.30 - 0.10
    net, notes = extractor.parse_telebirr_amount("telebirr\n-100.30 (ETB)\nService Fee 0.10")
    assert net == Decimal("100.20") and isinstance(net, Decimal) and notes == []
    net, _ = extractor.parse_telebirr_amount("telebirr\n-3,009.00 (ETB)\nService Fee: 9.00")
    assert net == Decimal("3000.00")
    assert extractor.parse_telebirr_amount("telebirr\n-1,000.00 (ETB)")[0] == Decimal("1000.00")


def test_cbe_service_charge_still_ignored_by_generic_path():
    assert extractor.parse_receipt_amount(CBE) == (1000.0, [])
