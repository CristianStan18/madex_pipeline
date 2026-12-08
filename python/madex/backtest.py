"""
Event-driven replay over the exported feature stream.

Fill model, stated explicitly because every backtest lies and the only
useful kind tells you how:

  * A decision made on bar N is filled at the OPEN of bar N+1. There is no
    same-bar entry; the strategy cannot act on information it only has once
    the bar has closed.
  * Prices in the feed are bid prices. A buy fills at open + spread, a sell
    at open. Both exit on the side that costs money.
  * Within a bar we only know open/high/low/close, not the path. When both
    the stop and the target lie inside a bar's range we assume THE STOP HIT
    FIRST. That is pessimistic and it is deliberate: the optimistic
    assumption manufactures edge out of ignorance, and the gap between the
    two is a useful measure of how path-dependent a strategy is. Set
    `pessimistic=False` to measure that gap, never to report a result.
  * Commission is charged per round turn in points, and defaults to zero.
    Set it. On most retail accounts it is the difference between a strategy
    that works and one that does not.

Everything is in points. Converting to currency is the caller's job.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from .schema import Bar
from .strategy import Action, Decision, Position, Strategy


@dataclass(slots=True)
class Trade:
    direction: int
    entry_time: object
    exit_time: object
    entry_price: float
    exit_price: float
    pnl_pts: float
    bars_held: int
    exit_kind: str          # "tp" | "sl" | "close" | "eod"
    reason: str


@dataclass
class Result:
    trades: List[Trade] = field(default_factory=list)
    bars: int = 0
    commission_pts: float = 0.0

    @property
    def n(self) -> int:
        return len(self.trades)

    @property
    def gross_pts(self) -> float:
        return sum(t.pnl_pts for t in self.trades)

    @property
    def net_pts(self) -> float:
        return self.gross_pts - self.commission_pts * self.n

    @property
    def expectancy(self) -> float:
        return self.net_pts / self.n if self.n else 0.0

    @property
    def win_rate(self) -> float:
        if not self.n:
            return 0.0
        w = sum(1 for t in self.trades if t.pnl_pts - self.commission_pts > 0)
        return 100.0 * w / self.n

    @property
    def profit_factor(self) -> float:
        g = sum(t.pnl_pts - self.commission_pts for t in self.trades
                if t.pnl_pts - self.commission_pts > 0)
        l = -sum(t.pnl_pts - self.commission_pts for t in self.trades
                 if t.pnl_pts - self.commission_pts <= 0)
        return g / l if l > 0 else float("inf")

    @property
    def max_drawdown_pts(self) -> float:
        eq = 0.0
        peak_v = 0.0
        dd = 0.0
        for t in self.trades:
            eq += t.pnl_pts - self.commission_pts
            peak_v = max(peak_v, eq)
            dd = max(dd, peak_v - eq)
        return dd

    def summary(self) -> str:
        if not self.n:
            return f"no trades over {self.bars} bars"
        return (f"trades {self.n} | net {self.net_pts:+.0f} pts | "
                f"exp {self.expectancy:+.2f} pts/trade | "
                f"WR {self.win_rate:.1f}% | PF {self.profit_factor:.2f} | "
                f"maxDD {self.max_drawdown_pts:.0f} pts | bars {self.bars}")


def run(bars: Sequence[Bar], strategy: Strategy, point: float = 1.0,
        commission_pts: float = 0.0, pessimistic: bool = True,
        history_window: int = 200) -> Result:
    """Replay `bars` through `strategy`.

    `point` is the price increment of one point, used to convert the
    point-denominated stops the strategy emits into prices.
    """
    res = Result(commission_pts=commission_pts)
    strategy.on_start()

    pos: Optional[Position] = None
    pending: Optional[Decision] = None
    entry_bar_idx = 0

    for i, bar in enumerate(bars):
        res.bars += 1

        # ---- 1. resolve an open position against THIS bar -------------
        if pos is not None:
            tp_price = pos.entry_price + pos.direction * pos.tp_pts * point
            sl_price = pos.entry_price - pos.direction * pos.sl_pts * point

            if pos.direction > 0:
                hit_tp = bar.high >= tp_price
                hit_sl = bar.low <= sl_price
            else:
                hit_tp = bar.low <= tp_price
                hit_sl = bar.high >= sl_price

            exit_price = None
            kind = ""
            if hit_tp and hit_sl:
                # Ambiguous: path unknown. Pessimistic by default.
                if pessimistic:
                    exit_price, kind = sl_price, "sl"
                else:
                    exit_price, kind = tp_price, "tp"
            elif hit_tp:
                exit_price, kind = tp_price, "tp"
            elif hit_sl:
                exit_price, kind = sl_price, "sl"

            if exit_price is not None:
                pnl = pos.direction * (exit_price - pos.entry_price) / point
                res.trades.append(Trade(
                    direction=pos.direction, entry_time=pos.entry_time,
                    exit_time=bar.time, entry_price=pos.entry_price,
                    exit_price=exit_price, pnl_pts=pnl,
                    bars_held=i - entry_bar_idx, exit_kind=kind,
                    reason=pos.reason))
                pos = None

        # ---- 2. fill anything the previous bar asked for --------------
        if pending is not None and pos is None:
            if pending.action in (Action.BUY, Action.SELL):
                d = 1 if pending.action is Action.BUY else -1
                # buy pays the spread on entry; sell pays it on exit, which
                # the exit prices below already reflect via the bid feed
                entry = bar.open + (bar.spread_avg * point if d > 0 else 0.0)
                pos = Position(direction=d, entry_price=entry,
                               entry_time=bar.time, sl_pts=pending.sl_pts,
                               tp_pts=pending.tp_pts, size=pending.size,
                               reason=pending.reason)
                entry_bar_idx = i
        pending = None

        # ---- 3. ask the strategy, using only bars up to and incl. i ---
        lo = max(0, i - history_window)
        decision = strategy.decide(bar, bars[lo:i], pos)

        if decision.action is Action.CLOSE and pos is not None:
            exit_price = bar.close
            pnl = pos.direction * (exit_price - pos.entry_price) / point
            res.trades.append(Trade(
                direction=pos.direction, entry_time=pos.entry_time,
                exit_time=bar.time, entry_price=pos.entry_price,
                exit_price=exit_price, pnl_pts=pnl,
                bars_held=i - entry_bar_idx, exit_kind="close",
                reason=pos.reason))
            pos = None
        elif decision.action in (Action.BUY, Action.SELL) and pos is None:
            if decision.sl_pts > 0 and decision.tp_pts > 0:
                pending = decision

    strategy.on_finish()
    return res


def walk_forward(bars: Sequence[Bar], make_strategy, folds: int = 4,
                 **kw) -> List[Result]:
    """Split chronologically and replay each fold separately.

    A strategy that is profitable overall but loses in half the folds is
    not a strategy, it is a lucky period. The November level-break work
    failed exactly this test: 0 of 23 hourly cells held out of sample.
    """
    n = len(bars)
    size = n // folds
    out: List[Result] = []
    for f in range(folds):
        lo = f * size
        hi = n if f == folds - 1 else (f + 1) * size
        out.append(run(bars[lo:hi], make_strategy(), **kw))
    return out
