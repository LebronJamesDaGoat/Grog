"""Helius on-chain checks for the practice desk. Read-only. The API key is never logged, stored, or put in URLs."""
import collections, os, re, time
import requests
import limiter
from common import redact as _common_redact

HELIUS_RPC = "https://mainnet.helius-rpc.com/"
HELIUS_PARSE = "https://mainnet.helius-rpc.com/v0/transactions"

# Accounts owned by these programs are pools, curves or vaults — excluded from holder totals.
POOL_PROGRAMS = {
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",   # Pump.fun curve
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap AMM
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",  # Raydium authority
    "CPMMoo8L3F4NbTegxTYpYf9B4wN1pPYcv7qYuPEooLw",  # Raydium CPMM
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
    "5quBtoiQqxF9Jv6KYKctB59NT3gtJD2Y65kdnB1Uev3h",  # Raydium stable
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",  # Meteora DLMM
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora AMM
    "cpamdpZCGKUy5JxQXB4dcpGUSFkNjUgQCMSHBuYf1MG",  # Meteora DAMM v2
    "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4UdSEMy8",  # Meteora DBC
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca whirlpool
    "9W959DqEETiUZgKbDsQZ5CBCx2eVSozYJr6P5c8V",    # Orca v1
    "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY",  # Phoenix
    "opnb2LAfJYbRMAHHvqJcwtrgyM5uU1o1n2zqK1rY8rP",  # Openbook v2
    "FLUXubRmkEi2q6K3Y9kBPg9248ggaZVsoSFhtJHSrm1X",  # Fluxbeam
    "SSwpkEEcvv7PNMX5ez8UB7b4NPVz1zB8BBwsNHvYNHk",   # Saber
    "Lock7kBijGCQLEFAmXceng7aUfh9EGzTDtGs7nxkguMW",  # streamflow-ish / common locker prefixes checked below
}
BURN = {
    "1nc1nerator11111111111111111111111111111111",
    "1111111111111111111111111111111111111111111",
}
SYSTEM = "11111111111111111111111111111111"
_session = requests.Session()
_last = 0.0


def redact(text):
    return _common_redact(text)


def key_present():
    return bool(os.environ.get("HELIUS_API_KEY"))


def _headers():
    # Header auth — the key never appears in the URL (confirmed working on mainnet.helius-rpc.com).
    return {"Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": "practice-desk/1.0 (paper trading research)",
            "x-api-key": os.environ.get("HELIUS_API_KEY") or ""}


def helius_call(kind, src, do_request, note, budget, interval, retries, timeout):
    """Run a Helius request against the shared limiter. Failures and traces are redacted."""
    if not key_present():
        note("helius:unavailable", False, "no_key")
        return None
    if budget[0] <= 0:
        return None
    budget[0] -= 1
    bucket = "helius#enhanced" if kind == "parse" else "helius#rpc"
    err = None
    for attempt in range(retries):
        limiter.acquire(bucket)
        try:
            r = do_request()
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception as e:
                    err = "bad_json " + redact(e)
                    note(src, False, err)
                    return None
                if isinstance(data, dict) and data.get("error"):
                    err = redact(data["error"].get("message") or data["error"])[:180]
                    # JSON-RPC too-many-requests sometimes arrives as 200 + error code -32005
                    msg = str((data.get("error") or {}).get("message") or "")
                    if "too many" in msg.lower() or (data.get("error") or {}).get("code") == -32005:
                        limiter.backoff_429(r.headers, attempt, bucket)
                        continue
                    note(src, False, err)
                    return None
                note(src, True)
                return data
            err = f"HTTP {r.status_code}"
            if r.status_code == 429:
                limiter.backoff_429(r.headers, attempt, bucket)
            elif r.status_code in (400, 401, 403, 404):
                break
            else:
                time.sleep(1.2 * (attempt + 1))
        except Exception as e:
            err = redact(repr(e))[:180]
            time.sleep(1.2 * (attempt + 1))
    note(src, False, err)
    return None


def rpc(method, params, note, budget, interval, retries, timeout):
    def do():
        return _session.post(HELIUS_RPC, headers=_headers(),
                             json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                             timeout=timeout)
    data = helius_call("rpc", "helius:rpc", do, note, budget, interval, retries, timeout)
    result = None if data is None else data.get("result")
    if result is not None:
        if method == "getTransactionsForAddress":
            limiter.add_credits(limiter.estimate_gtfa_credits(result), method)
        elif method in ("getAsset", "getTokenAccounts"):
            limiter.add_credits(10, method)  # DAS
        else:
            limiter.add_credits(1, method)
    elif data is not None and method == "getTransactionsForAddress":
        # successful empty still costs the 10-credit minimum
        limiter.add_credits(10, method)
    return result


def _f(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def enrich(mint, pair, creator=None, extra_excl=None, cfg=None, note=None, budget=None):
    """On-chain holder, early-buyer and creator-sell checks. Returns a dict; unknown fields are None."""
    C = cfg or {}
    interval = C.get("MIN_INTERVAL_S", {}).get("mainnet.helius-rpc.com", 0.15)
    retries = C.get("RETRIES", 3)
    timeout = C.get("TIMEOUT", (8, 25))
    token_budget = [min(C.get("MAX_HELIUS_CALLS_PER_TOKEN", 8), budget[0] if budget else 8)]
    # share the scan budget: spend from both
    class Twin(list):
        def __setitem__(self, i, v):
            delta = self[0] - v
            list.__setitem__(self, 0, v)
            if budget is not None:
                budget[0] = max(0, budget[0] - delta)
    tb = Twin([token_budget[0]])
    kw = dict(note=note, budget=tb, interval=interval, retries=retries, timeout=timeout)
    out = {
        "status": "error", "top10_pct": None, "creator_pct": None,
        "mint_auth_enabled": None, "freeze_auth_enabled": None,
        "early_buy_pct": None, "early_wallets": None, "early_hold_pct": None,
        "early_top_pct": None, "early_truncated": False,
        "creator_sold_alloc_pct": None, "creator_sold_supply_pct": None,
        "creator_received_pct": None, "n_calls": 0,
    }
    if not key_present():
        out["status"] = "no_key"
        return out
    if budget is not None and budget[0] <= 0:
        out["status"] = "budget_exhausted"
        return out
    start_left = tb[0]
    excl = set(extra_excl or ()) | BURN
    if pair:
        excl.add(pair)

    try:
        _holders(out, mint, creator, excl, kw)
        _early_and_creator(out, mint, pair, creator, excl, C, kw)
        out["status"] = "ok" if any(out[k] is not None for k in (
            "top10_pct", "creator_pct", "early_buy_pct", "mint_auth_enabled")) else "empty"
    except Exception as e:
        note("helius:rpc", False, redact(e))
        out["status"] = "error"
    out["n_calls"] = start_left - tb[0]
    return out


def _holders(out, mint, creator, excl, kw):
    info = rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}], **kw)
    parsed = ((((info or {}).get("value") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
    if parsed:
        out["mint_auth_enabled"] = parsed.get("mintAuthority") is not None
        out["freeze_auth_enabled"] = parsed.get("freezeAuthority") is not None
        out["supply"] = _f(parsed.get("supply"))
        out["decimals"] = int(parsed.get("decimals") or 0)
    supply = out.get("supply")
    largest = rpc("getTokenLargestAccounts", [mint], **kw)
    accs = (largest or {}).get("value") or []
    if not accs or not supply:
        return
    addrs = [a["address"] for a in accs]
    raws = (rpc("getMultipleAccounts", [addrs, {"encoding": "jsonParsed"}], **kw) or {}).get("value") or []
    owners, amounts = [], []
    for a, raw in zip(accs, raws):
        owner = None
        if raw:
            owner = (((raw.get("data") or {}).get("parsed") or {}).get("info") or {}).get("owner")
        owners.append(owner)
        amounts.append(_f(a.get("amount")) or 0.0)
    # which owners are program-owned (pools / lockers)?
    uniq = [o for o in dict.fromkeys(owners) if o]
    metas = (rpc("getMultipleAccounts", [uniq, {"encoding": "jsonParsed"}], **kw) or {}).get("value") or []
    for o, raw in zip(uniq, metas):
        if not raw:
            continue
        prog, exe = raw.get("owner"), raw.get("executable")
        if exe or (prog and prog in POOL_PROGRAMS) or (prog and prog != SYSTEM):
            excl.add(o)
    by_owner = collections.Counter()
    for o, amt in zip(owners, amounts):
        if o and o not in excl:
            by_owner[o] += amt
    if by_owner:
        out["top10_pct"] = round(100 * sum(v for _, v in by_owner.most_common(10)) / supply, 2)
        out["_held_by"] = {o: 100 * amt / supply for o, amt in by_owner.items()}
    if creator:
        if creator in by_owner:
            out["creator_pct"] = round(100 * by_owner[creator] / supply, 2)
        else:
            cur = rpc("getTokenAccountsByOwner", [creator, {"mint": mint}, {"encoding": "jsonParsed"}], **kw)
            total = 0.0
            for a in (cur or {}).get("value") or []:
                ta = (((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info", {}).get("tokenAmount") or {}
                total += _f(ta.get("amount")) or 0.0
            out["creator_pct"] = round(100 * total / supply, 2)


def _early_and_creator(out, mint, pair, creator, excl, C, kw):
    supply, decimals = out.get("supply"), out.get("decimals") or 0
    if not supply or not pair:
        return
    ui_supply = supply / (10 ** decimals) if decimals else supply
    window = int(C.get("EARLY_WINDOW_SLOTS", 32))
    full_limit = int(C.get("EARLY_FULL_LIMIT", C.get("EARLY_PARSE_LIMIT", 200)))
    # One full historical call instead of Enhanced parse (100 credits): 10 credits per 100 txs, min 10.
    full = rpc("getTransactionsForAddress", [pair, {
        "limit": full_limit, "sortOrder": "asc", "transactionDetails": "full",
        "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1,
        "filters": {"status": "succeeded"},
    }], **kw)
    rows = (full or {}).get("data") or []
    if not rows:
        return
    launch = rows[0].get("slot")
    in_window = [t for t in rows if t.get("slot") is not None and t["slot"] <= launch + window]
    if len(rows) == full_limit and rows[-1].get("slot", launch) <= launch + window:
        out["early_truncated"] = True
    if not in_window:
        return
    ordered = in_window

    def _fee_payer(tx):
        msg = ((tx.get("transaction") or {}).get("message") or {})
        aks = msg.get("accountKeys") or []
        if not aks:
            return None
        a0 = aks[0]
        return a0.get("pubkey") if isinstance(a0, dict) else a0

    def _ui(bal):
        ua = bal.get("uiTokenAmount") or {}
        amt, dec = _f(ua.get("amount")), int(ua.get("decimals") or 0)
        if amt is not None:
            return amt / (10 ** dec) if dec else amt
        return _f(ua.get("uiAmount")) or 0.0

    def _deltas(tx):
        meta = tx.get("meta") or {}
        pre = {b.get("owner"): _ui(b) for b in (meta.get("preTokenBalances") or []) if b.get("mint") == mint and b.get("owner")}
        post = {b.get("owner"): _ui(b) for b in (meta.get("postTokenBalances") or []) if b.get("mint") == mint and b.get("owner")}
        return {o: post.get(o, 0.0) - pre.get(o, 0.0) for o in set(pre) | set(post)}

    if not creator and ordered:
        creator = _fee_payer(ordered[0])  # launch tx fee payer is typically the pool/token creator
    out["_creator"] = creator

    buys = collections.Counter()
    received = collections.Counter()  # any inbound to a non-pool wallet (allocation + buys)
    for i, t in enumerate(ordered):
        for owner, delta in _deltas(t).items():
            if delta <= 0 or not owner or owner in excl:
                continue
            received[owner] += delta
            if i > 0:  # skip the create/seed transaction; later positive deltas are buys
                buys[owner] += delta

    buy_total = sum(buys.values())
    out["early_buy_pct"] = round(100 * buy_total / ui_supply, 2) if ui_supply else None
    out["early_wallets"] = len(buys)
    if buys:
        top4 = sum(v for _, v in buys.most_common(4))
        out["early_top_pct"] = round(100 * top4 / ui_supply, 2)
    held_map = out.get("_held_by") or {}
    early_hold = sum(held_map.get(w, 0) for w in buys)
    out["early_hold_pct"] = round(float(early_hold), 2) if (held_map or buys) else None

    if creator and ui_supply:
        rec = received.get(creator, 0.0)
        # current UI balance from creator_pct (already computed) if present; else skip sold math if we have no current
        current_ui = None
        if out.get("creator_pct") is not None:
            current_ui = out["creator_pct"] / 100.0 * ui_supply
        out["creator_received_pct"] = round(100 * rec / ui_supply, 2)
        if current_ui is not None:
            sold_ui = max(0.0, rec - current_ui)
            out["creator_sold_supply_pct"] = round(100 * sold_ui / ui_supply, 2)
            out["creator_sold_alloc_pct"] = round(100 * sold_ui / rec, 2) if rec > ui_supply * 0.0001 else (
                0.0 if (current_ui or 0) >= rec else None)
        # if we somehow never fetched creator_pct, one more current-balance call may already have happened in _holders
