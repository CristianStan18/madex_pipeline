"""Market holidays and bank holidays, so unusual days are labelled as such.

US30 is a CFD on the Dow, so on a US market holiday the broker still quotes it
but the cash market behind it is shut: spreads widen, volume vanishes and the
day says little about the strategy. Bank holidays matter less but still thin
the market. Four kinds of day are labelled:

    us_closed   US stock market closed (NYSE holiday)
    us_early    US stock market closes early, at 13:00 New York time
    us_bank     US bank holiday with the stock market open (bond and FX
                markets closed): Columbus Day, Veterans Day
    uk_bank     bank holiday in England and Wales (the broker's home market)

Dates follow the published rules, with the known one-off closures listed
below; any other exception can be added in a CSV file named by the
MADEX_HOLIDAYS setting, with the columns date,kind,name.

Checked against the official NYSE 2026 calendar (see tests).
"""
from __future__ import annotations

import csv
import os
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Optional

KINDS = {
    "us_closed": "US market closed",
    "us_early": "US market closes early",
    "us_bank": "US bank holiday (stocks open)",
    "uk_bank": "UK bank holiday",
}

# One-off closures that no rule predicts.
SPECIAL = [
    (date(2018, 12, 5), "us_closed", "National day of mourning (G. H. W. Bush)"),
    (date(2025, 1, 9), "us_closed", "National day of mourning (J. Carter)"),
    (date(2022, 6, 3), "uk_bank", "Platinum Jubilee"),
    (date(2022, 9, 19), "uk_bank", "State funeral of Queen Elizabeth II"),
    (date(2023, 5, 8), "uk_bank", "Coronation of King Charles III"),
]
# UK bank holidays moved from their usual date in these years: (year, usual name) -> new date
UK_MOVED = {(2020, "Early May bank holiday"): date(2020, 5, 8),
            (2022, "Spring bank holiday"): date(2022, 6, 2)}


def easter(y: int) -> date:
    """Western Easter Sunday (anonymous Gregorian algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(y, month, (h + l - 7 * m + 114) % 31 + 1)


def nth(y: int, month: int, weekday: int, n: int) -> date:
    """n-th given weekday (Monday = 0) of a month; n = -1 for the last."""
    if n > 0:
        d = date(y, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(y + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    """US rule: a Saturday holiday is kept on Friday, a Sunday one on Monday."""
    return d - timedelta(days=1) if d.weekday() == 5 else (d + timedelta(days=1) if d.weekday() == 6 else d)


def us_market(y: int) -> list[tuple]:
    out = []
    nyd = date(y, 1, 1)
    if nyd.weekday() != 5:                       # NYSE does not close on Friday 31 Dec for it
        out.append((_observed(nyd), "us_closed", "New Year's Day"))
    out += [(nth(y, 1, 0, 3), "us_closed", "Martin Luther King Jr. Day"),
            (nth(y, 2, 0, 3), "us_closed", "Washington's Birthday"),
            (easter(y) - timedelta(days=2), "us_closed", "Good Friday"),
            (nth(y, 5, 0, -1), "us_closed", "Memorial Day")]
    if y >= 2022:
        out.append((_observed(date(y, 6, 19)), "us_closed", "Juneteenth"))
    out += [(_observed(date(y, 7, 4)), "us_closed", "Independence Day"),
            (nth(y, 9, 0, 1), "us_closed", "Labor Day")]
    thanks = nth(y, 11, 3, 4)
    out += [(thanks, "us_closed", "Thanksgiving Day"),
            (_observed(date(y, 12, 25)), "us_closed", "Christmas Day"),
            (thanks + timedelta(days=1), "us_early", "Day after Thanksgiving")]
    j3 = date(y, 7, 3)
    if date(y, 7, 4).weekday() in (1, 2, 3, 4):  # 4 July on Tuesday to Friday
        out.append((j3, "us_early", "Day before Independence Day"))
    ce = date(y, 12, 24)
    if ce.weekday() in (0, 1, 2, 3):             # Christmas Eve on Monday to Thursday
        out.append((ce, "us_early", "Christmas Eve"))
    return out


def us_bank(y: int) -> list[tuple]:
    """Federal bank holidays on which the stock market is open."""
    out = [(nth(y, 10, 0, 2), "us_bank", "Columbus Day")]
    v = date(y, 11, 11)
    if v.weekday() != 5:                         # the Federal Reserve does not move a Saturday holiday
        out.append((v + timedelta(days=1) if v.weekday() == 6 else v, "us_bank", "Veterans Day"))
    return out


def uk_bank(y: int) -> list[tuple]:
    e = easter(y)
    nyd = date(y, 1, 1)
    nyd = nyd + timedelta(days={5: 2, 6: 1}.get(nyd.weekday(), 0))
    out = [(nyd, "uk_bank", "New Year's Day"),
           (e - timedelta(days=2), "uk_bank", "Good Friday"),
           (e + timedelta(days=1), "uk_bank", "Easter Monday")]
    for name, d in (("Early May bank holiday", nth(y, 5, 0, 1)), ("Spring bank holiday", nth(y, 5, 0, -1)),
                    ("Summer bank holiday", nth(y, 8, 0, -1))):
        out.append((UK_MOVED.get((y, name), d), "uk_bank", name))
    xmas, box = date(y, 12, 25), date(y, 12, 26)
    wd = xmas.weekday()
    if wd == 4:                                  # Friday: Boxing Day moves to Monday
        box = date(y, 12, 28)
    elif wd == 5:                                # Saturday: both move to Monday and Tuesday
        xmas, box = date(y, 12, 27), date(y, 12, 28)
    elif wd == 6:                                # Sunday: Christmas moves to Tuesday
        xmas = date(y, 12, 27)
    out += [(xmas, "uk_bank", "Christmas Day"), (box, "uk_bank", "Boxing Day")]
    return out


def _overrides() -> list[tuple]:
    p = os.environ.get("MADEX_HOLIDAYS")
    if not p or not Path(p).is_file():
        return []
    out = []
    with open(p, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                if r["kind"] in KINDS:
                    out.append((date.fromisoformat(r["date"].strip()), r["kind"], r.get("name", "").strip()))
            except (KeyError, ValueError):
                continue
    return out


@lru_cache(maxsize=64)
def _year(y: int, overrides: tuple) -> dict:
    days: dict = {}
    for d, kind, name in us_market(y) + us_bank(y) + uk_bank(y) + [s for s in SPECIAL if s[0].year == y] + \
            [o for o in overrides if o[0].year == y]:
        days.setdefault(d, [])
        if (kind, name) not in [(x["kind"], x["name"]) for x in days[d]]:
            days[d].append(dict(kind=kind, name=name, label=KINDS[kind]))
    for v in days.values():
        v.sort(key=lambda x: list(KINDS).index(x["kind"]))
    return days


def info(d) -> list[dict]:
    """Every label for one day ([] for an ordinary day). Accepts a date or 'YYYY-MM-DD'."""
    d = date.fromisoformat(d[:10]) if isinstance(d, str) else d
    return _year(d.year, tuple(_overrides())).get(d, [])


def note(d) -> Optional[str]:
    """One short line for tables, e.g. 'US market closed: Thanksgiving Day'."""
    items = info(d)
    return "; ".join(f"{x['label']}: {x['name']}" for x in items) or None


def between(start, end) -> list[dict]:
    s = date.fromisoformat(start[:10]) if isinstance(start, str) else start
    e = date.fromisoformat(end[:10]) if isinstance(end, str) else end
    out, d = [], s
    while d <= e:
        for x in info(d):
            out.append(dict(day=d.isoformat(), **x))
        d += timedelta(days=1)
    return out
