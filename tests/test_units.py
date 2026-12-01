import pytest

from app.units import UNITS, VALID_UNITS, find_units, normalize_unit, resolve_unit


def test_roster_counts():
    assert len(UNITS) == len(VALID_UNITS) == 197
    by_floor = {}
    for u in UNITS:
        by_floor[u.floor] = by_floor.get(u.floor, 0) + 1
    assert by_floor[1] == 12 and by_floor[2] == 9
    assert all(by_floor[f] == 11 for f in range(3, 19))
    assert "1001" in VALID_UNITS and "1811" in VALID_UNITS
    assert "113" not in VALID_UNITS and "210" not in VALID_UNITS and "1812" not in VALID_UNITS


@pytest.mark.parametrize("raw,exp", [
    ("13/10", "1310"), ("13 / 10", "1310"), ("1/05", "105"), ("10/01", "1001"),
    ("#305", "305"), ("House 1811", "1811"), ("2/10", None), ("0/1", None), ("999", None),
])
def test_normalize(raw, exp):
    assert normalize_unit(raw) == exp


def test_find_and_resolve():
    assert find_units("Paid for house 13/10 Hidar, 1,000 birr") == ["1310"]
    assert resolve_unit(["Hidar fee", "unit 305"]) == ("305", "OK")
    assert resolve_unit(["305 and 306"]) == (None, "NEEDS_REVIEW")
    assert resolve_unit([None, "no unit here"]) == (None, "NEEDS_REVIEW")
