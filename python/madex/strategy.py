"""
The decision contract.

A strategy is a pure function of (current bar, history, open position) ->
Decision. That is the whole interface, and it is deliberately small: it is
the one thing that has to exist in both MQL5 and Python, so every line of
it is a line you will write twice.

Keep state out of strategies where you can. Anything derived from history
should be computed from the bars passed in rather than accumulated in the
object, because an accumulator that drifts between the two implementations
is the hardest kind of port bug to find.

Stops and targets are expressed in POINTS, not prices, so the same numbers
mean the same thing on both sides of the bridge.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import List, Optional, Sequence

from .schema import Bar


class Action(Enum):
    HOLD = 0
    BUY = 1
    SELL = -1
    CLOSE = 2


@dataclass(slots=True)
class Decision:
    """What the strategy wants to happen on the NEXT bar."""
    action: Action = Action.HOLD
    sl_pts: float = 0.0        # distance from entry, positive
    tp_pts: float = 0.0        # distance from entry, positive
    size: float = 1.0          # relative; the sizer turns this into lots
    reason: str = ""           # free text, logged - keep it short

    @property
    def rr(self) -> float:
        return self.tp_pts / self.sl_pts if self.sl_pts > 0 else 0.0


@dataclass(slots=True)
class Position:
    direction: int             # +1 long, -1 short
    entry_price: float
    entry_time: object
    sl_pts: float
    tp_pts: float
    size: float
    reason: str = ""


class Strategy:
    """Subclass and implement decide()."""

    name = "base"

    def on_start(self) -> None:
        pass

    def decide(self, bar: Bar, history: Sequence[Bar],
               position: Optional[Position]) -> Decision:
        raise NotImplementedError

    def on_finish(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Reference implementations. These exist to exercise the pipeline, not to
# make money - the break strategy below is the one the November analysis
# showed has no edge, kept as the NULL BASELINE every later candidate must
# beat. A candidate that cannot beat a known-dead strategy is not a
# candidate.
# ---------------------------------------------------------------------------

class FlatStrategy(Strategy):
    """Never trades. The true zero line: any strategy whose net result is
    worse than this is actively destroying money, not merely failing."""
    name = "flat"

    def decide(self, bar, history, position):
        return Decision()


class LevelBreakStrategy(Strategy):
    """The November hypothesis, preserved as the null baseline.

    Enter on an intrabar breach of the armed level, in the breach direction,
    sized by ATR. Shown to be unprofitable out-of-sample on US30 and USDCHF.
    """
    name = "level_break"

    def __init__(self, tp_atr: float = 1.0, sl_atr: float = 1.0,
                 hours: Optional[Sequence[int]] = None,
                 max_spread_atr: float = 1e9):
        self.tp_atr = tp_atr
        self.sl_atr = sl_atr
        self.hours = set(hours) if hours is not None else None
        self.max_spread_atr = max_spread_atr

    def decide(self, bar, history, position):
        if position is not None:
            return Decision()
        if bar.atr_pts <= 0:
            return Decision()
        if self.hours is not None and bar.hour not in self.hours:
            return Decision()
        if bar.spread_atr > self.max_spread_atr:
            return Decision()

        if bar.break_up and not bar.break_dn:
            act = Action.BUY
        elif bar.break_dn and not bar.break_up:
            act = Action.SELL
        else:
            return Decision()

        return Decision(action=act,
                        sl_pts=self.sl_atr * bar.atr_pts,
                        tp_pts=self.tp_atr * bar.atr_pts,
                        reason="armed break")
