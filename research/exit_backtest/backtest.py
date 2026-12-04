"""Exit-policy backtester for the paper desk (PAPER RESEARCH ONLY).
Replays every closed position on GeckoTerminal 1-minute candles over its 6h window.
Conventions (conservative):
  - returns are per trade, equal-weight $40 notional, so account-1 $1,000 positions don't dominate
  - entry = the desk's actual fill vs its spot (real entry slippage); path = candle prices / entry-candle open
  - exits: 3% haircut (desk flat model; CPMM+1% fee is ~2% at these sizes) + 2% extra slip on stop-type exits
  - gaps: if a bar opens through a stop, fill at the open (not the stop)
  - same bar hits stop and target: stop first (pessimistic), unless the bar opened above target
  - liquidity drains / rug closes / resets are FORCED: if a policy is still open at the desk's real close time
    for those reasons, it exits at the desk's real realized % (candles have no liquidity)
"""
import json, os, sqlite3, math, statistics as st, sys
sys.path.insert(0, "/workspace/grog-repo")
import rescore as RS
BASE = "/workspace/exit-research"
HAIR = 0.03
STOP_SLIP = 0.02
NOTIONAL = 40.0
FORCED = ("liq_drain", "liquidity_collapse", "pair_unavailable")   # market rug events; account_reset is administrative


def load():
    db = sqlite3.connect(os.path.join(BASE, "desk.db")); db.row_factory = sqlite3.Row
    out = []
    for p in db.execute("SELECT * FROM positions WHERE status='closed' ORDER BY opened_at"):
        f = os.path.join(BASE, "ohlcv", f"{p['id']}.json")
        if not os.path.exists(f):
            continue
        c = json.load(open(f))["candles"]
        t0 = int(p["opened_at"])
        pre = [x for x in c if x[0] < t0 - 60]
        win = [x for x in c if t0 - 60 <= x[0] <= t0 + 6 * 3600]
        if len(win) < 3:
            continue
        ref = win[0][4] if win[0][0] < t0 else win[0][1]       # price at entry minute
        if not ref or ref <= 0:
            continue
        spot = p["entry_spot_price"] or p["entry_price"]
        entry_slip = max(0.0, (p["entry_price"] / spot) - 1) if spot else HAIR
        if spot and not (0.5 <= spot / ref <= 2.0):     # candle feed priced in a different unit/pool (e.g. id 48)
            continue
        bars = [(x[0], x[1] / ref, x[2] / ref, x[3] / ref, x[4] / ref, x[5]) for x in win if x[0] >= t0 - 60]
        prebars = [(x[0], x[1] / ref, x[2] / ref, x[3] / ref, x[4] / ref, x[5]) for x in pre[-60:]]
        reason = (p["exit_reason"] or "").split("(")[0]
        forced = reason in FORCED
        out.append(dict(id=p["id"], sym=p["symbol"], t0=t0, t1=int(p["closed_at"]), score=p["score"] or 100,
                        actual_pct=(p["pnl_pct"] or 0) / 100, reason=reason, forced=forced, entry_slip=entry_slip,
                        bars=bars, pre=prebars, ratio=(spot / ref) if ref else None))
    return out


def feats(bars, i, pre):
    """Rescore inputs available at the close of bar i (no look-ahead)."""
    hist = (pre + bars[: i + 1])[-40:]
    c = [b[4] for b in hist]; v = [b[5] or 0 for b in hist]
    def ret(n):
        return c[-1] / c[-1 - n] - 1 if len(c) > n and c[-1 - n] > 0 else 0.0
    up = sum(v[k] for k in range(max(1, len(c) - 10), len(c)) if c[k] >= c[k - 1])
    dn = sum(v[k] for k in range(max(1, len(c) - 10), len(c)) if c[k] < c[k - 1])
    press = (up - dn) / (up + dn) if up + dn > 0 else 0.0           # -1..1 buy/sell pressure proxy
    v5 = sum(v[-5:]) / 5 if len(v) >= 5 else (sum(v) / max(1, len(v)))
    v30 = sum(v[-35:-5]) / 30 if len(v) >= 35 else (sum(v[:-5]) / max(1, len(v) - 5) if len(v) > 5 else v5)
    vtrend = math.log((v5 + 1) / (v30 + 1))                          # volume trend
    rng = [(b[2] - b[3]) / b[4] for b in hist[-15:] if b[4] > 0]
    atr = st.mean(rng) if rng else 0.05
    return dict(m5=ret(5), m15=ret(15), press=press, vtrend=vtrend, atr=atr)


def rescore(f, pnl, peak, prior, w):
    """Continuous score (~-100..+100). Entry score is only a decaying prior."""
    dd = (peak - (1 + pnl)) / peak if peak > 0 else 0
    s = (w["prior"] * (prior - 110) / 20
         + w["m5"] * max(-1, min(1, f["m5"] / 0.15))
         + w["m15"] * max(-1, min(1, f["m15"] / 0.30))
         + w["press"] * f["press"]
         + w["vol"] * max(-1, min(1, f["vtrend"] / 1.5))
         - w["dd"] * max(0, min(1, dd / 0.30)))
    return 100 * s / (w["prior"] + w["m5"] + w["m15"] + w["press"] + w["vol"] + w["dd"])


DEFAULT_W = dict(prior=1, m5=2, m15=2, press=2, vol=1, dd=3)


def simulate(tr, pol, log=None):
    """PnL of one trade in units of its initial notional ($1 in). Tracks tokens and cash, so scale-outs and adds are exact."""
    bars, entry = tr["bars"], 1 + tr["entry_slip"]
    tokens, cost, cash = 1.0 / entry, 1.0, 0.0
    stop = entry * (1 + pol["sl"])                       # desk basis: % vs the entry fill
    tp = entry * (1 + pol["tp"]) if pol.get("tp") else None
    peak, scaled, added = 1.0, 0, False
    w = pol.get("w", DEFAULT_W)
    R = pol.get("rescore")
    def sell(px, frac, stopish, why):
        nonlocal tokens, cash
        q = tokens * frac
        cash += q * px * (1 - HAIR - (STOP_SLIP if stopish else 0))
        tokens -= q
        if log is not None: log.append(why)
    for i, b in enumerate(bars):
        t, o, h, l, c, v = b
        if tr["forced"] and t >= tr["t1"]:
            cash += tokens * entry * max(0.0, 1 + tr["actual_pct"]); tokens = 0
            if log is not None: log.append("forced:" + tr["reason"])
            break
        if l <= stop:
            px = o if o < stop else stop
            if l < stop * 0.90 and c < stop:        # crashed far through inside the minute: 10s polling gets ~halfway
                px = min(px, (stop + l) / 2)
            sell(px, 1.0, True, "stop"); break
        if tp and h >= tp:
            sell(max(tp, o), 1.0, False, "tp"); break
        for k, (lvl, frac) in enumerate(pol.get("ladder", [])):
            if scaled <= k and h >= 1 + lvl:
                sell(max(1 + lvl, o), frac, False, f"scale{k}"); scaled = k + 1
                if pol.get("be_after_scale"):
                    stop = max(stop, entry * 1.02)
        if tokens <= 1e-12:
            break
        peak = max(peak, h)
        pnl = c / entry - 1
        held = (t - tr["t0"]) / 60
        if pol.get("be_at") and peak >= 1 + pol["be_at"]:
            stop = max(stop, entry * 1.02)
        if pol.get("trail") and peak >= 1 + pol.get("trail_arm", 0):
            stop = max(stop, peak * (1 - pol["trail"]))
        if pol.get("time_min") and held >= pol["time_min"] and pnl < pol.get("time_need", 0.05):
            stop = max(stop, c * (1 - pol.get("time_tight", 0.10)))
        if R:                                                # live engine's own decide(): identical logic
            f = feats(bars, i, tr["pre"]); f["liq_chg"] = None
            d = RS.decide({"entry": entry, "price": c, "peak": peak, "stop": stop, "held_min": held,
                           "prior_score": tr["score"], "scaled": bool(scaled), "added": added}, f, R)
            if d["exit"]:
                sell(c, 1.0, False, d["exit"].split("(")[0]); break
            stop = d["stop"]
            if d["scale_frac"] > 0:
                sell(c, d["scale_frac"], False, "rescore_scale"); scaled = 1
            if d["add_frac"] > 0:
                px = c * 1.02 * (1 + HAIR / 3)
                tokens += d["add_frac"] / px; cost += d["add_frac"]; added = True
                if log is not None: log.append("add")
        if held / 60 >= pol.get("max_hold_h", 6):
            sell(c, 1.0, False, "max_hold"); break
    if tokens > 1e-12:
        sell(bars[-1][4], 1.0, False, "end")
    return cash - cost


def metrics(rets):
    pnl = [r * NOTIONAL for r in rets]
    wins = [x for x in pnl if x > 0]; loss = [x for x in pnl if x <= 0]
    eq, pk, mdd = 0, 0, 0
    for x in pnl:
        eq += x; pk = max(pk, eq); mdd = min(mdd, eq - pk)
    pf = sum(wins) / -sum(loss) if loss and sum(loss) < 0 else float("inf")
    return dict(n=len(pnl), total=round(sum(pnl), 2), win_rate=round(100 * len(wins) / max(1, len(pnl)), 1),
                avg_win=round(st.mean(wins), 2) if wins else 0, avg_loss=round(st.mean(loss), 2) if loss else 0,
                worst=round(min(pnl), 2) if pnl else 0, pf=round(pf, 2), mdd=round(mdd, 2))


BASELINE = dict(name="baseline (TP+100, SL-25, 6h)", sl=-0.25, tp=1.00)
