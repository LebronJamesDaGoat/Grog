"""Fast exit checker (PAPER TRADING ONLY). Batch-reprices open positions on their STORED PAIR ADDRESS through
DexScreener latest/dex/pairs/solana (<=30 pairs/call, 'pairs' limiter bucket) and applies stop / take-profit /
liquidity-drain / max-hold exits immediately. There is no fallback to another pool of the same mint.
Also re-checks due entry-confirmation candidates (batched with the same DexScreener call, on their stored pair).
Runs inside ci_loop.py on its own SQLite connection; writes are short, conditional (status='open')
and alerts use an atomic claim, so it cannot clash with the discovery scan."""
import sqlite3, time
import alerts, limiter, account, pairprice, poolmig, rescore
from common import DB_PATH, now
from scan import CONFIG as C, fnum

BACKOFF = pairprice.BACKOFF
STATS = pairprice.STATS            # shared counters: calls / retries / fail / missing_after_retry


def fetch_fast_pairs(pairs):
    """Batched pair-address lookup (<=30/call) with short-backoff retries. Returns {pairAddress: pair dict}."""
    return pairprice.fetch_pairs_by_address(pairs)


def _db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


# Recent (ts, liq) ticks per open position, kept in this process for the 30s drain window.
_LIQ_HIST = {}
_PRICED_ONCE = set()     # (position id, pair): log once per process that the position is priced on its stored pair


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
        addrs = [p["pair"] for p in opens if p["pair"]] + [r["pair"] for r in pending if r["pair"]]
        by_pair = fetch_fast_pairs(addrs)      # network, no DB lock held; priced on the stored pair only
        closed, bought, t = 0, 0, now()
        mig_budget = [int(C.get("MIGRATION_MAX_LOOKUPS_PER_TICK", 3))]
        for p in opens:
            pair = pairprice.pair_for(by_pair, p["pair"], p["mint"])
            # Stored pair missing or a bonding curve: has the token graduated to a new pool? (healthy AMM pairs never look elsewhere)
            if poolmig.should_lookup(p, pair, t, mig_budget):
                mig_budget[0] -= 1
                new = poolmig.maybe_migrate(db, p, pair, say, t)
                if new:
                    p = dict(db.execute("SELECT * FROM positions WHERE id=?", (p["id"],)).fetchone())
                    pair = new
                    _LIQ_HIST.pop(p["id"], None)      # liquidity ticks of the old pool are not comparable
            price = fnum(pair.get("priceUsd")) if pair else None
            if not price:
                continue          # stored pair unreadable: no fallback to another pool; the scan counts misses (miss_count)
            liq = fnum((pair.get("liquidity") or {}).get("usd"))
            if (p["id"], p["pair"]) not in _PRICED_ONCE:
                _PRICED_ONCE.add((p["id"], p["pair"]))
                say(f"  PRICED {p['symbol']:<12} on stored pair {p['pair']} ({pair.get('dexId')}) price {price:.4e} "
                    f"liq {('$%.0f' % liq) if liq is not None else 'n/a'} (entry {p['entry_price']:.4e})")
            hist = _LIQ_HIST.setdefault(p["id"], [])
            reason = None
            drain = confirm.liq_drain_reason(p["entry_liq"], liq, hist, t)
            chg = (price / p["entry_price"] - 1) * 100
            # TP first so a winner is not cut by a liq wobble; drain before the price stop so a
            # rug is labelled liq_drain even if price has also breached the stop on the same tick.
            dyn = C.get("RESCORE_ENABLED")
            tp_pct = C.get("RESCORE_FIXED_TP_PCT") if dyn else C["TAKE_PROFIT_PCT"]
            dyn_reason = None
            if dyn:
                try:
                    dyn_reason = rescore.manage(db, p, pair, price, liq, t, say)
                    p = db.execute("SELECT * FROM positions WHERE id=?", (p["id"],)).fetchone()   # qty/stop may have changed
                except Exception as e:
                    say(f"  rescore error {p['symbol']}: {type(e).__name__}: {str(e)[:120]}")
            if tp_pct is not None and chg >= tp_pct: reason = f"take_profit({chg:+.0f}%)"
            elif drain: reason = drain
            elif dyn_reason: reason = dyn_reason
            elif chg <= C["STOP_LOSS_PCT"]: reason = f"stop_loss({chg:+.0f}%)"
            elif liq is not None and liq < C["LIQ_COLLAPSE_USD"]: reason = f"liquidity_collapse(${liq:,.0f})"
            elif (t - p["opened_at"]) / 3600 >= C["MAX_HOLD_HOURS"]: reason = f"max_hold({C['MAX_HOLD_HOURS']:g}h)"
            if liq is not None:
                hist.append((t, liq))
                cutoff = t - float(C.get("LIQ_DRAIN_FAST_SEC", 30)) - 5
                _LIQ_HIST[p["id"]] = [(ts, x) for ts, x in hist if ts >= cutoff]
            if not reason:
                db.execute("UPDATE positions SET last_price=?,last_liq=?,last_priced_at=?,peak_price=MAX(COALESCE(peak_price,0),?),miss_count=0,pair_dex=?,pair_created_ms=? WHERE id=? AND status='open'",
                           (price, liq, t, price, pair.get("dexId"), pair.get("pairCreatedAt"), p["id"]))
                continue
            exit_price, imp = account.exit_fill(price, liq if liq is not None else (p["last_liq"] or p["entry_liq"]), p["qty"])
            pnl = p["qty"] * exit_price + account._pp(p) - p["size_usd"]
            cur = db.execute("""UPDATE positions SET status='closed',closed_at=?,exit_price=?,exit_reason=?,pnl_usd=?,pnl_pct=?,
                                last_price=?,last_liq=?,last_priced_at=?,exit_impact_pct=? WHERE id=? AND status='open'""",
                             (t, exit_price, reason, pnl, pnl / p["size_usd"] * 100, price, liq, t, imp, p["id"]))
            if cur.rowcount == 1:
                closed += 1
                _LIQ_HIST.pop(p["id"], None)
                rescore.forget(p["id"])
                say(f"  FAST CLOSE {p['symbol']:<12} entry {p['entry_price']:.3e} exit {exit_price:.3e}  P&L ${pnl:+.2f} ({pnl/p['size_usd']*100:+.0f}%)  {reason}")
        db.commit()
        for row in pending:
            status, _ = confirm.apply_confirm(db, row, pairprice.pair_for(by_pair, row["pair"], row["mint"]), say)
            if status == "bought":
                bought += 1
        account.check(db, say)          # drawdown review / bust (bust closes positions itself)
        mgmt = 0
        try:
            if db.execute("""SELECT 1 FROM positions p
                             WHERE (COALESCE(p.scaled_out,0)!=0 AND NOT EXISTS (SELECT 1 FROM trade_alerts a WHERE a.position_id=p.id AND a.event='SCALE'))
                                OR (COALESCE(p.added_usd,0)!=0 AND NOT EXISTS (SELECT 1 FROM trade_alerts a WHERE a.position_id=p.id AND a.event='ADD'))
                             LIMIT 1""").fetchone():
                mgmt = 1
        except sqlite3.Error:
            pass
        if closed or bought or mgmt or db.execute("SELECT 1 FROM positions p WHERE status='closed' AND NOT EXISTS (SELECT 1 FROM trade_alerts a WHERE a.position_id=p.id AND a.event='SELL') LIMIT 1").fetchone():
            alerts.notify_if_needed(db)
        return len(opens), closed, bought
    finally:
        db.close()
