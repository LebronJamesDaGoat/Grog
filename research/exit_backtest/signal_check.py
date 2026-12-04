"""Does the rescore predict the next 30 minutes? Every trade, every 5th minute of its first 6h (no exit rules)."""
import json, statistics as st, sys
import backtest as B
sys.path.insert(0, "/workspace/grog-repo"); import rescore as RS
tr = B.load()
W = RS.DEFAULTS["RESCORE_W"]
rows = []
for t in tr:
    bars = t["bars"]; entry = 1 + t["entry_slip"]; peak = 1.0
    for i, b in enumerate(bars):
        peak = max(peak, b[2])
        if i % 5 or i + 30 >= len(bars): continue
        held = (b[0] - t["t0"]) / 60
        if held < 0: continue
        f = B.feats(bars, i, t["pre"]); f["liq_chg"] = None
        a = min(1, held / 60); prior = t["score"] * (1 - a) + 110 * a
        pnl = b[4] / entry - 1
        s = RS.score(f, pnl, peak, prior, W)
        fwd = bars[i + 30][4] / b[4] - 1
        fmin = min(x[3] for x in bars[i + 1:i + 31]) / b[4] - 1
        rows.append((s, fwd, fmin, pnl))
bk = [(-100, -45), (-45, -25), (-25, 0), (0, 20), (20, 40), (40, 101)]
out = []
for lo, hi in bk:
    xs = [r for r in rows if lo <= r[0] < hi]
    if not xs: continue
    out.append(dict(bucket=f"{lo}..{hi}", n=len(xs), fwd30_mean=round(100*st.mean(r[1] for r in xs), 2),
                    fwd30_median=round(100*st.median(r[1] for r in xs), 2),
                    p_drop20=round(100*sum(1 for r in xs if r[2] <= -0.20)/len(xs), 1),
                    p_up30=round(100*sum(1 for r in xs if r[1] >= 0.30)/len(xs), 1)))
for o in out: print(o)
json.dump(out, open("/workspace/exit-research/signal_check.json", "w"), indent=1)
