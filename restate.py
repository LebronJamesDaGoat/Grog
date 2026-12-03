"""One-time, idempotent restatements of account #2 positions that were booked on a WRONG POOL quote (PAPER ONLY).

Cause: positions were priced by mint through DexScreener tokens/v1, which can return a stale/frozen bonding-curve pool
instead of the pool the desk actually bought (see pairprice.py). Applied from account.migrate() on the Actions run
(the canonical desk.db lives on the `data` branch). Each item runs once: it writes an account_events row
(event='restatement', arm_seq=position id) and is skipped forever after. Items whose guard does not match
(position missing / different pair / already corrected / not open) are logged as skipped, never forced. Account #1 is never touched.
"""
import json
from common import now

# Corrections approved by Alex (Dec 3, 2026 12:01 PM PT, "do everything you recommend").
ITEMS = [
    # EPEP was booked at the stale pump.fun pool's price at the 6h max-hold; held pumpswap pool traded ~1.83e-06.
    {"kind": "exit", "account_id": 2, "position_id": 41, "pair": "BFTCJP7YGt1t2TtmGyz29PiS32fHFFwSXDAy8RLsJLc",
     "old_exit_price": 2.629179e-05, "new_exit_price": 1.825794e-06,
     "source": "held pumpswap pool BFTCJP7Y... price at the close; booked fill was the stale pump.fun pool"},
    # QRAFT / CAT were bought on the stale bonding-curve quote; entry spot re-based to the held pool's price at opened_at
    # (GeckoTerminal pool trades: last trade at/before opened_at; QRAFT cross-checked with the 1m OHLCV close).
    {"kind": "rebase", "account_id": 2, "position_id": 63, "pair": "GQmPqEuPN9ae6xZuL2z2nxLZ1MUrhXabK59uUb1UMRNV",
     "old_entry_price": 2.8673244117222898e-05, "new_spot": 1.6687e-05,
     "source": "GeckoTerminal pool trades: last trade before opened_at 1796326974 = 1.6687e-05 (1m OHLCV close 11:42 = 1.6687e-05)"},
    {"kind": "rebase", "account_id": 2, "position_id": 64, "pair": "5vQ3aKo42dwPPadXqwd2PTj3NY3ZxJT7AtfDKXEhXoAB",
     "old_entry_price": 2.9710313110291694e-05, "new_spot": 4.7877e-05,
     "source": "GeckoTerminal pool trades: last trade at/before opened_at 1796327690 = 4.7877e-05 (trades in the same second 4.79e-05 to 4.82e-05)"},
]


def _rel_close(a, b, tol=1e-6):
    return a is not None and b and abs(a - b) <= tol * abs(b)


def _log(db, aid, pid, status, detail):
    import account
    b = account.book(db, db.execute("SELECT * FROM accounts WHERE account_id=?", (aid,)).fetchone())
    db.execute("""INSERT OR IGNORE INTO account_events(account_id,event,arm_seq,ts,equity,reference_equity,status,detail)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (aid, "restatement", pid, now(), b["equity"], b["reference_equity"], status, json.dumps(detail)))


def apply(db, say=print, items=None):
    """Apply each pending restatement once. Returns the list of (position_id, outcome)."""
    import account
    out = []
    for it in (ITEMS if items is None else items):
        aid, pid = it["account_id"], it["position_id"]
        if aid == 1:
            continue
        if db.execute("SELECT 1 FROM account_events WHERE account_id=? AND event='restatement' AND arm_seq=?", (aid, pid)).fetchone():
            continue
        if not db.execute("SELECT 1 FROM accounts WHERE account_id=?", (aid,)).fetchone():
            continue
        p = db.execute("SELECT * FROM positions WHERE id=? AND account_id=?", (pid, aid)).fetchone()
        if not p:
            continue            # not in this database (fresh DB / tests): nothing to restate, retry never needed
        if p["pair"] != it["pair"]:
            _log(db, aid, pid, "skipped", {"kind": it["kind"], "why": "pair_mismatch", "pair": p["pair"]})
            db.commit(); out.append((pid, "skipped:pair_mismatch")); continue
        if it["kind"] == "exit":
            if p["status"] != "closed" or not _rel_close(p["exit_price"], it["old_exit_price"]):
                _log(db, aid, pid, "skipped", {"kind": "exit", "why": "guard_not_matched", "status": p["status"],
                                               "exit_price": p["exit_price"]})
                db.commit(); out.append((pid, "skipped:guard")); continue
            new_exit = it["new_exit_price"]
            new_pnl = p["qty"] * new_exit - p["size_usd"]
            adj = new_pnl - p["pnl_usd"]
            db.execute("""UPDATE positions SET exit_price=?, pnl_usd=?, pnl_pct=?, exit_reason=exit_reason||' [restated: wrong-pool exit]'
                          WHERE id=? AND status='closed'""", (new_exit, new_pnl, new_pnl / p["size_usd"] * 100, pid))
            _log(db, aid, pid, "applied", {"kind": "exit", "symbol": p["symbol"], "old_exit_price": p["exit_price"],
                                           "new_exit_price": new_exit, "old_pnl_usd": p["pnl_usd"], "new_pnl_usd": new_pnl,
                                           "adjustment_usd": adj, "source": it["source"]})
            db.commit()
            say(f"  RESTATEMENT {p['symbol']} #{pid}: exit {p['exit_price']:.4e} -> {new_exit:.4e}, pnl {p['pnl_usd']:+.2f} -> {new_pnl:+.2f} (adjustment {adj:+.2f})")
            out.append((pid, "applied")); continue
        # rebase an open position's entry to the held pool's price at entry
        if p["status"] != "open" or not _rel_close(p["entry_price"], it["old_entry_price"]):
            _log(db, aid, pid, "skipped", {"kind": "rebase", "why": "guard_not_matched", "status": p["status"],
                                           "entry_price": p["entry_price"]})
            db.commit(); out.append((pid, "skipped:guard")); continue
        new_entry, imp = account.entry_fill(it["new_spot"], p["entry_liq"], p["size_usd"])
        new_qty = p["size_usd"] / new_entry
        db.execute("""UPDATE positions SET entry_price=?, qty=?, entry_spot_price=?, entry_impact_pct=?, peak_price=?, miss_count=0
                      WHERE id=? AND status='open'""", (new_entry, new_qty, it["new_spot"], imp, it["new_spot"], pid))
        _log(db, aid, pid, "applied", {"kind": "rebase", "symbol": p["symbol"], "old_entry_price": p["entry_price"],
                                       "new_entry_price": new_entry, "old_qty": p["qty"], "new_qty": new_qty,
                                       "old_entry_spot": p["entry_spot_price"], "new_entry_spot": it["new_spot"],
                                       "size_usd": p["size_usd"], "source": it["source"]})
        db.commit()
        say(f"  RESTATEMENT {p['symbol']} #{pid}: entry {p['entry_price']:.4e} -> {new_entry:.4e} (held-pool spot {it['new_spot']:.4e}), qty {p['qty']:.0f} -> {new_qty:.0f}")
        out.append((pid, "applied"))
    return out
