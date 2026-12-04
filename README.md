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
- **Filters (skip if failed):** age 3 min-48 h; liquidity >= $5k; >= 15 txns in 1h; 1h buy ratio between 0.40 and 0.85. If the DexScreener batch (or GeckoTerminal) has no pool depth, a fresh DexScreener pair read (and, if needed, other pools for the mint) is used; the token is still skipped when liquidity cannot be determined. A live trial of the 3-minute minimum age started 10:40 PM PT Dec 2, 2026 and runs through 12:00 PM PT Dec 3, 2026.
  mint/freeze authority must be disabled; top-10 holders (excluding pool/locker accounts) <= 50% (higher of RugCheck vs Helius when both exist);
  creator holds <= 10%; no RugCheck "danger" risk; holder/authority data from RugCheck or Helius must be available.
  With Helius: skip if non-pool wallets bought > 35% of supply in the first ~32 slots (~13s) after the pool's first tx, if those early wallets still hold > 25%,
  if 4 or fewer wallets bought >= 20% in that window (bundle/sniper), or if the creator sold >= 50% of their allocation or >= 3% of supply.
- **Score (max 145, pass >= 65):** liquidity 15/+10 at $30k, age 15m-6h 10, 1h volume >= half of liquidity 10, buy ratio 0.50-0.75 10,
  >= 100 txns/1h 10, mint off 10, freeze off 10, top-10 <= 30% 15 (<= 50% 5), creator <= 5% 10, LP locked/burned >= 90% 10,
  early buyers now hold <= 10% +10, creator has not sold +10; penalties: insider networks > 20% of supply -10, RugCheck warnings -5, elevated early buying -10.
- **Entries:** 6% of current equity per position (4.5% step-down if aggregate unrealized is weak; see sizing below). Best-scoring passers first, max 5 new per scan, one position per token ever. A passer is not bought immediately: it is queued and re-checked ~90s later in the 10s fast-exit loop (price within -10% / +25% of the pass price, liquidity not down 10%, 5-minute buy ratio still >= 0.45). Failures are skipped as `confirm_failed:<why>`. Fills use the constant-product model plus a 1% fee.
- **Exits (checked every ~10s in the fast-exit loop, and again on each discovery scan):** +100% take profit, -25% stop, 6h max hold, liquidity < $2k (rug), liquidity drain (pool depth down 25% from entry, or 15% within 30s), or pair unreadable 3 scans in a row (closed at 0). Exits fill at the price seen at check time, with a modeled impact.

## Dynamic position management (rescore) — ON (with adding to winners)

`rescore.py` re-evaluates every open position about once a minute inside the fast exit loop, using the
DexScreener pair row that loop already fetches (no extra API calls). The entry score is only a starting prior that
fades out over the first hour. Each cycle builds a live score (about -100..+100) from:

- 5m and ~15m price change (a 5m jump of 10%+ counts as exhaustion, not strength; spikes faded in the backtest),
- 5m buy/sell transaction pressure, volume trend (5m vs the 1h average),
- volatility (range of the last 15 minutes of this process's own price ticks) and drawdown from the position's peak,
- liquidity change vs entry (weight 0 until it can be backtested).

What the score drives (pure function `rescore.decide`, shared with the backtest):

| Situation | Action |
|---|---|
| score <= `RESCORE_EXIT_BELOW` (-40) and the trade is below `RESCORE_EXIT_IF_PNL_BELOW_PCT` (+10%) | sell all (`rescore_exit`) |
| score <= `RESCORE_TIGHTEN_BELOW` (-25) | pull the stop up under the price (room = max 8%, 3x volatility) |
| price reaches `RESCORE_TP_PCT` (+100%) and score < `RESCORE_STRONG_ABOVE` (30) | sell all (`rescore_tp`) |
| price reaches +100% and score >= 30 | sell half, keep a runner with its stop at max(entry +50%, peak -35%) |
| optional: `RESCORE_ADD_FRAC` > 0 | add once to a winner (+30%, score >= 15, first 2h), sized by the normal sizer and exposure cap |
| optional: `RESCORE_SPIKE_SELL_FRAC`, `RESCORE_SCALE_AT_PCT`, `RESCORE_TRAIL_ARM_PCT` | sell into spikes / early scale / pre-TP trail (all off; they cut winners in the backtest) |

Stops only move up. The -25% hard stop, liquidity-drain, liquidity-collapse and 6h max-hold rules stay in force.
Partial sells bank `partial_proceeds_usd` (counted in equity and in the final P&L) and are logged in
`position_actions`; trade alerts get `SELL_PARTIAL` / `ADD` actions.

Backtest (Dec 4, 2026; 101 closed desk trades, GeckoTerminal 1-minute candles, desk fill model, first 60% by time to
choose settings, last 40% to test): baseline train -$49 / test -$120 per $40 a trade; rescore train +$137 / test +$76;
average loser -$6.60 vs -$13.06; max drawdown -$71 vs -$217. Research scripts live in `research/exit_backtest/`.

Turned on Dec 4, 2026 with `"RESCORE_ENABLED": True` and `"RESCORE_ADD_FRAC": 0.5` (add half the original size once to a winner). Existing open positions are rescored from the next cycle using stored entry/peak/opened_at; missing in-process price ticks are treated as neutral, so a restart does not mass-exit for lack of history.

## Files
`scan.py`, `report.py`, `run_loop.py`, `watchdog.py`, `limiter.py`, `alerts.py`, `common.py`, `helius_checks.py`, `desk.db` (tables: scans, evaluations, positions, price_log, rc_cache, helius_cache, helius_credit_log, trade_alerts), `reports/`, `logs/`. Webhook secret: `.webhook_secret` (not logged).

## GitHub Actions desk (the live one)
The desk runs in `.github/workflows/desk.yml` (cron every 30 min + manual dispatch, one run at a time, ~5h40m job). `ci_loop.py` runs the discovery scan every 4 min (180 s timeout each) and, in the same process, a fast exit loop (`fast_exit.py`, every ~10 s) that batch-reprices open positions via DexScreener, applies stop/take-profit/liquidity-drain exits, confirms queued entries, and posts alerts immediately. State (`desk.db`) lives on the single-commit `data` branch (force-pushed every 3 scans, after fast exits, and at job end). Secrets: `HELIUS_API_KEY`, `WEBHOOK_SECRET`, `WEBHOOK_URL`. `sync_from_github.sh` pulls the latest DB to a box for `report.py` / `dashboard_data.py`. A `DISABLED` file on a box stops its local loop/watchdog/scan.

## Accounts, sizing and guards (since Dec 2, 2026 post-mortem)
- Every paper account starts at **$1,000** (`accounts` table; `positions.account_id`). Equity = start + realized + unrealized (open positions marked at the last price with a modeled exit fill). Cash = equity - open cost basis.
- Sizing: each buy = **6% of current equity**, total open cost <= **50% of equity** (~8 slots), never more than cash, nothing under $5.
  Step-down: before each new buy, aggregate unrealized P&L of the account's open positions (marked at the latest prices the desk has, with modeled exit fills) is compared to current equity. If it is at or below **-5% of equity**, new buys are **4.5%** of equity. The 4.5% mode is stored on the account (`accounts.size_mode`, survives job restarts) and stays in force until aggregate unrealized recovers **above -2% of equity**, then sizing returns to 6%. Mode changes are logged in `account_events` as `size_mode_stepdown` / `size_mode_full` (status `logged`, not posted to the review webhook). Each buy log line and `positions.entry_risk_pct` record the size % used.
- Fills: constant-product price impact (size / (liquidity/2)) plus a 1% fee/spread allowance, on entry and exit (`FILL_MODEL`, `FEE_PCT`).
- Stale-data guard: no buys if the scan has run > 90s by the time it buys; a fresh price is fetched just before each fill and the buy is skipped if it differs > 3% from the evaluation price. Fetch times are stored (`evaluations.price_fetched_at`, `positions.price_fetched_at`).
- Momentum filter: skip when 5-minute volume >= 30% of pool liquidity. Rug gates unchanged.
- Entry confirmation: after a coin passes every gate, it is queued (`pending_entries`) and re-checked ~90s later in the fast-exit loop (batched with open-position reprices). The buy happens only if price is within -10% / +25% of the pass spot, liquidity has not dropped 10%, and 5-minute buy pressure still holds (ratio >= 0.45). Otherwise it is skipped as `confirm_failed:<why>`. Sizing, the 5-per-scan cap, cash and the 50% exposure cap are applied at confirm time.
- Liquidity-drain exit: every ~10s, close (`liq_drain`) if pool liquidity is down 25% from entry, or down 15% versus the peak seen in the last 30s. Existing stop, take-profit, $2k collapse and max-hold exits remain.
- Drawdown review: when equity <= 50% of the account's `reference_equity`, one `drawdown_review` event is POSTed (deduped per arm cycle in `account_events`); trading continues. It re-arms only on reset or `account.rearm()` after Alex approves changes.
- Bust: equity <= $0 or cash < $5 -> no new buys, all open positions closed at the current price (modeled fills), account marked `busted`, one `account_bust` event POSTed. The code never resets on its own.
- Events go to `REVIEW_WEBHOOK_URL` with `Authorization: Bearer $REVIEW_WEBHOOK_SECRET` (Actions secrets), body `{event, account_id, equity, reference_equity, ts, ts_pt}`. Without the secret, events are stored as `no_secret`, retried when it appears, and expire after 6h.
- A mint is never traded twice across accounts (`positions.mint` is unique).

## Reset command
Run from the box after the account summary Page is written:

```
cd /workspace/grog-repo && ./request_reset.sh "account #N summary written"
```

This commits `control/reset_request.json` (`{"request_id": "reset-<UTC time>", ...}`) to `main` with `gh api`. The running Actions desk polls it every ~60s (and at job start), applies each `request_id` exactly once (`control_requests` table): closes the active or busted account's open positions at current prices (modeled fills; archive closes are not sent as trade alerts), marks it `archived` (or keeps `busted`) with `end_equity`, starts account N+1 at $1,000 with the review armed, and publishes desk.db to the `data` branch. Verify with `/workspace/practice-desk/sync_from_github.sh` then `SELECT * FROM accounts`.

Alternative when no run is active: `gh workflow run desk.yml -R LebronJamesDaGoat/Grog -f reset=true` (applies at that run's start; a queued dispatch can be replaced by a later cron run, so prefer the request file).
