"""Continuous rescore and dynamic management of OPEN paper positions (PAPER TRADING ONLY).

Every RESCORE_EVERY_SEC (default 60s, inside the existing ~10s fast-exit loop, no extra API calls: it reuses the
DexScreener pair rows that loop already fetches) each open position gets a fresh score from live data:

  momentum (5m and ~15m price change), buy/sell pressure (5m buys vs sells), volume trend (5m vs 1h average),
  liquidity trend (vs entry), and the PnL path (drawdown from the peak). The entry score is only a prior that
  fades out over the first hour.

The score drives the decision each cycle:
  exit      score <= EXIT_BELOW while not meaningfully up  -> close now (reason rescore_exit)
  tighten   score <= TIGHTEN_BELOW                         -> stop ratchets to price*(1 - max(TIGHT_MIN, TIGHT_ATR*atr))
  trail     once up ARM%, trail from the peak: wide (TRAIL_WIDE) when the score is strong, else TRAIL_NORM
  scale     up SCALE_AT% and the score is not strong       -> sell SCALE_FRAC of the bag, stop to breakeven
  add       up ADD_AT%, score >= ADD_ABOVE, within 2h      -> add ADD_FRAC of the original size (once), stop to breakeven
Stops only ever move up. Everything is behind CONFIG["RESCORE_ENABLED"] (default False); with it off nothing
here runs and the desk behaves exactly as before. decide() is a pure function so the backtest
(/workspace/exit-research) runs the identical logic on historical 1-minute candles.
"""
import math

DEFAULTS = {
    "RESCORE_ENABLED": False,
    "RESCORE_EVERY_SEC": 60,
    # weights from the Dec 4 feature study: 5m spikes fade (exhaustion), high volatility and deep drawdown from the
    # peak precede crashes, moderate trend helps; buy/sell pressure was weak alone
    "RESCORE_W": {"prior": 1, "m5": 1, "m15": 1, "press": 1, "vol": 0, "dd": 3, "liq": 0, "atr": 2, "spike": 2},
    "RESCORE_SPIKE_M5_PCT": 10.0,        # a 5m move this big counts as exhaustion, not strength
    "RESCORE_SPIKE_MIN_PNL_PCT": 30.0,   # sell into a spike once the trade is up this much
    "RESCORE_SPIKE_SELL_FRAC": 0.0,      # fraction sold into the spike (0 = off)
    "RESCORE_INITIAL_STOP_PCT": -25.0,
    "RESCORE_FIXED_TP_PCT": None,        # None = no fixed take-profit; RESCORE_TP_PCT decides at +100% instead
    "RESCORE_EXIT_BELOW": -40,
    "RESCORE_EXIT_IF_PNL_BELOW_PCT": 10.0,   # score exit only cuts trades below +10% (winners are managed by the TP point)
    "RESCORE_TIGHTEN_BELOW": -25,
    "RESCORE_TIGHT_MIN_PCT": 8.0,
    "RESCORE_TIGHT_ATR": 3.0,
    "RESCORE_STRONG_ABOVE": 30,
    "RESCORE_TRAIL_ARM_PCT": 1000.0,     # pre-TP trailing off by default (backtest: it cut winners)
    "RESCORE_TRAIL_NORM_PCT": 25.0,
    "RESCORE_TRAIL_WIDE_PCT": 40.0,
    "RESCORE_SCALE_AT_PCT": 0.0,         # optional early scale-out (0 = off)
    "RESCORE_SCALE_FRAC": 0.33,
    "RESCORE_TP_PCT": 100.0,             # take-profit DECISION point: weak/neutral score -> sell all; strong -> sell part, keep a runner
    "RESCORE_TP_STRONG_SELL_FRAC": 0.5,
    "RESCORE_RUNNER_LOCK_PCT": 50.0,     # runner's stop never below entry +50%
    "RESCORE_RUNNER_TRAIL_PCT": 35.0,    # runner trails this far under its peak (wide trail when score stays strong)
    "RESCORE_ADD_FRAC": 0.0,             # pyramiding off unless set (e.g. 0.5 = add half the original size once)
    "RESCORE_ADD_AT_PCT": 30.0,
    "RESCORE_ADD_ABOVE": 15,
    "RESCORE_ADD_MAX_HELD_MIN": 120,
}


def cfg(c=None):
    if c is None:
        from scan import CONFIG
        c = CONFIG
    out = dict(DEFAULTS)
    out.update({k: v for k, v in c.items() if k.startswith("RESCORE_")})
    return out


def _clip(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def score(f, pnl, peak_mult, prior, w):
    """Score about -100..+100. f: m5, m15 (fractions), press (-1..1), vtrend (log ratio), liq_chg (fraction or None).
    pnl: current return vs entry fill (fraction). peak_mult: peak price / entry spot. prior: decayed entry score."""
    cur_mult = 1 + pnl
    dd = (peak_mult - cur_mult) / peak_mult if peak_mult > 0 else 0.0
    liq = f.get("liq_chg")
    m5 = f.get("m5", 0)
    spike = m5 >= f.get("_spike", 0.10)
    parts = {
        "prior": w.get("prior", 0) * _clip((prior - 110) / 20),
        "m5": 0.0 if spike else w.get("m5", 0) * _clip(m5 / 0.07),
        "spike": -w.get("spike", 0) * (1.0 if spike else 0.0),
        "atr": -w.get("atr", 0) * _clip((f.get("atr", 0.03) - 0.03) / 0.07, 0, 1),
        "m15": w.get("m15", 0) * _clip(f.get("m15", 0) / 0.30),
        "press": w.get("press", 0) * _clip(f.get("press", 0)),
        "vol": w.get("vol", 0) * _clip(f.get("vtrend", 0) / 1.5),
        "dd": -w.get("dd", 0) * _clip(dd / 0.30, 0, 1),
        "liq": w.get("liq", 0) * (_clip(liq / 0.25, -1, 0) if liq is not None else 0),
    }
    tot = sum(abs(v) for v in w.values()) or 1
    return 100 * sum(parts.values()) / tot


def decide(st, f, c):
    """Pure decision for one rescore cycle.
    st: entry (fill, in spot units), price, peak (max price seen), stop (current, price units), held_min, prior_score,
        scaled (bool), added (bool)
    Returns dict(score, stop, exit (reason|None), scale_frac (0..1), add_frac (of original size))."""
    pnl = st["price"] / st["entry"] - 1
    a = min(1.0, st["held_min"] / 60)
    prior = st["prior_score"] * (1 - a) + 110 * a
    f = dict(f, _spike=c["RESCORE_SPIKE_M5_PCT"] / 100)
    s = score(f, pnl, st["peak"], prior, c["RESCORE_W"])
    out = {"score": s, "stop": st["stop"], "exit": None, "scale_frac": 0.0, "add_frac": 0.0}
    if s <= c["RESCORE_EXIT_BELOW"] and pnl < c["RESCORE_EXIT_IF_PNL_BELOW_PCT"] / 100:
        out["exit"] = f"rescore_exit(score {s:.0f})"
        return out
    stop = st["stop"]
    if (c["RESCORE_SPIKE_SELL_FRAC"] and not st["scaled"] and f.get("m5", 0) >= c["RESCORE_SPIKE_M5_PCT"] / 100
            and pnl >= c["RESCORE_SPIKE_MIN_PNL_PCT"] / 100):
        out["scale_frac"] = c["RESCORE_SPIKE_SELL_FRAC"]
        out["stop"] = max(stop, st["entry"] * 1.02, st["peak"] * (1 - c["RESCORE_RUNNER_TRAIL_PCT"] / 100))
        out["spike_sale"] = True
        return out
    tp = c.get("RESCORE_TP_PCT")
    if tp and not st["scaled"] and pnl >= tp / 100:
        if s >= c["RESCORE_STRONG_ABOVE"]:
            out["scale_frac"] = c["RESCORE_TP_STRONG_SELL_FRAC"]
            out["stop"] = max(stop, st["entry"] * (1 + c["RESCORE_RUNNER_LOCK_PCT"] / 100),
                              st["peak"] * (1 - c["RESCORE_RUNNER_TRAIL_PCT"] / 100))
            out["runner"] = True
            return out
        out["exit"] = f"rescore_tp({pnl * 100:+.0f}%, score {s:.0f})"
        return out
    if st["scaled"] and tp:                       # runner: trail wide from the peak, never under the lock
        trail = c["RESCORE_RUNNER_TRAIL_PCT"] if s >= c["RESCORE_TIGHTEN_BELOW"] else c["RESCORE_TRAIL_NORM_PCT"]
        lock = st["entry"] * (1 + c["RESCORE_RUNNER_LOCK_PCT"] / 100) if st["peak"] >= st["entry"] * (1 + tp / 100) else st["entry"] * 1.02
        stop = max(stop, lock, st["peak"] * (1 - trail / 100))
    if s <= c["RESCORE_TIGHTEN_BELOW"]:
        stop = max(stop, st["price"] * (1 - max(c["RESCORE_TIGHT_MIN_PCT"] / 100, c["RESCORE_TIGHT_ATR"] * f.get("atr", 0.05))))
    if st["peak"] >= 1 + c["RESCORE_TRAIL_ARM_PCT"] / 100:
        wide = c["RESCORE_TRAIL_WIDE_PCT"] if s >= c["RESCORE_STRONG_ABOVE"] else c["RESCORE_TRAIL_NORM_PCT"]
        stop = max(stop, st["peak"] * (1 - wide / 100))
    if c["RESCORE_SCALE_AT_PCT"] and not st["scaled"] and pnl >= c["RESCORE_SCALE_AT_PCT"] / 100 and s < c["RESCORE_STRONG_ABOVE"]:
        out["scale_frac"] = c["RESCORE_SCALE_FRAC"]
        stop = max(stop, st["entry"] * 1.02)
    if (c["RESCORE_ADD_FRAC"] and not st["added"] and pnl >= c["RESCORE_ADD_AT_PCT"] / 100
            and s >= c["RESCORE_ADD_ABOVE"] and st["held_min"] <= c["RESCORE_ADD_MAX_HELD_MIN"]):
        out["add_frac"] = c["RESCORE_ADD_FRAC"]
        stop = max(stop, st["entry"] * 1.02)
    out["stop"] = stop
    return out


# ---------------------------------------------------------------- live features from a DexScreener pair row
def live_features(pair, entry_liq=None, ticks=None):
    """Features from the DexScreener pair dict the fast loop already has, plus this process's own price ticks
    [(ts, price)] for a ~15-minute return and an ATR-like range. Missing fields count as neutral (0)."""
    def fnum(x):
        try:
            return None if x is None else float(x)
        except (TypeError, ValueError):
            return None
    pc = pair.get("priceChange") or {}
    tx = (pair.get("txns") or {}).get("m5") or {}
    vol = pair.get("volume") or {}
    m5 = (fnum(pc.get("m5")) or 0.0) / 100
    h1 = (fnum(pc.get("h1")) or 0.0) / 100
    m15 = h1 / 4
    atr = 0.05
    if ticks:
        t_now, p_now = ticks[-1]
        back = [p for t, p in ticks if t_now - t >= 15 * 60 - 30]
        if back and back[-1] > 0:
            m15 = p_now / back[-1] - 1
        recent = [p for t, p in ticks if t_now - t <= 15 * 60]
        if len(recent) >= 3 and p_now > 0:
            atr = max(0.01, (max(recent) - min(recent)) / p_now / max(1, len(recent) / 6))   # ~per-minute range
    b, s = tx.get("buys") or 0, tx.get("sells") or 0
    press = (b - s) / (b + s) if (b + s) else 0.0
    v5, v1h = fnum(vol.get("m5")) or 0.0, fnum(vol.get("h1")) or 0.0
    vtrend = math.log((v5 + 1) / (v1h / 12 + 1))
    liq = fnum((pair.get("liquidity") or {}).get("usd"))
    liq_chg = (liq / entry_liq - 1) if (liq and entry_liq) else None
    return {"m5": m5, "m15": m15, "press": press, "vtrend": vtrend, "atr": atr, "liq_chg": liq_chg}


POS_COLS = [("mgmt_stop", "REAL"), ("mgmt_score", "REAL"), ("mgmt_at", "INTEGER"), ("scaled_out", "INTEGER DEFAULT 0"),
            ("added_usd", "REAL DEFAULT 0"), ("partial_proceeds_usd", "REAL DEFAULT 0"), ("mgmt_note", "TEXT")]
ACTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS position_actions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, ts INTEGER, action TEXT, price REAL,
  qty REAL, usd REAL, score REAL, stop REAL, note TEXT);
"""


def migrate(db):
    db.executescript(ACTIONS_SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(positions)")}
    for col, typ in POS_COLS:
        if col not in have:
            db.execute(f"ALTER TABLE positions ADD COLUMN {col} {typ}")
    db.commit()


def _col(p, k, default=None):
    try:
        v = p[k]
    except (KeyError, IndexError):
        return default
    return default if v is None else v


_LAST = {}     # position id -> last rescore ts (per process)
_TICKS = {}    # position id -> [(ts, price)] last ~20 minutes


def manage(db, p, pair, price, liq, t, say=print, c=None):
    """Run one rescore cycle for an open position when due. Applies scale-outs/adds and returns an exit reason
    (or None). The caller still applies its own stop/TP/drain/max-hold rules; dynamic stop hits are reported
    here as 'dyn_stop(...)'. Never raises out to the loop for data problems."""
    import account
    c = cfg(c)
    if not c["RESCORE_ENABLED"] or not price:
        return None
    ticks = _TICKS.setdefault(p["id"], [])
    ticks.append((t, price))
    _TICKS[p["id"]] = [(a, b) for a, b in ticks if t - a <= 20 * 60]
    stop = _col(p, "mgmt_stop") or p["entry_price"] * (1 + c["RESCORE_INITIAL_STOP_PCT"] / 100)   # same basis as STOP_LOSS_PCT
    if price <= stop:
        return f"dyn_stop({(price / p['entry_price'] - 1) * 100:+.0f}%)"
    if t - _LAST.get(p["id"], 0) < c["RESCORE_EVERY_SEC"]:
        return None
    _LAST[p["id"]] = t
    f = live_features(pair or {}, p["entry_liq"], _TICKS[p["id"]])
    peak = max(_col(p, "peak_price", price) or price, price)
    st = {"entry": p["entry_price"], "price": price, "peak": peak, "stop": stop,
          "held_min": (t - p["opened_at"]) / 60, "prior_score": p["score"] or 110,
          "scaled": bool(_col(p, "scaled_out", 0)), "added": bool(_col(p, "added_usd", 0))}
    d = decide(st, f, c)
    db.execute("UPDATE positions SET mgmt_stop=?, mgmt_score=?, mgmt_at=? WHERE id=? AND status='open'",
               (d["stop"], d["score"], t, p["id"]))
    if d["exit"]:
        db.commit()
        return d["exit"]
    if d["scale_frac"] > 0:
        q = p["qty"] * d["scale_frac"]
        px, _ = account.exit_fill(price, liq or p["entry_liq"], q)
        usd = q * px
        db.execute("""UPDATE positions SET qty=qty-?, partial_proceeds_usd=COALESCE(partial_proceeds_usd,0)+?, scaled_out=1
                      WHERE id=? AND status='open'""", (q, usd, p["id"]))
        db.execute("INSERT INTO position_actions(position_id,ts,action,price,qty,usd,score,stop,note) VALUES(?,?,?,?,?,?,?,?,?)",
                   (p["id"], t, "SCALE", px, q, usd, d["score"], d["stop"], f"sold {d['scale_frac']:.0%}"))
        say(f"  SCALE {p['symbol']:<12} sold {d['scale_frac']:.0%} at {px:.3e} (${usd:,.2f}) score {d['score']:.0f}; stop -> breakeven")
    if d["add_frac"] > 0:
        size, why, b = account.size_for(db, say)
        want = min(p["size_usd"] * d["add_frac"], size or 0)
        if want >= c.get("MIN_POSITION_USD", 5.0):
            px, _ = account.entry_fill(price, liq or p["entry_liq"], want)
            q = want / px
            db.execute("""UPDATE positions SET qty=qty+?, size_usd=size_usd+?, added_usd=COALESCE(added_usd,0)+?
                          WHERE id=? AND status='open'""", (q, want, want, p["id"]))
            db.execute("INSERT INTO position_actions(position_id,ts,action,price,qty,usd,score,stop,note) VALUES(?,?,?,?,?,?,?,?,?)",
                       (p["id"], t, "ADD", px, q, want, d["score"], d["stop"], "pyramid add"))
            say(f"  ADD   {p['symbol']:<12} +${want:,.2f} at {px:.3e} score {d['score']:.0f}; stop -> breakeven")
    db.commit()
    return None


def forget(pid):
    _LAST.pop(pid, None); _TICKS.pop(pid, None)
