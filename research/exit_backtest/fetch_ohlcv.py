"""Fetch GeckoTerminal 1-minute OHLCV for every traded pool over its hold window (+ pre-entry history).
Free public API (~30 req/min). Cached as JSON per position id. PAPER RESEARCH ONLY."""
import json, os, sqlite3, time, requests
BASE = "/workspace/exit-research"
OUT = os.path.join(BASE, "ohlcv")
db = sqlite3.connect(os.path.join(BASE, "desk.db")); db.row_factory = sqlite3.Row
rows = db.execute("SELECT id, symbol, mint, pair, opened_at, closed_at FROM positions WHERE status='closed' ORDER BY opened_at").fetchall()
s = requests.Session(); s.headers["User-Agent"] = "Mozilla/5.0 paper-research"
def get(url, params):
    for a in range(5):
        try:
            r = s.get(url, params=params, timeout=25)
            if r.status_code == 429:
                time.sleep(20 * (a + 1)); continue
            if r.status_code == 200:
                return r.json()
            return {"_status": r.status_code}
        except Exception as e:
            time.sleep(5)
    return None
for p in rows:
    f = os.path.join(OUT, f"{p['id']}.json")
    if os.path.exists(f):
        continue
    end = int(p["opened_at"]) + 6 * 3600 + 600          # full 6h window even if the desk closed early
    params = {"aggregate": 1, "limit": 1000, "before_timestamp": end, "currency": "usd", "token": p["mint"]}
    d = get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{p['pair']}/ohlcv/minute", params)
    if d and "_status" in d and d["_status"] == 422:   # token param rejected (mint not in pool?) retry base
        params.pop("token"); d = get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{p['pair']}/ohlcv/minute", params)
    candles = ((d or {}).get("data") or {}).get("attributes", {}).get("ohlcv_list") if d and "data" in d else None
    json.dump({"id": p["id"], "symbol": p["symbol"], "pair": p["pair"], "status": (d or {}).get("_status"),
               "candles": sorted(candles or [])}, open(f, "w"))
    print(p["id"], p["symbol"], len(candles or []), (d or {}).get("_status"), flush=True)
    time.sleep(2.3)
print("done")
