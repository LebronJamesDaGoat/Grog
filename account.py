"""Paper account model, position sizing, fill model, drawdown/bust triggers and resets (PAPER TRADING ONLY).

Equity = start_balance + realized P&L + unrealized P&L (open positions marked at last price with a modeled exit fill)
Cash   = equity - open cost basis
Nothing here touches a wallet or real money. Webhook secrets are read from env and never logged.
"""
import json, os, time
import requests
from common import now, fmt_la, redact

REVIEW_URL_DEFAULT = "https://api2.cursor.sh/automations/webhook/2e1e8f51-e174-5918-86d6-f09aee01b89e"

ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  account_id INTEGER PRIMARY KEY, start_balance REAL NOT NULL, started_at INTEGER, ended_at INTEGER,
  end_equity REAL, status TEXT NOT NULL DEFAULT 'active', reference_equity REAL,
  review_armed INTEGER NOT NULL DEFAULT 1, arm_seq INTEGER NOT NULL DEFAULT 1, note TEXT,
  size_mode TEXT NOT NULL DEFAULT 'full', size_mode_seq INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS account_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL, event TEXT NOT NULL, arm_seq INTEGER NOT NULL,
  ts INTEGER, equity REAL, reference_equity REAL, status TEXT, http_status INTEGER, sent_at INTEGER,
  detail TEXT,
  UNIQUE(account_id, event, arm_seq));
CREATE TABLE IF NOT EXISTS control_requests(
  request_id TEXT PRIMARY KEY, kind TEXT, received_at INTEGER, processed_at INTEGER, result TEXT);
"""
POS_NEW_COLS = [("account_id", "INTEGER"), ("entry_eval_price", "REAL"), ("entry_spot_price", "REAL"),
                ("price_fetched_at", "INTEGER"), ("entry_impact_pct", "REAL"), ("exit_impact_pct", "REAL"),
                ("entry_risk_pct", "REAL"), ("pair_dex", "TEXT"), ("pair_created_ms", "INTEGER")]
ACCT_NEW_COLS = [("size_mode", "TEXT NOT NULL DEFAULT 'full'"),
                 ("size_mode_seq", "INTEGER NOT NULL DEFAULT 0")]
EVENT_NEW_COLS = [("detail", "TEXT")]


def C():
    from scan import CONFIG
    return CONFIG


def _col(p, k, default=None):
    try:
        v = p[k]
    except (KeyError, IndexError):
        return default
    return default if v is None else v


def _pp(p):
    """Proceeds already banked by rescore scale-outs on this position (0 when rescore never touched it)."""
    try:
        return p["partial_proceeds_usd"] or 0.0
    except (KeyError, IndexError):
        return 0.0


# ---------------------------------------------------------------- schema / migration
def migrate(db):
    import confirm, rescore
    db.executescript(ACCOUNT_SCHEMA)
    confirm.migrate(db)
    rescore.migrate(db)
    have = {r[1] for r in db.execute("PRAGMA table_info(positions)")}
    for col, typ in POS_NEW_COLS:
        if col not in have:
            db.execute(f"ALTER TABLE positions ADD COLUMN {col} {typ}")
    have = {r[1] for r in db.execute("PRAGMA table_info(evaluations)")}
    if "price_fetched_at" not in have:
        db.execute("ALTER TABLE evaluations ADD COLUMN price_fetched_at INTEGER")
    have = {r[1] for r in db.execute("PRAGMA table_info(accounts)")}
    for col, typ in ACCT_NEW_COLS:
        if col not in have:
            db.execute(f"ALTER TABLE accounts ADD COLUMN {col} {typ}")
    db.execute("UPDATE accounts SET size_mode='full' WHERE size_mode IS NULL OR size_mode=''")
    db.execute("UPDATE accounts SET size_mode_seq=0 WHERE size_mode_seq IS NULL")
    have = {r[1] for r in db.execute("PRAGMA table_info(account_events)")}
    for col, typ in EVENT_NEW_COLS:
        if col not in have:
            db.execute(f"ALTER TABLE account_events ADD COLUMN {col} {typ}")
    if db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0:
        first = db.execute("SELECT MIN(opened_at) FROM positions").fetchone()[0] or now()
        # Account #1 predates the account model; it was already far below 50% when the model shipped,
        # so its review trigger starts disarmed (the post-mortem already ran) and it waits for the reset command.
        db.execute("""INSERT INTO accounts(account_id,start_balance,started_at,status,reference_equity,review_armed,note)
                      VALUES(1,1000,?,'active',1000,0,'legacy: $1,000 flat positions before the account model')""", (first,))
    db.execute("UPDATE positions SET account_id=(SELECT MIN(account_id) FROM accounts) WHERE account_id IS NULL")
    db.commit()
    try:                       # one-time, idempotent wrong-pool restatements (account #2 only; see restate.py)
        import restate
        restate.apply(db)
    except Exception as e:
        print(f"  restate skipped: {type(e).__name__}: {str(e)[:200]}")


def active(db):
    return db.execute("SELECT * FROM accounts WHERE status='active' ORDER BY account_id DESC LIMIT 1").fetchone()


def latest(db):
    return db.execute("SELECT * FROM accounts ORDER BY account_id DESC LIMIT 1").fetchone()


# ---------------------------------------------------------------- fill model
def entry_fill(spot, liq_usd, size_usd):
    """Constant-product buy: average price = spot * (1 + S/R) where R = quote reserve ~ liq/2; plus fee/spread.
    Falls back to the flat haircut when liquidity is unknown. Returns (fill_price, impact_pct)."""
    c = C()
    fee = c["FEE_PCT"] / 100
    if c.get("FILL_MODEL") == "cpmm" and liq_usd and liq_usd > 0:
        r = liq_usd / 2.0
        impact = size_usd / r
        return spot * (1 + impact) * (1 + fee), impact * 100
    return spot * (1 + c["SLIPPAGE_PCT"] / 100), c["SLIPPAGE_PCT"]


def exit_fill(spot, liq_usd, qty):
    """Constant-product sell of qty tokens worth V = qty*spot: proceeds = R*V/(R+V), less fee/spread."""
    c = C()
    fee = c["FEE_PCT"] / 100
    if not spot:
        return 0.0, 0.0
    if c.get("FILL_MODEL") == "cpmm" and liq_usd and liq_usd > 0:
        r = liq_usd / 2.0
        v = qty * spot
        eff = spot * r / (r + v)
        return eff * (1 - fee), (1 - r / (r + v)) * 100
    return spot * (1 - c["SLIPPAGE_PCT"] / 100), c["SLIPPAGE_PCT"]


# ---------------------------------------------------------------- equity / sizing
def book(db, acct=None):
    """dict(account_id, start, realized, unrealized, equity, open_cost, cash, n_open)."""
    acct = acct or active(db) or latest(db)
    if not acct:
        return None
    aid = acct["account_id"]
    realized = db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE status='closed' AND account_id=?", (aid,)).fetchone()[0]
    opens = db.execute("SELECT * FROM positions WHERE status='open' AND account_id=?", (aid,)).fetchall()
    unreal, cost = 0.0, 0.0
    for p in opens:
        last = p["last_price"] or p["entry_price"]
        px, _ = exit_fill(last, p["last_liq"] or p["entry_liq"], p["qty"])
        unreal += p["qty"] * px + (_pp(p)) - p["size_usd"]
        cost += p["size_usd"]
    eq = acct["start_balance"] + realized + unreal
    return {"account_id": aid, "status": acct["status"], "start": acct["start_balance"], "realized": realized,
            "unrealized": unreal, "equity": eq, "open_cost": cost, "cash": eq - cost, "n_open": len(opens),
            "reference_equity": acct["reference_equity"] or acct["start_balance"], "armed": acct["review_armed"]}


def _acct_field(acct, key, default=None):
    try:
        v = acct[key]
    except (KeyError, IndexError):
        return default
    return default if v is None else v


def refresh_size_mode(db, acct=None, b=None, say=print):
    """Hysteresis on aggregate unrealized P&L (latest marked prices, modeled exit fills).

    Enter 4.5% (stepdown) when unrealized <= SIZE_STEPDOWN_ENTER_UNREAL_PCT of current equity.
    Leave stepdown only once unrealized recovers above SIZE_STEPDOWN_EXIT_UNREAL_PCT of equity.
    Persists accounts.size_mode so the mode survives job restarts. Mode changes are written
    to account_events with status='logged' (not posted to the review webhook).
    Returns (mode, risk_pct, book).
    """
    c = C()
    acct = acct or active(db)
    if not acct:
        return "full", c["RISK_PCT_OF_EQUITY"], b
    b = b or book(db, acct)
    eq = b["equity"]
    unreal = b["unrealized"]
    unreal_pct = (unreal / eq * 100.0) if eq else 0.0
    b["unreal_pct_of_equity"] = unreal_pct
    mode = _acct_field(acct, "size_mode", "full") or "full"
    enter = c["SIZE_STEPDOWN_ENTER_UNREAL_PCT"]
    leave = c["SIZE_STEPDOWN_EXIT_UNREAL_PCT"]
    new_mode = mode
    if mode != "stepdown" and unreal_pct <= enter:
        new_mode = "stepdown"
    elif mode == "stepdown" and unreal_pct > leave:
        new_mode = "full"
    if new_mode != mode:
        seq = int(_acct_field(acct, "size_mode_seq", 0) or 0) + 1
        db.execute("UPDATE accounts SET size_mode=?, size_mode_seq=? WHERE account_id=?",
                   (new_mode, seq, acct["account_id"]))
        ev = "size_mode_stepdown" if new_mode == "stepdown" else "size_mode_full"
        risk = c["SIZE_STEPDOWN_PCT"] if new_mode == "stepdown" else c["RISK_PCT_OF_EQUITY"]
        detail = json.dumps({"from": mode, "to": new_mode, "risk_pct": risk,
                             "unrealized": round(unreal, 4), "unreal_pct_of_equity": round(unreal_pct, 4),
                             "open_cost": round(b["open_cost"], 4), "n_open": b["n_open"]})
        db.execute("""INSERT INTO account_events(account_id,event,arm_seq,ts,equity,reference_equity,status,detail)
                      VALUES(?,?,?,?,?,?,'logged',?)""",
                   (acct["account_id"], ev, seq, now(), eq, b.get("reference_equity") or acct["reference_equity"], detail))
        db.commit()
        say(f"  SIZE MODE account #{acct['account_id']}: {mode} -> {new_mode} "
            f"(unrealized ${unreal:+.2f} = {unreal_pct:+.2f}% of equity ${eq:.2f}; new buys {risk:g}%)")
        mode = new_mode
    risk_pct = c["SIZE_STEPDOWN_PCT"] if mode == "stepdown" else c["RISK_PCT_OF_EQUITY"]
    b["size_mode"] = mode
    b["risk_pct"] = risk_pct
    return mode, risk_pct, b


def size_for(db, say=print):
    """Next position size in USD and the reason when it is 0.

    Applies the unrealized-P&L step-down (6% -> 4.5%) before sizing. The book dict
    includes size_mode, risk_pct, and unreal_pct_of_equity so the buy log can
    print the size % used.
    """
    c = C()
    acct = active(db)
    if not acct:
        return 0.0, "no_active_account(awaiting reset)", None
    b = book(db, acct)
    if b["equity"] <= 0:
        return 0.0, "equity<=0", b
    mode, risk_pct, b = refresh_size_mode(db, acct, b, say)
    size = b["equity"] * risk_pct / 100
    room = b["equity"] * c["MAX_OPEN_EXPOSURE_PCT"] / 100 - b["open_cost"]
    size = min(size, room, b["cash"])
    if size < c["MIN_POSITION_USD"]:
        why = "exposure_cap" if room < c["MIN_POSITION_USD"] else ("cash" if b["cash"] < c["MIN_POSITION_USD"] else "min_size")
        return 0.0, f"sizing_blocked({why})", b
    return round(size, 2), None, b


# ---------------------------------------------------------------- closing positions (bust / reset)
def close_all(db, aid, reason, say=print):
    """Close every open position of the account at a fresh price (fallback: last price) with modeled fills."""
    opens = db.execute("SELECT * FROM positions WHERE status='open' AND account_id=?", (aid,)).fetchall()
    if not opens:
        return 0
    fresh = {}
    try:
        import fast_exit
        fresh = fast_exit.fetch_fast_pairs([p["pair"] for p in opens if p["pair"]])   # stored pair only
    except Exception as e:
        say(f"  close_all: fresh price fetch failed ({type(e).__name__}); using last prices")
    from scan import fnum
    n, t = 0, now()
    for p in opens:
        import pairprice
        pair = pairprice.pair_for(fresh, p["pair"], p["mint"])
        price = fnum(pair.get("priceUsd")) if pair else None
        liq = fnum((pair.get("liquidity") or {}).get("usd")) if pair else None
        src = "fresh"
        if not price:
            price, liq, src = (p["last_price"] or p["entry_price"]), (p["last_liq"] or p["entry_liq"]), "last"
        px, imp = exit_fill(price, liq, p["qty"])
        pnl = p["qty"] * px + _pp(p) - p["size_usd"]
        cur = db.execute("""UPDATE positions SET status='closed',closed_at=?,exit_price=?,exit_reason=?,pnl_usd=?,pnl_pct=?,
                            last_price=?,last_liq=?,last_priced_at=?,exit_impact_pct=? WHERE id=? AND status='open'""",
                         (t, px, f"{reason}({src} price)", pnl, pnl / p["size_usd"] * 100, price, liq, t, imp, p["id"]))
        if cur.rowcount == 1:
            n += 1
            say(f"  {reason.upper()} CLOSE {p['symbol']:<12} exit {px:.3e} P&L ${pnl:+.2f} ({src} price)")
    db.commit()
    return n


# ---------------------------------------------------------------- events / webhook
def _post(event_row, say=print):
    secret = os.environ.get("REVIEW_WEBHOOK_SECRET", "").strip()
    url = os.environ.get("REVIEW_WEBHOOK_URL", "").strip() or REVIEW_URL_DEFAULT
    if not secret:
        return 0, "no_secret"
    body = {"event": event_row["event"], "account_id": event_row["account_id"], "equity": round(event_row["equity"], 2),
            "reference_equity": round(event_row["reference_equity"], 2), "ts": event_row["ts"],
            "ts_pt": fmt_la(event_row["ts"], "%b %d %I:%M:%S %p"), "paper_trading_only": True}
    if os.environ.get("DESK_DRY_RUN_WEBHOOK") == "1":
        say(f"  DRY RUN webhook {json.dumps(body)}")
        return 299, "dry_run"
    try:
        r = requests.post(url, headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json",
                                        "User-Agent": "practice-desk/1.0 (paper account events)"},
                          data=json.dumps(body), timeout=20)
        return r.status_code, ("sent" if 200 <= r.status_code < 300 else "failed")
    except Exception as e:
        say("  account event post failed: " + redact(type(e).__name__))
        return 0, "failed"


def record_event(db, aid, event, arm_seq, equity, ref):
    """Insert once per (account, event, arm cycle). True if newly recorded."""
    cur = db.execute("""INSERT OR IGNORE INTO account_events(account_id,event,arm_seq,ts,equity,reference_equity,status)
                        VALUES(?,?,?,?,?,?,'pending')""", (aid, event, arm_seq, now(), equity, ref))
    db.commit()
    return cur.rowcount == 1


def flush_events(db, say=print):
    """Send pending/failed/no_secret events (dedupe: each row is sent until one 2xx)."""
    # an event that could not be sent for 6h (e.g. no secret configured) is stale: keep it in the DB, stop retrying
    db.execute("UPDATE account_events SET status='expired_unsent' WHERE status IN ('pending','failed','no_secret') AND ts < ?", (now() - 6 * 3600,))
    db.commit()
    rows = db.execute("""SELECT * FROM account_events WHERE status IN ('pending','failed','no_secret')
                         AND event IN ('drawdown_review','account_bust') ORDER BY id""").fetchall()
    for r in rows:
        if r["status"] == "no_secret" and not os.environ.get("REVIEW_WEBHOOK_SECRET", "").strip():
            continue                                   # nothing changed; do not re-log every 10s
        code, st = _post(r, say)
        db.execute("UPDATE account_events SET status=?,http_status=?,sent_at=? WHERE id=?", (st, code or None, now(), r["id"]))
        db.commit()
        say(f"  ACCOUNT EVENT {r['event']} account #{r['account_id']} equity ${r['equity']:.2f} -> {st} (HTTP {code}; secret not logged)")


def check(db, say=print):
    """Run after every scan and every fast exit check. Fires drawdown_review once per arm cycle; busts at equity<=0."""
    c = C()
    acct = active(db)
    if not acct:
        flush_events(db, say)
        return None
    b = book(db, acct)
    _, _, b = refresh_size_mode(db, acct, b, say)
    aid, ref = acct["account_id"], (acct["reference_equity"] or acct["start_balance"])
    if b["equity"] <= 0 or b["cash"] < c["MIN_POSITION_USD"]:
        say(f"  ACCOUNT BUST #{aid}: equity ${b['equity']:.2f}, cash ${b['cash']:.2f}; closing open positions, no new buys until reset")
        close_all(db, aid, "account_bust", say)
        b = book(db, acct)
        db.execute("UPDATE accounts SET status='busted',ended_at=?,end_equity=?,review_armed=0 WHERE account_id=? AND status='active'",
                   (now(), b["equity"], aid))
        db.commit()
        record_event(db, aid, "account_bust", acct["arm_seq"], b["equity"], ref)
    elif acct["review_armed"] and b["equity"] <= c["DRAWDOWN_REVIEW_FRACTION"] * ref:
        say(f"  DRAWDOWN REVIEW #{aid}: equity ${b['equity']:.2f} <= {c['DRAWDOWN_REVIEW_FRACTION']:.0%} of ${ref:.2f}; firing once, trading continues")
        db.execute("UPDATE accounts SET review_armed=0 WHERE account_id=?", (aid,))
        db.commit()
        record_event(db, aid, "drawdown_review", acct["arm_seq"], b["equity"], ref)
    flush_events(db, say)
    return b


def rearm(db, new_reference=None):
    """Alex approved review changes: re-arm the drawdown trigger against a new reference (default: current equity)."""
    acct = active(db)
    if not acct:
        return None
    ref = new_reference if new_reference is not None else book(db, acct)["equity"]
    db.execute("UPDATE accounts SET reference_equity=?,review_armed=1,arm_seq=arm_seq+1 WHERE account_id=?", (ref, acct["account_id"]))
    db.commit()
    return ref


def reset(db, request_id, say=print, start_balance=1000.0):
    """Archive the active/busted account (closing its open positions at current prices) and start the next one at $1,000, armed."""
    if db.execute("SELECT 1 FROM control_requests WHERE request_id=? AND processed_at IS NOT NULL", (request_id,)).fetchone():
        return None
    db.execute("INSERT OR IGNORE INTO control_requests(request_id,kind,received_at) VALUES(?, 'reset', ?)", (request_id, now()))
    cur = latest(db)
    old = None
    if cur and cur["status"] in ("active", "busted"):
        aid = cur["account_id"]
        n = close_all(db, aid, "account_reset", say)
        # the archive closes are bookkeeping, not trades: keep them out of the trade-alert feed
        for r in db.execute("SELECT id FROM positions WHERE account_id=? AND exit_reason LIKE 'account_reset%'", (aid,)).fetchall():
            db.execute("""INSERT INTO trade_alerts(position_id,event,alerted_at,status) VALUES(?, 'SELL', ?, 'skipped_reset')
                          ON CONFLICT(position_id,event) DO NOTHING""", (r["id"], now()))
        b = book(db, cur)
        status = "busted" if cur["status"] == "busted" else "archived"
        db.execute("UPDATE accounts SET status=?, ended_at=COALESCE(ended_at, ?), end_equity=? WHERE account_id=?",
                   (status, now(), b["equity"], aid))
        old = {"account_id": aid, "end_equity": round(b["equity"], 2), "closed_on_reset": n, "status": status}
    new_id = (cur["account_id"] + 1) if cur else 1
    db.execute("""INSERT INTO accounts(account_id,start_balance,started_at,status,reference_equity,review_armed,arm_seq,note)
                  VALUES(?,?,?,'active',?,1,1,?)""", (new_id, start_balance, now(), start_balance, f"reset by {request_id}"))
    result = {"archived": old, "new_account": new_id, "start_balance": start_balance}
    db.execute("UPDATE control_requests SET processed_at=?, result=? WHERE request_id=?", (now(), json.dumps(result), request_id))
    db.commit()
    say(f"  RESET {request_id}: {json.dumps(result)}")
    return result
