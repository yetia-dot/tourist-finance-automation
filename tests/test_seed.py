from app.db import connect, init_db
from app.seed import seed_units


def test_seed_idempotent_and_preserves_flags():
    conn = connect(":memory:")
    init_db(conn)
    assert seed_units(conn) == 197
    conn.execute("UPDATE units SET ev_charging='CODE2' WHERE unit_no='305'")
    assert seed_units(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 197
    assert conn.execute("SELECT ev_charging FROM units WHERE unit_no='305'").fetchone()[0] == "CODE2"
