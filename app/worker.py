"""Background worker: automatically OCR/parse receipts the listener has queued.

    python -m app.worker      # extraction loop only (run next to app.telegram_listener)

`python -m app.serve` runs this same loop as a thread alongside the web UI and
the Telegram listener. `python -m app.extractor` is unchanged: a one-off batch.

Every cycle opens its own SQLite connection (connections are per-thread), runs
`process_pending_receipts`, and optionally writes a WAL-safe backup.
"""
from __future__ import annotations

import logging
import signal
import threading
import time

from . import config, db, ops
from .extractor import _get_ocr_engine, process_pending_receipts

log = logging.getLogger(__name__)


class ExtractorWorker(threading.Thread):
    def __init__(self, stop: threading.Event | None = None, *,
                 interval: float | None = None, backup_interval_hours: float | None = None):
        super().__init__(name="extractor-worker", daemon=True)
        self.stop_event = stop or threading.Event()
        self.interval = config.EXTRACT_INTERVAL_SECONDS if interval is None else max(0.1, interval)
        self.backup_interval = (config.BACKUP_INTERVAL_HOURS if backup_interval_hours is None
                                else backup_interval_hours) * 3600
        self._next_backup = 0.0  # monotonic deadline; 0 => first cycle

    def run(self) -> None:
        try:  # load the OCR model once up front instead of on the first receipt
            _get_ocr_engine()
        except Exception:
            log.exception("OCR engine failed to load; receipts will be flagged for manual review")
        log.info("Extractor worker started (every %.0fs)", self.interval)
        while not self.stop_event.is_set():
            self.run_cycle()
            self.stop_event.wait(self.interval)
        log.info("Extractor worker stopped")

    def run_cycle(self) -> None:
        """One pass: extract pending receipts, then maybe back up. Never raises."""
        try:
            conn = db.connect()
        except Exception:
            log.exception("Worker could not open the database")
            return
        try:
            stats = process_pending_receipts(conn)
            if stats:
                log.info("Processed %d receipt(s): %s", sum(stats.values()),
                         ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
            self._maybe_backup(conn)
        except Exception:
            log.exception("Worker cycle failed")
        finally:
            conn.close()

    def _maybe_backup(self, conn) -> None:
        if self.backup_interval <= 0 or time.monotonic() < self._next_backup:
            return
        path = ops.backup_db(conn, config.BACKUP_DIR)
        removed = ops.prune_backups(config.BACKUP_DIR, config.BACKUP_KEEP)
        self._next_backup = time.monotonic() + self.backup_interval
        log.info("Backup written: %s (pruned %d)", path, len(removed))


def install_stop_signals(stop: threading.Event) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())


def main() -> int:
    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config.ensure_dirs()
    conn = db.connect()
    db.init_db(conn)
    conn.close()
    stop = threading.Event()
    install_stop_signals(stop)
    worker = ExtractorWorker(stop)
    worker.start()
    while worker.is_alive() and not stop.is_set():
        stop.wait(1.0)
    stop.set()
    worker.join(timeout=60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
