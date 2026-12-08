"""Pipeline smoke test + the null-baseline comparison every candidate faces."""
import sys
sys.path.insert(0, ".")
from madex import load_features, run, walk_forward, FlatStrategy, LevelBreakStrategy

path = sys.argv[1] if len(sys.argv) > 1 else "../data/sample_M1_features.csv"
bars = load_features(path)
print(f"loaded {len(bars)} bars  {bars[0].time} -> {bars[-1].time}")
print(f"median spread/ATR: "
      f"{sorted(b.spread_atr for b in bars)[len(bars)//2]:.3f}\n")

COMM = 2.0  # points per round turn - set this to your broker's real number

print("--- null baseline ---")
print("flat        :", run(bars, FlatStrategy(), commission_pts=COMM).summary())

print("\n--- level break (known dead; must be beaten, not matched) ---")
for tp, sl in [(1.0, 1.0), (2.0, 1.0), (1.0, 2.0), (3.0, 1.5)]:
    s = LevelBreakStrategy(tp_atr=tp, sl_atr=sl)
    r = run(bars, s, commission_pts=COMM)
    print(f"  TP{tp}xATR SL{sl}xATR : {r.summary()}")

print("\n--- session + cost filtered ---")
s = LevelBreakStrategy(tp_atr=2.0, sl_atr=1.0, hours=range(14, 19),
                       max_spread_atr=0.15)
print("  h14-18, spread/ATR<0.15 :", run(bars, s, commission_pts=COMM).summary())

print("\n--- path sensitivity (optimistic vs pessimistic fills) ---")
s = LevelBreakStrategy(tp_atr=2.0, sl_atr=1.0)
p = run(bars, s, commission_pts=COMM, pessimistic=True)
o = run(bars, LevelBreakStrategy(tp_atr=2.0, sl_atr=1.0), commission_pts=COMM,
        pessimistic=False)
print(f"  pessimistic {p.expectancy:+.2f} | optimistic {o.expectancy:+.2f} "
      f"| gap {o.expectancy - p.expectancy:.2f} pts/trade")
print("  (a large gap means the result is path-dependent and the bar-level")
print("   backtest cannot settle it - go back to tick replay)")

print("\n--- walk-forward, 4 folds ---")
for i, r in enumerate(walk_forward(bars, lambda: LevelBreakStrategy(2.0, 1.0),
                                   folds=4, commission_pts=COMM)):
    print(f"  fold {i+1}: {r.summary()}")
