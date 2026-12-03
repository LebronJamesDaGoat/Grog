"""Shared token-bucket rate limiter (about 80% of each service's published limit).

The Helius API key is never read, logged, or placed in a URL here.
"""
import random, time, threading
from collections import defaultdict

# Published limits (see README for sources) and the 80% pace we actually use.
# `rate` is tokens per second; `burst` is the bucket size.
LIMITS = {
    # Official Public API swagger on api.geckoterminal.com: ~10 calls/min.
    # CoinGecko keyless docs say ~5/min (dynamic); support article says 30/min for "the free API".
    # We pace at 80% of the host's own swagger (10/min). 429s still back off.
    "api.geckoterminal.com": {
        "rate": 4 / 60, "burst": 1,
        "published": "~5/min keyless (dynamic); swagger also says ~10/min; support article 30/min",
        "pace": "4/min (80% of the conservative keyless ~5/min)",
        "source": "https://docs.coingecko.com/docs/keyless-public-api (host we call); swagger 10/min 429'd at 8/min",
    },
    # DexScreener has two official groups on the same host.
    "api.dexscreener.com#lists": {
        "rate": 48 / 60, "burst": 4,
        "published": "60/min", "pace": "48/min (80%)",
        "source": "https://docs.dexscreener.com/api/reference (token-profiles, token-boosts)",
    },
    "api.dexscreener.com#pairs": {
        "rate": 240 / 60, "burst": 8,
        "published": "300/min", "pace": "240/min (80%)",
        "source": "https://docs.dexscreener.com/api/reference (tokens/pairs/search)",
    },
    # FluxRPC no-auth docs: 1 req/s. Live header X-Rate-Limit-Limit=15 reset ~1s;
    # we stay at 80% of the published 1/s so we do not depend on the undocumented 15.
    "api.rugcheck.xyz": {
        "rate": 0.8, "burst": 1,
        "published": "1/s (no-auth)", "pace": "0.8/s (80%)",
        "source": "https://fluxrpc.com/docs/rugcheck/getting-started",
    },
    # Plan could not be read from RPC headers or Admin API (needs a project id).
    # Assumed Free: 10 RPC/s, 2 Enhanced+DAS/s, 1M credits/month.
    "helius#rpc": {
        "rate": 8.0, "burst": 4,
        "published": "10/s RPC (Free, assumed)", "pace": "8/s (80%)",
        "source": "https://www.helius.dev/docs/billing/rate-limits",
    },
    "helius#enhanced": {
        "rate": 1.6, "burst": 1,
        "published": "2/s Enhanced & DAS (Free, assumed)", "pace": "1.6/s (80%)",
        "source": "https://www.helius.dev/docs/billing/rate-limits",
    },
}

# Assumed Free-tier monthly credits (plan was not detectable).
HELIUS_MONTHLY_CREDITS = 1_000_000
HELIUS_MONTHLY_SAFETY = 0.80  # do not plan to use more than 80% of the month

STATS = {
    "http_429": 0,
    "retries": 0,
    "calls": defaultdict(int),
    "credits": 0,
    "http_429_by": defaultdict(int),
}


class TokenBucket:
    def __init__(self, rate, burst):
        self.rate = float(rate)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.ts = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self):
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.burst, self.tokens + (now - self.ts) * self.rate)
                self.ts = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate if self.rate > 0 else 1
            time.sleep(min(max(wait, 0.01), 30))


_buckets = {name: TokenBucket(cfg["rate"], cfg["burst"]) for name, cfg in LIMITS.items()}


def bucket_for(url):
    host = url.split("/")[2]
    path = url.split(host, 1)[-1]
    if host == "api.dexscreener.com":
        if any(p in path for p in ("/tokens/", "/token-pairs/", "/latest/dex/pairs", "/latest/dex/search")):
            return "api.dexscreener.com#pairs"
        return "api.dexscreener.com#lists"
    if host in ("mainnet.helius-rpc.com", "api.helius.xyz"):
        if "/v0/transactions" in path or "/v0/addresses/" in path or "/v1/parsed-events" in path:
            return "helius#enhanced"
        return "helius#rpc"
    return host


def acquire(name):
    b = _buckets.get(name)
    if b:
        b.acquire()
        STATS["calls"][name] += 1


def record_429(bucket=None):
    STATS["http_429"] += 1
    STATS["retries"] += 1
    if bucket:
        STATS["http_429_by"][bucket] += 1


def backoff_429(headers, attempt, bucket=None):
    """Honor Retry-After; otherwise 1s, 2s, 4s… max 30s with ±25% jitter (Helius docs)."""
    record_429(bucket)
    ra = None
    if headers is not None:
        raw = headers.get("Retry-After")
        if raw:
            try:
                ra = float(raw)
            except (TypeError, ValueError):
                ra = None
    if ra is not None:
        delay = min(max(ra, 0.5), 30)
    else:
        delay = min(2 ** attempt, 30)
    time.sleep(delay * random.uniform(0.75, 1.25))


def add_credits(n, note=""):
    STATS["credits"] += int(n or 0)


def estimate_gtfa_credits(result):
    """getTransactionsForAddress: 10 credits flat for signatures; 10 per 100 full txs, min 10."""
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not data:
        return 10
    if isinstance(data[0], dict) and "transaction" in data[0]:
        return 10 * max(1, (len(data) + 99) // 100)
    return 10


def daily_credit_budget():
    """80% of 1M credits, spread evenly across the calendar month (Los Angeles date)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Los_Angeles"))
    # days in this month
    if today.month == 12:
        dim = 31
    else:
        from calendar import monthrange
        dim = monthrange(today.year, today.month)[1]
    return int(HELIUS_MONTHLY_CREDITS * HELIUS_MONTHLY_SAFETY / dim)


def credits_used_today(db):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    start = datetime.now(ZoneInfo("America/Los_Angeles")).replace(hour=0, minute=0, second=0, microsecond=0)
    row = db.execute("SELECT COALESCE(SUM(credits),0) FROM helius_credit_log WHERE ts>=?",
                     (int(start.timestamp()),)).fetchone()
    return int(row[0] if row else 0)


def log_credits(db, scan_id, credits, note=""):
    if not credits:
        return
    db.execute("INSERT INTO helius_credit_log(ts,scan_id,credits,note) VALUES(?,?,?,?)",
               (int(time.time()), scan_id, int(credits), note[:200]))
    db.commit()


def snapshot():
    return {
        "http_429": STATS["http_429"],
        "retries": STATS["retries"],
        "credits": STATS["credits"],
        "calls": dict(STATS["calls"]),
        "http_429_by": dict(STATS["http_429_by"]),
    }


def format_limits():
    lines = []
    for name, cfg in LIMITS.items():
        lines.append(f"  {name}: published {cfg['published']} -> pace {cfg['pace']}")
    return "\n".join(lines)
