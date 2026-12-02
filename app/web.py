"""Local accountant UI. Stdlib only, bound to 127.0.0.1. Run: python -m app.web"""
from __future__ import annotations

import dataclasses
import html
import mimetypes
import sqlite3
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

from app import billing, db
from app.billing import BillingError
from app.config import RECEIPTS_DIR
from app.et_calendar import et_today
from app.extractor import process_pending_receipts

HOST, PORT = "127.0.0.1", 8000
QUEUE_STATUSES = ("NEEDS_REVIEW", "MISMATCH_CHECK", "DUPLICATE_WARNING", "PENDING")
FIELDS = ("unit_no", "amount", "transaction_id", "paid_et_date", "telegram_sent_et_date",
          "receiver_account", "receiver_name", "linked_text", "review_notes")
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
e = html.escape


def _open() -> sqlite3.Connection:
    conn = db.connect()
    conn.row_factory = sqlite3.Row
    return conn


def _as_dict(obj) -> dict:
    if isinstance(obj, Mapping):
        return dict(obj)
    if isinstance(obj, sqlite3.Row):
        return {k: obj[k] for k in obj.keys()}
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    return dict(vars(obj))


def _ym(as_of) -> tuple[str, str]:
    try:
        return str(as_of.year), str(as_of.month)
    except AttributeError:
        try:
            return str(as_of[0]), str(as_of[1])
        except Exception:
            return "", ""


def _table(rows: list[dict]) -> str:
    if not rows:
        return "<p><em>No rows.</em></p>"
    cols = list(rows[0].keys())
    head = "".join(f"<th>{e(str(c))}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{e(str(r.get(c, '')))}</td>" for c in cols) + "</tr>"
                   for r in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


CSS = """body{font-family:sans-serif;margin:1.5rem;max-width:1200px}
table{border-collapse:collapse;margin:.5rem 0}td,th{border:1px solid #ccc;padding:4px 8px;text-align:left;vertical-align:top}
.card{border:1px solid #bbb;padding:.8rem;margin:1rem 0;border-radius:6px}
.ok{background:#e6f6e6;padding:.5rem}.err{background:#fde8e8;padding:.5rem}
img{max-width:260px;max-height:260px;display:block;margin:.3rem 0}
form.inline{display:inline}label{margin-right:.8rem}input[type=text]{width:9rem}"""


def _page(title: str, body: str, msg: str = "", kind: str = "ok") -> str:
    banner = f'<div class="{"err" if kind == "err" else "ok"}">{e(msg)}</div>' if msg else ""
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{e(title)}</title>"
            f"<style>{CSS}</style></head><body><nav><a href='/'>Review queue</a> | "
            f"<a href='/balances'>Balances &amp; exports</a></nav><h1>{e(title)}</h1>"
            f"{banner}{body}</body></html>")


def _receipt_card(r: dict, default_year: str, default_month: str) -> str:
    rid = r["id"]
    fp = r.get("file_path") or ""
    preview = ""
    if fp:
        link = f"/receipts/{rid}/file"
        if (mimetypes.guess_type(fp)[0] or "").startswith("image/"):
            preview = f"<a href='{link}'><img src='{link}' alt='receipt {rid}'></a>"
        else:
            preview = f"<a href='{link}' target='_blank'>Open file ({e(fp)})</a>"
    rows = "".join(f"<tr><th>{f}</th><td>{e(str(r.get(f) if r.get(f) is not None else ''))}</td></tr>"
                   for f in FIELDS)
    val = lambda k: e(str(r.get(k) or ""))  # noqa: E731
    return f"""<div class="card"><h3>Receipt #{rid} — {e(str(r.get('status')))}</h3>{preview}
<table>{rows}</table>
<form method="post" action="/receipts/{rid}/confirm">
<label>Unit <input type="text" name="unit_no" value="{val('unit_no')}" required></label>
<label>Paid ET date <input type="text" name="paid_et_date" value="{val('paid_et_date')}" placeholder="YYYY-MM-DD" required></label>
<label>ET year <input type="text" name="et_year" size="5" value="{e(default_year)}" required></label>
<label>ET month <input type="text" name="et_month" size="3" value="{e(default_month)}" required></label><br>
<label>Reviewer <input type="text" name="reviewer" required></label>
<label>Note <input type="text" name="note"></label>
<label><input type="checkbox" name="override_duplicate" value="1"> Override duplicate</label>
<button type="submit">Confirm</button></form>
<form method="post" action="/receipts/{rid}/reject">
<label>Reason <input type="text" name="reason" required></label>
<label>Reviewer <input type="text" name="reviewer"></label>
<button type="submit">Reject</button></form></div>"""


class App:
    def __init__(self, connect_fn: Callable[[], sqlite3.Connection] = _open,
                 receipts_dir: Path | str = RECEIPTS_DIR):
        self.connect_fn = connect_fn
        self.receipts_dir = Path(receipts_dir)

    # ---------- views ----------
    def queue(self, conn, msg="", kind="ok") -> str:
        ph = ",".join("?" * len(QUEUE_STATUSES))
        rows = [_as_dict(r) for r in conn.execute(
            f"SELECT * FROM receipts WHERE status IN ({ph}) ORDER BY id", QUEUE_STATUSES)]
        y, m = _ym(et_today())
        pending = sum(1 for r in rows if r["status"] == "PENDING")
        body = (f"<form method='post' action='/run-extractor'><button>Run extractor "
                f"({pending} pending)</button></form>")
        for st in QUEUE_STATUSES:
            group = [r for r in rows if r["status"] == st]
            body += f"<h2>{st} ({len(group)})</h2>"
            body += "".join(_receipt_card(r, y, m) for r in group) or "<p><em>None.</em></p>"
        return _page("Review queue", body, msg, kind)

    def balances(self, conn, unit: str = "", msg="", kind="ok") -> str:
        as_of = et_today()
        rows = [_as_dict(r) for r in billing.compute_unpaid(conn, as_of)]
        if unit:
            rows = [r for r in rows if str(r.get("unit_no")) == unit]
        body = f"""<p>As of ET date: <strong>{e(str(as_of))}</strong></p>
<form method="get" action="/balances"><label>Unit lookup <input type="text" name="unit" value="{e(unit)}"></label>
<button>Look up</button></form>
<form method="post" action="/snapshot" class="inline"><button>Record snapshot</button></form>
<form method="post" action="/export/unpaid" class="inline"><button>Export unpaid CSV</button></form>
<form method="post" action="/export/ledger" class="inline"><label>Unit <input type="text" name="unit_no" value="{e(unit)}" required></label>
<button>Export unit ledger CSV</button></form>
<h2>Unpaid ({len(rows)})</h2>{_table(rows)}"""
        return _page("Balances & exports", body, msg, kind)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "BuildingFinance/1"

        def log_message(self, *a):  # quiet
            pass

        # ---- helpers ----
        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if host not in ALLOWED_HOSTS:
                self._send(403, "Forbidden host")
                return False
            origin = self.headers.get("Origin")
            if self.command == "POST" and origin and urlparse(origin).hostname not in ALLOWED_HOSTS:
                self._send(403, "Forbidden origin")
                return False
            return True

        def _send(self, code: int, body: str | bytes, ctype="text/html; charset=utf-8", headers=None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, path: str, msg: str, kind: str = "ok"):
            sep = "&" if "?" in path else "?"
            self.send_response(303)
            self.send_header("Location", f"{path}{sep}{urlencode({'msg': msg, 'kind': kind})}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _form(self) -> dict[str, str]:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode() if n else ""
            return {k: v[0].strip() for k, v in parse_qs(raw, keep_blank_values=True).items()}

        # ---- GET ----
        def do_GET(self):
            if not self._guard():
                return
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            msg, kind = q.get("msg", ""), q.get("kind", "ok")
            conn = app.connect_fn()
            try:
                if url.path == "/":
                    return self._send(200, app.queue(conn, msg, kind))
                if url.path == "/balances":
                    return self._send(200, app.balances(conn, q.get("unit", "").strip(), msg, kind))
                parts = url.path.strip("/").split("/")
                if len(parts) == 3 and parts[0] == "receipts" and parts[2] == "file" and parts[1].isdigit():
                    return self._serve_receipt(conn, int(parts[1]))
                self._send(404, "Not found")
            finally:
                conn.close()

        def _serve_receipt(self, conn, rid: int):
            row = conn.execute("SELECT file_path FROM receipts WHERE id=?", (rid,)).fetchone()
            if not row or not row[0]:
                return self._send(404, "No file")
            base = app.receipts_dir.resolve()
            path = (base / row[0]).resolve()
            if base not in path.parents or not path.is_file():
                return self._send(404, "File not found")
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self._send(200, path.read_bytes(), ctype, {"X-Content-Type-Options": "nosniff"})

        # ---- POST ----
        def do_POST(self):
            if not self._guard():
                return
            path = urlparse(self.path).path
            form = self._form()
            conn = app.connect_fn()
            try:
                if path == "/run-extractor":
                    return self._run_extractor(conn)
                if path == "/snapshot":
                    return self._snapshot(conn)
                if path == "/export/unpaid":
                    return self._export(lambda: billing.export_unpaid_csv(conn, et_today()),
                                        "unpaid.csv")
                if path == "/export/ledger":
                    unit = form.get("unit_no", "")
                    if not unit:
                        return self._redirect("/balances", "Unit number required.", "err")
                    return self._export(
                        lambda: billing.export_unit_ledger_csv(conn, unit, et_today()),
                        f"ledger_{unit}.csv")
                parts = path.strip("/").split("/")
                if len(parts) == 3 and parts[0] == "receipts" and parts[1].isdigit():
                    rid = int(parts[1])
                    if parts[2] == "confirm":
                        return self._confirm(conn, rid, form)
                    if parts[2] == "reject":
                        return self._reject(conn, rid, form)
                self._send(404, "Not found")
            finally:
                conn.close()

        def _run_extractor(self, conn):
            try:
                result = process_pending_receipts(conn)
                conn.commit()
            except Exception as exc:  # surface to reviewer
                return self._redirect("/", f"Extractor failed: {exc}", "err")
            self._redirect("/", f"Extractor finished: {result}")

        def _confirm(self, conn, rid: int, f: dict):
            try:
                year, month = int(f["et_year"]), int(f["et_month"])
                billing.confirm_receipt(
                    conn, rid,
                    unit_no=f["unit_no"], paid_et_date=f["paid_et_date"],
                    et_year=year, et_month=month,
                    reviewer=f["reviewer"], note=f.get("note", ""),
                    override_duplicate=f.get("override_duplicate") == "1",
                )
                conn.commit()
            except BillingError as exc:
                conn.rollback()
                return self._redirect("/", f"Receipt #{rid} not confirmed: {exc}", "err")
            except (KeyError, ValueError) as exc:
                conn.rollback()
                return self._redirect("/", f"Invalid input for #{rid}: {exc}", "err")
            self._redirect("/", f"Receipt #{rid} confirmed.")

        def _reject(self, conn, rid: int, f: dict):
            reason = f.get("reason", "")
            if not reason:
                return self._redirect("/", "Rejection reason required.", "err")
            who = f.get("reviewer") or "unknown"
            cur = conn.execute(
                "UPDATE receipts SET status='REJECTED', "
                "review_notes=TRIM(COALESCE(review_notes,'') || ' [REJECTED by ' || ? || ': ' || ? || ']') "
                "WHERE id=? AND status IN (?,?,?,?)",
                (who, reason, rid, *QUEUE_STATUSES))
            conn.commit()
            if cur.rowcount == 0:
                return self._redirect("/", f"Receipt #{rid} not found or not rejectable.", "err")
            self._redirect("/", f"Receipt #{rid} rejected.")

        def _snapshot(self, conn):
            try:
                billing.record_snapshot(conn, et_today())
                conn.commit()
            except BillingError as exc:
                return self._redirect("/balances", f"Snapshot failed: {exc}", "err")
            self._redirect("/balances", "Snapshot recorded.")

        def _export(self, fn, default_name: str):
            try:
                result = fn()
            except BillingError as exc:
                return self._redirect("/balances", f"Export failed: {exc}", "err")
            p = Path(str(result)) if result else None
            if p and p.is_file():
                return self._send(200, p.read_bytes(), "text/csv; charset=utf-8", {
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(p.name or default_name)}"})
            self._redirect("/balances", f"Export saved: {result}")

    return Handler


def make_server(app: App | None = None, host: str = HOST, port: int = PORT) -> ThreadingHTTPServer:
    if host not in ALLOWED_HOSTS:
        raise ValueError("web UI must bind to 127.0.0.1 only")
    return ThreadingHTTPServer((host, port), make_handler(app or App()))


def main() -> None:
    conn = _open()
    db.init_db(conn)
    conn.commit()
    conn.close()
    server = make_server()
    print(f"Accountant UI running at http://{HOST}:{PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()