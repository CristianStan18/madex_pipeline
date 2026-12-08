"""
The feature contract.

These columns, in this order, are what MADEX_FeatureExport.mq5 writes and
what every strategy - MQL5 or Python - consumes. Changing this file means
changing the exporter's header in the same commit, or the two drift apart
and the whole point of the contract is lost.

A Bar is one closed M1 bar plus everything known at its close. A strategy
may look at the current Bar and any earlier Bar. It may never look at a
later one; the backtester enforces that by construction.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator, List, Optional

FEATURE_COLUMNS: List[str] = [
    "time", "open", "high", "low", "close",
    "ticks", "spread_avg", "spread_min", "spread_max",
    "atr_pts", "rvol_pts", "path_pts", "range_pts", "net_pts", "efficiency",
    "hour", "dow",
    "armed_high", "armed_low", "dist_high_pts", "dist_low_pts",
    "alive_high", "alive_low", "break_up", "break_dn",
    "struct_trend", "struct_event", "bars_since_event",
]


@dataclass(slots=True)
class Bar:
    """One closed M1 bar. Prices are chart (bid) prices; *_pts are points."""
    time: datetime
    open: float
    high: float
    low: float
    close: float

    ticks: int
    spread_avg: float
    spread_min: float
    spread_max: float

    atr_pts: float
    rvol_pts: float
    path_pts: float       # total distance travelled by mid within the bar
    range_pts: float
    net_pts: float
    efficiency: float     # |net| / path; 1 = straight line, 0 = pure churn

    hour: int
    dow: int

    armed_high: float     # newest alive high level, 0 if none
    armed_low: float
    dist_high_pts: float  # armed_high - close, in points
    dist_low_pts: float   # close - armed_low, in points
    alive_high: int
    alive_low: int
    break_up: int         # armed high was breached intrabar during this bar
    break_dn: int

    struct_trend: int     # +1 bull, -1 bear, 0 none
    struct_event: int     # 1 BOS bull, -1 BOS bear, 2 CHoCH bull, -2 CHoCH bear
    bars_since_event: int # -1 if no event yet

    @property
    def spread_atr(self) -> float:
        """Cost per unit of opportunity. Below ~0.15 is a workable scalping
        environment; above ~0.4 the spread eats the move."""
        return self.spread_avg / self.atr_pts if self.atr_pts > 0 else float("inf")


def _f(v: str, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v: str, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def parse_row(row: dict) -> Optional[Bar]:
    try:
        t = datetime.strptime(row["time"].strip(), "%Y.%m.%d %H:%M:%S")
    except (KeyError, ValueError):
        return None
    return Bar(
        time=t,
        open=_f(row["open"]), high=_f(row["high"]),
        low=_f(row["low"]), close=_f(row["close"]),
        ticks=_i(row["ticks"]),
        spread_avg=_f(row["spread_avg"]), spread_min=_f(row["spread_min"]),
        spread_max=_f(row["spread_max"]),
        atr_pts=_f(row["atr_pts"]), rvol_pts=_f(row["rvol_pts"]),
        path_pts=_f(row["path_pts"]), range_pts=_f(row["range_pts"]),
        net_pts=_f(row["net_pts"]), efficiency=_f(row["efficiency"]),
        hour=_i(row["hour"]), dow=_i(row["dow"]),
        armed_high=_f(row["armed_high"]), armed_low=_f(row["armed_low"]),
        dist_high_pts=_f(row["dist_high_pts"]), dist_low_pts=_f(row["dist_low_pts"]),
        alive_high=_i(row["alive_high"]), alive_low=_i(row["alive_low"]),
        break_up=_i(row["break_up"]), break_dn=_i(row["break_dn"]),
        struct_trend=_i(row["struct_trend"]), struct_event=_i(row["struct_event"]),
        bars_since_event=_i(row["bars_since_event"], -1),
    )


def load_features(path: str) -> List[Bar]:
    """Read an exporter CSV into Bars, chronologically ordered."""
    bars: List[Bar] = []
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            b = parse_row(row)
            if b is not None:
                bars.append(b)
    bars.sort(key=lambda b: b.time)
    return bars


def iter_features(path: str) -> Iterator[Bar]:
    """Streaming variant for files too large to hold in memory."""
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            b = parse_row(row)
            if b is not None:
                yield b
