"""Exact 197-unit roster generator, house-number normalization and validation."""
from __future__ import annotations

import re
from typing import Iterable, NamedTuple


class Unit(NamedTuple):
    unit_no: str
    floor: int
    seq: int


def generate_units() -> list[Unit]:
    """G-floor excluded. F1: 101-112 (12), F2: 201-209 (9), F3-F18: 11 each."""
    units = [Unit(str(100 + s), 1, s) for s in range(1, 13)]
    units += [Unit(str(200 + s), 2, s) for s in range(1, 10)]
    for f in range(3, 19):
        units += [Unit(str(f * 100 + s), f, s) for s in range(1, 12)]
    assert len(units) == 197
    return units


UNITS: list[Unit] = generate_units()
VALID_UNITS: frozenset[str] = frozenset(u.unit_no for u in UNITS)

_PAIR = re.compile(r"^(\d{1,2})\s*[/\-.]\s*(\d{1,2})$")
_PAIR_IN_TEXT = re.compile(r"(?<![\d/.,])(\d{1,2})\s*/\s*(\d{1,2})(?![\d/.,]?\d)")
_NUM_IN_TEXT = re.compile(r"(?<![\d/.,])(\d{3,4})(?![\d]|[.,]\d)")


def normalize_unit(raw: str) -> str | None:
    """'13/10' -> '1310', '1/05' -> '105', '#305' -> '305'. None if not a valid unit."""
    s = re.sub(r"^(?:house|unit|apt|no\.?|#|h-?)\s*", "", raw.strip().lower()).strip()
    m = _PAIR.match(s)
    if m:
        s = str(int(m.group(1)) * 100 + int(m.group(2)))
    return s if s in VALID_UNITS else None


def find_units(text: str | None) -> list[str]:
    """All distinct valid unit numbers mentioned in free text (document order)."""
    if not text:
        return []
    hits: list[tuple[int, str]] = []
    for rx, pair in ((_PAIR_IN_TEXT, True), (_NUM_IN_TEXT, False)):
        for m in rx.finditer(text):
            u = normalize_unit(f"{m.group(1)}/{m.group(2)}" if pair else m.group(1))
            if u:
                hits.append((m.start(), u))
    seen: dict[str, None] = {}
    for _, u in sorted(hits):
        seen.setdefault(u)
    return list(seen)


def resolve_unit(texts: Iterable[str | None]) -> tuple[str | None, str]:
    """Combine caption / replied-to / nearby same-sender texts. Never guesses:
    returns (unit, 'OK') only if exactly one valid unit is mentioned overall;
    otherwise (None, 'NEEDS_REVIEW')."""
    found: dict[str, None] = {}
    for t in texts:
        for u in find_units(t):
            found.setdefault(u)
    if len(found) == 1:
        return next(iter(found)), "OK"
    return None, "NEEDS_REVIEW"
