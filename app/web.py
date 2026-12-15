"""Accountant review UI. Stdlib only. Run: python -m app.web

Defaults to 127.0.0.1 with no login (local use). Any other bind address (WEB_HOST)
requires WEB_PASSWORD and enables HTTP Basic auth; terminate TLS in front of it
(Railway/Render/Caddy/nginx). GET /healthz is unauthenticated for platform probes.
"""
from __future__ import annotations

import base64
import dataclasses
import hmac
import html
import math
import mimetypes
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

from app import billing, config, db, units, web_ui
from app.billing import BillingError
from app.config import RECEIPTS_DIR
from app.et_calendar import et_today
from app.extractor import process_pending_receipts

HOST, PORT = config.WEB_HOST, config.WEB_PORT
QUEUE_STATUSES = ("NEEDS_REVIEW", "MISMATCH_CHECK", "DUPLICATE_WARNING", "PENDING")
FIELDS = ("unit_no", "amount", "transaction_id", "paid_et_date", "telegram_sent_et_date",
          "receiver_account", "receiver_name", "linked_text", "review_notes")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
ALLOWED_HOSTS = LOOPBACK_HOSTS  # backwards-compatible alias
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


CSS = web_ui.CSS          # kept for backwards compatibility
_page = web_ui.page

# Columns a reviewer may edit from the verification form. Names are interpolated into SQL,
# so they must only ever come from this fixed tuple, never from request data.
EDIT_FIELDS = ("unit_no", "amount", "transaction_id", "paid_et_date",
               "receiver_account", "receiver_name", "review_notes")
CONFIRM_EDIT_FIELDS = ("amount", "transaction_id", "receiver_account", "receiver_name",
                       "review_notes")  # unit_no / paid_et_date are applied by confirm_receipt
EDITABLE_STATUSES = tuple(sorted(web_ui.EDITABLE_STATUSES))
MAX_FIELD_CHARS, MAX_NOTE_CHARS = 200, 4000
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ET_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _clean(value: str, limit: int, *, multiline: bool = False) -> str:
    """NFC-normalise, drop control chars, normalise newlines. Ethiopic text is kept verbatim."""
    v = unicodedata.normalize("NFC", (value or "").replace("\r\n", "\n").replace("\r", "\n"))
    v = _CTRL.sub("", v)
    v = v.strip() if multiline else " ".join(v.split())
    if len(v) > limit:
        raise ValueError(f"text too long ({len(v)} > {limit} characters)")
    return v


def _parse_edits(form: Mapping[str, str], keys=EDIT_FIELDS) -> dict:
    """Validate only the editable fields present in the form -> {column: value | None}."""
    out: dict = {}
    for k in keys:
        if k not in form:
            continue
        if k == "review_notes":
            out[k] = _clean(form[k], MAX_NOTE_CHARS, multiline=True) or None
            continue
        raw = _clean(form[k], MAX_FIELD_CHARS)
        if not raw:
            out[k] = None
        elif k == "unit_no":
            unit = units.normalize_unit(raw)
            if unit is None:
                raise ValueError(f"{raw!r} is not a valid unit number")
            out[k] = unit
        elif k == "amount":
            txt = re.sub(r"(?i)\s*etb\s*|,", "", raw).replace(" ", "")
            try:
                amount = float(txt)
            except ValueError:
                raise ValueError(f"amount {raw!r} is not a number") from None
            if not math.isfinite(amount) or not 0 < amount < 1e9:
                raise ValueError("amount must be greater than 0")
            out[k] = amount
        elif k == "paid_et_date":
            m = _ET_DATE.match(raw)
            ok = bool(m) and 1 <= int(m[2]) <= 13 and 1 <= int(m[3]) <= (6 if int(m[2]) == 13 else 30)
            if not ok:
                raise ValueError("payment date must be a valid Ethiopian date, YYYY-MM-DD")
            out[k] = raw
        else:
            out[k] = raw
    return out


def _apply_edits(conn: sqlite3.Connection, rid: int, edits: dict) -> None:
    if not edits:
        return
    assert set(edits) <= set(EDIT_FIELDS)
    sets = ", ".join(f"{col} = ?" for col in edits)
    ph = ",".join("?" * len(EDITABLE_STATUSES))
    cur = conn.execute(f"UPDATE receipts SET {sets} WHERE id = ? AND status IN ({ph})",
                       (*edits.values(), rid, *EDITABLE_STATUSES))
    if cur.rowcount == 0:
        raise ValueError(f"receipt #{rid} not found or not editable in its current status")


class App:
    def __init__(self, connect_fn: Callable[[], sqlite3.Connection] = _open,
                 receipts_dir: Path | str = RECEIPTS_DIR, *,
                 username: str | None = None, password: str | None = None,
                 allowed_hosts=None):
        self.connect_fn = connect_fn
        self.receipts_dir = Path(receipts_dir)
        self.username = config.WEB_USERNAME if username is None else username
        self.password = config.WEB_PASSWORD if password is None else password
        self.allowed_hosts = (config.WEB_ALLOWED_HOSTS if allowed_hosts is None
                              else frozenset(h.strip().lower() for h in allowed_hosts))
        self.any_host = False  # set by make_server when bound beyond loopback with no allow-list

    def host_allowed(self, host: str | None) -> bool:
        host = (host or "").strip().lower()
        if host in LOOPBACK_HOSTS:
            return True
        if self.allowed_hosts:
            return host in self.allowed_hosts
        return self.any_host

    # ---------- receipt files ----------
    def resolve_receipt_file(self, file_path) -> Path | None:
        """Resolve a DB-stored file name to a real file strictly inside receipts_dir.

        Returns None for empty, absolute, '..'-escaping, symlink-escaping, NUL-containing or
        non-file paths. Every read of a receipt file (page preview AND /file route) goes here.
        """
        if not file_path:
            return None
        try:
            base = self.receipts_dir.resolve()
            path = (base / str(file_path)).resolve()
        except (OSError, ValueError):
            return None
        if base not in path.parents or not path.is_file():
            return None
        return path

    def preview_kind(self, file_path) -> str:
        path = self.resolve_receipt_file(file_path)
        if path is None:
            return "missing"
        ctype = mimetypes.guess_type(path.name)[0] or ""
        if ctype == "application/pdf":
            return "pdf"
        if ctype.startswith("image/") and ctype != "image/svg+xml":
            return "image"
        return "other"

    @staticmethod
    def _tenant_name(conn, unit_no) -> str:
        if not unit_no:
            return ""
        try:
            row = conn.execute(
                "SELECT r.full_name FROM residencies x JOIN residents r ON r.id = x.resident_id "
                "WHERE x.unit_no = ? AND x.is_active = 1", (str(unit_no),)).fetchone()
        except sqlite3.Error:
            return ""
        return (row[0] or "") if row else ""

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
            body += f"<h2 id='{st}'>{st} ({len(group)})</h2>"
            body += "".join(
                web_ui.receipt_card(r, preview_kind=self.preview_kind(r.get("file_path")),
                                    tenant=self._tenant_name(conn, r.get("unit_no")),
                                    default_year=y, default_month=m)
                for r in group) or "<p><em>None.</em></p>"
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
        def _authorized(self) -> bool:
            if not app.password:
                return True
            scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
            if scheme.lower() != "basic":
                return False
            try:
                user, _, pw = base64.b64decode(token.strip()).decode("utf-8").partition(":")
            except Exception:
                return False
            ok_user = hmac.compare_digest(user.encode(), app.username.encode())
            ok_pw = hmac.compare_digest(pw.encode(), app.password.encode())
            return ok_user and ok_pw

        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if not app.host_allowed(host):
                self._send(403, "Forbidden host")
                return False
            if not self._authorized():
                self._send(401, "Authentication required",
                           headers={"WWW-Authenticate": 'Basic realm="Building Finance", charset="UTF-8"'})
                return False
            origin = self.headers.get("Origin")
            if self.command == "POST" and origin and not app.host_allowed(urlparse(origin).hostname):
                self._send(403, "Forbidden origin")
                return False
            return True

        def _healthz(self):
            """Unauthenticated liveness/readiness probe: proves the DB is reachable."""
            try:
                conn = app.connect_fn()
                try:
                    conn.execute("SELECT 1").fetchone()
                finally:
                    conn.close()
            except Exception:
                return self._send(503, "db unavailable", "text/plain; charset=utf-8")
            self._send(200, "ok", "text/plain; charset=utf-8")

        def _send(self, code: int, body: str | bytes, ctype="text/html; charset=utf-8", headers=None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, path: str, msg: str, kind: str = "ok", anchor: str = ""):
            sep = "&" if "?" in path else "?"
            frag = f"#{quote(anchor)}" if anchor else ""
            self.send_response(303)
            self.send_header("Location", f"{path}{sep}{urlencode({'msg': msg, 'kind': kind})}{frag}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _form(self) -> dict[str, str]:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode() if n else ""
            return {k: v[0].strip() for k, v in parse_qs(raw, keep_blank_values=True).items()}

        # ---- GET ----
        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/healthz":
                return self._healthz()
            if not self._guard():
                return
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
            path = app.resolve_receipt_file(row[0])
            if path is None:
                return self._send(404, "File not found")
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            headers = {"X-Content-Type-Options": "nosniff"}
            if app.preview_kind(row[0]) == "other":  # never render html/svg/etc. same-origin
                headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(path.name)}"
            self._send(200, path.read_bytes(), ctype, headers)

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
                    if parts[2] == "save":
                        return self._save(conn, rid, form)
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

        def _save(self, conn, rid: int, f: dict):
            anchor = f"receipt-{rid}"
            try:
                edits = _parse_edits(f, EDIT_FIELDS)
                if not edits:
                    return self._redirect("/", f"Receipt #{rid}: nothing to save.", "err", anchor)
                _apply_edits(conn, rid, edits)
                conn.commit()
            except ValueError as exc:
                conn.rollback()
                return self._redirect("/", f"Receipt #{rid} not saved: {exc}", "err", anchor)
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                return self._redirect("/", f"Receipt #{rid} not saved: {exc}", "err", anchor)
            msg = f"Receipt #{rid} saved."
            txn = edits.get("transaction_id")
            if txn:
                dups = [d[0] for d in conn.execute(
                    "SELECT id FROM receipts WHERE transaction_id = ? AND id <> ? AND status <> 'REJECTED'",
                    (txn, rid))]
                if dups:
                    msg += f" Warning: transaction reference also on receipt(s) {dups}."
            self._redirect("/", msg, "ok", anchor)

        def _confirm(self, conn, rid: int, f: dict):
            anchor = f"receipt-{rid}"
            saved = False
            try:
                edits = _parse_edits(f, CONFIRM_EDIT_FIELDS)  # form values the reviewer corrected
                if edits:
                    _apply_edits(conn, rid, edits)
                    conn.commit()  # keep corrections even if approval is refused below
                    saved = True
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
                tail = " Your edits were saved." if saved else ""
                return self._redirect("/", f"Receipt #{rid} not confirmed: {exc}.{tail}", "err", anchor)
            except (KeyError, ValueError) as exc:
                conn.rollback()
                tail = " Your edits were saved." if saved else ""
                return self._redirect("/", f"Invalid input for #{rid}: {exc}.{tail}", "err", anchor)
            self._redirect("/", f"Receipt #{rid} confirmed.")

        def _reject(self, conn, rid: int, f: dict):
            reason = f.get("reason", "")
            anchor = f"receipt-{rid}"
            if not reason:
                return self._redirect("/", "Rejection reason required.", "err", anchor)
            try:
                _apply_edits(conn, rid, _parse_edits(f, ("review_notes",)))  # keep typed notes
            except ValueError as exc:
                conn.rollback()
                return self._redirect("/", f"Receipt #{rid} not rejected: {exc}", "err", anchor)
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
    app = app or App()
    if host not in LOOPBACK_HOSTS:
        if not app.password:
            raise ValueError(
                f"refusing to bind {host!r} without a password: set WEB_PASSWORD "
                "(or bind WEB_HOST=127.0.0.1 for local-only use)")
        app.any_host = True
    return ThreadingHTTPServer((host, port), make_handler(app))


def main() -> None:
    config.ensure_dirs()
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