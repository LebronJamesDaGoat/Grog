"""Entry confirmation and liquidity-drain helpers (PAPER TRADING ONLY).

A passer is queued and re-checked ~CONFIRM_WAIT_SEC later in the fast-exit loop
(not on the next 4-minute scan). Liquidity-drain exits run on every ~10s tick.
"""
import json
from common import now, j

PENDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_entries(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scan_id INTEGER, account_id INTEGER,
  mint TEXT NOT NULL, symbol TEXT, pair TEXT, score REAL,
  pass_price REAL, pass_liq REAL, pass_buys_5m INTEGER, pass_sells_5m INTEGER, pass_vol_5m REAL,
  pass_at INTEGER, ready_at INTEGER, status TEXT NOT NULL DEFAULT 'pending',
  skip_reason TEXT, payload TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ix_pending_mint_open ON pending_entries(mint) WHERE status='pending';
"""


def cfg(c=None):
    if c is None:
        from scan import CONFIG
        c = CONFIG
    return c


def migrate(db):
    db.executescript(PENDING_SCHEMA)
    db.commit()


def confirm_decision(pass_price, pass_liq, pass_buys_5m, pass_sells_5m,
                     now_price, now_liq, now_buys_5m, now_sells_5m, now_vol_5m=None, c=None):
    """Return (ok, reason). reason is None on pass, else confirm_failed:<why>."""
    c = cfg(c)
    if not now_price:
        return False, "confirm_failed:price_unavailable"
    if not pass_price:
        return False, "confirm_failed:missing_pass_price"
    chg = (now_price / pass_price - 1) * 100
    max_down = float(c.get("CONFIRM_MAX_DOWN_PCT", 10.0))
    max_up = float(c.get("CONFIRM_MAX_UP_PCT", 25.0))
    # Compare multiplicatively so an exact 10% / 25% move is not lost to float rounding.
    if now_price <= pass_price * (1 - max_down / 100):
        return False, f"confirm_failed:price_down({chg:+.1f}%)"
    if now_price >= pass_price * (1 + max_up / 100):
        return False, f"confirm_failed:price_up({chg:+.1f}%)"
    if pass_liq and now_liq is not None:
        lchg = (now_liq / pass_liq - 1) * 100
        drop = float(c.get("CONFIRM_MAX_LIQ_DROP_PCT", 10.0))
        if now_liq <= pass_liq * (1 - drop / 100):
            return False, f"confirm_failed:liq_drop({lchg:+.1f}%)"
    if now_liq is not None and now_vol_5m is not None and now_liq > 0:
        if now_vol_5m >= c["MAX_VOL5M_TO_LIQ"] * now_liq:
            return False, f"confirm_failed:momentum_chase(5m vol {now_vol_5m / now_liq:.0%} of liq)"
    b, s = now_buys_5m, now_sells_5m
    if b is not None and s is not None and (b + s) >= 4:
        ratio = b / (b + s) if (b + s) else None
        min_ratio = float(c.get("CONFIRM_MIN_BUY_RATIO_5M", 0.45))
        if ratio is not None and ratio < min_ratio and b < s:
            return False, f"confirm_failed:sell_pressure_5m(buy_ratio {ratio:.2f})"
    return True, None


def liq_drain_reason(entry_liq, current_liq, recent_ticks, t, c=None):
    """Return an exit reason or None. recent_ticks is a list of (ts, liq) not including the current tick."""
    c = cfg(c)
    if not entry_liq or current_liq is None:
        return None
    from_entry = float(c.get("LIQ_DRAIN_FROM_ENTRY_PCT", 25.0))
    if current_liq <= entry_liq * (1 - from_entry / 100):
        pct = (current_liq / entry_liq - 1) * 100
        return f"liq_drain({pct:+.0f}% from entry)"
    window_s = float(c.get("LIQ_DRAIN_FAST_SEC", 30))
    fast_pct = float(c.get("LIQ_DRAIN_FAST_PCT", 15.0))
    peak = None
    for ts, liq in recent_ticks:
        if liq and t - ts <= window_s and t - ts > 0:
            if peak is None or liq > peak:
                peak = liq
    if peak and current_liq <= peak * (1 - fast_pct / 100):
        pct = (current_liq / peak - 1) * 100
        return f"liq_drain({pct:+.0f}% in {window_s:.0f}s)"
    return None


def queue(db, scan_id, account_id, m, score, spot, liq, fetched_at, wait_s, say=print):
    """Insert a pending entry. Returns the row id, or None if the mint is already pending or held."""
    if db.execute("SELECT 1 FROM positions WHERE mint=?", (m["mint"],)).fetchone():
        return None
    if db.execute("SELECT 1 FROM pending_entries WHERE mint=? AND status='pending'", (m["mint"],)).fetchone():
        return None
    t = now()
    payload = j({"mint": m["mint"], "symbol": m["symbol"], "pair": m["pair"], "price": m.get("price") or spot,
                 "liq": liq, "score": score, "scan_id": scan_id, "fetched_at": fetched_at})
    cur = db.execute("""INSERT INTO pending_entries(
            scan_id,account_id,mint,symbol,pair,score,pass_price,pass_liq,pass_buys_5m,pass_sells_5m,pass_vol_5m,
            pass_at,ready_at,status,payload)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
                     (scan_id, account_id, m["mint"], m["symbol"], m["pair"], score, spot, liq,
                      m.get("buys_5m"), m.get("sells_5m"), m.get("vol_5m"), t, t + int(wait_s), payload))
    db.commit()
    say(f"  QUEUE {m['symbol']:<12} confirm in {int(wait_s)}s  spot {spot:.3e} liq ${(liq or 0):,.0f} score {score:g}  "
        f"https://dexscreener.com/solana/{m['pair']}")
    return cur.lastrowid


def due(db, t=None):
    t = t or now()
    return list(db.execute("SELECT * FROM pending_entries WHERE status='pending' AND ready_at<=? ORDER BY ready_at,id", (t,)))


def expire_stale(db, t=None, say=print):
    """Mark pending rows that sat ready too long without a decision (e.g. price fetch failed)."""
    c = cfg()
    t = t or now()
    limit = int(c.get("CONFIRM_EXPIRE_SEC", 180))
    rows = db.execute("SELECT * FROM pending_entries WHERE status='pending' AND ready_at<=?", (t - limit,)).fetchall()
    n = 0
    for r in rows:
        db.execute("UPDATE pending_entries SET status='skipped',skip_reason='confirm_failed:expired' WHERE id=? AND status='pending'",
                   (r["id"],))
        db.execute("UPDATE evaluations SET decision='skip',reasons=? WHERE scan_id=? AND mint=?",
                   ("confirm_failed:expired", r["scan_id"], r["mint"]))
        say(f"  SKIP  {r['symbol']:<12} confirm_failed:expired")
        n += 1
    if n:
        db.commit()
    return n


def apply_confirm(db, row, pair, say=print):
    """Re-check a due pending row against the DexScreener row of its STORED pair (row["pair"]; never another pool
    of the same mint). Returns ('bought'|'skipped'|None, size_or_None). A missing pair is retried until expiry."""
    from scan import fnum, open_position, C, entry_pool_skip
    import account, alerts
    if not pair or (pair.get("pairAddress") and pair.get("pairAddress") != row["pair"]):
        return None, None  # stored pair unreadable: try again next tick until expire (no other-pool fallback)
    spot = fnum(pair.get("priceUsd"))
    liq = fnum((pair.get("liquidity") or {}).get("usd"))
    tx = (pair.get("txns") or {}).get("m5") or {}
    vol = (pair.get("volume") or {})
    buys, sells = tx.get("buys"), tx.get("sells")
    vol_5m = fnum(vol.get("m5"))
    # Last-line defense: never paper-buy a bonding curve or a pair with no DexScreener liquidity.usd,
    # including anything already queued before this filter landed.
    pool_why = entry_pool_skip(pair.get("dexId"), liq)
    if pool_why:
        db.execute("UPDATE pending_entries SET status='skipped',skip_reason=? WHERE id=? AND status='pending'",
                   (pool_why, row["id"]))
        db.execute("UPDATE evaluations SET decision='skip',reasons=? WHERE scan_id=? AND mint=?",
                   (pool_why, row["scan_id"], row["mint"]))
        db.commit()
        say(f"  SKIP  {row['symbol']:<12} {pool_why}")
        return "skipped", None
    ok, why = confirm_decision(row["pass_price"], row["pass_liq"], row["pass_buys_5m"], row["pass_sells_5m"],
                               spot, liq, buys, sells, vol_5m)
    if not ok:
        db.execute("UPDATE pending_entries SET status='skipped',skip_reason=? WHERE id=? AND status='pending'",
                   (why, row["id"]))
        db.execute("UPDATE evaluations SET decision='skip',reasons=? WHERE scan_id=? AND mint=?",
                   (why, row["scan_id"], row["mint"]))
        db.commit()
        say(f"  SKIP  {row['symbol']:<12} {why}")
        return "skipped", None
    size, szwhy, b = account.size_for(db, say)
    if not size:
        db.execute("UPDATE pending_entries SET status='skipped',skip_reason=? WHERE id=? AND status='pending'",
                   (szwhy or "confirm_failed:sizing_blocked", row["id"]))
        db.execute("UPDATE evaluations SET decision='skip',reasons=? WHERE scan_id=? AND mint=?",
                   (szwhy or "confirm_failed:sizing_blocked", row["scan_id"], row["mint"]))
        db.commit()
        say(f"  SKIP  {row['symbol']:<12} {szwhy}")
        return "skipped", None
    ev = {"mint": row["mint"], "symbol": row["symbol"], "pair": row["pair"], "price": row["pass_price"]}
    fill, imp = open_position(db, row["scan_id"], ev, row["score"], size, spot, liq,
                              now(), row["account_id"], b.get("risk_pct"))
    db.execute("UPDATE pending_entries SET status='bought' WHERE id=? AND status='pending'", (row["id"],))
    db.execute("UPDATE evaluations SET decision='pass',reasons=? WHERE scan_id=? AND mint=?",
               (f"confirmed({((spot / row['pass_price']) - 1) * 100:+.1f}% vs pass, wait {now() - row['pass_at']}s)",
                row["scan_id"], row["mint"]))
    db.commit()
    risk = b.get("risk_pct")
    say(f"  OPEN  {row['symbol']:<12} ${size:,.2f} ({risk:g}% of equity ${b['equity']:,.2f}, mode={b.get('size_mode')}, "
        f"unreal {b['unrealized']:+,.2f} ({b.get('unreal_pct_of_equity', 0):+.1f}%), open ${b['open_cost']:,.2f}) "
        f"spot {spot:.3e} fill {fill:.3e} impact {imp:.2f}% confirmed {now() - row['pass_at']}s after pass "
        f"score {row['score']:g} liq ${(liq or row['pass_liq'] or 0):,.0f}  https://dexscreener.com/solana/{row['pair']}")
    try:
        alerts.notify_if_needed(db)
    except Exception as e:
        say(f"  alerts skipped: {e}")
    account.check(db, say)
    return "bought", size
