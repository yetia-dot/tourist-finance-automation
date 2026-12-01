"""Idempotent seeder: `python -m app.seed`."""
from __future__ import annotations

import sqlite3

from .db import connect, init_db
from .units import UNITS


def seed_units(conn: sqlite3.Connection) -> int:
    """Insert missing units only; never overwrites ev_charging/is_active. Returns #new."""
    before = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO units (unit_no, floor, seq) VALUES (?, ?, ?)",
        [(u.unit_no, u.floor, u.seq) for u in UNITS],
    )
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] - before


def main() -> None:
    conn = connect()
    init_db(conn)
    added = seed_units(conn)
    total = conn.execute("SELECT COUNT(*) FROM units WHERE is_active = 1").fetchone()[0]
    print(f"Seeded {added} new units; {total} active units total.")


if __name__ == "__main__":
    main()
