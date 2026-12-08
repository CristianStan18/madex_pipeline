"""Generate a synthetic feature CSV matching the exporter contract, so the
Python side can be exercised before any MQL5 run exists."""
import csv, math, random, sys
from datetime import datetime, timedelta
from madex.schema import FEATURE_COLUMNS

random.seed(7)
out = sys.argv[1] if len(sys.argv) > 1 else "../data/sample_M1_features.csv"
t = datetime(2026,1,2,0,0,0)
price = 42000.0
armed_h, armed_l = price+80, price-80
rows=[]
for i in range(20000):
    atr = 60 + 160*max(0.0, math.sin((t.hour-6)/24*2*math.pi))
    step = random.gauss(0, atr/4)
    o = price; price += step
    h = max(o,price)+abs(random.gauss(0,atr/8))
    l = min(o,price)-abs(random.gauss(0,atr/8))
    spread = 20.0
    path = abs(step)+abs(random.gauss(0,atr/3))
    net = price-o
    bu = bd = 0
    if h > armed_h: bu=1; armed_h = h+random.uniform(40,120)
    if l < armed_l: bd=1; armed_l = l-random.uniform(40,120)
    rows.append({
      "time":t.strftime("%Y.%m.%d %H:%M:%S"),
      "open":round(o,1),"high":round(h,1),"low":round(l,1),"close":round(price,1),
      "ticks":random.randint(20,400),"spread_avg":spread,"spread_min":spread-2,
      "spread_max":spread+8,"atr_pts":round(atr,1),"rvol_pts":round(atr/3,2),
      "path_pts":round(path,1),"range_pts":round(h-l,1),"net_pts":round(net,1),
      "efficiency":round(abs(net)/path,4) if path>0 else 0,
      "hour":t.hour,"dow":t.weekday()+1,
      "armed_high":round(armed_h,1),"armed_low":round(armed_l,1),
      "dist_high_pts":round(armed_h-price,1),"dist_low_pts":round(price-armed_l,1),
      "alive_high":random.randint(1,30),"alive_low":random.randint(1,30),
      "break_up":bu,"break_dn":bd,
      "struct_trend":random.choice([-1,0,1]),"struct_event":0,"bars_since_event":i%50})
    t += timedelta(minutes=1)
with open(out,"w",newline="") as f:
    w=csv.DictWriter(f,fieldnames=FEATURE_COLUMNS); w.writeheader(); w.writerows(rows)
print("wrote",len(rows),"bars ->",out)
