"""Silent, read-only Telegram listener.

Archives receipt files (photos / PDFs / image documents), logs group text, and
bundles same-sender context (+/- RECEIPT_LINK_WINDOW_SECONDS) into
receipts.linked_text. It NEVER sends anything to Telegram.

Run:  python -m app.telegram_listener

Note: the bot must have privacy mode disabled (BotFather -> /setprivacy) to see
all group messages.

receipts.file_path is stored relative to config.RECEIPTS_DIR (posix style).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, db
from .et_calendar import ADDIS_TZ, to_et_date

log = logging.getLogger(__name__)

UTC = timezone.utc
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"  # fixed-width => lexicographic == chronological
_ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic"}
_MIME_EXT = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


@dataclass(frozen=True)
class Attachment:
    file_id: str
    file_unique_id: str
    ext: str


@dataclass(frozen=True)
class IncomingMessage:
    chat_id: int
    message_id: int
    sender_id: int | None
    sender_name: str | None
    sent_at: datetime
    text: str | None = None
    caption: str | None = None
    reply_to_message_id: int | None = None
    reply_to: "IncomingMessage | None" = None  # text-only snapshot of the replied-to message
    attachment: Attachment | None = None


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------
def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return _utc(dt).strftime(_TS_FMT)


def _parse(s: str) -> datetime:
    return datetime.strptime(s, _TS_FMT).replace(tzinfo=UTC)


def _bounds(dt: datetime) -> tuple[str, str]:
    w = timedelta(seconds=config.RECEIPT_LINK_WINDOW_SECONDS)
    return _iso(dt - w), _iso(dt + w)


# --------------------------------------------------------------------------
# Telegram -> IncomingMessage (duck-typed; no telegram import needed)
# --------------------------------------------------------------------------
def _attachment(m) -> Attachment | None:
    if getattr(m, "photo", None):
        p = max(m.photo, key=lambda x: (x.width * x.height, x.file_size or 0))
        return Attachment(p.file_id, p.file_unique_id, ".jpg")
    d = getattr(m, "document", None)
    if d is not None:
        ext = Path(d.file_name or "").suffix.lower()
        if ext not in _ALLOWED_EXT:
            ext = _MIME_EXT.get((d.mime_type or "").lower(), "")
        if ext:
            return Attachment(d.file_id, d.file_unique_id, ext)
    return None


def to_incoming(m, *, is_reply: bool = False) -> IncomingMessage:
    user = m.from_user
    replied = None if is_reply else m.reply_to_message
    reply = None
    if replied is not None:
        reply = to_incoming(replied, is_reply=True)
        if not (reply.text or "").strip():
            reply = None
    return IncomingMessage(
        chat_id=m.chat.id,
        message_id=m.message_id,
        sender_id=user.id if user else None,
        sender_name=user.full_name if user else None,
        sent_at=_utc(m.date),
        text=(m.text or m.caption) if is_reply else m.text,
        caption=None if is_reply else m.caption,
        reply_to_message_id=replied.message_id if replied is not None else None,
        reply_to=reply,
        attachment=None if is_reply else _attachment(m),
    )


def chat_allowed(chat_id: int, chat_type: str | None = None) -> bool:
    configured = str(config.TELEGRAM_CHAT_ID).strip()
    if configured:
        return str(chat_id) == configured
    return chat_type in (None, "group", "supergroup")


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
def _rel_path(msg: IncomingMessage) -> str:
    local = msg.sent_at.astimezone(ADDIS_TZ)
    uid = re.sub(r"[^A-Za-z0-9_-]", "", msg.attachment.file_unique_id) or "file"
    return f"{local:%Y-%m}/{abs(msg.chat_id)}_{msg.message_id}_{uid}{msg.attachment.ext}"


def _receipt_exists(conn: sqlite3.Connection, msg: IncomingMessage, rel: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM receipts WHERE chat_id=? AND message_id=? AND file_path=?",
        (msg.chat_id, msg.message_id, rel),
    ).fetchone() is not None


def needs_download(conn: sqlite3.Connection, msg: IncomingMessage) -> bool:
    """True if msg carries an attachment that has not been archived yet."""
    return msg.attachment is not None and not _receipt_exists(conn, msg, _rel_path(msg))


def _store_text(conn: sqlite3.Connection, m: IncomingMessage) -> bool:
    """Insert a text message; False if empty or already stored."""
    if not (m.text or "").strip():
        return False
    cur = conn.execute(
        """INSERT OR IGNORE INTO telegram_messages
           (chat_id, message_id, sender_id, sender_name, text, reply_to_message_id, sent_at)
           VALUES (?,?,?,?,?,?,?)""",
        (m.chat_id, m.message_id, m.sender_id, m.sender_name, m.text,
         m.reply_to_message_id, _iso(m.sent_at)),
    )
    return cur.rowcount > 0


def _relink(conn: sqlite3.Connection, receipt_id: int) -> None:
    """Rebuild receipts.linked_text: replied-to text, then same-sender texts within window."""
    r = conn.execute(
        "SELECT chat_id, sender_id, reply_to_message_id, telegram_sent_at FROM receipts WHERE id=?",
        (receipt_id,),
    ).fetchone()
    if r is None:
        return
    rows: list[sqlite3.Row] = []
    if r["reply_to_message_id"] is not None:
        rows += conn.execute(
            "SELECT message_id, text FROM telegram_messages WHERE chat_id=? AND message_id=?",
            (r["chat_id"], r["reply_to_message_id"]),
        ).fetchall()
    if r["sender_id"] is not None:
        lo, hi = _bounds(_parse(r["telegram_sent_at"]))
        rows += conn.execute(
            """SELECT message_id, text FROM telegram_messages
               WHERE chat_id=? AND sender_id=? AND sent_at BETWEEN ? AND ?
               ORDER BY sent_at, message_id""",
            (r["chat_id"], r["sender_id"], lo, hi),
        ).fetchall()
    seen: set[int] = set()
    parts: list[str] = []
    for row in rows:
        text = (row["text"] or "").strip()
        if text and row["message_id"] not in seen:
            seen.add(row["message_id"])
            parts.append(text)
    conn.execute("UPDATE receipts SET linked_text=? WHERE id=?",
                 ("\n".join(parts) or None, receipt_id))


def _batch_key(conn: sqlite3.Connection, msg: IncomingMessage) -> str:
    """Reuse the sender's batch if their previous receipt is within the window."""
    lo, _ = _bounds(msg.sent_at)
    row = conn.execute(
        """SELECT batch_key FROM receipts
           WHERE chat_id=? AND sender_id IS ? AND batch_key IS NOT NULL
             AND telegram_sent_at BETWEEN ? AND ?
           ORDER BY telegram_sent_at DESC, id DESC LIMIT 1""",
        (msg.chat_id, msg.sender_id, lo, _iso(msg.sent_at)),
    ).fetchone()
    if row:
        return row["batch_key"]
    sid = msg.sender_id if msg.sender_id is not None else 0
    return f"{msg.chat_id}:{sid}:{int(_utc(msg.sent_at).timestamp())}"


def _unit_hint(conn: sqlite3.Connection, sender_id: int | None) -> str | None:
    """Unconfirmed hint: sender maps to exactly one active unit."""
    if sender_id is None:
        return None
    units = conn.execute(
        """SELECT DISTINCT rs.unit_no FROM residents r
           JOIN residencies rs ON rs.resident_id = r.id AND rs.is_active = 1
           WHERE r.telegram_user_id = ?""",
        (sender_id,),
    ).fetchall()
    return units[0]["unit_no"] if len(units) == 1 else None


def _ingest_text(conn: sqlite3.Connection, msg: IncomingMessage) -> str:
    with conn:
        if not _store_text(conn, msg):
            return "duplicate"
        ids: set[int] = {
            r["id"] for r in conn.execute(
                "SELECT id FROM receipts WHERE chat_id=? AND reply_to_message_id=?",
                (msg.chat_id, msg.message_id))
        }
        if msg.sender_id is not None:
            lo, hi = _bounds(msg.sent_at)
            ids |= {
                r["id"] for r in conn.execute(
                    """SELECT id FROM receipts
                       WHERE chat_id=? AND sender_id=? AND telegram_sent_at BETWEEN ? AND ?""",
                    (msg.chat_id, msg.sender_id, lo, hi))
            }
        for rid in ids:  # photo-before-text backfill
            _relink(conn, rid)
    return "text"


def _ingest_receipt(conn: sqlite3.Connection, msg: IncomingMessage,
                    data: bytes | None, receipts_dir: Path) -> str:
    rel = _rel_path(msg)
    if _receipt_exists(conn, msg, rel):
        return "duplicate"
    if data is None:
        raise ValueError("attachment bytes required for a new receipt")

    dest = receipts_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, dest)

    with conn:
        if msg.reply_to is not None:
            _store_text(conn, msg.reply_to)
        cur = conn.execute(
            """INSERT OR IGNORE INTO receipts
               (chat_id, message_id, sender_id, sender_name, batch_key, file_path, file_sha256,
                caption, reply_to_message_id, telegram_sent_at, telegram_sent_et_date,
                unit_no, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING')""",
            (msg.chat_id, msg.message_id, msg.sender_id, msg.sender_name,
             _batch_key(conn, msg), rel, hashlib.sha256(data).hexdigest(),
             msg.caption, msg.reply_to_message_id, _iso(msg.sent_at),
             to_et_date(_utc(msg.sent_at)).iso, _unit_hint(conn, msg.sender_id)),
        )
        if cur.rowcount == 0:
            return "duplicate"
        _relink(conn, cur.lastrowid)
    return "receipt"


def ingest(conn: sqlite3.Connection, msg: IncomingMessage,
           data: bytes | None = None, receipts_dir: Path | None = None) -> str:
    """Persist one update. Idempotent. Returns 'receipt' | 'text' | 'duplicate' | 'ignored'."""
    if msg.attachment is not None:
        return _ingest_receipt(conn, msg, data, Path(receipts_dir or config.RECEIPTS_DIR))
    if (msg.text or "").strip():
        return _ingest_text(conn, msg)
    return "ignored"


# --------------------------------------------------------------------------
# Telegram wiring (long polling, listen-only)
# --------------------------------------------------------------------------
def build_application(conn: sqlite3.Connection):
    from telegram import Update
    from telegram.ext import Application, ContextTypes, MessageHandler, filters

    async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        m = update.message
        if m is None or not chat_allowed(m.chat.id, m.chat.type):
            return
        try:
            incoming = to_incoming(m)
            data = None
            if needs_download(conn, incoming):
                tg_file = await context.bot.get_file(incoming.attachment.file_id)
                data = bytes(await tg_file.download_as_bytearray())
            outcome = ingest(conn, incoming, data)
            log.info("chat=%s msg=%s -> %s", incoming.chat_id, incoming.message_id, outcome)
        except Exception:
            log.exception("failed to ingest message %s", getattr(m, "message_id", "?"))

    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).build()
    app.add_handler(MessageHandler(
        (filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.Document.ALL,
        on_message,
    ))
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (see .env)")
    config.ensure_dirs()
    conn = db.connect()
    db.init_db(conn)
    app = build_application(conn)
    log.info("Listening (read-only) chat=%s", config.TELEGRAM_CHAT_ID or "any group")
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
