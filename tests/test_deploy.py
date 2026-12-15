"""Cloud-deployment hardening: env-driven config, SQLite pragmas, web auth/health, worker."""
from __future__ import annotations

import base64
import http.client
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app import config, db, web
from app.worker import ExtractorWorker

ROOT = Path(__file__).resolve().parent.parent
_CFG_KEYS = ("DATA_DIR", "DB_PATH", "RECEIPTS_DIR", "EXPORTS_DIR", "BACKUP_DIR", "WEB_HOST",
             "WEB_PORT", "PORT", "WEB_PASSWORD", "WEB_USERNAME", "WEB_ALLOWED_HOSTS")


def _cfg(**env) -> dict:
    """Evaluate app.config in a clean subprocess so module state never leaks between tests."""
    clean = dict(os.environ)
    for k in _CFG_KEYS:
        clean[k] = ""
    clean.update(env)
    code = ("import json; from app import config as c; "
            "print(json.dumps({k: str(getattr(c, k)) for k in "
            "('DB_PATH','RECEIPTS_DIR','EXPORTS_DIR','BACKUP_DIR','WEB_HOST','WEB_PORT')}))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=clean,
                         capture_output=True, text=True, check=True).stdout
    import json
    return json.loads(out)


# ------------------------------------------------------------------ config
def test_defaults_keep_local_layout():
    c = _cfg()
    assert Path(c["DB_PATH"]) == ROOT / "data" / "building.db"
    assert Path(c["RECEIPTS_DIR"]) == ROOT / "data" / "receipts"
    assert Path(c["EXPORTS_DIR"]) == ROOT / "data" / "exports"
    assert Path(c["BACKUP_DIR"]) == ROOT / "data" / "backups"
    assert (c["WEB_HOST"], c["WEB_PORT"]) == ("127.0.0.1", "8000")


def test_data_dir_moves_everything_and_specific_vars_win():
    c = _cfg(DATA_DIR="/data")
    assert c["DB_PATH"] == "/data/building.db" and c["RECEIPTS_DIR"] == "/data/receipts"
    assert c["BACKUP_DIR"] == "/data/backups"
    c = _cfg(DATA_DIR="/data", DB_PATH="/elsewhere/x.db")
    assert c["DB_PATH"] == "/elsewhere/x.db" and c["RECEIPTS_DIR"] == "/data/receipts"


def test_port_fallbacks():
    assert _cfg(PORT="9123")["WEB_PORT"] == "9123"
    assert _cfg(PORT="9123", WEB_PORT="7000")["WEB_PORT"] == "7000"
    assert _cfg(PORT="not-a-number")["WEB_PORT"] == "8000"


def test_ensure_dirs_creates_nested_parents(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "a" / "b" / "building.db")
    monkeypatch.setattr(config, "RECEIPTS_DIR", tmp_path / "c" / "receipts")
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "c" / "exports")
    config.ensure_dirs()
    config.ensure_dirs()  # idempotent
    assert (tmp_path / "a" / "b").is_dir() and (tmp_path / "c" / "receipts").is_dir()
    assert (tmp_path / "c" / "exports").is_dir()


# ------------------------------------------------------------------ sqlite
def test_connect_sets_wal_busy_timeout_and_creates_parent(tmp_path):
    conn = db.connect(tmp_path / "deep" / "dir" / "b.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == config.SQLITE_BUSY_TIMEOUT_MS == 5000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_reader_not_blocked_by_open_writer(tmp_path):
    path = tmp_path / "b.db"
    w = db.connect(path)
    db.init_db(w)
    r = db.connect(path)
    try:
        w.execute("BEGIN IMMEDIATE")
        w.execute("INSERT INTO units (unit_no, floor, seq) VALUES ('999', 9, 9)")
        # WAL: readers see the last committed snapshot instead of 'database is locked'
        assert r.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 0
        w.commit()
        assert r.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 1
    finally:
        w.close(); r.close()


# --------------------------------------------------------------------- web
@pytest.fixture
def secured(tmp_path):
    path = tmp_path / "w.db"
    c = db.connect(path); db.init_db(c); c.close()
    app = web.App(lambda: db.connect(path), tmp_path / "receipts",
                  username="boss", password="s3cret", allowed_hosts=["app.example.com"])
    server = web.make_server(app, host="0.0.0.0", port=0)
    t = threading.Thread(target=server.serve_forever, daemon=True); t.start()
    yield server.server_address[1]
    server.shutdown(); server.server_close()


def _get(port, path="/", host=None, user="boss", pw="s3cret", method="GET"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {}
    if host:
        headers["Host"] = host
    if user is not None:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
    c.request(method, path, headers=headers)
    r = c.getresponse(); body = r.read()
    c.close()
    return r.status, r.getheader("WWW-Authenticate"), body


def test_exposed_bind_requires_password(tmp_path):
    with pytest.raises(ValueError):
        web.make_server(web.App(lambda: db.connect(tmp_path / "x.db"), tmp_path, password=""),
                        host="0.0.0.0", port=0)


def test_basic_auth_enforced(secured):
    status, challenge, _ = _get(secured, user=None)
    assert status == 401 and "Basic" in challenge
    assert _get(secured, pw="wrong")[0] == 401
    assert _get(secured, user="intruder")[0] == 401
    assert _get(secured)[0] == 200


def test_healthz_needs_no_auth_or_allowed_host(secured):
    status, _, body = _get(secured, "/healthz", user=None, host="internal-probe.local")
    assert (status, body) == (200, b"ok")


def test_host_allow_list(secured):
    assert _get(secured, host="evil.example")[0] == 403
    assert _get(secured, host="app.example.com")[0] == 200
    assert _get(secured, host="app.example.com:443")[0] == 200


def test_post_from_foreign_origin_rejected(secured):
    c = http.client.HTTPConnection("127.0.0.1", secured, timeout=5)
    tok = base64.b64encode(b"boss:s3cret").decode()
    c.request("POST", "/snapshot", headers={"Authorization": f"Basic {tok}", "Origin": "https://evil.example"})
    assert c.getresponse().status == 403
    c.close()


def test_local_default_still_open_without_login(tmp_path):
    path = tmp_path / "l.db"
    c = db.connect(path); db.init_db(c); c.close()
    server = web.make_server(web.App(lambda: db.connect(path), tmp_path, password=""), port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert _get(server.server_address[1], user=None)[0] == 200
    finally:
        server.shutdown(); server.server_close()


# ------------------------------------------------------------------ worker
def _pending_receipt(conn):
    conn.execute(
        "INSERT INTO receipts (chat_id, message_id, file_path, telegram_sent_at, telegram_sent_et_date)"
        " VALUES (1, 1, '2026-12/missing.jpg', '2026-12-14T00:00:00Z', '2019-04-05')")
    conn.commit()


def test_worker_cycle_processes_pending_and_backs_up(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "b.db")
    monkeypatch.setattr(config, "RECEIPTS_DIR", tmp_path / "data" / "receipts")
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "data" / "backups")
    monkeypatch.setattr(config, "BACKUP_KEEP", 1)
    conn = db.connect(); db.init_db(conn); _pending_receipt(conn); conn.close()

    w = ExtractorWorker(threading.Event(), interval=1, backup_interval_hours=1)
    w.run_cycle()

    conn = db.connect()
    status = conn.execute("SELECT status FROM receipts").fetchone()[0]
    conn.close()
    assert status == "NEEDS_REVIEW"  # unreadable file is routed to human review, not left PENDING
    assert len(list((tmp_path / "data" / "backups").glob("*.sqlite3"))) == 1
    w.run_cycle()  # backup not due again within the interval
    assert len(list((tmp_path / "data" / "backups").glob("*.sqlite3"))) == 1


def test_worker_cycle_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "nope" / "b.db")
    monkeypatch.setattr("app.worker.process_pending_receipts",
                        lambda conn: (_ for _ in ()).throw(RuntimeError("boom")))
    ExtractorWorker(threading.Event(), interval=1).run_cycle()
