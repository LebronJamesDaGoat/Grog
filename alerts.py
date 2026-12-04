"""Paper-trade webhook alerts. The secret is never logged or printed."""
import json, os, sqlite3
import requests
from common import BASE, WEBHOOK_SECRET_PATH, connect, fmt_la, now, redact

def _webhook_url():
    u = os.environ.get("DESK_WEBHOOK_URL", "").strip()
    if u:
        return u
    try:
        return open(os.path.join(BASE, ".webhook_url")).read().strip()
    except OSError:
        return ""


def load_secret():
    if os.path.isfile(WEBHOOK_SECRET_PATH):
        try:
            return open(WEBHOOK_SECRET_PATH).read().strip()
        except OSError:
            return ""
    return os.environ.get("ROUTINE_WEBHOOK_SECRET_F22EAA26F0AE") or ""


def dexscreener(pair):
    return f"https://dexscreener.com/solana/{pair}" if pair else ""


def book(db):
    """Open-position count and the ACTIVE account's P&L (equity - start; open marked with modeled exit fills)."""
    import account
    b = account.book(db)
    if not b:
        return 0, 0.0
    return b["n_open"], round(b["equity"] - b["start"], 2)


def _action_row(db, position_id, action):
    if db is None:
        return None
    try:
        return db.execute("SELECT * FROM position_actions WHERE position_id=? AND action=? ORDER BY id DESC LIMIT 1",
                          (position_id, action)).fetchone()
    except sqlite3.Error:
        return None


def trade_payload(row, action, db=None):
    if action in ("SCALE", "ADD"):          # rescore partial sell / pyramid add (only when RESCORE_ENABLED)
        a = _action_row(db, row["id"], action)
        return {
            "action": "SELL_PARTIAL" if action == "SCALE" else "ADD",
            "symbol": row["symbol"],
            "mint": row["mint"],
            "price": a["price"] if a else None,
            "size_usd": a["usd"] if a else None,
            "score": round(a["score"], 1) if a and a["score"] is not None else None,
            "exit_reason": (a["note"] if a else None),
            "pnl_pct": None,
            "pnl_usd": None,
            "dexscreener_url": dexscreener(row["pair"]),
            "time_pt": fmt_la(a["ts"]) if a else None,
        }
    if action == "BUY":
        return {
            "action": "BUY",
            "symbol": row["symbol"],
            "mint": row["mint"],
            "price": row["entry_price"],
            "size_usd": row["size_usd"],
            "score": row["score"],
            "exit_reason": None,
            "pnl_pct": None,
            "pnl_usd": None,
            "dexscreener_url": dexscreener(row["pair"]),
            "time_pt": fmt_la(row["opened_at"]),
        }
    return {
        "action": "SELL",
        "symbol": row["symbol"],
        "mint": row["mint"],
        "price": row["exit_price"],
        "size_usd": row["size_usd"],
        "score": row["score"],
        "exit_reason": row["exit_reason"],
        "pnl_pct": row["pnl_pct"],
        "pnl_usd": row["pnl_usd"],
        "dexscreener_url": dexscreener(row["pair"]),
        "time_pt": fmt_la(row["closed_at"]),
    }


def pending_events(db):
    """Unalerted BUY (any open or historically opened) and SELL (closed) events, excluding already-recorded ones."""
    pending = []
    for row in db.execute("SELECT * FROM positions ORDER BY id"):
        seen = {r["event"]: ("failed" if r["status"] == "sending" and (now() - (r["alerted_at"] or 0)) > 120 else r["status"]) for r in
                db.execute("SELECT event, status, alerted_at FROM trade_alerts WHERE position_id=?", (row["id"],))}
        if "BUY" not in seen or seen.get("BUY") == "failed":
            pending.append((row["id"], "BUY", row))
        for ev, flag in (("SCALE", "scaled_out"), ("ADD", "added_usd")):
            try:
                on = row[flag]
            except (KeyError, IndexError):
                on = None
            if on and (ev not in seen or seen.get(ev) == "failed"):
                pending.append((row["id"], ev, row))
        if row["status"] == "closed" and ("SELL" not in seen or seen.get("SELL") == "failed"):
            pending.append((row["id"], "SELL", row))
    return pending


def mark(db, position_id, event, status, http_status=None):
    db.execute("""INSERT INTO trade_alerts(position_id, event, alerted_at, status, http_status)
                  VALUES(?,?,?,?,?)
                  ON CONFLICT(position_id, event) DO UPDATE SET
                    alerted_at=excluded.alerted_at, status=excluded.status, http_status=excluded.http_status""",
               (position_id, event, now(), status, http_status))
    db.commit()


def post_batch(trades, open_positions, total_practice_pnl_usd):
    """POST one JSON batch. Returns HTTP status (or 0 on network error). Never logs the secret."""
    secret = load_secret()
    url = _webhook_url()
    if not secret or not url:
        print("  alerts: no webhook secret on disk or in env; skipping post")
        return 0
    body = {
        "trades": trades,
        "open_positions": open_positions,
        "total_practice_pnl_usd": total_practice_pnl_usd,   # P&L of the ACTIVE account since its $1,000 start
    }
    try:
        import account
        from common import connect as _c
        _db = _c(); b = account.book(_db); _db.close()
        if b:
            body.update({"account_id": b["account_id"], "account_equity_usd": round(b["equity"], 2),
                         "account_start_usd": b["start"], "account_status": b["status"]})
    except Exception:
        pass
    try:
        r = requests.post(
            url,
            headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json",
                     "User-Agent": "practice-desk/1.0 (paper trading alerts)"},
            data=json.dumps(body, default=str),
            timeout=20,
        )
        return r.status_code
    except Exception as e:
        print("  alerts: post failed:", redact(e))
        return 0


def claim(db, position_id, event):
    """Atomically claim an event for posting. True only for one caller (others see sending/sent)."""
    t = now()
    cur = db.execute("""INSERT INTO trade_alerts(position_id, event, alerted_at, status, http_status)
                        VALUES(?,?,?,'sending',NULL)
                        ON CONFLICT(position_id, event) DO UPDATE SET status='sending', alerted_at=excluded.alerted_at
                        WHERE trade_alerts.status='failed' OR (trade_alerts.status='sending' AND trade_alerts.alerted_at < ?)""",
                     (position_id, event, t, t - 120))
    db.commit()
    return cur.rowcount == 1


def notify_if_needed(db, quiet=False):
    """If any unalerted opens/closes exist, POST one batch and record results. Retries prior failures."""
    pending = [e for e in pending_events(db) if claim(db, e[0], e[1])]
    if not pending:
        if not quiet:
            print("  alerts: nothing to send")
        return None
    n_open, total = book(db)
    trades = [trade_payload(row, action, db) for _, action, row in pending]
    status = post_batch(trades, n_open, total)
    ok = 200 <= status < 300
    for pid, event, _ in pending:
        mark(db, pid, event, "sent" if ok else "failed", status or None)
    if not quiet:
        print(f"  alerts: posted {len(trades)} trade(s), HTTP {status}" + (" (secret not logged)" if ok else ""))
    return status


def suppress_historical(db, keep=None):
    """Mark pre-existing trades as skipped so the first live scan does not dump history. `keep` is a set of (position_id, event) left pending."""
    keep = keep or set()
    for row in db.execute("SELECT * FROM positions"):
        events = ["BUY"] + (["SELL"] if row["status"] == "closed" else [])
        for ev in events:
            if (row["id"], ev) in keep:
                continue
            exists = db.execute("SELECT 1 FROM trade_alerts WHERE position_id=? AND event=?", (row["id"], ev)).fetchone()
            if not exists:
                mark(db, row["id"], ev, "skipped_historical", None)
