import http.client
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