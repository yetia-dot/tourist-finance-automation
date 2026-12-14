"""All-in-one process for cloud hosting: `python -m app.serve`

Runs, in ONE process so a single container / single persistent volume suffices
(SQLite cannot be shared across hosts):

  * Telegram listener   (long polling, read-only)           -> main thread
  * Extractor worker    (OCR + parse queued receipts)       -> background thread
  * Review web UI       (HTTP Basic auth when exposed)      -> background thread

The individual commands still work on their own for local use:
  python -m app.telegram_listener | python -m app.extractor | python -m app.web
Run only ONE instance per bot token (Telegram allows a single poller).
"""
from __future__ import annotations

import logging
import threading

from . import config, db, web
from .seed import seed_units
from .telegram_listener import build_application
from .worker import ExtractorWorker, install_stop_signals

log = logging.getLogger("app.serve")


def _startup_checks() -> None:
    if not config.TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN is not set: Telegram listener disabled")
    elif not str(config.TELEGRAM_CHAT_ID).strip():
        log.warning("TELEGRAM_CHAT_ID is not set: the bot will accept ANY group it is added to")
    if not config.RECEIVING_ACCOUNT:
        log.warning("RECEIVING_ACCOUNT is not set: receiver-account verification is skipped")


def main() -> int:
    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config.ensure_dirs()
    conn = db.connect()
    db.init_db(conn)
    added = seed_units(conn)  # idempotent; fills a fresh volume with the 197-unit roster
    conn.close()
    log.info("DB=%s receipts=%s (new units seeded: %d)", config.DB_PATH, config.RECEIPTS_DIR, added)
    _startup_checks()

    stop = threading.Event()
    server = None
    if config.RUN_WEB:
        try:
            server = web.make_server()
        except ValueError as exc:  # e.g. WEB_HOST exposed without WEB_PASSWORD
            raise SystemExit(f"Web UI not started: {exc}")
        threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
        log.info("Web UI listening on %s:%s (auth %s)", config.WEB_HOST, config.WEB_PORT,
                 "on" if config.WEB_PASSWORD else "off")

    worker = ExtractorWorker(stop)
    worker.start()

    try:
        if config.TELEGRAM_BOT_TOKEN:
            listener_conn = db.connect()
            application = build_application(listener_conn)
            log.info("Telegram listener running (read-only) chat=%s",
                     config.TELEGRAM_CHAT_ID or "any group")
            application.run_polling(allowed_updates=["message"])  # blocks; handles SIGINT/SIGTERM
        else:
            install_stop_signals(stop)
            stop.wait()
    finally:
        stop.set()
        if server is not None:
            server.shutdown()
            server.server_close()
        worker.join(timeout=60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
