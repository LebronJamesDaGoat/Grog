"""Pair-specific DexScreener pricing (PAPER TRADING ONLY).

A position (or pending entry) is priced on the exact pool it was bought on: the stored pair address,
read from https://api.dexscreener.com/latest/dex/pairs/solana/{a,b,...} (<=30 pairs per call).
There is NO fallback to another pool for the same mint: a pair missing from the response is a miss.
(Pricing by mint via tokens/v1 returned a stale, frozen bonding-curve pool for some tokens, which is why
EPEP never stopped out and QRAFT/CAT were bought on a wrong-pool quote.)
"""
import time
import requests
import limiter

UA = {"User-Agent": "practice-desk/1.0 (paper trading research; no keys)", "Accept": "application/json"}
BUCKET = "api.dexscreener.com#pairs"
URL = "https://api.dexscreener.com/latest/dex/pairs/solana/"
BATCH = 30
BACKOFF = (0.4, 0.8, 1.6)          # short retry delays; every attempt still takes a pairs-bucket token (240/min)
STATS = {"calls": 0, "retries": 0, "fail": 0, "missing_after_retry": 0}
_sess = requests.Session()
_sess.headers.update(UA)


def fetch_pairs_by_address(pairs, retries=True):
    """Return {pairAddress: pair dict} for the stored pair addresses (batched, <=30 per call).
    Failed calls and addresses missing from a response are retried with short backoff; whatever is still
    missing is simply absent from the result (callers treat that as a miss, never as 'use another pool')."""
    out, need = {}, []
    for a in pairs:
        if a and a not in need:
            need.append(a)
    for attempt in range(len(BACKOFF) + 1 if retries else 1):
        if not need:
            break
        if attempt:
            STATS["retries"] += 1
            time.sleep(BACKOFF[attempt - 1])
        for i in range(0, len(need), BATCH):
            chunk = need[i:i + BATCH]
            limiter.acquire(BUCKET)
            STATS["calls"] += 1
            try:
                r = _sess.get(URL + ",".join(chunk), timeout=(3, 6))
                if r.status_code == 429:
                    limiter.backoff_429(r.headers, attempt, BUCKET)
                    STATS["fail"] += 1
                    continue
                if r.status_code != 200:
                    STATS["fail"] += 1
                    continue
                data = r.json()
            except Exception:
                STATS["fail"] += 1
                continue
            rows = (data or {}).get("pairs") or [] if isinstance(data, dict) else (data or [])
            for p in rows:
                try:
                    if p.get("chainId") == "solana" and p["pairAddress"] in chunk:
                        out[p["pairAddress"]] = p
                except (KeyError, TypeError, AttributeError):
                    continue
        need = [a for a in need if a not in out]
    STATS["missing_after_retry"] += len(need)
    return out


def pair_for(by_pair, pair_addr, mint=None):
    """The stored pair's DexScreener row, or None. Rejects a row whose base token is not `mint`
    (the price would then be the quote token's, not the token we hold)."""
    p = by_pair.get(pair_addr) if pair_addr else None
    if not p:
        return None
    if mint:
        try:
            if p["baseToken"]["address"] != mint:
                return None
        except (KeyError, TypeError):
            return None
    return p
