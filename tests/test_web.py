import http.client
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from app import billing, db, web
from app.billing import BillingError


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    receipts = tmp_path / "receipts"
    receipts.mkdir()

    def connect():
        c = sqlite3.connect(db_file)
        c.row_factory = sqlite3.Row
        return c

    conn = connect()
    db.init_db(conn)
    conn.commit()

    def insert(**vals):
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(receipts)")}
        row = dict(vals)
        for name, info in cols.items():  # fill required columns we don't care about
            if name not in row and info["notnull"] and info["dflt_value"] is None and not info["pk"]:
                row[name] = 0 if "INT" in (info["type"] or "").upper() else ""
        keys = ",".join(row)
        cur = conn.execute(f"INSERT INTO receipts ({keys}) VALUES ({','.join('?' * len(row))})",
                           list(row.values()))
        conn.commit()
        return cur.lastrowid

    server = web.make_server(web.App(connect, receipts), port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(web, "et_today", lambda: (2018, 4, 10))
    yield base, insert, connect, receipts
    server.shutdown()
    server.server_close()
    conn.close()


def get(url):
    with urllib.request.urlopen(url) as r:
        return r.status, r.headers, r.read()


def post(url, data=None):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data or {}).encode())
    with urllib.request.urlopen(req) as r:  # follows 303
        return r.status, r.headers, r.read().decode()


def test_queue_lists_only_reviewable(env):
    base, insert, _, receipts = env
    (receipts / "a.png").write_bytes(b"\x89PNG")
    insert(status="NEEDS_REVIEW", file_path="a.png", unit_no="101", amount=1000,
           transaction_id="TX1", paid_et_date="2018-04-02", receiver_name="Bldg Mgmt",
           review_notes="check amount")
    insert(status="CONFIRMED", transaction_id="TX-DONE")
    _, _, body = get(base + "/")
    page = body.decode()
    assert "TX1" in page and "Bldg Mgmt" in page and "check amount" in page
    assert "/receipts/1/file" in page and "TX-DONE" not in page
    _, headers, data = get(base + "/receipts/1/file")
    assert data == b"\x89PNG" and headers["Content-Type"] == "image/png"


def test_receipt_file_blocks_traversal(env):
    base, insert, _, _ = env
    insert(status="PENDING", file_path="../../etc/passwd")
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(base + "/receipts/1/file")
    assert exc.value.code == 404


def test_confirm_success_and_error(env, monkeypatch):
    base, insert, _, _ = env
    rid = insert(status="NEEDS_REVIEW", unit_no="101")
    calls = []
    monkeypatch.setattr(billing, "confirm_receipt", lambda conn, r, **kw: calls.append((r, kw)))
    form = {"unit_no": "102", "paid_et_date": "2018-04-03", "et_year": "2018", "et_month": "4",
            "reviewer": "Abebe", "note": "ok", "override_duplicate": "1"}
    _, _, page = post(f"{base}/receipts/{rid}/confirm", form)
    assert "confirmed" in page
    r, kw = calls[0]
    assert r == rid and kw["unit_no"] == "102" and kw["et_year"] == 2018
    assert kw["et_month"] == 4 and kw["override_duplicate"] is True and kw["reviewer"] == "Abebe"

    def boom(*a, **k):
        raise BillingError("duplicate transaction")

    monkeypatch.setattr(billing, "confirm_receipt", boom)
    _, _, page = post(f"{base}/receipts/{rid}/confirm", form)
    assert "not confirmed" in page and "duplicate transaction" in page


def test_confirm_rejects_bad_period(env):
    base, insert, _, _ = env
    rid = insert(status="NEEDS_REVIEW")
    _, _, page = post(f"{base}/receipts/{rid}/confirm", {
        "unit_no": "101", "paid_et_date": "2018-04-03", "et_year": "x", "et_month": "4",
        "reviewer": "A"})
    assert "Invalid input" in page


def test_reject_receipt(env):
    base, insert, connect, _ = env
    rid = insert(status="NEEDS_REVIEW", review_notes="blurry")
    _, _, page = post(f"{base}/receipts/{rid}/reject", {"reason": "spam", "reviewer": "Abebe"})
    assert "rejected" in page
    row = connect().execute("SELECT status, review_notes FROM receipts WHERE id=?", (rid,)).fetchone()
    assert row["status"] == "REJECTED" and "spam" in row["review_notes"] and "blurry" in row["review_notes"]
    _, _, page = post(f"{base}/receipts/{rid}/reject", {"reason": ""})
    assert "reason required" in page


def test_run_extractor(env, monkeypatch):
    base, _, _, _ = env
    monkeypatch.setattr(web, "process_pending_receipts", lambda conn: {"processed": 3})
    _, _, page = post(base + "/run-extractor")
    assert "Extractor finished" in page and "processed" in page


def test_balances_and_unit_lookup(env, monkeypatch):
    base, _, _, _ = env
    monkeypatch.setattr(billing, "compute_unpaid", lambda conn, as_of: [
        {"unit_no": "101", "owed": 1100}, {"unit_no": "102", "owed": 2200}])
    _, _, body = get(base + "/balances")
    assert b"1100" in body and b"2200" in body
    _, _, body = get(base + "/balances?unit=102")
    assert b"2200" in body and b"1100" not in body


def test_snapshot(env, monkeypatch):
    base, _, _, _ = env
    seen = []
    monkeypatch.setattr(billing, "record_snapshot", lambda conn, as_of: seen.append(as_of))
    monkeypatch.setattr(billing, "compute_unpaid", lambda conn, as_of: [])
    _, _, page = post(base + "/snapshot")
    assert seen and "Snapshot recorded" in page


def test_export_unpaid_download_and_ledger(env, monkeypatch, tmp_path):
    base, _, _, _ = env
    out = tmp_path / "unpaid.csv"
    out.write_text("unit_no,owed\n101,1100\n")
    monkeypatch.setattr(billing, "export_unpaid_csv", lambda conn, as_of: out)
    status, headers, body = post(base + "/export/unpaid")
    assert status == 200 and headers["Content-Type"].startswith("text/csv")
    assert "attachment" in headers["Content-Disposition"] and "101,1100" in body

    monkeypatch.setattr(billing, "export_unit_ledger_csv", lambda conn, unit, as_of: f"saved/{unit}.csv")
    monkeypatch.setattr(billing, "compute_unpaid", lambda conn, as_of: [])
    _, _, page = post(base + "/export/ledger", {"unit_no": "101"})
    assert "saved/101.csv" in page


def test_rejects_foreign_host_and_origin(env):
    base, _, _, _ = env
    port = int(base.rsplit(":", 1)[1])
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/", headers={"Host": "evil.example"})
    assert c.getresponse().status == 403
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("POST", "/snapshot", headers={"Origin": "https://evil.example"})
    assert c.getresponse().status == 403


def test_bind_must_be_loopback():
    with pytest.raises(ValueError):
        web.make_server(host="0.0.0.0", port=0)


# ============================================================================
# Side-by-side review UI, mixed Amharic/English notes, receipt preview safety
# ============================================================================
MIXED = "ክፍያው ተረጋግጧል — paid via CBE, ref FT26345 ✔ ሰላም"  # Ethiopic (U+1200-137F) + Latin
PNG = b"\x89PNG\r\n\x1a\n"


def page_of(base, path="/"):
    return get(base + path)[2].decode("utf-8")


def card_html(page, rid):
    m = re.search(rf'<section class="card review" id="receipt-{rid}".*?</section>', page, re.S)
    assert m, f"card for receipt {rid} not rendered"
    return m.group(0)


def row_of(connect, rid):
    return connect().execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()


def test_review_page_is_side_by_side(env):
    base, insert, _, receipts = env
    (receipts / "a.png").write_bytes(PNG)
    rid = insert(status="NEEDS_REVIEW", file_path="a.png", unit_no="101", amount=1000.0,
                 transaction_id="FT111", paid_et_date="2018-04-02", receiver_account="1000123",
                 receiver_name="Bldg Mgmt", extracted_text="Transferred ETB 1,000.00\nብር 1,000",
                 review_notes="Amount not found.")
    status, headers, body = get(base + "/")
    page = body.decode("utf-8")
    assert status == 200 and "charset=utf-8" in headers["Content-Type"]
    assert '<meta name=\'viewport\'' in page
    card = card_html(page, rid)
    # two panes: sticky preview on the left, verification form on the right
    assert card.index('class="pane preview"') < card.index('class="pane verify"')
    assert 'class="review-grid"' in card
    # layout CSS: 1fr 1fr on wide screens, single column on narrow ones, sticky left pane
    assert re.search(r"\.review-grid\{display:grid;grid-template-columns:1fr 1fr", page)
    assert re.search(r"@media \(max-width:900px\)\{\s*\.review-grid\{grid-template-columns:1fr\}", page)
    assert re.search(r"\.pane\.preview\{position:sticky", page)
    # left pane: image + zoom + full-size link + raw OCR drawer
    assert f'<img src="/receipts/{rid}/file"' in card and "data-zoom" in card
    assert f'href="/receipts/{rid}/file" target="_blank" rel="noopener"' in card
    assert '<details class="ocr">' in card and "ብር 1,000" in card
    # right pane: editable fields + the three actions
    for name in ("unit_no", "amount", "transaction_id", "paid_et_date", "receiver_account",
                 "receiver_name", "et_year", "et_month", "reviewer"):
        assert f'name="{name}"' in card
    assert 'value="FT111"' in card and 'value="1000"' in card and 'value="Bldg Mgmt"' in card
    assert 'name="review_notes"' in card and "Amount not found." in card
    assert f'formaction="/receipts/{rid}/confirm"' in card and f'formaction="/receipts/{rid}/reject"' in card
    assert f'action="/receipts/{rid}/save"' in card
    # Enter in a text field must hit Save (first submit button), never Approve/Reject
    assert card.index('class="btn-save"') < card.index('class="btn-approve"')


def test_lined_note_css_for_mixed_ethiopic_latin(env):
    base, insert, _, _ = env
    insert(status="NEEDS_REVIEW", caption=MIXED, linked_text="101 " + MIXED)
    page = page_of(base)
    assert ('--font-note:"Noto Sans Ethiopic","Nyala","Abyssinica SIL",system-ui,'
            '-apple-system,sans-serif') in page
    lh = float(re.search(r"--note-lh:([\d.]+)", page).group(1))
    assert 1.7 <= lh <= 1.8
    # one ruled line == one text line: both derive from the same variables
    assert "--lh:calc(var(--note-fs) * var(--note-lh))" in page
    assert "line-height:var(--note-lh)" in page and "background-size:100% var(--lh)" in page
    assert "unicode-bidi:plaintext" in page and "background-attachment:local" in page
    lined = re.search(r"\.lined\{(.*?)\}", page, re.S).group(1)
    assert "padding:0 .75rem" in lined  # zero vertical padding keeps rules aligned with line boxes
    # read-only caption/linked preview and the editable textarea both use the lined class
    assert page.count('class="lined" dir="auto">' + MIXED) >= 1
    assert re.search(r'<textarea class="lined" dir="auto"[^>]*name="review_notes"', page)


def test_preview_fallbacks_pdf_other_missing(env):
    base, insert, _, receipts = env
    (receipts / "s.pdf").write_bytes(b"%PDF-1.4")
    (receipts / "x.html").write_text("<script>alert(1)</script>")
    pdf = insert(status="NEEDS_REVIEW", file_path="s.pdf")
    other = insert(status="NEEDS_REVIEW", file_path="x.html")
    gone = insert(status="NEEDS_REVIEW", file_path="nope.png")
    blank = insert(status="NEEDS_REVIEW", file_path="")
    page = page_of(base)
    assert "Open PDF" in card_html(page, pdf) and "<img" not in card_html(page, pdf)
    assert "Download file" in card_html(page, other) and "<img" not in card_html(page, other)
    for rid in (gone, blank):
        c = card_html(page, rid)
        assert "Receipt file not found" in c and "<img" not in c and f"/receipts/{rid}/file" not in c
    _, headers, _ = get(f"{base}/receipts/{other}/file")  # never rendered same-origin
    assert headers["Content-Disposition"].startswith("attachment")
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_pending_receipt_is_locked_but_rejectable(env):
    base, insert, _, _ = env
    rid = insert(status="PENDING")
    card = card_html(page_of(base), rid)
    assert re.search(r'class="btn-save" disabled', card) and re.search(r'btn-approve"[^>]*disabled', card)
    assert 'name="amount"' in card and re.search(r'name="amount"[^>]*disabled', card)
    assert not re.search(r'btn-reject"[^>]*disabled', card)


def test_save_amharic_and_english_notes_round_trip(env):
    base, insert, connect, _ = env
    rid = insert(status="NEEDS_REVIEW", unit_no="101", amount=1.0, transaction_id="OLD")
    notes = f"{MIXED}\nsecond line: ማስታወሻ <b>bold</b> & \"quotes\"\nthird: Unit 305 ብር 1,000"
    status, _, page = post(f"{base}/receipts/{rid}/save", {
        "unit_no": "13/10", "amount": "1,250.50 ETB", "transaction_id": "FT-አ-26345",
        "paid_et_date": "2018-04-03", "receiver_account": "1000123456789",
        "receiver_name": "ዘሀራ Zehara", "review_notes": notes})
    assert status == 200 and f"Receipt #{rid} saved." in page
    row = row_of(connect, rid)
    assert row["review_notes"] == notes                    # byte-for-byte, Ethiopic intact
    assert row["receiver_name"] == "ዘሀራ Zehara" and row["transaction_id"] == "FT-አ-26345"
    assert row["unit_no"] == "1310" and row["amount"] == 1250.5
    assert row["paid_et_date"] == "2018-04-03" and row["status"] == "NEEDS_REVIEW"  # status untouched
    # re-rendered into the lined textarea, HTML-escaped (no markup injection)
    card = card_html(page, rid)
    assert MIXED in card and "&lt;b&gt;bold&lt;/b&gt;" in card and "<b>bold</b>" not in card
    assert 'value="ዘሀራ Zehara"' in card and 'value="1250.50"' in card


def test_save_is_idempotent_for_notes_with_leading_newline_textarea(env):
    base, insert, connect, _ = env
    rid = insert(status="NEEDS_REVIEW", review_notes=MIXED)
    page = page_of(base)
    # textarea content starts with a newline (the HTML parser eats exactly that one)
    assert f">\n{MIXED}</textarea>" in card_html(page, rid)
    post(f"{base}/receipts/{rid}/save", {"review_notes": MIXED})
    assert row_of(connect, rid)["review_notes"] == MIXED


@pytest.mark.parametrize("field,value,needle", [
    ("unit_no", "999", "not a valid unit"),
    ("amount", "abc", "not a number"),
    ("amount", "-5", "greater than 0"),
    ("amount", "nan", "greater than 0"),
    ("paid_et_date", "2018-14-01", "valid Ethiopian date"),
    ("paid_et_date", "2018-13-07", "valid Ethiopian date"),
    ("paid_et_date", "04/03/2018", "valid Ethiopian date"),
    ("review_notes", "ሀ" * 4001, "too long"),
    ("transaction_id", "x" * 201, "too long"),
])
def test_save_rejects_invalid_values_without_changing_row(env, field, value, needle):
    base, insert, connect, _ = env
    rid = insert(status="NEEDS_REVIEW", unit_no="101", amount=1000.0, transaction_id="T1",
                 paid_et_date="2018-04-01", review_notes="keep")
    _, _, page = post(f"{base}/receipts/{rid}/save", {"unit_no": "101", "amount": "1000", field: value})
    assert "not saved" in page and needle in page
    row = row_of(connect, rid)
    assert (row["unit_no"], row["amount"], row["transaction_id"], row["review_notes"]) == \
           ("101", 1000.0, "T1", "keep")


@pytest.mark.parametrize("status", ["PENDING", "CONFIRMED", "REJECTED"])
def test_save_only_allowed_for_reviewable_statuses(env, status):
    base, insert, connect, _ = env
    rid = insert(status=status, amount=7.0)
    _, _, page = post(f"{base}/receipts/{rid}/save", {"amount": "9"})
    assert "not saved" in page and "not editable" in page
    assert row_of(connect, rid)["amount"] == 7.0
    _, _, page = post(f"{base}/receipts/999/save", {"amount": "9"})
    assert "not saved" in page


def test_save_warns_on_duplicate_transaction_reference(env):
    base, insert, _, _ = env
    insert(status="CONFIRMED", transaction_id="DUP1", message_id=1)
    rid = insert(status="NEEDS_REVIEW", message_id=2)
    _, _, page = post(f"{base}/receipts/{rid}/save", {"transaction_id": "DUP1"})
    assert "saved" in page and "Warning" in page and "[1]" in page


def test_approve_applies_reviewer_corrections_and_keeps_them_if_refused(env, monkeypatch):
    base, insert, connect, _ = env
    rid = insert(status="NEEDS_REVIEW", unit_no="101", amount=1000.0, transaction_id="T1")
    seen = []

    def spy(conn, r, **kw):  # sees the corrected row, as the real confirm_receipt would
        seen.append(dict(conn.execute("SELECT amount, review_notes FROM receipts WHERE id=?", (r,)).fetchone()))

    monkeypatch.setattr(billing, "confirm_receipt", spy)
    form = {"unit_no": "101", "paid_et_date": "2018-04-03", "et_year": "2018", "et_month": "4",
            "reviewer": "Abebe", "note": MIXED, "amount": "2500", "transaction_id": "FT9",
            "receiver_account": "", "receiver_name": "ዘሀራ", "review_notes": MIXED}
    _, _, page = post(f"{base}/receipts/{rid}/confirm", form)
    assert "confirmed" in page
    assert seen == [{"amount": 2500.0, "review_notes": MIXED}]  # edit is not silently ignored

    rid2 = insert(status="NEEDS_REVIEW", amount=1.0, message_id=2)

    def refuse(*a, **k):
        raise BillingError("duplicate transaction")

    monkeypatch.setattr(billing, "confirm_receipt", refuse)
    _, _, page = post(f"{base}/receipts/{rid2}/confirm", {**form, "amount": "77"})
    assert "not confirmed" in page and "Your edits were saved" in page
    assert row_of(connect, rid2)["amount"] == 77.0
    _, _, page = post(f"{base}/receipts/{rid2}/confirm", {**form, "amount": "oops"})
    assert "Invalid input" in page and row_of(connect, rid2)["amount"] == 77.0


def test_reject_keeps_typed_amharic_notes(env):
    base, insert, connect, _ = env
    rid = insert(status="NEEDS_REVIEW", review_notes="blurry")
    _, _, page = post(f"{base}/receipts/{rid}/reject", {
        "reason": "ተመሳሳይ ደረሰኝ duplicate", "reviewer": "Abebe", "review_notes": "blurry\n" + MIXED})
    assert "rejected" in page
    row = row_of(connect, rid)
    assert row["status"] == "REJECTED"
    assert MIXED in row["review_notes"] and "ተመሳሳይ ደረሰኝ duplicate" in row["review_notes"]


def test_save_redirect_returns_to_the_same_card(env):
    base, insert, _, _ = env
    rid = insert(status="NEEDS_REVIEW")
    port = int(base.rsplit(":", 1)[1])
    c = http.client.HTTPConnection("127.0.0.1", port)
    body = urllib.parse.urlencode({"amount": "5"})
    c.request("POST", f"/receipts/{rid}/save", body=body,
              headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse()
    assert r.status == 303 and r.getheader("Location").endswith(f"#receipt-{rid}")


# ---------------------------------------------------------------- path safety
def _evil_paths(receipts, outside):
    (receipts / "dir").mkdir()
    cases = {
        "dotdot": "../outside.txt",
        "nested_dotdot": "dir/../../outside.txt",
        "absolute": str(outside),
        "directory": "dir",
        "nul_byte": "a.png\x00../../outside.txt",
        "empty": "",
    }
    link = receipts / "link.png"
    try:
        os.symlink(outside, link)
        cases["symlink_escape"] = "link.png"
    except (OSError, NotImplementedError):
        pass
    return cases


def test_receipt_preview_and_file_route_never_leave_receipts_dir(env, tmp_path):
    base, insert, _, receipts = env
    outside = tmp_path / "outside.txt"
    outside.write_text("TOP-SECRET-OUTSIDE")
    ids = {name: insert(status="NEEDS_REVIEW", file_path=fp) for name, fp in _evil_paths(receipts, outside).items()}
    page = page_of(base)
    assert "TOP-SECRET-OUTSIDE" not in page
    for name, rid in ids.items():
        card = card_html(page, rid)
        assert "Receipt file not found" in card, name
        assert f"/receipts/{rid}/file" not in card and "<img" not in card, name
        with pytest.raises(urllib.error.HTTPError) as exc:
            get(f"{base}/receipts/{rid}/file")
        assert exc.value.code == 404, name


def test_receipt_file_route_ignores_path_in_url_and_serves_nested_files(env, tmp_path):
    base, insert, _, receipts = env
    (tmp_path / "outside.txt").write_text("TOP-SECRET-OUTSIDE")
    (receipts / "2026" / "12").mkdir(parents=True)
    (receipts / "2026" / "12" / "ok.jpg").write_bytes(b"\xff\xd8\xff")
    rid = insert(status="NEEDS_REVIEW", file_path="2026/12/ok.jpg")
    assert "Open full size" in page_of(base)
    _, headers, data = get(f"{base}/receipts/{rid}/file")
    assert data == b"\xff\xd8\xff" and headers["Content-Type"] == "image/jpeg"
    for bad in ("/receipts/../outside.txt/file", "/receipts/1/../file", "/receipts/%2e%2e/file",
                f"/receipts/{rid}/file/../../outside.txt", "/receipts/1x/file"):
        try:
            _, _, data = get(base + bad)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404, bad
        else:
            assert b"TOP-SECRET-OUTSIDE" not in data, bad


def test_resolve_receipt_file_unit(tmp_path):
    base = tmp_path / "receipts"
    base.mkdir()
    (base / "a.png").write_bytes(PNG)
    (tmp_path / "evil.png").write_bytes(PNG)
    app = web.App(lambda: None, base)
    assert app.resolve_receipt_file("a.png") == (base / "a.png").resolve()
    for bad in (None, "", "missing.png", "../evil.png", str(tmp_path / "evil.png"),
                "a.png/../../evil.png", "\x00", "."):
        assert app.resolve_receipt_file(bad) is None, bad

