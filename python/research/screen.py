"""
MADEX feature screen.

Question it answers: given everything known at the close of an M1 bar, can
ANY combination of indicator inputs predict what a trade opened on the next
bar will do, after costs, on data the model has never seen?

It replaces testing hand-written rules one at a time. Every rule of the form
"MACD above x and EMA slope above y" is one point in the space this searches.

Method
  1. Indicators are computed here from the exported bars (MACD, EMA slope,
     ADX, RSI, returns, candle shape), all scaled by ATR so a threshold means
     the same thing at 07:00 and at 16:30.
  2. Every bar is labelled with the outcome of a long AND a short opened at
     the next bar's open, with target and stop at k x ATR and a time limit.
     Costs are in the label: a long buys at ask and sells at bid, a short the
     reverse. If target and stop fall in the same bar the stop is assumed
     first.
  3. A gradient-boosted model is trained on the early part of the file and
     scored on the later part, with a gap between them so no label straddles
     the split.
  4. The verdict is the realised P&L of the trades the model ranks highest in
     the unseen part. Trades on neighbouring bars overlap, so significance is
     computed across DAYS, not across trades.

Usage
  python screen.py <features.csv> [--point 0.1] [--k 1.0] [--horizon 30]

Needs: pandas, numpy, scikit-learn.
"""
from __future__ import annotations
import argparse
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor, HistGradientBoostingClassifier
from sklearn.metrics import roc_auc_score


# ----------------------------------------------------------------- loading
def load(path: str) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["time"] = pd.to_datetime(d["time"], format="%Y.%m.%d %H:%M:%S")
    return d.sort_values("time").reset_index(drop=True)


# -------------------------------------------------------------- indicators
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def add_indicators(d: pd.DataFrame, point: float) -> pd.DataFrame:
    """Everything here uses bar i and earlier only."""
    f = pd.DataFrame(index=d.index)
    c, o, h, l = d["close"], d["open"], d["high"], d["low"]
    atr = (d["atr_pts"] * point).clip(lower=point)          # ATR in price units

    # --- MACD (12, 26, 9), the ingredients of the MACD-cross idea
    macd = ema(c, 12) - ema(c, 26)
    sig = ema(macd, 9)
    f["macd_atr"] = macd / atr
    f["macd_hist_atr"] = (macd - sig) / atr
    f["macd_chg3_atr"] = (macd - macd.shift(3)) / atr
    sign = np.sign(macd)
    cross = (sign != sign.shift(1)).astype(int)
    grp = cross.cumsum()
    f["bars_since_macd_cross"] = d.groupby(grp).cumcount().clip(upper=120)
    f["macd_side"] = sign

    # --- EMA(20): slope and distance, the ingredients of the slope idea
    e20, e50, e200 = ema(c, 20), ema(c, 50), ema(c, 200)
    f["ema20_slope2_atr"] = (e20 - e20.shift(2)) / atr
    f["ema20_slope5_atr"] = (e20 - e20.shift(5)) / atr
    f["dist_ema20_atr"] = (c - e20) / atr
    f["dist_ema50_atr"] = (c - e50) / atr
    f["dist_ema200_atr"] = (c - e200) / atr
    f["ema20_vs_50_atr"] = (e20 - e50) / atr

    # --- candle shape
    f["body_atr"] = (c - o) / atr
    f["range_atr"] = (h - l) / atr
    f["upper_wick_atr"] = (h - np.maximum(c, o)) / atr
    f["lower_wick_atr"] = (np.minimum(c, o) - l) / atr

    # --- recent returns
    for n in (1, 3, 5, 15, 30, 60):
        f[f"ret{n}_atr"] = (c - c.shift(n)) / atr
    f["pos_in_range60"] = (c - l.rolling(60).min()) / (
        (h.rolling(60).max() - l.rolling(60).min()).clip(lower=point))

    # --- ADX (14) and RSI (14)
    up, dn = h.diff(), -l.diff()
    plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=d.index)
    minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=d.index)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr14 = wilder(tr, 14).clip(lower=point)
    pdi, mdi = 100 * wilder(plus_dm, 14) / atr14, 100 * wilder(minus_dm, 14) / atr14
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).clip(lower=1e-9)
    adx = wilder(dx, 14)
    f["adx"] = adx
    f["adx_slope3"] = adx - adx.shift(3)
    f["di_diff"] = pdi - mdi
    delta = c.diff()
    rs = wilder(delta.clip(lower=0), 14) / wilder((-delta).clip(lower=0), 14).clip(lower=1e-12)
    f["rsi"] = 100 - 100 / (1 + rs)

    # --- microstructure and cost, straight from the exporter
    f["spread_atr"] = d["spread_avg"] / d["atr_pts"].clip(lower=1)
    f["efficiency"] = d["efficiency"]
    f["eff15"] = (c - c.shift(15)).abs() / c.diff().abs().rolling(15).sum().clip(lower=point)
    f["path_atr"] = d["path_pts"] / d["atr_pts"].clip(lower=1)
    f["ticks"] = d["ticks"]
    f["ticks_rel"] = d["ticks"] / d["ticks"].rolling(240).median().clip(lower=1)
    f["atr_rel"] = d["atr_pts"] / d["atr_pts"].rolling(1440).median().clip(lower=1)
    f["rvol_atr"] = d["rvol_pts"] / d["atr_pts"].clip(lower=1)

    # --- MADEX levels and structure
    f["dist_high_atr"] = d["dist_high_pts"] / d["atr_pts"].clip(lower=1)
    f["dist_low_atr"] = d["dist_low_pts"] / d["atr_pts"].clip(lower=1)
    f["alive_high"] = d["alive_high"]
    f["alive_low"] = d["alive_low"]
    f["break_up"] = d["break_up"]
    f["break_dn"] = d["break_dn"]
    f["struct_trend"] = d["struct_trend"]
    f["struct_event"] = d["struct_event"]
    f["bars_since_event"] = d["bars_since_event"].clip(upper=2000)

    # --- clock
    f["hour"] = d["hour"]
    f["minute"] = d["time"].dt.minute
    f["dow"] = d["dow"]
    return f


# ------------------------------------------------------------------ labels
def label(d: pd.DataFrame, point: float, k: float, horizon: int) -> pd.DataFrame:
    """Outcome of a long and a short opened at the next bar's open.

    Feed prices are bid. Long: buy at ask (open + spread), exit on bid.
    Short: sell at bid (open), exit on ask (bid + spread).
    """
    n = len(d)
    O, H, L, C = (d[x].to_numpy() for x in ("open", "high", "low", "close"))
    S = d["spread_avg"].to_numpy() * point
    A = d["atr_pts"].to_numpy() * point * k
    T = d["time"].to_numpy().astype("datetime64[s]").astype(np.int64)

    idx = np.arange(n)
    e = np.minimum(idx + 1, n - 1)                       # entry bar
    le, se = O[e] + S[e], O[e]                           # long / short entry price
    l_tp, l_sl = le + A, le - A
    s_tp, s_sl = se - A, se + A

    l_pnl = np.full(n, np.nan); s_pnl = np.full(n, np.nan)
    l_open = np.ones(n, bool);  s_open = np.ones(n, bool)
    for j in range(1, horizon + 1):
        b = np.minimum(idx + j, n - 1)
        hb, lb, sb = H[b], L[b], S[b]
        # long: stop first if both inside the bar
        hit_sl = l_open & (lb <= l_sl); l_pnl[hit_sl] = -A[hit_sl]; l_open &= ~hit_sl
        hit_tp = l_open & (hb >= l_tp); l_pnl[hit_tp] = A[hit_tp];  l_open &= ~hit_tp
        # short, marked on the ask
        hit_sl = s_open & (hb + sb >= s_sl); s_pnl[hit_sl] = -A[hit_sl]; s_open &= ~hit_sl
        hit_tp = s_open & (lb + sb <= s_tp); s_pnl[hit_tp] = A[hit_tp];  s_open &= ~hit_tp
    last = np.minimum(idx + horizon, n - 1)
    l_pnl[l_open] = (C[last] - le)[l_open]
    s_pnl[s_open] = (se - (C[last] + S[last]))[s_open]

    # a label is valid only if its whole window is continuous trading
    valid = (idx + horizon < n) & ((T[last] - T) == horizon * 60)
    out = pd.DataFrame({
        "long_pnl": l_pnl / point, "short_pnl": s_pnl / point,
        "fwd_mid": (C[last] - C) / point,                # cost-free direction
        "valid": valid})
    return out


# -------------------------------------------------------------- evaluation
def daily_t(pnl: pd.Series, day: pd.Series):
    """Mean per trade, and a t-statistic computed across days."""
    by = pnl.groupby(day).sum()
    cnt = pnl.groupby(day).size()
    if len(by) < 5 or by.std() == 0:
        return pnl.mean(), float("nan"), len(by)
    return pnl.sum() / cnt.sum(), by.mean() / (by.std() / np.sqrt(len(by))), len(by)


def report_side(name, score, pnl, day, hour):
    print(f"\n  {name}: realised P&L of the trades the model ranks highest (unseen data)")
    print(f"    {'slice':<12}{'trades':>8}{'pts/trade':>11}{'win%':>7}{'t (days)':>10}{'days':>6}   top hours")
    order = np.argsort(-score.to_numpy())
    for lab, frac in (("all bars", 1.0), ("top 20%", .2), ("top 10%", .1),
                      ("top 5%", .05), ("top 1%", .01)):
        sel = order[: max(1, int(len(order) * frac))]
        p, dd, hh = pnl.iloc[sel], day.iloc[sel], hour.iloc[sel]
        m, t, nd = daily_t(p, dd)
        top = ",".join(str(int(x)) for x in hh.value_counts().index[:3])
        print(f"    {lab:<12}{len(sel):>8}{m:>11.2f}{100*(p>0).mean():>7.1f}{t:>10.2f}{nd:>6}   {top}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--point", type=float, default=0.1)
    ap.add_argument("--k", type=float, default=1.0, help="target and stop, in ATR")
    ap.add_argument("--horizon", type=int, default=30, help="time limit, bars")
    ap.add_argument("--train-frac", type=float, default=0.5)
    a = ap.parse_args()

    d = load(a.csv)
    X = add_indicators(d, a.point)
    Y = label(d, a.point, a.k, a.horizon)
    ok = Y["valid"] & X.notna().all(axis=1)
    ok.iloc[:1500] = False                                 # indicator warm-up
    day = d["time"].dt.date

    n = len(d)
    cut = int(n * a.train_frac)
    tr = ok & (d.index < cut - a.horizon)                  # gap = one horizon
    te = ok & (d.index >= cut)
    print(f"bars {n} | usable {int(ok.sum())} | target=stop={a.k}xATR | limit {a.horizon} bars")
    print(f"train {d.time[tr].min():%Y-%m-%d} .. {d.time[tr].max():%Y-%m-%d} ({int(tr.sum())})")
    print(f"test  {d.time[te].min():%Y-%m-%d} .. {d.time[te].max():%Y-%m-%d} ({int(te.sum())})")
    print(f"median spread {d.spread_avg.median():.0f} pts | median ATR {d.atr_pts.median():.0f} pts")

    kw = dict(max_iter=300, learning_rate=0.05, max_depth=5, min_samples_leaf=200,
              l2_regularization=1.0, random_state=0)

    # 1. pure direction, no costs: is there anything to find at all?
    yd = (Y["fwd_mid"] > 0).astype(int)
    mdir = HistGradientBoostingClassifier(**kw).fit(X[tr], yd[tr])
    auc_tr = roc_auc_score(yd[tr], mdir.predict_proba(X[tr])[:, 1])
    auc_te = roc_auc_score(yd[te], mdir.predict_proba(X[te])[:, 1])
    print(f"\nDIRECTION over the next {a.horizon} bars, costs ignored (0.50 = coin flip)")
    print(f"  AUC on training data {auc_tr:.3f} | on unseen data {auc_te:.3f}")

    # 2. the tradeable question: net P&L after costs, long and short
    print("\nTRADING after costs")
    for side in ("long", "short"):
        y = Y[f"{side}_pnl"]
        m = HistGradientBoostingRegressor(**kw).fit(X[tr], y[tr])
        score = pd.Series(m.predict(X[te]), index=X[te].index)
        report_side(side.upper(), score, y[te], day[te], d["hour"][te])
        if side == "long":
            keep = m

    # 3. which inputs the long model leaned on
    from sklearn.inspection import permutation_importance
    sub = X[te].sample(min(20000, int(te.sum())), random_state=0)
    imp = permutation_importance(keep, sub, Y["long_pnl"].loc[sub.index],
                                 n_repeats=3, random_state=0)
    top = sorted(zip(X.columns, imp.importances_mean), key=lambda t: -t[1])[:8]
    print("\nInputs the long model relied on most (unseen data):")
    for nme, v in top:
        print(f"    {nme:<22}{v:>9.4f}")


if __name__ == "__main__":
    main()
