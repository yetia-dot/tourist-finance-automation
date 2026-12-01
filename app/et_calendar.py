"""Ethiopian calendar conversion and due-date / compounding-penalty logic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import config

ADDIS_TZ = ZoneInfo("Africa/Addis_Ababa")
JDN_EPOCH = 1723856  # Ethiopian epoch (JDN of Meskerem 1, year 1 EC)

MONTHS = (
    "Meskerem", "Tikimt", "Hidar", "Tahsas", "Tir", "Yekatit", "Megabit",
    "Miazia", "Ginbot", "Sene", "Hamle", "Nehase", "Pagume",
)


@dataclass(frozen=True, order=True)
class EtDate:
    year: int
    month: int  # 1..13
    day: int

    @property
    def month_index(self) -> int:
        """Monotonic month counter for month-difference math."""
        return self.year * 13 + (self.month - 1)

    @property
    def iso(self) -> str:
        return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"

    @classmethod
    def from_iso(cls, s: str) -> "EtDate":
        y, m, d = (int(x) for x in s.split("-"))
        return cls(y, m, d)

    def __str__(self) -> str:
        return f"{MONTHS[self.month - 1]} {self.day}, {self.year}"


def _gregorian_to_jdn(y: int, m: int, d: int) -> int:
    a = (14 - m) // 12
    yy = y + 4800 - a
    mm = m + 12 * a - 3
    return d + (153 * mm + 2) // 5 + 365 * yy + yy // 4 - yy // 100 + yy // 400 - 32045


def _jdn_to_gregorian(jdn: int) -> date:
    a = jdn + 32044
    b = (4 * a + 3) // 146097
    c = a - 146097 * b // 4
    d = (4 * c + 3) // 1461
    e = c - 1461 * d // 4
    m = (5 * e + 2) // 153
    return date(100 * b + d - 4800 + m // 10, m + 3 - 12 * (m // 10), e - (153 * m + 2) // 5 + 1)


def et_to_jdn(y: int, m: int, d: int) -> int:
    return JDN_EPOCH + 365 * y + y // 4 + 30 * m + d - 31


def jdn_to_et(jdn: int) -> EtDate:
    r = (jdn - JDN_EPOCH) % 1461
    n = r % 365 + 365 * (r // 1460)
    year = 4 * ((jdn - JDN_EPOCH) // 1461) + r // 365 - r // 1460
    return EtDate(year, n // 30 + 1, n % 30 + 1)


def to_et_date(value: date | datetime) -> EtDate:
    """Convert a date/datetime to Ethiopian. Aware datetimes are converted to
    Africa/Addis_Ababa first; naive datetimes are assumed to be Addis local."""
    if isinstance(value, datetime):
        value = (value.astimezone(ADDIS_TZ) if value.tzinfo else value).date()
    return jdn_to_et(_gregorian_to_jdn(value.year, value.month, value.day))


def to_gregorian(et: EtDate) -> date:
    return _jdn_to_gregorian(et_to_jdn(et.year, et.month, et.day))


def et_today() -> EtDate:
    return to_et_date(datetime.now(ADDIS_TZ))


def is_billable(due_year: int, due_month: int) -> bool:
    return (due_year, due_month) >= config.BILLING_START


def is_late(paid: EtDate, due_year: int, due_month: int) -> bool:
    return penalty_for(paid, due_year, due_month) > 0


def penalty_for(paid: EtDate, due_year: int, due_month: int) -> int:
    """Penalty (ETB) on the base fee for a payment made on `paid` (actual payment
    date, Ethiopian) toward the (due_year, due_month) fee.

    - Paid in due month, day 1-8 -> 0
    - Paid in due month, day 9+  -> 100
    - Each later month           -> +100 (month+1 => 200, month+2 => 300, ...)
    - Paid before the due month  -> 0
    """
    months_after = paid.month_index - (due_year * 13 + (due_month - 1))
    if months_after < 0:
        return 0
    if months_after == 0:
        return config.PENALTY_STEP if paid.day > config.DUE_DAY_LAST else 0
    return config.PENALTY_STEP * (months_after + 1)


def fee_breakdown(paid: EtDate, due_year: int, due_month: int, ev_charging: str = "NONE") -> list[dict]:
    """Charge lines owed for one unit-month if paid on `paid`."""
    if not is_billable(due_year, due_month):
        return []
    lines = [{"charge_type": "MONTHLY_FEE", "amount": config.BASE_MONTHLY_FEE}]
    ev = config.EV_FEES[ev_charging]
    if ev:
        lines.append({"charge_type": "EV_CHARGING", "amount": ev})
    pen = penalty_for(paid, due_year, due_month)
    if pen:
        lines.append({"charge_type": "PENALTY", "amount": pen})
    return lines


def total_due(paid: EtDate, due_year: int, due_month: int, ev_charging: str = "NONE") -> int:
    return sum(l["amount"] for l in fee_breakdown(paid, due_year, due_month, ev_charging))
