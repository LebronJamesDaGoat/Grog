"""Per-feature quintiles vs next-30-min return and drop risk (every 5th minute of each trade's first 6h)."""
import json, statistics as st, sys
import backtest as B
tr = B.load()
rows = []
for t in tr:
    bars = t["bars"]; entry = 1 + t["entry_slip"]; peak = 1.0
    for i, b in enumerate(bars):
        peak = max(peak, b[2])
        if i % 5 or i + 30 >= len(bars) or b[0] < t["t0"]: continue
        f = B.feats(bars, i, t["pre"])
        f["pnl"] = b[4] / entry - 1
        f["dd"] = (peak - b[4]) / peak
        f["held"] = (b[0] - t["t0"]) / 60
        fwd = bars[i + 30][4] / b[4] - 1
        fmin = min(x[3] for x in bars[i + 1:i + 31]) / b[4] - 1
        fmax = max(x[2] for x in bars[i + 1:i + 31]) / b[4] - 1
        rows.append((f, fwd, fmin, fmax))
res = {}
for k in ["m5", "m15", "press", "vtrend", "atr", "pnl", "dd", "held"]:
    xs = sorted(rows, key=lambda r: r[0][k]); n = len(xs); q = []
    for j in range(5):
        part = xs[j * n // 5:(j + 1) * n // 5]
        q.append(dict(lo=round(part[0][0][k], 3), hi=round(part[-1][0][k], 3), fwd=round(100 * st.mean(r[1] for r in part), 1),
                      med=round(100 * st.median(r[1] for r in part), 1),
                      drop20=round(100 * sum(1 for r in part if r[2] <= -0.2) / len(part)),
                      up30=round(100 * sum(1 for r in part if r[3] >= 0.3) / len(part))))
    res[k] = q
    print(k, [(x["lo"], x["hi"], x["fwd"], x["med"], x["drop20"], x["up30"]) for x in q])
json.dump(res, open("/workspace/exit-research/feature_check.json", "w"), indent=1)
print("rows", len(rows), "trades", len(tr))
