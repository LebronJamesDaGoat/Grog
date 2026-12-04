#!/usr/bin/env python3
"""PRACTICE-ONLY Solana new-coin scanner. Paper trades only: no wallets, accounts, keys or real money.
Run:  python3 /workspace/practice-desk/scan.py
"""
import fcntl, os, sys, time, traceback
import requests
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import connect, now, j, fmt_la, BASE
from helius_checks import enrich as helius_enrich, key_present as helius_key_present
from common import redact
import limiter, alerts, account, confirm, pairprice, poolmig

# ----------------------------------------------------------------------------------------------
# CONFIG - every rule lives here. Edit and re-run; nothing else needs to change.
# ----------------------------------------------------------------------------------------------
CONFIG = {
    # --- paper trading ---
    # --- account & sizing (post-mortem Dec 2: $1,000 flat on a $1,000 account wiped it out) ---
    "START_BALANCE_USD": 1000.0,     # every account starts here; resets start a new account at this balance
    "RISK_PCT_OF_EQUITY": 6.0,       # each new position = 6% of current equity (step-down to 4.5% when unrealized is weak)
    "MAX_OPEN_EXPOSURE_PCT": 50.0,   # total open cost basis stays <= 50% of equity (~8 slots at 6%)
    "SIZE_STEPDOWN_PCT": 4.5,        # reduced size once aggregate unrealized is at or below the enter threshold
    "SIZE_STEPDOWN_ENTER_UNREAL_PCT": -5.0,  # enter 4.5% mode when unrealized <= -5% of current equity
    "SIZE_STEPDOWN_EXIT_UNREAL_PCT": -2.0,   # revert to 6% only once unrealized recovers above -2% of equity
    "MIN_POSITION_USD": 5.0,         # below this there is nothing to trade: no buy (and cash < this = bust)
    "DRAWDOWN_REVIEW_FRACTION": 0.5, # equity <= 50% of the account's reference fires one drawdown_review event
    "MAX_NEW_POSITIONS_PER_SCAN": 5,
    # --- continuous rescore of OPEN positions (rescore.py). ON as of Dec 4 2026 (Alex: with adding to winners) ---
    "RESCORE_ENABLED": True,         # every ~60s each open position is rescored and its stop/trail/scale/add/exit decided
    "RESCORE_EVERY_SEC": 60,
    "RESCORE_FIXED_TP_PCT": None,    # with rescore on, the fixed TAKE_PROFIT_PCT is replaced by this (None = no fixed TP)
    "RESCORE_ADD_FRAC": 0.5,         # add half the original size once to a winner (+30%, score >= 15, first 2h)
    # --- fills: constant-product price impact on the pool + fee/spread, both ways ---
    "FILL_MODEL": "cpmm",            # "cpmm" (impact = size / (liquidity/2)) or "flat" (SLIPPAGE_PCT)
    "FEE_PCT": 1.0,                  # LP fee + spread/priority allowance per side, on top of impact
    "SLIPPAGE_PCT": 3.0,             # flat haircut, used only when FILL_MODEL="flat" or liquidity is unknown
    # --- stale-data and momentum guards (post-mortem: post-freeze buys + momentum chasers) ---
    "MAX_SCAN_AGE_AT_ENTRY_SEC": 90, # skip all buys if the scan has run longer than this when it gets to buying
    "MAX_ENTRY_PRICE_DRIFT_PCT": 3.0,# fresh price fetched just before the fill vs evaluation price; beyond = skip
    "MAX_VOL5M_TO_LIQ": 0.30,        # 5m volume >= 30% of pool liquidity = momentum chase = skip
    "CHURN_VOL_LIQ_MAX": 5,          # skip when 1h volume > this multiple of pool liquidity (USD); rug research Dec 3 (skip reason churn_vol_liq)
    # --- entry confirmation (re-check ~90s later in the fast-exit loop, not on the next 4-min scan) ---
    "CONFIRM_WAIT_SEC": 90,          # queue a passer, buy only if it still holds up after this wait
    "CONFIRM_MAX_DOWN_PCT": 10.0,    # skip if price is down this much vs the pass/fresh spot
    "CONFIRM_MAX_UP_PCT": 25.0,      # skip if it already ran this far (keeps early runners like baton)
    "CONFIRM_MAX_LIQ_DROP_PCT": 10.0,# skip if pool depth fell this much
    "CONFIRM_MIN_BUY_RATIO_5M": 0.45,# 5m buy ratio must stay at least this when there are enough 5m txns
    "CONFIRM_EXPIRE_SEC": 180,       # give up if a due row cannot be priced for this long
    # --- liquidity-drain exit (fast-exit loop, every ~10s); existing stop/TP/$2k collapse still apply ---
    "LIQ_DRAIN_FROM_ENTRY_PCT": 25.0,# exit if liq falls this much from entry_liq
    "LIQ_DRAIN_FAST_PCT": 15.0,      # or this much versus the peak liq seen in the last...
    "LIQ_DRAIN_FAST_SEC": 30,        # ...this many seconds
    # --- exit rules (checked each scan, so fills happen at the price seen at scan time, not at the trigger) ---
    "TAKE_PROFIT_PCT": 100.0,       # close at >= +100%
    "STOP_LOSS_PCT": -25.0,         # close at <= -25%
    "MAX_HOLD_HOURS": 6.0,          # close after 6h whatever the price
    "LIQ_COLLAPSE_USD": 2000.0,     # close if pool liquidity falls below this (looks like a rug)
    "MIGRATION_MIN_LIQ_USD": 1000.0,     # new pool must hold at least this much liquidity to follow a migrating position
    "MIGRATION_COOLDOWN_SEC": 60,        # per-position gap between token-pairs lookups (missing pair / curve pair only)
    "MIGRATION_MAX_LOOKUPS_PER_TICK": 3, # cap on migration lookups per fast-loop tick / scan reprice pass
    "MAX_MISSES": 3,                # pair unreadable for this many scans in a row -> close at 0 (assume dead)
    # --- candidate filters (cheap, checked before any RugCheck call) ---
    "MIN_AGE_MIN": 3,               # 4-hour live trial started 10:40 PM PT Dec 2, 2026; was 5, then 7, then 10
    "MAX_AGE_HOURS": 48,            # was 24h; 24-48h still produced liquid, active names in the Dec 2 replay
    "MIN_LIQUIDITY_USD": 5000.0,    # was $10k, then $7k
    "MIN_TXNS_1H": 15,              # was 30, then 20
    "MAX_LIQ_REFRESH_PER_SCAN": 40, # fresh DexScreener pair reads when the batch/GT liquidity is missing
    "MIN_BUY_RATIO_1H": 0.40,       # buys/(buys+sells)
    "MAX_BUY_RATIO_1H": 0.85,       # above this = suspicious one-way flow / wash buying
    "MAX_RUGCHECK_CALLS_PER_SCAN": 50,
    "GECKO_NEW_POOL_PAGES": 6,
    "LOOP_INTERVAL_MIN": 4,           # run_loop.py default; 11pm-7am PT = 120 scans/night
    "SCAN_TIMEOUT_SEC": 180,         # run_loop kills scan.py after this many wall-clock seconds
    "RC_CACHE_MIN": 30,             # reuse a RugCheck result for this many minutes
    # --- Helius (read-only; key from env HELIUS_API_KEY, never logged) ---
    "MAX_HELIUS_TOKENS_PER_SCAN": 50,
    "MAX_HELIUS_CALLS_PER_SCAN": 400,
    "MAX_HELIUS_CALLS_PER_TOKEN": 8,
    "HELIUS_CACHE_MIN": 30,
    "EARLY_WINDOW_SLOTS": 32,           # ~13s after the pool's first tx
    "EARLY_SIG_LIMIT": 200,              # kept for docs; early window now uses one full GTFA call
    "EARLY_FULL_LIMIT": 200,             # full txs in one getTransactionsForAddress (20 credits if 101-200)
    "EARLY_PARSE_LIMIT": 200,
    "MAX_EARLY_BUY_PCT": 35.0,          # skip if this much supply was bought in the window
    "MAX_EARLY_HOLD_PCT": 25.0,         # skip if those early wallets still hold this much
    "MAX_EARLY_TOP_WALLETS": 4,         # skip if this few wallets bought...
    "MAX_EARLY_TOP_WALLETS_PCT": 20.0,  # ...this much of supply in the window (bundle/sniper)
    "MAX_CREATOR_SOLD_ALLOC_PCT": 50.0, # skip if the creator sold this share of their allocation
    "MAX_CREATOR_SOLD_SUPPLY_PCT": 3.0, # or this share of total supply
    # --- hard gates (fail => skip) ---
    "MAX_TOP10_PCT": 50.0,          # top-10 holders excluding pool/locker accounts
    "MAX_CREATOR_PCT": 10.0,
    "REQUIRE_HOLDER_DATA": True,    # unknown holder/authority data (RugCheck and Helius) => skip
    # --- score rubric (points) and pass mark ---
    "PASS_SCORE": 65,
    "POINTS": {
        "liq_ge_10k": 15, "liq_ge_30k": 10,           # cumulative: 10k -> 15, 30k -> 25
        "age_15m_to_6h": 10,
        "vol1h_ge_half_liq": 10,
        "buy_ratio_ok_50_to_75": 10,
        "txns_1h_ge_100": 10,
        "mint_auth_disabled": 10, "freeze_auth_disabled": 10,
        "top10_le_30": 15, "top10_le_50": 5,          # <=30 -> 15, else <=50 -> 5
        "creator_le_5": 10,
        "lp_locked_ge_90": 10,
        "insider_gt_20_penalty": -10, "rc_warn_penalty": -5,
        "early_hold_le_10": 10,                       # early buyers no longer park a big share
        "creator_not_sold": 10,                       # measured, and the creator has not dumped
        "early_bundle_penalty": -10,                  # elevated early buying, below the skip line
    },                                                # max = 145
    # --- politeness ---
    "TIMEOUT": (8, 25),
    "RETRIES": 5,                        # includes 429 backoff (Helius recommends up to 5)
    "MIN_INTERVAL_S": {"mainnet.helius-rpc.com": 0.12},  # unused fallback; limiter.py is the source of pace
}
C = CONFIG


def _disabled_guard():
    """Box desk is retired (runs in GitHub Actions). Refuse to trade on a stale local DB."""
    if os.path.exists(os.path.join(BASE, "DISABLED")) and os.environ.get("GITHUB_ACTIONS") != "true":
        print("practice desk is DISABLED on this box (it runs in GitHub Actions); run sync_from_github.sh for data. exiting")
        sys.exit(0)
UA = {"User-Agent": "practice-desk/1.0 (paper trading research; no keys)", "Accept": "application/json"}
SOL_MINT = "So11111111111111111111111111111111111111112"
QUOTES = {SOL_MINT, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}

_session = requests.Session()
_session.headers.update(UA)
_last_call = {}
SRC = {}      # source name -> {"ok": n, "fail": n, "last_error": str}
ERRORS = []


def note(src, ok, err=None):
    s = SRC.setdefault(src, {"ok": 0, "fail": 0, "last_error": None})
    s["ok" if ok else "fail"] += 1
    if not ok:
        s["last_error"] = redact(str(err))[:200]


def get_json(url, src, params=None):
    """Polite GET: shared token-bucket limiter, timeout, retries, honours 429 Retry-After. Returns None on failure."""
    err = None
    for attempt in range(C["RETRIES"]):
        limiter.acquire(limiter.bucket_for(url))
        try:
            r = _session.get(url, params=params, timeout=C["TIMEOUT"])
            if r.status_code == 200:
                note(src, True)
                return r.json()
            err = f"HTTP {r.status_code}"
            if r.status_code == 429:
                limiter.backoff_429(r.headers, attempt, limiter.bucket_for(url))
            elif r.status_code in (400, 404):
                break                     # not retryable (e.g. token unknown to RugCheck)
            else:
                time.sleep(1.5 * (attempt + 1))
        except Exception as e:            # timeouts, connection resets, bad JSON
            err = redact(repr(e))
            time.sleep(1.5 * (attempt + 1))
    note(src, False, err)
    return None


def fnum(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------------------------
# 1. Discovery
# ----------------------------------------------------------------------------------------------
def discover():
    """Returns {mint: {"sources": set, "gt": {...} or None}}"""
    cands = {}

    def add(mint, source, gt=None):
        if not mint or mint in QUOTES:
            return
        c = cands.setdefault(mint, {"sources": set(), "gt": None})
        c["sources"].add(source)
        if gt:
            c["gt"] = gt

    for page in range(1, int(C.get("GECKO_NEW_POOL_PAGES", 6)) + 1):
        d = get_json("https://api.geckoterminal.com/api/v2/networks/solana/new_pools", "geckoterminal:new_pools",
                     params={"include": "base_token", "page": page})
        if not d:
            continue
        tokens = {t["id"]: t["attributes"] for t in d.get("included", []) if t.get("type") == "token"}
        for p in d.get("data", []):
            a = p["attributes"]
            bt = p["relationships"]["base_token"]["data"]["id"]
            mint = bt.split("_", 1)[1]
            gt = dict(a, _pool=a.get("address"), _dex=p["relationships"]["dex"]["data"]["id"],
                      _sym=tokens.get(bt, {}).get("symbol"), _name=tokens.get(bt, {}).get("name"))
            add(mint, "gt_new", gt)

    for path, tag in (("token-profiles/latest/v1", "dex_profile"),
                      ("token-profiles/recent-updates/v1", "dex_profile_upd"),
                      ("token-boosts/latest/v1", "dex_boost"),
                      ("token-boosts/top/v1", "dex_boost_top")):
        d = get_json(f"https://api.dexscreener.com/{path}", f"dexscreener:{path.split('/')[0]}")
        for x in d or []:
            if x.get("chainId") == "solana":
                add(x.get("tokenAddress"), tag)
    return cands


def fetch_pairs(mints):
    """DexScreener batched lookup (30/addr per call) -> {mint: best pair dict by liquidity}"""
    best = {}
    mints = list(mints)
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        d = get_json("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk), "dexscreener:tokens")
        for p in d or []:
            if p.get("chainId") != "solana":
                continue
            m = p["baseToken"]["address"]
            if m not in chunk or p["quoteToken"]["address"] not in QUOTES:
                continue
            liq = fnum((p.get("liquidity") or {}).get("usd")) or 0
            if m not in best or liq > (fnum((best[m].get("liquidity") or {}).get("usd")) or 0):
                best[m] = p
    return best


def metrics_from_dex(p):
    tx, vol = p.get("txns") or {}, p.get("volume") or {}
    created = p.get("pairCreatedAt")
    return dict(
        pair=p["pairAddress"], dex=p.get("dexId"), symbol=p["baseToken"].get("symbol"), name=p["baseToken"].get("name"),
        price=fnum(p.get("priceUsd")), liq=fnum((p.get("liquidity") or {}).get("usd")),
        fdv=fnum(p.get("fdv")), mcap=fnum(p.get("marketCap")),
        age_min=(time.time() - created / 1000) / 60 if created else None,
        vol_5m=fnum(vol.get("m5")), vol_1h=fnum(vol.get("h1")),
        buys_5m=(tx.get("m5") or {}).get("buys"), sells_5m=(tx.get("m5") or {}).get("sells"),
        buys_1h=(tx.get("h1") or {}).get("buys"), sells_1h=(tx.get("h1") or {}).get("sells"), src="dexscreener")


def metrics_from_gt(a):
    from datetime import datetime, timezone
    created = None
    if a.get("pool_created_at"):
        created = datetime.strptime(a["pool_created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    tx, vol = a.get("transactions") or {}, a.get("volume_usd") or {}
    return dict(
        pair=a["_pool"], dex=a["_dex"], symbol=a.get("_sym"), name=a.get("_name"),
        price=fnum(a.get("base_token_price_usd")), liq=fnum(a.get("reserve_in_usd")),
        fdv=fnum(a.get("fdv_usd")), mcap=fnum(a.get("market_cap_usd")),
        age_min=(time.time() - created) / 60 if created else None,
        vol_5m=fnum(vol.get("m5")), vol_1h=fnum(vol.get("h1")),
        buys_5m=(tx.get("m5") or {}).get("buys"), sells_5m=(tx.get("m5") or {}).get("sells"),
        buys_1h=(tx.get("h1") or {}).get("buys"), sells_1h=(tx.get("h1") or {}).get("sells"), src="geckoterminal")


def _pair_liq(p):
    return fnum((p.get("liquidity") or {}).get("usd")) if p else None


def fetch_dex_pair(pair):
    """Fresh DexScreener pair read. Returns the pair dict or None."""
    if not pair:
        return None
    d = get_json(f"https://api.dexscreener.com/latest/dex/pairs/solana/{pair}", "dexscreener:pair")
    if isinstance(d, dict):
        if isinstance(d.get("pair"), dict):
            return d["pair"]
        pairs = d.get("pairs") or []
        return pairs[0] if pairs else None
    if isinstance(d, list) and d:
        return d[0]
    return None


def fetch_token_pairs(mint):
    """All DexScreener pairs for a mint (used when the known pair still has no depth)."""
    if not mint:
        return []
    d = get_json(f"https://api.dexscreener.com/token-pairs/v1/solana/{mint}", "dexscreener:token-pairs")
    if isinstance(d, list):
        rows = d
    elif isinstance(d, dict):
        rows = d.get("pairs") or []
    else:
        return []
    out = []
    for p in rows:
        if not isinstance(p, dict) or p.get("chainId") != "solana":
            continue
        q = (p.get("quoteToken") or {}).get("address")
        if q and q not in QUOTES:
            continue
        out.append(p)
    return out


def _worth_liq_refresh(m):
    """Spend a pair call only on names that could still clear the other market gates."""
    if m.get("liq") or m.get("price") is None:
        return False
    age = m.get("age_min")
    if age is not None and (age < C["MIN_AGE_MIN"] or age > C["MAX_AGE_HOURS"] * 60):
        return False
    b1, s1 = m.get("buys_1h"), m.get("sells_1h")
    tx = (b1 or 0) + (s1 or 0)
    if b1 is not None and tx < C["MIN_TXNS_1H"]:
        return False
    return True


def _adopt_pair(m, p):
    """Make DexScreener pair `p` the candidate's pair. If it is a different pool than the one the metrics came from,
    take price / liquidity / volume / txns from THAT pool (not just its address): mixing a new pair address with the
    old pool's price is how QRAFT and CAT were bought on a stale bonding-curve quote. Token age (age_min) is kept."""
    addr = p.get("pairAddress")
    if not addr:
        return
    if addr != m.get("pair"):
        try:
            new = metrics_from_dex(p)
        except (KeyError, TypeError):
            m["price"] = None          # cannot price this pool: skip rather than keep another pool's price
            m["pair"] = addr
            return
        for k in ("price", "liq", "fdv", "mcap", "vol_5m", "vol_1h", "buys_5m", "sells_5m", "buys_1h", "sells_1h"):
            m[k] = new[k]
        m["price_src_pair"] = addr
    m["pair"] = addr
    if p.get("dexId"):
        m["dex"] = p.get("dexId")


def fill_missing_liquidity(m):
    """If batch/GT liquidity is missing or zero, try a fresh DexScreener pair read, then other pools for the mint.
    Leaves liq unset when depth still cannot be determined (CPMM fills need it). Returns True if filled."""
    if m.get("liq"):
        return False
    p = fetch_dex_pair(m.get("pair"))
    liq = _pair_liq(p)
    if liq:
        m["liq"] = liq
        m["liq_src"] = "dexscreener:pair"
        _adopt_pair(m, p)
        return True
    best, best_liq = None, 0.0
    for q in fetch_token_pairs(m.get("mint")):
        qliq = _pair_liq(q) or 0.0
        if qliq > best_liq:
            best, best_liq = q, qliq
    if best and best_liq:
        m["liq"] = best_liq
        m["liq_src"] = "dexscreener:token-pairs"
        _adopt_pair(m, best)
        return True
    return False


# ----------------------------------------------------------------------------------------------
# 2. RugCheck (public, keyless)
# ----------------------------------------------------------------------------------------------
def rugcheck(db, mint, budget):
    """Returns (dict|None, used_call). Cached for RC_CACHE_MIN minutes. Unknown fields are None, never guessed."""
    row = db.execute("SELECT ts,data FROM rc_cache WHERE mint=?", (mint,)).fetchone()
    if row and now() - row["ts"] < C["RC_CACHE_MIN"] * 60:
        import json
        data = json.loads(row["data"])
        if "creator" in data and "excl" in data:   # skip pre-Helius cache rows
            return data, False
    if budget[0] <= 0:
        return None, False
    budget[0] -= 1
    rep = get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", "rugcheck:report")
    if not rep:
        return None, True
    summ = get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary", "rugcheck:summary") or {}
    out = parse_rc(rep, summ)
    db.execute("INSERT OR REPLACE INTO rc_cache VALUES(?,?,?)", (mint, now(), j(out)))
    db.commit()
    return out, True


def helius_check(db, mint, pair, rc, h_budget, token_slots):
    """Cached Helius enrich. token_slots is a remaining-token counter; h_budget is remaining HTTP calls."""
    import json
    row = db.execute("SELECT ts,data FROM helius_cache WHERE mint=?", (mint,)).fetchone()
    if row and now() - row["ts"] < C["HELIUS_CACHE_MIN"] * 60:
        return json.loads(row["data"]), False
    if not helius_key_present():
        return {"status": "no_key"}, False
    if token_slots[0] <= 0 or (h_budget is not None and h_budget[0] <= 0):
        return {"status": "budget_exhausted"}, False
    token_slots[0] -= 1
    creator = (rc or {}).get("creator")
    excl = set((rc or {}).get("excl") or ())
    hz = helius_enrich(mint, pair, creator=creator, extra_excl=excl, cfg=C, note=note, budget=h_budget)
    slim = {k: v for k, v in (hz or {}).items() if not str(k).startswith("_")}
    db.execute("INSERT OR REPLACE INTO helius_cache VALUES(?,?,?)", (mint, now(), j(slim)))
    db.commit()
    return slim, True


def parse_rc(rep, summ):
    tok = rep.get("token") or {}
    supply = fnum(tok.get("supply"))
    mint_auth = rep.get("mintAuthority", tok.get("mintAuthority")) if ("mintAuthority" in rep or "mintAuthority" in tok) else "?"
    freeze_auth = rep.get("freezeAuthority", tok.get("freezeAuthority")) if ("freezeAuthority" in rep or "freezeAuthority" in tok) else "?"
    known = rep.get("knownAccounts") or {}
    excl = {a for a, v in known.items() if v.get("type") in ("AMM", "LOCKER")}
    for m in rep.get("markets") or []:
        excl.update(x for x in (m.get("pubkey"), m.get("liquidityA"), m.get("liquidityB")) if x)
    top10 = None
    if rep.get("topHolders") is not None and supply:
        hs = [h for h in rep["topHolders"] if h.get("address") not in excl and h.get("owner") not in excl]
        top10 = round(sum(fnum(h.get("pct")) or 0 for h in hs[:10]), 2)
    creator_pct = None
    if supply and rep.get("creator") and rep.get("creatorBalance") is not None:
        creator_pct = round(100 * (fnum(rep["creatorBalance"]) or 0) / supply, 2)
    insider = None
    if supply and rep.get("insiderNetworks") is not None:
        insider = round(100 * sum(fnum(n.get("currentHolding")) or 0 for n in rep["insiderNetworks"]) / supply, 2)
        if insider > 100:
            insider = None        # RugCheck figures inconsistent with supply (seen on burned-supply tokens) -> unknown
    risks = rep.get("risks") or summ.get("risks") or []
    return {
        "mint_auth_enabled": None if mint_auth == "?" else mint_auth is not None,
        "freeze_auth_enabled": None if freeze_auth == "?" else freeze_auth is not None,
        "top10_pct": top10, "creator_pct": creator_pct, "insider_pct": insider,
        "lp_locked_pct": fnum(summ.get("lpLockedPct")),
        "rugged": bool(rep.get("rugged")),
        "danger": [r.get("name") for r in risks if r.get("level") == "danger"],
        "warn": [r.get("name") for r in risks if r.get("level") == "warn"],
        "holders": rep.get("totalHolders"),
        "creator": rep.get("creator"),
        "excl": sorted(excl),
    }


def dexscreener_liq_usd(m):
    """DexScreener liquidity.usd for the pair we would trade.

    GeckoTerminal reserve_in_usd is not a substitute: DexScreener omits liquidity.usd on
    pump.fun bonding-curve pairs (see ABBOTT / ALY5v9kit7pvkH6pibm4rQBHA8JRaRaC1MdqSsoJz6Xe),
    and filling from GT is how those curves previously passed the liquidity gate.
    """
    src = m.get("liq_src") or ""
    if str(src).startswith("geckoterminal"):
        return None
    if m.get("src") == "geckoterminal" and not str(src).startswith("dexscreener"):
        return None
    return m.get("liq")


def entry_pool_skip(dex=None, liq=None):
    """Refuse a paper buy when the pool is a bonding curve or DexScreener liquidity.usd is missing/0.

    Launch curves (dexId 'pumpfun', and the other names in poolmig.CURVE_DEXES) are skipped;
    graduated AMMs such as 'pumpswap' / raydium / meteora are not. Following an already-open
    position to a new pool is unchanged (poolmig). Returns a skip reason or None.
    """
    if poolmig.is_curve(dex):
        return f"bonding_curve({dex})"
    if not liq:
        return "no_liq_data"
    try:
        if float(liq) <= 0:
            return "no_liq_data"
    except (TypeError, ValueError):
        return "no_liq_data"
    return None


# ----------------------------------------------------------------------------------------------
# 3. Scoring
# ----------------------------------------------------------------------------------------------
def _pick(a, b, prefer="max"):
    """Combine two independent measurements. None means unknown, never guessed."""
    if a is None: return b
    if b is None: return a
    return max(a, b) if prefer == "max" else a


def score_token(m, rc, hz=None):
    """Returns (score, flags[], skip_reasons[]). 'unknown' is recorded in flags, never guessed."""
    P, flags, skips, score = C["POINTS"], [], [], 0
    hz = hz or {}
    liq, age = m["liq"], m["age_min"]
    b1, s1 = m["buys_1h"], m["sells_1h"]
    tx1 = (b1 or 0) + (s1 or 0)
    ratio = (b1 / tx1) if (b1 is not None and tx1) else None

    # --- hard gates from market data ---
    # Bonding-curve / missing DexScreener liquidity.usd: never paper-buy (ABBOTT was dexId pumpfun, liq None).
    if poolmig.is_curve(m.get("dex")):
        skips.append(f"bonding_curve({m.get('dex')})")
    dex_liq = dexscreener_liq_usd(m)
    if m["price"] is None:
        skips.append("no_price_data")
    if not dex_liq:
        skips.append("no_liq_data")
    elif dex_liq < C["MIN_LIQUIDITY_USD"]:
        skips.append(f"low_liquidity(<${C['MIN_LIQUIDITY_USD']:,.0f})")
    if age is None:
        flags.append("age:unknown"); skips.append("age_unknown")
    elif age < C["MIN_AGE_MIN"]:
        skips.append(f"too_new(<{C['MIN_AGE_MIN']}m)")
    elif age > C["MAX_AGE_HOURS"] * 60:
        skips.append(f"too_old(>{C['MAX_AGE_HOURS']}h)")
    if b1 is None:
        flags.append("txns:unknown"); skips.append("txn_data_unknown")
    elif tx1 < C["MIN_TXNS_1H"]:
        skips.append(f"thin_activity(<{C['MIN_TXNS_1H']} txns/1h)")
    if ratio is not None and tx1 >= C["MIN_TXNS_1H"]:
        if ratio < C["MIN_BUY_RATIO_1H"]:
            skips.append(f"sell_pressure(buy_ratio {ratio:.2f})"); flags.append("sell_heavy")
        elif ratio > C["MAX_BUY_RATIO_1H"]:
            skips.append(f"suspicious_buy_ratio({ratio:.2f})"); flags.append("buy_only_flow")
    # Momentum is a later filter: only evaluate it when every earlier market gate already passed,
    # so skip reasons name the first real failure (not "momentum_chase" on a token that is also too new or thin).
    # Churn: 1h volume more than CHURN_VOL_LIQ_MAX x pool liquidity (same pair data as the other gates). Checked before
    # the momentum gate so the skip is attributed to churn_vol_liq.
    if not skips and liq and m.get("vol_1h") is not None and m["vol_1h"] > C["CHURN_VOL_LIQ_MAX"] * liq:
        skips.append(f"churn_vol_liq(1h vol {m['vol_1h'] / liq:.1f}x liq > {C['CHURN_VOL_LIQ_MAX']:g}x)")
    if not skips and liq and m.get("vol_5m") is not None and m["vol_5m"] >= C["MAX_VOL5M_TO_LIQ"] * liq:
        skips.append(f"momentum_chase(5m vol {m['vol_5m'] / liq:.0%} of liq)")

    # --- points from market data ---
    if liq:
        if liq >= 10000: score += P["liq_ge_10k"]
        if liq >= 30000: score += P["liq_ge_30k"]
    if age is not None and 15 <= age <= 360: score += P["age_15m_to_6h"]
    if liq and m["vol_1h"] is not None and m["vol_1h"] >= 0.5 * liq: score += P["vol1h_ge_half_liq"]
    if ratio is not None and 0.50 <= ratio <= 0.75: score += P["buy_ratio_ok_50_to_75"]
    if tx1 >= 100: score += P["txns_1h_ge_100"]

    # --- Authorities, holders, liquidity lock (RugCheck and/or Helius) ---
    hz_status = hz.get("status")
    if hz_status in (None, "", "no_key", "unavailable"):
        flags.append("helius:unavailable" if not helius_key_present() else "helius:not_checked")
    elif hz_status not in ("ok", "empty", "partial"):
        flags.append(f"helius:{hz_status}")

    if rc is None and hz_status not in ("ok", "partial", "empty"):
        flags.append("rugcheck:unknown")
        if C["REQUIRE_HOLDER_DATA"]:
            skips.append("holder_data_unavailable(cannot verify)")
        return score, flags, skips
    rc = rc or {"mint_auth_enabled": None, "freeze_auth_enabled": None, "top10_pct": None,
                "creator_pct": None, "insider_pct": None, "lp_locked_pct": None,
                "rugged": False, "danger": [], "warn": []}

    for key, label, pts in (("mint_auth_enabled", "mint_authority", "mint_auth_disabled"),
                            ("freeze_auth_enabled", "freeze_authority", "freeze_auth_disabled")):
        v = rc[key] if rc[key] is not None else hz.get(key)
        if v is None:
            flags.append(f"{label}:unknown")
            if C["REQUIRE_HOLDER_DATA"]: skips.append(f"{label}_unknown")
        elif v:
            flags.append(f"{label}:ENABLED"); skips.append(f"{label}_enabled")
        else:
            score += P[pts]
    t10 = _pick(rc.get("top10_pct"), hz.get("top10_pct"), "max")  # conservative: higher concentration
    if rc.get("top10_pct") is not None and hz.get("top10_pct") is not None:
        flags.append(f"top10_rc:{rc['top10_pct']:.0f}%")
        flags.append(f"top10_helius:{hz['top10_pct']:.0f}%")
        if abs(rc["top10_pct"] - hz["top10_pct"]) >= 15:
            flags.append("top10_mismatch")
    if t10 is None:
        flags.append("top10:unknown")
        if C["REQUIRE_HOLDER_DATA"]: skips.append("holders_unknown")
    else:
        if t10 > C["MAX_TOP10_PCT"]:
            skips.append(f"top10_concentrated({t10:.0f}%)"); flags.append(f"top10:{t10:.0f}%")
        elif t10 <= 30: score += P["top10_le_30"]
        else: score += P["top10_le_50"]
        flags.append(f"top10:{t10:.0f}%")
    cp = _pick(rc.get("creator_pct"), hz.get("creator_pct"), "max")
    if cp is None:
        flags.append("creator:unknown")
    elif cp > C["MAX_CREATOR_PCT"]:
        skips.append(f"creator_holds_{cp:.0f}%"); flags.append(f"creator:{cp:.0f}%")
    elif cp <= 5:
        score += P["creator_le_5"]
        flags.append(f"creator:{cp:.0f}%")
    else:
        flags.append(f"creator:{cp:.0f}%")
    lp = rc["lp_locked_pct"]
    if lp is None:
        flags.append("lp_lock:unknown")
    elif lp >= 90:
        score += P["lp_locked_ge_90"]
    else:
        flags.append(f"lp_locked:{lp:.0f}%")
    if rc["insider_pct"] is None:
        flags.append("insiders:unknown")
    elif rc["insider_pct"] > 20:
        score += P["insider_gt_20_penalty"]; flags.append(f"insiders:{rc['insider_pct']:.0f}%")
    if rc["rugged"]: skips.append("rugcheck_flagged_rugged")
    if rc["danger"]: skips.append("rugcheck_danger:" + "/".join(rc["danger"])[:60])
    if rc["warn"]:
        score += P["rc_warn_penalty"]; flags.append("rc_warn:" + "/".join(rc["warn"])[:60])

    # --- Helius early buyers / creator sells ---
    ebp, ehp, ew = hz.get("early_buy_pct"), hz.get("early_hold_pct"), hz.get("early_wallets")
    if ebp is None and hz_status in ("ok", "partial", "empty"):
        flags.append("early_buyers:unknown")
    elif ebp is not None:
        flags.append(f"early_buy:{ebp:.0f}%")
        flags.append(f"early_wallets:{ew if ew is not None else '?'}")
        if ehp is not None:
            flags.append(f"early_hold:{ehp:.0f}%")
        if hz.get("early_truncated"):
            flags.append("early_window:truncated")
        if ebp > C["MAX_EARLY_BUY_PCT"]:
            skips.append(f"early_snipers(bought {ebp:.0f}%)")
        if ehp is not None and ehp > C["MAX_EARLY_HOLD_PCT"]:
            skips.append(f"early_wallets_still_hold({ehp:.0f}%)")
        top_pct = hz.get("early_top_pct")
        if top_pct is not None and top_pct >= C["MAX_EARLY_TOP_WALLETS_PCT"] and (ew or 99) <= C["MAX_EARLY_TOP_WALLETS"]:
            skips.append(f"early_bundle({ew} wallets bought {top_pct:.0f}%)")
        if ehp is not None and ehp <= 10 and not hz.get("early_truncated"):
            score += P["early_hold_le_10"]
        elif ebp >= 20 and ebp <= C["MAX_EARLY_BUY_PCT"]:
            score += P["early_bundle_penalty"]
    sold_a, sold_s = hz.get("creator_sold_alloc_pct"), hz.get("creator_sold_supply_pct")
    if sold_a is None and sold_s is None and hz_status in ("ok", "partial"):
        flags.append("creator_sold:unknown")
    elif sold_a is not None or sold_s is not None:
        tag = sold_a if sold_a is not None else sold_s
        flags.append(f"creator_sold:{tag:.0f}%")
        if (sold_a is not None and sold_a >= C["MAX_CREATOR_SOLD_ALLOC_PCT"]) or (
            sold_s is not None and sold_s >= C["MAX_CREATOR_SOLD_SUPPLY_PCT"]):
            skips.append(f"creator_selling(sold {tag:.0f}%)")
        elif (sold_a is not None and sold_a < 5) or (sold_a is None and (sold_s or 0) < 1):
            score += P["creator_not_sold"]
    return score, flags, skips


# ----------------------------------------------------------------------------------------------
# 4. Paper positions
# ----------------------------------------------------------------------------------------------
def reprice_and_close(db, scan_id):
    """Mark every open position to market and apply exit rules. Returns number closed."""
    opens = db.execute("SELECT * FROM positions WHERE status='open'").fetchall()
    if not opens:
        return 0
    by_pair = pairprice.fetch_pairs_by_address([p["pair"] for p in opens if p["pair"]])   # stored pair only, no other-pool fallback
    closed, t = 0, now()
    mig_budget = [int(C.get("MIGRATION_MAX_LOOKUPS_PER_TICK", 3))]
    for p in opens:
        pair = pairprice.pair_for(by_pair, p["pair"], p["mint"])
        if poolmig.should_lookup(p, pair, t, mig_budget):          # stored pair missing or a curve: genuine migration?
            mig_budget[0] -= 1
            new = poolmig.maybe_migrate(db, p, pair, print, t)
            if new:
                p = db.execute("SELECT * FROM positions WHERE id=?", (p["id"],)).fetchone()
                pair = new
        price = fnum(pair.get("priceUsd")) if pair else None
        liq = fnum((pair.get("liquidity") or {}).get("usd")) if pair else None
        reason = None
        if price is None:
            miss = p["miss_count"] + 1
            db.execute("UPDATE positions SET miss_count=? WHERE id=?", (miss, p["id"]))
            db.execute("INSERT INTO price_log(position_id,scan_id,ts,note) VALUES(?,?,?,?)", (p["id"], scan_id, t, f"no_price miss={miss}"))
            if miss >= C["MAX_MISSES"]:
                reason, price = "pair_unavailable(assumed dead, exit at 0)", 0.0
            elif (t - p["opened_at"]) / 3600 >= C["MAX_HOLD_HOURS"]:
                # cannot price it, but the hold limit is up: keep last known price
                reason, price = "max_hold(stale price)", p["last_price"] or p["entry_price"]
        else:
            peak = max(p["peak_price"] or 0, price)
            db.execute("UPDATE positions SET last_price=?,last_liq=?,last_priced_at=?,peak_price=?,miss_count=0,pair_dex=?,pair_created_ms=? WHERE id=?",
                       (price, liq, t, peak, pair.get("dexId"), pair.get("pairCreatedAt"), p["id"]))
            db.execute("INSERT INTO price_log(position_id,scan_id,ts,price,liquidity_usd) VALUES(?,?,?,?,?)", (p["id"], scan_id, t, price, liq))
            chg = (price / p["entry_price"] - 1) * 100
            dyn = C.get("RESCORE_ENABLED")
            tp_pct = C.get("RESCORE_FIXED_TP_PCT") if dyn else C["TAKE_PROFIT_PCT"]
            dyn_stop = account._col(p, "mgmt_stop") if dyn else None
            if tp_pct is not None and chg >= tp_pct: reason = f"take_profit({chg:+.0f}%)"
            elif dyn_stop and price <= dyn_stop: reason = f"dyn_stop({chg:+.0f}%)"
            elif chg <= C["STOP_LOSS_PCT"]: reason = f"stop_loss({chg:+.0f}%)"
            elif liq is not None and liq < C["LIQ_COLLAPSE_USD"]: reason = f"liquidity_collapse(${liq:,.0f})"
            elif (t - p["opened_at"]) / 3600 >= C["MAX_HOLD_HOURS"]: reason = f"max_hold({C['MAX_HOLD_HOURS']:g}h)"
        if reason:
            exit_price, imp = account.exit_fill(price, liq if liq is not None else (p["last_liq"] or p["entry_liq"]), p["qty"])
            pnl = p["qty"] * exit_price + account._pp(p) - p["size_usd"]
            cur = db.execute("""UPDATE positions SET status='closed',closed_at=?,exit_price=?,exit_reason=?,pnl_usd=?,pnl_pct=?,exit_impact_pct=? WHERE id=? AND status='open'""",
                       (t, exit_price, reason, pnl, pnl / p["size_usd"] * 100, imp, p["id"]))
            if cur.rowcount != 1:
                continue      # the fast exit loop already closed it
            closed += 1
            print(f"  CLOSE {p['symbol']:<12} entry {p['entry_price']:.3e} exit {exit_price:.3e}  P&L ${pnl:+.2f} ({pnl/p['size_usd']*100:+.0f}%)  {reason}")
    db.commit()
    return closed


def open_position(db, scan_id, ev, score, size, spot, liq, fetched_at, account_id, risk_pct=None):
    """Paper buy at a fresh spot price with modeled constant-product impact + fee. Returns (fill, impact_pct)."""
    price, imp = account.entry_fill(spot, liq, size)
    t = now()
    db.execute("""INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,last_price,last_liq,last_priced_at,peak_price,
                                        account_id,entry_eval_price,entry_spot_price,price_fetched_at,entry_impact_pct,entry_risk_pct)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (ev["mint"], ev["symbol"], ev["pair"], scan_id, score, t, price, size, size / price, liq, spot, liq, fetched_at, spot,
                account_id, ev["price"], spot, fetched_at, imp, risk_pct))
    return price, imp


# ----------------------------------------------------------------------------------------------
def main():
    _disabled_guard()
    lock = open(os.path.join(BASE, ".scan.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another scan is running; exiting"); return 0
    db = connect()
    t0 = now()
    scan_id = db.execute("INSERT INTO scans(started_at) VALUES(?)", (t0,)).lastrowid
    db.commit()
    print(f"[scan {scan_id}] {fmt_la(t0)}  PAPER TRADING ONLY")
    print("  limiter (80% of published limits):")
    print(limiter.format_limits())
    n_eval = n_open = n_closed = 0
    cands = {}
    try:
        # exits first, using fresh prices
        n_closed = reprice_and_close(db, scan_id)

        if limiter.credits_used_today(db) >= limiter.daily_credit_budget():
            print("  Helius daily credit cap already reached; skipping new paper buys; exit checks still run")

        t_discover = now()
        cands = discover()
        print(f"  discovered {len(cands)} candidate tokens")
        pairs_fetched_at = now()
        pairs = fetch_pairs(cands.keys())
        held = {r["mint"] for r in db.execute("SELECT mint FROM positions")}
        budget = [C["MAX_RUGCHECK_CALLS_PER_SCAN"]]
        h_budget = [C["MAX_HELIUS_CALLS_PER_SCAN"]]
        h_slots = [C["MAX_HELIUS_TOKENS_PER_SCAN"]]
        if not helius_key_present():
            note("helius:unavailable", False, "no_key")
        rows = []
        for mint, c in cands.items():
            m = metrics_from_dex(pairs[mint]) if mint in pairs else (metrics_from_gt(c["gt"]) if c["gt"] else None)
            if m:
                m["mint"], m["sources"] = mint, sorted(c["sources"])
                m["liq_src"] = "dexscreener" if mint in pairs else "geckoterminal"
                m["fetched_at"] = pairs_fetched_at if mint in pairs else t_discover
                if m["liq"] is None and c["gt"] and fnum(c["gt"].get("reserve_in_usd")) is not None:
                    # Keep GT reserve for display/sort only; dexscreener_liq_usd() will still treat this as no_liq_data.
                    m["liq"], m["liq_src"] = fnum(c["gt"]["reserve_in_usd"]), "geckoterminal"   # DexScreener omits liquidity on pump.fun curve pairs
                rows.append(m)
        # Fresh DexScreener pair read when the batch/GT liquidity is missing; still skip if depth is unknown
        n_liq_try = n_liq_fill = 0
        for m in rows:
            if m.get("liq") or not _worth_liq_refresh(m):
                continue
            if n_liq_try >= int(C.get("MAX_LIQ_REFRESH_PER_SCAN", 40)):
                break
            n_liq_try += 1
            if fill_missing_liquidity(m):
                n_liq_fill += 1
        if n_liq_try:
            print(f"  liquidity refresh: filled {n_liq_fill} of {n_liq_try} missing (DexScreener pair/token-pairs)")
        # check best-looking (most liquid) first so the RugCheck budget goes to likely candidates
        rows.sort(key=lambda m: -(m["liq"] or 0))
        passing = []
        for m in rows:
            n_eval += 1
            pre_score, pre_flags, pre_skips = score_token(m, {"mint_auth_enabled": False, "freeze_auth_enabled": False,
                                                            "top10_pct": 0, "creator_pct": 0, "insider_pct": 0,
                                                            "lp_locked_pct": 100, "rugged": False, "danger": [], "warn": []})
            rc, rc_status, hz, hz_status = None, "not_checked(failed market gates)", None, "not_checked"
            if not pre_skips:
                rc, used = rugcheck(db, m["mint"], budget)
                rc_status = "ok" if rc else ("unavailable" if used or budget[0] > 0 else "budget_exhausted")
                if m["mint"] not in held:
                    if limiter.credits_used_today(db) + limiter.STATS["credits"] >= limiter.daily_credit_budget():
                        hz, h_used = {"status": "credit_budget_exhausted"}, False
                    else:
                        hz, h_used = helius_check(db, m["mint"], m.get("pair"), rc, h_budget, h_slots)
                    hz_status = (hz or {}).get("status") or ("unavailable" if h_used else "budget_exhausted")
                else:
                    hz_status = "skipped_already_traded"
            if m["mint"] in held:
                score, flags, skips = (pre_score, pre_flags, ["already_traded"]) if rc is None else score_token(m, rc, hz)
                skips = ["already_traded"]
            elif rc is None and pre_skips:
                score, flags, skips = pre_score, pre_flags + ["rugcheck:not_checked"], pre_skips
            else:
                score, flags, skips = score_token(m, rc, hz)
                if rc_status == "budget_exhausted":
                    skips = [s.replace("holder_data_unavailable(cannot verify)", "holder_data_budget_exhausted") for s in skips]
                    skips = [s.replace("rugcheck_unavailable(cannot verify)", "rugcheck_budget_exhausted") for s in skips]
            if not skips and score < C["PASS_SCORE"]:
                skips.append(f"score_below_{C['PASS_SCORE']}({score:g})")
            # Safer: once the daily Helius credit cap is hit, do not open new paper positions
            # (exit checks already ran, and do not use Helius).
            cap_hit = ((hz or {}).get("status") == "credit_budget_exhausted"
                       or limiter.credits_used_today(db) + limiter.STATS["credits"] >= limiter.daily_credit_budget())
            if not skips and cap_hit:
                skips.append("helius:budget")
                flags.append("helius:budget")
            decision = "skip" if skips else "pass"
            def _auth(k):
                v = None if rc is None else rc.get(k)
                if v is None and hz:
                    v = hz.get(k)
                return None if v is None else int(v)
            def _h(k):
                return None if not hz else hz.get(k)
            ev_id = db.execute("""INSERT INTO evaluations(scan_id,ts,mint,symbol,name,pair,dex,sources,price,liquidity_usd,fdv,mcap,age_min,
                vol_5m,vol_1h,buys_5m,sells_5m,buys_1h,sells_1h,mint_auth_enabled,freeze_auth_enabled,top10_pct,creator_pct,insider_pct,
                lp_locked_pct,rc_danger,rc_warn,rc_status,flags,score,decision,reasons,
                helius_status,helius_top10_pct,helius_creator_pct,early_buy_pct,early_wallets,early_hold_pct,creator_sold_pct,price_fetched_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scan_id, now(), m["mint"], m["symbol"], m["name"], m["pair"], m["dex"], ",".join(m["sources"] + [m["src"]]), m["price"], m["liq"],
                 m["fdv"], m["mcap"], m["age_min"], m["vol_5m"], m["vol_1h"], m["buys_5m"], m["sells_5m"], m["buys_1h"], m["sells_1h"],
                 _auth("mint_auth_enabled"), _auth("freeze_auth_enabled"),
                 (None if rc is None else rc.get("top10_pct")), (None if rc is None else rc.get("creator_pct")),
                 (None if rc is None else rc.get("insider_pct")), (None if rc is None else rc.get("lp_locked_pct")),
                 None if rc is None else ",".join(rc.get("danger") or []), None if rc is None else ",".join(rc.get("warn") or []), rc_status,
                 j(flags), score, decision, "; ".join(skips),
                 hz_status, _h("top10_pct"), _h("creator_pct"), _h("early_buy_pct"), _h("early_wallets"),
                 _h("early_hold_pct"), _h("creator_sold_alloc_pct") if _h("creator_sold_alloc_pct") is not None else _h("creator_sold_supply_pct"),
                 m.get("fetched_at"))).lastrowid
            if decision == "pass":
                passing.append((score, m))
        db.commit()
        # open top-scoring passers up to the cap, through the account, stale-data and fresh-price guards
        passing.sort(key=lambda x: (-x[0], -(x[1]["liq"] or 0)))
        acct = account.active(db)
        def _skip(m, why):
            db.execute("UPDATE evaluations SET decision='skip',reasons=? WHERE scan_id=? AND mint=?", (why, scan_id, m["mint"]))
            print(f"  SKIP  {m['symbol']:<12} {why}")
        if passing:
            age = now() - t0
            fresh, fresh_at = {}, now()
            if age <= C["MAX_SCAN_AGE_AT_ENTRY_SEC"]:
                fresh = pairprice.fetch_pairs_by_address([m["pair"] for _, m in passing[:C["MAX_NEW_POSITIONS_PER_SCAN"]]])
                fresh_at = now()
            for i, (score, m) in enumerate(passing):
                if i >= C["MAX_NEW_POSITIONS_PER_SCAN"]:
                    _skip(m, f"scan_position_cap({C['MAX_NEW_POSITIONS_PER_SCAN']})"); continue
                if not acct:
                    _skip(m, "no_active_account(awaiting reset)"); continue
                if age > C["MAX_SCAN_AGE_AT_ENTRY_SEC"]:
                    _skip(m, f"stale_scan({age}s > {C['MAX_SCAN_AGE_AT_ENTRY_SEC']}s)"); continue
                fp = pairprice.pair_for(fresh, m["pair"], m["mint"])      # the candidate's own pair, never another pool
                spot = fnum(fp.get("priceUsd")) if fp else None
                fliq = fnum((fp.get("liquidity") or {}).get("usd")) if fp else None
                if not spot:
                    _skip(m, "fresh_pair_price_unavailable"); continue
                pool_why = entry_pool_skip(fp.get("dexId") if fp else m.get("dex"), fliq)
                if pool_why:
                    _skip(m, pool_why); continue
                drift = (spot / m["price"] - 1) * 100
                if abs(drift) > C["MAX_ENTRY_PRICE_DRIFT_PCT"]:
                    _skip(m, f"price_drift({drift:+.1f}% vs eval, fetched {fresh_at - (m.get('fetched_at') or fresh_at)}s apart)"); continue
                size, why, b = account.size_for(db)
                if not size:
                    _skip(m, why); continue
                wait = int(C.get("CONFIRM_WAIT_SEC", 90))
                pid = confirm.queue(db, scan_id, acct["account_id"], m, score, spot, fliq, fresh_at, wait)
                if not pid:
                    _skip(m, "already_traded_or_pending"); continue
                db.execute("UPDATE evaluations SET decision='queued',reasons=? WHERE scan_id=? AND mint=?",
                           (f"confirm_wait({wait}s)", scan_id, m["mint"]))
                n_open += 1
                db.commit()
        db.commit()
        b = account.check(db)
        if b:
            print(f"  ACCOUNT #{b['account_id']} equity ${b['equity']:,.2f} (realized ${b['realized']:+,.2f}, open ${b['unrealized']:+,.2f}), "
                  f"cash ${b['cash']:,.2f}, open cost ${b['open_cost']:,.2f} in {b['n_open']} positions, review armed={b['armed']}")
        else:
            print("  ACCOUNT: none active (busted; awaiting reset command); exits only")
    except Exception:
        ERRORS.append(redact(traceback.format_exc()[-1500:]))
        print("ERROR during scan:\n" + ERRORS[-1])
    finally:
        db.execute("UPDATE scans SET finished_at=?,candidates=?,evaluated=?,opened=?,closed=?,source_status=?,errors=? WHERE id=?",
                   (now(), len(cands), n_eval, n_open, n_closed, j(SRC), "\n".join(ERRORS) or None, scan_id))
        db.commit()
    skipped = n_eval - n_open
    print(f"[scan {scan_id}] evaluated {n_eval}, queued {n_open}, skipped {skipped}, closed {n_closed}")
    print("  sources: " + ", ".join(f"{k} ok={v['ok']} fail={v['fail']}" for k, v in SRC.items()))
    h_ok = sum(v["ok"] for k, v in SRC.items() if k.startswith("helius:"))
    h_fail = sum(v["fail"] for k, v in SRC.items() if k.startswith("helius:"))
    if not helius_key_present():
        print("  helius: unavailable (no HELIUS_API_KEY) — used public sources only")
    else:
        print(f"  helius: {h_ok + h_fail} requests ({h_ok} ok, {h_fail} failed); key not logged")
    snap = limiter.snapshot()
    by = snap.get("http_429_by") or {}
    extra = ("  by bucket: " + ", ".join(f"{k}={v}" for k,v in by.items())) if by else ""
    print(f"  HTTP 429 count this scan: {snap['http_429']}  (retries {snap['retries']}){extra}")
    print(f"  estimated Helius credits this scan: {snap['credits']}")
    try:
        limiter.log_credits(db, scan_id, snap["credits"], "scan")
        used = limiter.credits_used_today(db)
        cap = limiter.daily_credit_budget()
        print(f"  Helius credit budget today (estimated): {used}/{cap}  (80% of 1M/month Free; month cap {int(limiter.HELIUS_MONTHLY_CREDITS * limiter.HELIUS_MONTHLY_SAFETY):,})")
    except Exception as e:
        print("  credit log skipped:", redact(e))
    try:
        alerts.notify_if_needed(db)
    except Exception as e:
        print("  alerts skipped:", redact(e))
    return 1 if ERRORS else 0


if __name__ == "__main__":
    sys.exit(main())
