"""The MADEX rule language.

A small, closed language for entry rules. A model may write rules in it, a
person may edit them, and code parses, explains and evaluates them. Nothing
outside the vocabulary below can be expressed, so a rule can never run
arbitrary code, and every value is computed from the signal bar and earlier
bars only, so a rule cannot see the future.

Grammar

    rule       :=  or_expr
    or_expr    :=  and_expr ( "or" and_expr )*
    and_expr   :=  unary ( "and" unary )*
    unary      :=  "not" unary  |  "(" or_expr ")"  |  condition
    condition  :=  cross  |  compare
    cross      :=  ("cross_above" | "cross_below") "(" expr "," expr [ "," N ] ")"
                   -- the first series crossed the second on this bar, or within
                      the last N bars (default 1)
    compare    :=  expr ( "<" | "<=" | ">" | ">=" ) expr
    expr       :=  term ( ("+" | "-") term )*
    term       :=  factor ( ("*" | "/") factor )*
    factor     :=  NUMBER  |  "-" factor  |  "(" expr ")"  |  series
    series     :=  NAME [ "(" N { "," N } ")" ] [ "[" N "]" ]
                   -- [k] means the value k bars ago

Example: the EA's own long signal is

    ema(20) - ema(20)[2] >= 0.2 * atr and close - open >= 0.4 * atr
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import pandas as pd

MAX_PERIOD = 1000
MAX_SHIFT = 500
MAX_CROSS_WINDOW = 120

# name: (allowed argument counts, description). Prices are in chart units.
SERIES = {
    "open":   ({0}, "the signal bar's open"),
    "high":   ({0}, "the signal bar's high"),
    "low":    ({0}, "the signal bar's low"),
    "close":  ({0}, "the signal bar's close"),
    "body":   ({0}, "close minus open of the signal bar"),
    "range":  ({0}, "high minus low of the signal bar"),
    "ema":    ({1}, "exponential moving average of close, ema(period)"),
    "sma":    ({1}, "simple moving average of close, sma(period)"),
    "rsi":    ({1}, "RSI of close, rsi(period), 0 to 100"),
    "adx":    ({1}, "ADX, adx(period)"),
    "atr":    ({0, 1}, "ATR in price units; atr is the EA's ATR(14), atr(period) any period"),
    "macd":   ({2}, "MACD line, macd(fast, slow)"),
    "macd_signal": ({3}, "MACD signal line, macd_signal(fast, slow, signal)"),
    "macd_hist":   ({3}, "MACD histogram, macd_hist(fast, slow, signal)"),
    "highest": ({1}, "highest high of the last N bars including this one, highest(N)"),
    "lowest":  ({1}, "lowest low of the last N bars including this one, lowest(N)"),
    "spread": ({0}, "average spread of the signal bar, in price units"),
    "hour":   ({0}, "hour of the entry bar, server time, 0 to 23"),
    "minute": ({0}, "minute of the entry bar, 0 to 59"),
    "dow":    ({0}, "day of week of the entry bar, 1 = Monday"),
    "efficiency": ({0}, "|net move| / distance travelled inside the signal bar, 0 to 1"),
    "ticks":  ({0}, "number of ticks in the signal bar"),
    "level_high": ({0}, "price of the armed MADEX high level (missing if none)"),
    "level_low":  ({0}, "price of the armed MADEX low level (missing if none)"),
    "trend":  ({0}, "MADEX structure trend: 1 bullish, -1 bearish, 0 none"),
}
LABEL = {"ema": "EMA", "sma": "SMA", "rsi": "RSI", "adx": "ADX", "atr": "ATR", "macd": "MACD",
         "macd_signal": "MACD signal", "macd_hist": "MACD histogram"}


class RuleError(ValueError):
    """A rule that does not parse, with the position of the problem."""


# ------------------------------------------------------------------- tokens
_TOKEN = re.compile(r"\s*(?:(\d+\.\d*|\.\d+|\d+)|([A-Za-z_][A-Za-z_0-9]*)|(<=|>=|<|>|[-+*/(),\[\]]))")


def tokenize(text: str) -> list[tuple[str, str, int]]:
    out, pos = [], 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise RuleError(f"unexpected character at position {pos + 1}: '{text[pos]}'")
        num, name, sym = m.groups()
        start = m.start(m.lastindex)
        if num is not None:
            out.append(("num", num, start))
        elif name is not None:
            out.append(("name", name.lower(), start))
        else:
            out.append(("sym", sym, start))
        pos = m.end()
    out.append(("end", "", len(text)))
    return out


# ---------------------------------------------------------------------- AST
@dataclass
class Num:
    value: float

    def describe(self):
        return f"{self.value:g}"

    def key(self):
        return f"{self.value:g}"


@dataclass
class Series:
    name: str
    args: tuple
    shift: int = 0

    def describe(self):
        base = LABEL.get(self.name, self.name)
        if self.args:
            base += "(" + ", ".join(str(a) for a in self.args) + ")"
        if self.shift:
            base += f" {self.shift} bar{'s' if self.shift > 1 else ''} ago"
        return base

    def key(self):
        a = "(" + ",".join(str(x) for x in self.args) + ")" if self.args else ""
        return f"{self.name}{a}" + (f"[{self.shift}]" if self.shift else "")


@dataclass
class Neg:
    x: object

    def describe(self):
        return f"−{_paren(self.x)}"

    def key(self):
        return f"-({self.x.key()})"


@dataclass
class BinOp:
    op: str
    a: object
    b: object

    def describe(self):
        sym = {"+": "+", "-": "−", "*": "×", "/": "÷"}[self.op]
        return f"{_paren(self.a)} {sym} {_paren(self.b)}"

    def key(self):
        return f"({self.a.key()}{self.op}{self.b.key()})"


@dataclass
class Compare:
    op: str
    a: object
    b: object

    def describe(self):
        words = {"<": "is below", "<=": "is at or below", ">": "is above", ">=": "is at or above"}[self.op]
        return f"{self.a.describe()} {words} {self.b.describe()}"


@dataclass
class Cross:
    kind: str           # above | below
    a: object
    b: object
    within: int = 1

    def describe(self):
        when = "on the signal bar" if self.within == 1 else f"within the last {self.within} bars"
        return f"{self.a.describe()} crossed {self.kind} {self.b.describe()} {when}"


@dataclass
class Logic:
    op: str             # and | or
    items: list

    def describe(self):
        return f" {self.op} ".join(f"({x.describe()})" if isinstance(x, Logic) else x.describe()
                                   for x in self.items)


@dataclass
class Not:
    x: object

    def describe(self):
        return f"not ({self.x.describe()})"


def _paren(x):
    return f"({x.describe()})" if isinstance(x, BinOp) else x.describe()


# ------------------------------------------------------------------- parser
class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.t = tokenize(text)
        self.i = 0

    def peek(self, k=0):
        return self.t[min(self.i + k, len(self.t) - 1)]

    def take(self):
        tok = self.t[self.i]
        self.i += 1
        return tok

    def want(self, kind, value=None):
        tok = self.take()
        if tok[0] != kind or (value is not None and tok[1] != value):
            seen = tok[1] or "the end of the rule"
            raise RuleError(f"expected {value or kind} at position {tok[2] + 1}, found '{seen}'")
        return tok

    def fail(self, msg):
        raise RuleError(f"{msg} at position {self.peek()[2] + 1}")

    # rule structure
    def rule(self):
        node = self.or_expr()
        if self.peek()[0] != "end":
            self.fail(f"unexpected '{self.peek()[1]}'")
        return node

    def or_expr(self):
        items = [self.and_expr()]
        while self.peek() == ("name", "or", self.peek()[2]):
            self.take()
            items.append(self.and_expr())
        return items[0] if len(items) == 1 else Logic("or", items)

    def and_expr(self):
        items = [self.unary()]
        while self.peek()[0] == "name" and self.peek()[1] == "and":
            self.take()
            items.append(self.unary())
        return items[0] if len(items) == 1 else Logic("and", items)

    def unary(self):
        tok = self.peek()
        if tok[0] == "name" and tok[1] == "not":
            self.take()
            return Not(self.unary())
        if tok[0] == "sym" and tok[1] == "(":
            save = self.i
            try:                                     # a bracketed condition ...
                self.take()
                node = self.or_expr()
                self.want("sym", ")")
                if self.peek()[0] == "sym" and self.peek()[1] in ("<", "<=", ">", ">=", "+", "-", "*", "/"):
                    raise RuleError("arithmetic")
                return node
            except RuleError:                        # ... or a bracketed number expression
                self.i = save
        return self.condition()

    def condition(self):
        tok = self.peek()
        if tok[0] == "name" and tok[1] in ("cross_above", "cross_below"):
            self.take()
            self.want("sym", "(")
            a = self.expr()
            self.want("sym", ",")
            b = self.expr()
            within = 1
            if self.peek()[0] == "sym" and self.peek()[1] == ",":
                self.take()
                within = self.integer(1, MAX_CROSS_WINDOW, "the cross window")
            self.want("sym", ")")
            return Cross(tok[1].split("_")[1], a, b, within)
        a = self.expr()
        op = self.peek()
        if not (op[0] == "sym" and op[1] in ("<", "<=", ">", ">=")):
            self.fail("expected a comparison (<, <=, >, >=) or a cross")
        self.take()
        return Compare(op[1], a, self.expr())

    # numbers
    def expr(self):
        node = self.term()
        while self.peek()[0] == "sym" and self.peek()[1] in ("+", "-"):
            node = BinOp(self.take()[1], node, self.term())
        return node

    def term(self):
        node = self.factor()
        while self.peek()[0] == "sym" and self.peek()[1] in ("*", "/"):
            node = BinOp(self.take()[1], node, self.factor())
        return node

    def factor(self):
        tok = self.peek()
        if tok[0] == "num":
            self.take()
            return Num(float(tok[1]))
        if tok[0] == "sym" and tok[1] == "-":
            self.take()
            return Neg(self.factor())
        if tok[0] == "sym" and tok[1] == "(":
            self.take()
            node = self.expr()
            self.want("sym", ")")
            return node
        if tok[0] == "name":
            return self.series()
        self.fail(f"expected a number or a series, found '{tok[1] or 'the end of the rule'}'")

    def integer(self, lo, hi, what):
        tok = self.want("num")
        if "." in tok[1]:
            raise RuleError(f"{what} must be a whole number at position {tok[2] + 1}")
        v = int(tok[1])
        if not lo <= v <= hi:
            raise RuleError(f"{what} must be between {lo} and {hi} at position {tok[2] + 1}")
        return v

    def series(self):
        tok = self.take()
        name = tok[1]
        if name not in SERIES:
            close = [n for n in SERIES if n.startswith(name[:2])][:4]
            hint = f" (did you mean {', '.join(close)}?)" if close else ""
            raise RuleError(f"unknown series '{name}' at position {tok[2] + 1}{hint}")
        args = []
        if self.peek()[0] == "sym" and self.peek()[1] == "(":
            self.take()
            args.append(self.integer(1, MAX_PERIOD, f"the period of {name}"))
            while self.peek()[0] == "sym" and self.peek()[1] == ",":
                self.take()
                args.append(self.integer(1, MAX_PERIOD, f"the period of {name}"))
            self.want("sym", ")")
        if len(args) not in SERIES[name][0]:
            n = sorted(SERIES[name][0])
            raise RuleError(f"{name} takes {' or '.join(map(str, n))} argument(s), got {len(args)} "
                            f"at position {tok[2] + 1}")
        shift = 0
        if self.peek()[0] == "sym" and self.peek()[1] == "[":
            self.take()
            shift = self.integer(0, MAX_SHIFT, "the bars-ago offset")
            self.want("sym", "]")
        return Series(name, tuple(args), shift)


def parse(text: str):
    if not text or not text.strip():
        raise RuleError("the rule is empty")
    return _Parser(text).rule()


def describe(text: str) -> str:
    """The rule in words, generated by code, so a person can check what will run."""
    return parse(text).describe()


def parameters(node) -> list:
    """Every number a person or a model chose in the rule (periods, thresholds, windows).
    Varying these is what overfits, so they are reported with each experiment."""
    out = []
    if isinstance(node, Num):
        out.append(node.value)
    elif isinstance(node, Series):
        out += list(node.args) + ([node.shift] if node.shift else [])
    elif isinstance(node, (BinOp, Compare)):
        out += parameters(node.a) + parameters(node.b)
    elif isinstance(node, Cross):
        out += parameters(node.a) + parameters(node.b) + ([node.within] if node.within > 1 else [])
    elif isinstance(node, Logic):
        for x in node.items:
            out += parameters(x)
    elif isinstance(node, (Not, Neg)):
        out += parameters(node.x)
    return out


def series_names(node) -> set:
    """The names of every series a rule reads (ema, close, rsi, ...), without
    their periods. Used to check that a variant of an idea uses only the
    indicators the idea itself uses."""
    if isinstance(node, Series):
        return {node.name}
    if isinstance(node, (BinOp, Compare, Cross)):
        return series_names(node.a) | series_names(node.b)
    if isinstance(node, Logic):
        out = set()
        for x in node.items:
            out |= series_names(x)
        return out
    if isinstance(node, (Not, Neg)):
        return series_names(node.x)
    return set()


# --------------------------------------------------------------- evaluation
def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def _wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


class Evaluator:
    """Evaluates rules over one dataset. Series are computed once and cached."""

    def __init__(self, ds: dict):
        self.ds = ds
        self.cache: dict = {}
        self.o, self.h = pd.Series(ds["O"]), pd.Series(ds["H"])
        self.l, self.c = pd.Series(ds["L"]), pd.Series(ds["C"])

    def series(self, s: Series) -> np.ndarray:
        k = s.key()
        if k not in self.cache:
            base = self._base(s.name, s.args)
            self.cache[k] = np.roll(base, s.shift) if s.shift else base
            if s.shift:
                self.cache[k][:s.shift] = np.nan
        return self.cache[k]

    def _base(self, name: str, args: tuple) -> np.ndarray:
        ds, o, h, l, c = self.ds, self.o, self.h, self.l, self.c
        cols = ds["cols"]
        if name in ("open", "high", "low", "close"):
            return {"open": o, "high": h, "low": l, "close": c}[name].to_numpy(dtype=float)
        if name == "body":
            return (c - o).to_numpy(dtype=float)
        if name == "range":
            return (h - l).to_numpy(dtype=float)
        if name == "ema":
            return _ema(c, args[0]).to_numpy()
        if name == "sma":
            return c.rolling(args[0]).mean().to_numpy()
        if name == "rsi":
            d = c.diff()
            rs = _wilder(d.clip(lower=0), args[0]) / _wilder((-d).clip(lower=0), args[0]).clip(lower=1e-12)
            return (100 - 100 / (1 + rs)).to_numpy()
        if name == "atr":
            if not args:
                return ds["A"].astype(float)
            tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
            return tr.rolling(args[0]).mean().to_numpy()          # MT5's iATR is a simple average
        if name == "adx":
            n = args[0]
            up, dn = h.diff(), -l.diff()
            pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0))
            mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0))
            tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
            a = _wilder(tr, n).clip(lower=1e-12)
            pdi, mdi = 100 * _wilder(pdm, n) / a, 100 * _wilder(mdm, n) / a
            return _wilder(100 * (pdi - mdi).abs() / (pdi + mdi).clip(lower=1e-9), n).to_numpy()
        if name in ("macd", "macd_signal", "macd_hist"):
            line = _ema(c, args[0]) - _ema(c, args[1])
            if name == "macd":
                return line.to_numpy()
            sig = _ema(line, args[2])
            return (sig if name == "macd_signal" else line - sig).to_numpy()
        if name == "highest":
            return h.rolling(args[0]).max().to_numpy()
        if name == "lowest":
            return l.rolling(args[0]).min().to_numpy()
        if name == "spread":
            return cols["spread_signal"].astype(float)
        if name in ("hour", "minute", "dow"):
            return ds["feats"][name].to_numpy(dtype=float)
        if name in ("efficiency", "ticks", "trend"):
            return cols[name].astype(float)
        if name in ("level_high", "level_low"):
            v = cols["armed_high" if name == "level_high" else "armed_low"].astype(float)
            return np.where(v > 0, v, np.nan)
        raise RuleError(f"unknown series '{name}'")

    def value(self, node) -> np.ndarray:
        if isinstance(node, Num):
            return np.full(self.ds["n"], node.value)
        if isinstance(node, Series):
            return self.series(node)
        if isinstance(node, Neg):
            return -self.value(node.x)
        if isinstance(node, BinOp):
            a, b = self.value(node.a), self.value(node.b)
            with np.errstate(divide="ignore", invalid="ignore"):
                return {"+": a + b, "-": a - b, "*": a * b, "/": np.where(b != 0, a / b, np.nan)}[node.op]
        raise RuleError("expected a number expression")

    def truth(self, node) -> np.ndarray:
        if isinstance(node, Compare):
            a, b = self.value(node.a), self.value(node.b)
            with np.errstate(invalid="ignore"):
                r = {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[node.op]
            return r & ~np.isnan(a) & ~np.isnan(b)
        if isinstance(node, Cross):
            a, b = self.value(node.a), self.value(node.b)
            pa, pb = np.roll(a, 1), np.roll(b, 1)
            with np.errstate(invalid="ignore"):
                ev = (a < b) & (pa >= pb) if node.kind == "below" else (a > b) & (pa <= pb)
            ev &= ~(np.isnan(a) | np.isnan(b) | np.isnan(pa) | np.isnan(pb))
            ev[0] = False
            if node.within > 1:
                ev = pd.Series(ev.astype(float)).rolling(node.within, min_periods=1).max().to_numpy() > 0
            return ev
        if isinstance(node, Logic):
            parts = [self.truth(x) for x in node.items]
            out = parts[0].copy()
            for p in parts[1:]:
                out = (out & p) if node.op == "and" else (out | p)
            return out
        if isinstance(node, Not):
            return ~self.truth(node.x)
        raise RuleError("expected a condition")

    def evaluate(self, text: str) -> np.ndarray:
        return self.truth(parse(text))


def vocabulary() -> dict:
    return {k: v[1] for k, v in SERIES.items()}
