from datetime import date, datetime, timezone

import pytest

from app.et_calendar import EtDate, et_to_jdn, jdn_to_et, penalty_for, to_et_date, to_gregorian, total_due


def test_known_conversions():
    assert to_et_date(date(2026, 9, 11)) == EtDate(2019, 1, 1)
    assert to_et_date(date(2026, 11, 10)) == EtDate(2019, 3, 1)  # Hidar 1, 2019
    assert to_et_date(date(2025, 9, 11)) == EtDate(2018, 1, 1)
    assert to_et_date(date(2023, 9, 12)) == EtDate(2016, 1, 1)


def test_roundtrip():
    for jdn in range(2459000, 2461500, 7):
        et = jdn_to_et(jdn)
        assert et_to_jdn(et.year, et.month, et.day) == jdn
        assert to_et_date(to_gregorian(et)) == et


def test_aware_datetime_uses_addis_time():
    # 22:00 UTC Nov 9 == 01:00 Nov 10 Addis (UTC+3) -> Hidar 1
    assert to_et_date(datetime(2026, 11, 9, 22, 0, tzinfo=timezone.utc)) == EtDate(2019, 3, 1)


@pytest.mark.parametrize("paid,exp", [
    (EtDate(2019, 3, 1), 0), (EtDate(2019, 3, 8), 0), (EtDate(2019, 3, 9), 100),
    (EtDate(2019, 3, 30), 100), (EtDate(2019, 4, 1), 200), (EtDate(2019, 4, 20), 200),
    (EtDate(2019, 5, 3), 300), (EtDate(2019, 2, 20), 0),
])
def test_penalty(paid, exp):
    assert penalty_for(paid, 2019, 3) == exp


def test_totals():
    assert total_due(EtDate(2019, 3, 5), 2019, 3) == 1000
    assert total_due(EtDate(2019, 3, 9), 2019, 3) == 1100
    assert total_due(EtDate(2019, 4, 2), 2019, 3) == 1200
    assert total_due(EtDate(2019, 5, 2), 2019, 3) == 1300
    assert total_due(EtDate(2019, 3, 9), 2019, 3, "CODE2") == 3100  # penalty on base only
    assert total_due(EtDate(2019, 2, 5), 2019, 2) == 0  # before billing start
