# Exit / rescore backtest (research only, not used by the desk)

1. Copy `desk.db` from the `data` branch to `/workspace/exit-research/desk.db`.
2. `python3 fetch_ohlcv.py` — GeckoTerminal 1-minute candles per closed position (keyless, slow: ~2-6 requests/min).
3. `python3 feature_check.py` — which live features predict the next 30 minutes.
4. `python3 run_grid.py` — fixed-rule and rescore grids, train = first 60% by open time, test = rest.
5. `python3 robust.py` — recommended setup, ablations, parameter neighborhood, other split points, time folds.

`backtest.simulate` calls the live `rescore.decide` once per 1-minute bar. Fills: entry at the desk's real slippage,
3% exit haircut, +2% on stop exits, gap fills at the bar open, crash-through fills halfway to the bar low.
Liquidity-drain / collapse exits use the desk's realized result. Paths are hard-coded to /workspace/exit-research.
