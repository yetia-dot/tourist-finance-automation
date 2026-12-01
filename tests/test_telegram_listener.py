import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from app import db
from app.et_calendar import to_et_date
from app.telegram_listener import Attachment, IncomingMessage, ingest

T0 = datetime(2026, 10, 13, 9, 0, tzinfo=timezone.utc)
CHAT = -100123


@pytest.fixture()
def conn():
    c = db.connect(":memory:")
    db.init_db(c)
    yield c
    c.close()


def msg(mid, offset, *, text=None, photo=False, sender=42, reply_to=None, caption=None):
    return IncomingMessage(
        chat_id=CHAT,
        message_id=mid,
        sender_id=sender,
        sender_name=f"user{sender}",
        sent_at=T0 + timedelta(seconds=offset),
        text=text,
        caption=caption,
        reply_to_message_id=reply_to.message_id if reply_to else None,
        reply_to=reply_to,
        attachment=Attachment(f"fid{mid}", f"uniq{mid}", ".jpg") if photo else None,
    )


def put(conn, tmp_path, m):
    return ingest(conn, m, f"img{m.message_id}".encode() if m.attachment else None, tmp_path)


def receipts(conn):
    return conn.execute("SELECT * FROM receipts ORDER BY id").fetchall()


def test_text_before_photo(conn, tmp_path):
    assert put(conn, tmp_path, msg(1, 0, text="13/10")) == "text"
    assert put(conn, tmp_path, msg(2, 30, photo=True, caption="cap")) == "receipt"
    (r,) = receipts(conn)
    assert r["linked_text"] == "13/10"
    assert r["status"] == "PENDING"
    assert r["caption"] == "cap"
    assert r["telegram_sent_at"] == "2026-10-13T09:00:30Z"
    assert r["telegram_sent_et_date"] == to_et_date(T0).iso
    assert r["file_sha256"] == hashlib.sha256(b"img2").hexdigest()
    assert r["file_path"].startswith("2026-10/")
    assert (tmp_path / r["file_path"]).read_bytes() == b"img2"


def test_photo_before_text_backfills(conn, tmp_path):
    put(conn, tmp_path, msg(1, 0, photo=True))
    assert receipts(conn)[0]["linked_text"] is None
    put(conn, tmp_path, msg(2, 30, text="13/10"))
    put(conn, tmp_path, msg(3, 400, text="thanks"))  # outside +/-300s
    put(conn, tmp_path, msg(4, 30, text="other sender", sender=7))
    (r,) = receipts(conn)
    assert r["linked_text"] == "13/10"


def test_two_screenshots_same_sender_stay_separate_and_batched(conn, tmp_path):
    put(conn, tmp_path, msg(1, 0, photo=True))
    put(conn, tmp_path, msg(2, 20, photo=True))
    put(conn, tmp_path, msg(3, 40, text="13/10"))
    put(conn, tmp_path, msg(4, 50, photo=True, sender=7))
    put(conn, tmp_path, msg(5, 1000, photo=True))
    a, b, other, later = receipts(conn)
    assert a["id"] != b["id"] and a["file_path"] != b["file_path"]
    assert a["batch_key"] == b["batch_key"]
    assert a["linked_text"] == b["linked_text"] == "13/10"
    assert other["batch_key"] != a["batch_key"]
    assert later["batch_key"] != a["batch_key"]
    assert later["linked_text"] is None


def test_reply_to_text_is_linked(conn, tmp_path):
    parent = msg(1, -3600, text="Hidar fee for 305", sender=7)
    put(conn, tmp_path, msg(2, 0, photo=True, reply_to=parent))
    (r,) = receipts(conn)
    assert r["reply_to_message_id"] == 1
    assert r["linked_text"] == "Hidar fee for 305"


def test_duplicate_updates_are_idempotent(conn, tmp_path):
    t, p = msg(1, 0, text="13/10"), msg(2, 10, photo=True)
    assert put(conn, tmp_path, t) == "text"
    assert put(conn, tmp_path, t) == "duplicate"
    assert put(conn, tmp_path, p) == "receipt"
    assert ingest(conn, p, None, tmp_path) == "duplicate"  # no bytes needed on replay
    assert put(conn, tmp_path, p) == "duplicate"
    assert conn.execute("SELECT COUNT(*) FROM telegram_messages").fetchone()[0] == 1
    assert len(receipts(conn)) == 1
    assert len(list(tmp_path.rglob("*.jpg"))) == 1
    assert receipts(conn)[0]["linked_text"] == "13/10"


def test_unit_hint_only_when_unique_and_never_confirms(conn, tmp_path):
    for u, seq in (("101", 1), ("102", 2)):
        conn.execute("INSERT INTO units (unit_no, floor, seq) VALUES (?,?,?)", (u, 1, seq))
    for rid, tg in ((1, 42), (2, 43), (3, 43)):
        conn.execute("INSERT INTO residents (id, full_name, telegram_user_id) VALUES (?,?,?)",
                     (rid, f"R{rid}", tg))
    for unit, rid in (("101", 1), ("102", 2)):
        conn.execute("INSERT INTO residencies (unit_no, resident_id) VALUES (?,?)", (unit, rid))
    conn.commit()
    conn.execute("INSERT INTO units (unit_no, floor, seq) VALUES ('103', 1, 3)")
    conn.execute("INSERT INTO residencies (unit_no, resident_id) VALUES ('103', 3)")
    conn.commit()

    put(conn, tmp_path, msg(1, 0, photo=True, sender=42))
    put(conn, tmp_path, msg(2, 0, photo=True, sender=43))  # maps to 102 and 103 -> ambiguous
    a, b = receipts(conn)
    assert a["unit_no"] == "101" and a["status"] == "PENDING"
    assert b["unit_no"] is None and b["status"] == "PENDING"
