"""Fast exit checker (PAPER TRADING ONLY). Batch-reprices open positions through DexScreener
tokens/v1/solana (<=30 mints/call, 'pairs' limiter bucket) and applies stop / take-profit /
liquidity / max-hold exits immediately, then posts the alert batch right away.
Runs inside ci_loop.py on its own SQLite connection; writes are short, conditional (status='open')
and alerts use an atomic claim, so it cannot clash with the discovery scan."""
import sqlite3, time
import alerts
from common import DB_PATH, now
from scan import CONFIG as C, fetch_pairs, fnum


def _db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def check_once(say=print):
    """Returns (n_open_checked, n_closed). Never raises for network trouble."""
    db = _db()
    try:
        opens = db.execute("SELECT * FROM positions WHERE status='open'").fetchall()
        db.commit()
        if not opens:
            return 0, 0
        by_mint = fetch_pairs([p["mint"] for p in opens])      # network, no DB lock held
        closed, t = 0, now()
        for p in opens:
            pair = by_mint.get(p["mint"])
            price = fnum(pair.get("priceUsd")) if pair else None
            if not price:
                continue                                      # misses are the scan's business
            liq = fnum((pair.get("liquidity") or {}).get("usd"))
            chg = (price / p["entry_price"] - 1) * 100
            reason = None
            if chg >= C["TAKE_PROFIT_PCT"]: reason = f"take_profit({chg:+.0f}%)"
            elif chg <= C["STOP_LOSS_PCT"]: reason = f"stop_loss({chg:+.0f}%)"
            elif liq is not None and liq < C["LIQ_COLLAPSE_USD"]: reason = f"liquidity_collapse(${liq:,.0f})"
            elif (t - p["opened_at"]) / 3600 >= C["MAX_HOLD_HOURS"]: reason = f"max_hold({C['MAX_HOLD_HOURS']:g}h)"
            if not reason:
                db.execute("UPDATE positions SET last_price=?,last_liq=?,last_priced_at=?,peak_price=MAX(COALESCE(peak_price,0),?),miss_count=0 WHERE id=? AND status='open'",
                           (price, liq, t, price, p["id"]))
                continue
            exit_price = price * (1 - C["SLIPPAGE_PCT"] / 100)
            pnl = p["qty"] * exit_price - p["size_usd"]
            cur = db.execute("""UPDATE positions SET status='closed',closed_at=?,exit_price=?,exit_reason=?,pnl_usd=?,pnl_pct=?,
                                last_price=?,last_liq=?,last_priced_at=? WHERE id=? AND status='open'""",
                             (t, exit_price, reason, pnl, pnl / p["size_usd"] * 100, price, liq, t, p["id"]))
            if cur.rowcount == 1:
                closed += 1
                say(f"  FAST CLOSE {p['symbol']:<12} entry {p['entry_price']:.3e} exit {exit_price:.3e}  P&L ${pnl:+.2f} ({pnl/p['size_usd']*100:+.0f}%)  {reason}")
        db.commit()
        if closed:
            alerts.notify_if_needed(db)
        return len(opens), closed
    finally:
        db.close()
