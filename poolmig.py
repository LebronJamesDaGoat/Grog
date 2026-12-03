"""Pool-migration handling for open paper positions (PAPER TRADING ONLY).

A position is priced on its stored pair (pairprice.py). A pump.fun / bonding-curve pair that graduates leaves the
stored pair frozen (or missing from DexScreener), while the token trades on a NEW pool. This module follows the
position to that new pool, but only on a genuine migration:

  trigger  : the stored pair is missing from latest/dex/pairs after retries, OR its dexId is a bonding curve
  candidate: same mint as base token, Solana, quote SOL/USDC/USDT, liquidity >= MIGRATION_MIN_LIQ_USD, created AFTER the
             stored pair, and (when the stored pair is a curve) not itself a curve; highest liquidity wins
  never    : a healthy stored AMM pair (e.g. raydium/pumpswap/meteora) is never re-priced off another pool, even a
             bigger one; no lookup is even made. If no candidate exists the existing miss_count dead-coin logic runs.

All pools of a mint come from DexScreener token-pairs/v1/solana/{mint} (tokens/v1 returns only ONE pool per mint, often
the stale curve, so it cannot find the new pool). One call per looked-up mint, rate-limited via the shared 'pairs'
bucket, with a per-position cooldown and a per-tick cap.
"""
import json
import time
import requests
import limiter, pairprice
from common import now

CURVE_DEXES = {"pumpfun", "moonshot", "meteoradbc", "launchlab", "letsbonk", "boop", "bonk", "believe", "heaven"}
OK_QUOTES = {"So11111111111111111111111111111111111111112",
             "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
             "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
_LAST_LOOKUP = {}          # position id -> ts of the last token-pairs lookup (per process)
STATS = {"lookups": 0, "fail": 0, "migrated": 0}


def _cfg():
    from scan import CONFIG
    return CONFIG


def is_curve(dex):
    return bool(dex) and str(dex).lower() in CURVE_DEXES


def _liq(p):
    try:
        return float((p.get("liquidity") or {}).get("usd") or 0)
    except (TypeError, ValueError):
        return 0.0


def _col(p, k):
    try:
        return p[k]
    except (KeyError, IndexError):
        return None


def should_lookup(p, stored_row, t=None, budget=None, c=None):
    """True only when a migration check is warranted: stored pair missing, or a curve pair; and not in cooldown."""
    c = c or _cfg()
    t = t or now()
    if stored_row is not None:
        if not is_curve(stored_row.get("dexId")):
            return False                          # healthy AMM pair: never look elsewhere
    if budget is not None and budget[0] <= 0:
        return False
    if t - _LAST_LOOKUP.get(p["id"], 0) < float(c.get("MIGRATION_COOLDOWN_SEC", 60)):
        return False
    return True


def fetch_token_pools(mint):
    """All DexScreener pools for a mint, or None when the call failed (distinct from an empty list)."""
    limiter.acquire(pairprice.BUCKET)
    STATS["lookups"] += 1
    try:
        r = pairprice._sess.get("https://api.dexscreener.com/token-pairs/v1/solana/" + mint, timeout=(3, 6))
        if r.status_code == 429:
            limiter.backoff_429(r.headers, 0, pairprice.BUCKET)
        if r.status_code != 200:
            STATS["fail"] += 1
            return None
        data = r.json()
    except Exception:
        STATS["fail"] += 1
        return None
    rows = data if isinstance(data, list) else (data or {}).get("pairs") or []
    return [x for x in rows if isinstance(x, dict)]


def pick_new_pool(p, stored_row, rows, c=None):
    """The migration target among `rows`, or None. See module docstring for the rules."""
    c = c or _cfg()
    min_liq = float(c.get("MIGRATION_MIN_LIQ_USD", 1000))
    stored_addr = p["pair"]
    by_addr = {x.get("pairAddress"): x for x in rows}
    srow = stored_row or by_addr.get(stored_addr)
    stored_dex = (srow or {}).get("dexId") or _col(p, "pair_dex")
    stored_created = (srow or {}).get("pairCreatedAt") or _col(p, "pair_created_ms") or int((p["opened_at"] or 0) * 1000)
    stored_curve = is_curve(stored_dex)
    best = None
    for x in rows:
        try:
            if x.get("chainId") != "solana" or x["pairAddress"] == stored_addr:
                continue
            if x["baseToken"]["address"] != p["mint"] or x["quoteToken"]["address"] not in OK_QUOTES:
                continue
            if _liq(x) < min_liq or not x.get("priceUsd"):
                continue
            if not x.get("pairCreatedAt") or x["pairCreatedAt"] <= stored_created:
                continue                              # a genuine migration creates the new pool after the old one
            if stored_curve and is_curve(x.get("dexId")):
                continue                              # curve -> another curve is not a graduation
        except (KeyError, TypeError):
            continue
        if best is None or _liq(x) > _liq(best):
            best = x
    return best


def maybe_migrate(db, p, stored_row, say=print, t=None, fetch=None, c=None):
    """Follow position `p` to its new pool if one genuinely exists. Returns the new pool's DexScreener row, or None
    (nothing changed: the caller keeps its normal handling, including miss_count for a missing pair)."""
    t = t or now()
    _LAST_LOOKUP[p["id"]] = t
    rows = (fetch or fetch_token_pools)(p["mint"])
    if not rows:
        return None
    new = pick_new_pool(p, stored_row, rows, c)
    if not new:
        return None
    old_pair, new_pair = p["pair"], new["pairAddress"]
    new_liq = _liq(new)
    cur = db.execute("""UPDATE positions SET pair=?, pair_dex=?, pair_created_ms=?, miss_count=0, last_price=?, last_liq=?,
                        last_priced_at=?, entry_liq=? WHERE id=? AND pair=? AND status='open'""",
                     (new_pair, new.get("dexId"), new.get("pairCreatedAt"), float(new["priceUsd"]), new_liq, t,
                      new_liq or p["entry_liq"], p["id"], old_pair))
    if cur.rowcount != 1:
        db.commit()
        return None                                   # the other loop already switched (or closed) it
    detail = {"position_id": p["id"], "symbol": p["symbol"], "mint": p["mint"], "old_pair": old_pair, "new_pair": new_pair,
              "old_dex": (stored_row or {}).get("dexId") or _col(p, "pair_dex"), "new_dex": new.get("dexId"),
              "new_liq_usd": new_liq, "new_price": new["priceUsd"], "old_entry_liq": p["entry_liq"],
              "stored_pair_state": "missing" if stored_row is None else "curve_still_listed"}
    equity = 0.0
    try:
        import account
        acct = db.execute("SELECT * FROM accounts WHERE account_id=?", (p["account_id"],)).fetchone()
        equity = account.book(db, acct)["equity"] if acct else 0.0
        ref = (acct["reference_equity"] if acct else None) or 0.0
    except Exception:
        ref = 0.0
    seq = db.execute("SELECT COALESCE(MAX(arm_seq),0)+1 FROM account_events WHERE account_id=? AND event='pool_migration'",
                     (p["account_id"],)).fetchone()[0]
    db.execute("""INSERT INTO account_events(account_id,event,arm_seq,ts,equity,reference_equity,status,detail)
                  VALUES(?,?,?,?,?,?,'logged',?)""", (p["account_id"], "pool_migration", seq, t, equity, ref, json.dumps(detail)))
    db.commit()
    STATS["migrated"] += 1
    say(f"  POOL MIGRATION {p['symbol']} #{p['id']}: {old_pair[:8]}.. ({detail['old_dex']}) -> {new_pair[:8]}.. ({new.get('dexId')}) "
        f"liq ${new_liq:,.0f} price {new['priceUsd']}")
    return new
