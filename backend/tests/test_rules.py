"""The rule language: parsing, wording, errors, and causal evaluation."""
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from madex_api import experiments, rules
from test_experiments import make_export


def test_parse_and_describe():
    r = "cross_below(ema(10), ema(50), 3) and cross_below(ema(20), ema(50), 3) and ema(50) < ema(100)"
    assert rules.describe(r) == ("EMA(10) crossed below EMA(50) within the last 3 bars and EMA(20) crossed "
                                 "below EMA(50) within the last 3 bars and EMA(50) is below EMA(100)")
    assert rules.describe("close[1] > high[2] or not (rsi(14) >= 70)") == \
        "close 1 bar ago is above high 2 bars ago or not (RSI(14) is at or above 70)"
    assert rules.describe("(close - open) > 0.4 * atr") == "close − open is above 0.4 × ATR"
    assert rules.describe("(close - open) * 2 > atr") == "(close − open) × 2 is above ATR"
    assert rules.parameters(rules.parse(r)) == [10, 50, 3, 20, 50, 3, 50, 100]


@pytest.mark.parametrize("text,msg", [
    ("", "empty"),
    ("ema(10) > ", "expected a number or a series"),
    ("vwap > close", "unknown series 'vwap'"),
    ("ema > close", "takes 1 argument"),
    ("ema(0) > close", "between 1 and 1000"),
    ("close > open and", "expected a number or a series"),
    ("close open", "expected a comparison"),
    ("cross_above(close, ema(20), 500)", "between 1 and 120"),
    ("close > open; import os", "unexpected character"),
    ("__import__ > 1", "unknown series"),
])
def test_errors_are_clear(text, msg):
    with pytest.raises(rules.RuleError, match=msg):
        rules.parse(text)


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    f = tmp_path_factory.mktemp("d") / "x.csv"
    make_export(f, planted=False, days=20)
    return experiments.load_dataset(Path(f))


def test_values_match_pandas(ds):
    ev = rules.Evaluator(ds)
    c = pd.Series(ds["C"])
    assert np.allclose(ev.series(rules.Series("ema", (20,))), c.ewm(span=20, adjust=False).mean())
    assert np.allclose(ev.series(rules.Series("close", (), 3))[3:], ds["C"][:-3])
    assert np.isnan(ev.series(rules.Series("close", (), 3))[:3]).all()
    cross = ev.evaluate("cross_above(close, ema(20))")
    e = c.ewm(span=20, adjust=False).mean()
    manual = (c > e) & (c.shift() <= e.shift())
    assert (cross[1:] == manual[1:].to_numpy()).all()
    win = ev.evaluate("cross_above(close, ema(20), 5)")
    assert win.sum() >= cross.sum() and (win | ~cross).all()


def test_no_lookahead(ds):
    """Changing the future must not change any rule value up to now."""
    rule = "cross_below(ema(10), ema(50), 3) and rsi(14) < 50 and close < lowest(20)[1] + atr"
    full = rules.Evaluator(ds).evaluate(rule)
    cut = 5000
    ds2 = dict(ds)
    for k in ("O", "H", "L", "C"):
        ds2[k] = ds[k].copy()
        ds2[k][cut:] = ds[k][cut:] * 1.5 + 100       # rewrite the future
    part = rules.Evaluator(ds2).evaluate(rule)
    assert (full[:cut] == part[:cut]).all()
