# Practice Desk - PAPER TRADING ONLY

A practice scanner for brand-new Solana tokens. **No real money, wallets, accounts, logins, API keys, referral links or
trading apps are involved.** It reads public keyless data and writes pretend trades to `desk.db` (SQLite).
Nothing here is financial advice; memecoins are extremely risky and paper fills are more generous than real ones.

## Commands
- `python3 /workspace/practice-desk/scan.py`   one scan pass (re-prices/closes open paper trades, then looks for new ones)
- `python3 /workspace/practice-desk/report.py [hours]`   plain-text report for the last 12h (default) -> also saved to `reports/YYYY-MM-DD.md` (Los Angeles date)
- `python3 /workspace/practice-desk/dashboard_data.py`   write `dashboard.json` for the Practice Desk page snapshot (no secrets). An agent must then update the Page; Python cannot.
- `python3 /workspace/practice-desk/run_loop.py --interval 4 --all-day`   repeat scans every 4 minutes, 24/7, until killed (lockfile `.loop.lock`, logs in `logs/`). Use `--once` for a single pass. The detached start command the watchdog should use is below.

## Data sources
Public, no key: DexScreener (token profiles, recent updates, boosts, batched token lookups), GeckoTerminal (new pools, 6 pages), RugCheck (report + summary).
Optional, from env `HELIUS_API_KEY` (read-only; the key is never written to the DB, reports or logs): on-chain top holders, early-buyer/sniper window, and whether the creator has sold. If the key is missing or Helius errors, the desk keeps using the public sources and records `helius:unavailable`.
A failed source is logged as `unknown`, never guessed. Boost/profile tokens are paid promotions - treat as extra suspicious.

## Rate limits and "full throttle"
A shared token-bucket limiter in `limiter.py` paces each host at about 80% of its published limit and backs off on HTTP 429 / Retry-After.

| Host / group | Published limit | Our pace (80%) | Source |
|---|---|---|---|
| GeckoTerminal public (`api.geckoterminal.com`) | Conflicting: swagger ~10/min; keyless docs ~5/min dynamic; support article 30/min. A test at 8/min (80% of 10) received HTTP 429, so we use the conservative keyless figure. | 4/min (80% of 5) | https://docs.coingecko.com/docs/keyless-public-api ; swagger https://api.geckoterminal.com/docs/v2/swagger.json |
| DexScreener profiles/boosts | 60/min | 48/min | https://docs.dexscreener.com/api/reference |
| DexScreener tokens/pairs | 300/min | 240/min | https://docs.dexscreener.com/api/reference |
| RugCheck no-auth | 1/s (docs). Live `X-Rate-Limit-Limit` was 15. | 0.8/s (80% of the documented 1/s) | https://fluxrpc.com/docs/rugcheck/getting-started |
| Helius RPC | 10/s on Free (assumed; plan was not in RPC headers, and the Admin usage API needs a project id we do not have) | 8/s | https://www.helius.dev/docs/billing/rate-limits |
| Helius Enhanced / DAS | 2/s on Free (assumed) | 1.6/s | same |

Helius credits (https://www.helius.dev/docs/billing/credits): standard RPC is 1 credit; `getTransactionsForAddress` is 10 credits for signatures or 10 per 100 full transactions (minimum 10). Legacy Enhanced parse costs 100 credits, so the desk no longer uses it — the early-buyer window is one full `getTransactionsForAddress` call instead. The user is on the Helius Free plan (1M credits/month). The desk will not plan to use more than 80% of that, spread evenly across the calendar month (about 25,806 estimated credits/day, 800k/month). When the daily cap is hit, Helius checks and new paper buys are skipped (`helius:budget`); exit checks keep running on public data only.

Overnight math at the 4-minute interval (11pm-7am PT = 120 scans): about 15-25 estimated credits per freshly enriched token, 50-token cap, 30-minute cache. A typical night with cache is a few thousand credits; a worst-case night with no cache and a full cap every scan is much higher, so the daily credit budget is the hard stop. At 80% of 1M over a 31-day month that is about 25,800 credits/day.

The 4-minute loop is a single long-running process, not a new agent every cycle. It now runs all day under the daily Helius cap (31 × 25,806 ≈ 800,000 credits/month, under the 1M Free allowance).

Paper buy and sell alerts: after any scan that opened or closed positions (and on retry of a failed post), the desk sends one JSON batch to a webhook. The secret lives in `.webhook_secret` (mode 600) and is never logged.

Detached all-day start command (kill any old loop first), plus the on-box watchdog:

```
mkdir -p /workspace/practice-desk/logs
nohup python3 -u /workspace/practice-desk/run_loop.py --interval 4 --all-day >> /workspace/practice-desk/logs/loop.stdout 2>&1 &
nohup python3 -u /workspace/practice-desk/watchdog.py >> /workspace/practice-desk/logs/watchdog.log 2>&1 &
```

`run_loop.py` kills `scan.py` after 180 seconds of *wall-clock* time (CONFIG `SCAN_TIMEOUT_SEC`) so a hung or post-freeze stale scan cannot block alerts or the next pass. After a long wall-clock gap it starts the next scan immediately instead of sleeping the full 4 minutes. HTTP calls already use timeouts: DexScreener/Gecko/RugCheck and Helius `(8, 25)` connect/read seconds, webhook 20s.

`watchdog.py` relaunches the loop if it dies, or if `logs/loop.heartbeat` goes stale while the box itself is still running. It cannot keep the box awake: if the VM is paused, the watchdog is paused too.

## Rules (all editable in the `CONFIG` dict at the top of `scan.py`)
- **Filters (skip if failed):** age 10 min-24 h; liquidity >= $10k; >= 30 txns in 1h; 1h buy ratio between 0.40 and 0.85;
  mint/freeze authority must be disabled; top-10 holders (excluding pool/locker accounts) <= 50% (higher of RugCheck vs Helius when both exist);
  creator holds <= 10%; no RugCheck "danger" risk; holder/authority data from RugCheck or Helius must be available.
  With Helius: skip if non-pool wallets bought > 35% of supply in the first ~32 slots (~13s) after the pool's first tx, if those early wallets still hold > 25%,
  if 4 or fewer wallets bought >= 20% in that window (bundle/sniper), or if the creator sold >= 50% of their allocation or >= 3% of supply.
- **Score (max 145, pass >= 65):** liquidity 15/+10 at $30k, age 15m-6h 10, 1h volume >= half of liquidity 10, buy ratio 0.50-0.75 10,
  >= 100 txns/1h 10, mint off 10, freeze off 10, top-10 <= 30% 15 (<= 50% 5), creator <= 5% 10, LP locked/burned >= 90% 10,
  early buyers now hold <= 10% +10, creator has not sold +10; penalties: insider networks > 20% of supply -10, RugCheck warnings -5, elevated early buying -10.
- **Entries:** $1,000 per position (positions opened before Dec 2 12:36 PM PT were $100), best-scoring passers first, max 5 new per scan, one position per token ever. 3% assumed slippage each side.
- **Exits (checked at each scan):** +100% take profit, -25% stop, 6h max hold, liquidity < $2k (rug), or pair unreadable 3 scans in a row (closed at 0).
  Because scans are hours apart overnight, exits fill at the price seen at scan time, which can be well beyond the trigger.

## Files
`scan.py`, `report.py`, `run_loop.py`, `watchdog.py`, `limiter.py`, `alerts.py`, `common.py`, `helius_checks.py`, `desk.db` (tables: scans, evaluations, positions, price_log, rc_cache, helius_cache, helius_credit_log, trade_alerts), `reports/`, `logs/`. Webhook secret: `.webhook_secret` (not logged).

## GitHub Actions desk (the live one)
The desk runs in `.github/workflows/desk.yml` (cron every 30 min + manual dispatch, one run at a time, ~5h40m job). `ci_loop.py` runs the discovery scan every 4 min (180 s timeout each) and, in the same process, a fast exit loop (`fast_exit.py`, every ~25 s) that batch-reprices open positions via DexScreener and applies stop/take-profit/liquidity exits and alerts immediately. State (`desk.db`) lives on the single-commit `data` branch (force-pushed every 3 scans, after fast exits, and at job end). Secrets: `HELIUS_API_KEY`, `WEBHOOK_SECRET`, `WEBHOOK_URL`. `sync_from_github.sh` pulls the latest DB to a box for `report.py` / `dashboard_data.py`. A `DISABLED` file on a box stops its local loop/watchdog/scan.
