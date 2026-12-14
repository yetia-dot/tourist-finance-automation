"""Local maintenance utilities: safe SQLite backups (WAL-safe)."""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


def backup_db(conn: sqlite3.Connection, dest_dir: str | Path) -> Path:
    """Copy the live database using SQLite's online backup API.

    Safe with WAL mode and concurrent writers. Writes to a temp file,
    verifies integrity, then atomically renames. Returns the backup path.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    src_file = conn.execute("PRAGMA database_list").fetchone()[2]
    stem = Path(src_file).stem if src_file else "memory"
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    out = dest / f"{stem}-{ts}.sqlite3"
    n = 1
    while out.exists():
        out = dest / f"{stem}-{ts}-{n}.sqlite3"
        n += 1

    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    target = sqlite3.connect(tmp)
    try:
        conn.backup(target)
        target.commit()
        result = target.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"Backup integrity check failed: {result}")
    except Exception:
        target.close()
        tmp.unlink(missing_ok=True)
        raise
    target.close()
    tmp.replace(out)
    return out


def _prune(dest_dir: Path, keep: int) -> list[Path]:
    files = sorted(dest_dir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime)
    stale = files[:-keep] if keep > 0 else []
    for p in stale:
        p.unlink()
    return stale


def prune_backups(dest_dir: str | Path, keep: int) -> list[Path]:
    """Delete all but the newest `keep` backups (keep <= 0 keeps everything)."""
    return _prune(Path(dest_dir), keep)


def _open_conn() -> sqlite3.Connection:
    from app import config, db

    for name in ("get_connection", "get_conn", "connect"):
        fn = getattr(db, name, None)
        if callable(fn):
            return fn()
    path = next(
        (getattr(config, n) for n in ("DB_PATH", "DB_FILE", "DATABASE_PATH") if hasattr(config, n)),
        None,
    )
    if path is None:
        raise RuntimeError("Cannot locate DB path; expose db.get_connection() or config.DB_PATH")
    return sqlite3.connect(path)


def _default_backup_dir() -> Path:
    from app import config

    for n in ("BACKUP_DIR", "BACKUPS_DIR"):
        if hasattr(config, n):
            return Path(getattr(config, n))  # config.BACKUP_DIR defaults to <DATA_DIR>/backups
    base = getattr(config, "BASE_DIR", None) or getattr(config, "DATA_DIR", None) or Path.cwd()
    return Path(base) / "backups"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.ops")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="Create a WAL-safe SQLite backup")
    b.add_argument("--dest", type=Path, default=None, help="Backup directory")
    b.add_argument("--keep", type=int, default=0, help="Keep only the newest N backups (0 = keep all)")
    args = parser.parse_args(argv)

    if args.cmd == "backup":
        dest = args.dest or _default_backup_dir()
        conn = _open_conn()
        try:
            path = backup_db(conn, dest)
        finally:
            conn.close()
        print(f"Backup written: {path}")
        if args.keep:
            removed = _prune(dest, args.keep)
            if removed:
                print(f"Pruned {len(removed)} old backup(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())