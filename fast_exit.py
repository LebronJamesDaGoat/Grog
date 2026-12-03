"""Fast exit checker (PAPER TRADING ONLY). Batch-reprices open positions through DexScreener
tokens/v1/solana (<=30 mints/call, 'pairs' limiter bucket) and applies stop / take-profit / liquidity-drain / max-hold exits immediately.
Also re-checks due entry-confirmation candidates (batched with the same DexScreener call).
Runs inside ci_loop.py on its own SQLite connection; writes are short, conditional (status='open')
and alerts use an atomic claim, so it cannot clash with the discovery scan."""
import sqlite3, time
import requests
import alerts, limiter, account
from common import DB_PATH, now
from scan import CONFIG as C, fnum, QUOTES, UA

_sess = requests.Session()
_sess.headers.update(UA)
BACKOFF = (0.4, 0.8, 1.6)          # short retry delays; each attempt still takes a pairs-bucket token (240/min)
STATS = {"calls": 0, "retries": 0, "fail": 0, "missing_after_retry": 0}


def fetch_fast(mints):
    """Batched DexScreener lookup (<=30 mints/call) with immediate short-backoff retries for
    failed calls and for mints missing from the response. Returns {mint: best pair}."""
    best, need = {}, list(mints)
    for attempt in range(len(BACKOFF) + 1):
        if not need:
            break
        if attempt:
            STATS["retries"] += 1
            time.sleep(BACKOFF[attempt - 1])
        for i in range(0, len(need), 30):
            chunk = need[i:i + 30]
            limiter.acquire("api.dexscreener.com#pairs")
            STATS["calls"] += 1
            try:
                r = _sess.get("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk), timeout=(3, 6))
                if r.status_code == 429:
                    limiter.backoff_429(r.headers, attempt, "api.dexscreener.com#pairs")
                    STATS["fail"] += 1
                    continue
                if r.status_code != 200:
                    STATS["fail"] += 1
                    continue
                data = r.json()
            except Exception:
                STATS["fail"] += 1
                continue
            for p in data or []:
                try:
                    m = p["baseToken"]["address"]
                    if p.get("chainId") != "solana" or m not in chunk or p["quoteToken"]["address"] not in QUOTES:
                        continue
                    liq = fnum((p.get("liquidity") or {}).get("usd")) or 0
                    if m not in best or liq > (fnum((best[m].get("liquidity") or {}).get("usd")) or 0):
                        best[m] = p
                except (KeyError, TypeError):
                    continue
        need = [m for m in need if m not in best]
    STATS["missing_after_retry"] += len(need)
    return best


def _db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


# Recent (ts, liq) ticks per open position, kept in this process for the 30s drain window.
_LIQ_HIST = {}


def check_once(say=print):
    """Returns (n_open_checked, n_closed, n_bought). Never raises for network trouble."""
    import confirm
    db = _db()
    try:
        confirm.migrate(db)
        confirm.expire_stale(db, say=say)
        opens = db.execute("SELECT * FROM positions WHERE status='open'").fetchall()
        pending = confirm.due(db)
        db.commit()
        if not opens and not pending:
            return 0, 0, 0
        mints = [p["mint"] for p in opens] + [r["mint"] for r in pending]
        # de-dupe, preserve order
        seen, uniq = set(), []
        for m in mints:
            if m not in seen:
                seen.add(m); uniq.append(m)
        by_mint = fetch_fast(uniq)      # network, no DB lock held
        closed, bought, t = 0, 0, now()
        for p in opens:
            pair = by_mint.get(p["mint"])
            price = fnum(pair.get("priceUsd")) if pair else None
            if not price:
                continue                                      # misses are the scan's business
            liq = fnum((pair.get("liquidity") or {}).get("usd"))
            hist = _LIQ_HIST.setdefault(p["id"], [])
            reason = None
            drain = confirm.liq_drain_reason(p["entry_liq"], liq, hist, t)
            chg = (price / p["entry_price"] - 1) * 100
            # TP first so a winner is not cut by a liq wobble; drain before the price stop so a
            # rug is labelled liq_drain even if price has also breached the stop on the same tick.
            if chg >= C["TAKE_PROFIT_PCT"]: reason = f"take_profit({chg:+.0f}%)"
            elif drain: reason = drain
            elif chg <= C["STOP_LOSS_PCT"]: reason = f"stop_loss({chg:+.0f}%)"
            elif liq is not None and liq < C["LIQ_COLLAPSE_USD"]: reason = f"liquidity_collapse(${liq:,.0f})"
            elif (t - p["opened_at"]) / 3600 >= C["MAX_HOLD_HOURS"]: reason = f"max_hold({C['MAX_HOLD_HOURS']:g}h)"
            if liq is not None:
                hist.append((t, liq))
                cutoff = t - float(C.get("LIQ_DRAIN_FAST_SEC", 30)) - 5
                _LIQ_HIST[p["id"]] = [(ts, x) for ts, x in hist if ts >= cutoff]
            if not reason:
                db.execute("UPDATE positions SET last_price=?,last_liq=?,last_priced_at=?,peak_price=MAX(COALESCE(peak_price,0),?),miss_count=0 WHERE id=? AND status='open'",
                           (price, liq, t, price, p["id"]))
                continue
            exit_price, imp = account.exit_fill(price, liq if liq is not None else (p["last_liq"] or p["entry_liq"]), p["qty"])
            pnl = p["qty"] * exit_price - p["size_usd"]
            cur = db.execute("""UPDATE positions SET status='closed',closed_at=?,exit_price=?,exit_reason=?,pnl_usd=?,pnl_pct=?,
                                last_price=?,last_liq=?,last_priced_at=?,exit_impact_pct=? WHERE id=? AND status='open'""",
                             (t, exit_price, reason, pnl, pnl / p["size_usd"] * 100, price, liq, t, imp, p["id"]))
            if cur.rowcount == 1:
                closed += 1
                _LIQ_HIST.pop(p["id"], None)
                say(f"  FAST CLOSE {p['symbol']:<12} entry {p['entry_price']:.3e} exit {exit_price:.3e}  P&L ${pnl:+.2f} ({pnl/p['size_usd']*100:+.0f}%)  {reason}")
        db.commit()
        for row in pending:
            status, _ = confirm.apply_confirm(db, row, by_mint.get(row["mint"]), say)
            if status == "bought":
                bought += 1
        account.check(db, say)          # drawdown review / bust (bust closes positions itself)
        if closed or bought or db.execute("SELECT 1 FROM positions p WHERE status='closed' AND NOT EXISTS (SELECT 1 FROM trade_alerts a WHERE a.position_id=p.id AND a.event='SELL') LIMIT 1").fetchone():
            alerts.notify_if_needed(db)
        return len(opens), closed, bought
    finally:
        db.close()
