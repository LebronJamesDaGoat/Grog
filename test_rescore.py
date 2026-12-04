#!/usr/bin/env python3
"""Tests for the continuous rescore of open positions (PAPER TRADING ONLY; no network)."""
import sqlite3
import unittest

import account
import alerts
import rescore
import scan
from common import SCHEMA


def cfg(**kw):
    c = dict(rescore.DEFAULTS); c["RESCORE_ENABLED"] = True; c.update(kw); return c


NEUTRAL = {"m5": 0.0, "m15": 0.0, "press": 0.0, "vtrend": 0.0, "atr": 0.02, "liq_chg": None}
HEALTHY = {"m5": 0.06, "m15": 0.30, "press": 0.9, "vtrend": 1.0, "atr": 0.02, "liq_chg": 0.1}   # steady climb
SPIKE = {"m5": 0.25, "m15": 0.50, "press": 0.9, "vtrend": 2.0, "atr": 0.12, "liq_chg": 0.1}     # blow-off candle
WEAK = {"m5": -0.20, "m15": -0.40, "press": -0.9, "vtrend": -1.0, "atr": 0.12, "liq_chg": -0.2}


def st(**kw):
    base = {"entry": 1.0, "price": 1.0, "peak": 1.0, "stop": 0.75, "held_min": 30, "prior_score": 110,
            "scaled": False, "added": False}
    base.update(kw); return base


class Decide(unittest.TestCase):
    def test_score_bounds_and_direction(self):
        w = rescore.DEFAULTS["RESCORE_W"]
        hi = rescore.score(HEALTHY, 0.3, 1.3, 130, w)
        spike = rescore.score(SPIKE, 0.3, 1.3, 130, w)
        lo = rescore.score(WEAK, -0.1, 1.3, 90, w)
        self.assertGreater(hi, 20); self.assertLess(lo, -50)
        self.assertLess(spike, hi)                    # a blow-off 5m candle is exhaustion, not strength
        for x in (hi, spike, lo):
            self.assertLessEqual(abs(x), 100)

    def test_weak_score_exits_loser(self):
        d = rescore.decide(st(price=0.9, peak=1.3), WEAK, cfg(RESCORE_EXIT_BELOW=-40))
        self.assertTrue(d["exit"].startswith("rescore_exit"))
        self.assertIsNone(rescore.decide(st(price=0.9, peak=1.3), WEAK, cfg(RESCORE_EXIT_BELOW=-999))["exit"])

    def test_weak_score_does_not_exit_a_winner_but_tightens(self):
        d = rescore.decide(st(price=1.6, peak=1.8, entry=1.0), WEAK, cfg(RESCORE_EXIT_BELOW=-40, RESCORE_TIGHTEN_BELOW=-25))
        self.assertIsNone(d["exit"])
        self.assertGreater(d["stop"], 1.0)            # pulled up above entry (room scales with volatility)

    def test_tp_point_neutral_sells_all(self):
        d = rescore.decide(st(price=2.1, peak=2.1), NEUTRAL, cfg(RESCORE_TP_PCT=100, RESCORE_STRONG_ABOVE=20))
        self.assertTrue(d["exit"].startswith("rescore_tp"))

    def test_tp_point_healthy_keeps_a_runner(self):
        c = cfg(RESCORE_TP_PCT=100, RESCORE_STRONG_ABOVE=15, RESCORE_TP_STRONG_SELL_FRAC=0.5, RESCORE_RUNNER_LOCK_PCT=50)
        d = rescore.decide(st(price=2.1, peak=2.1), HEALTHY, c)
        self.assertIsNone(d["exit"]); self.assertEqual(d["scale_frac"], 0.5); self.assertTrue(d.get("runner"))
        self.assertGreaterEqual(d["stop"], 1.5)       # runner can't give back below +50%

    def test_runner_trails_from_peak(self):
        c = cfg(RESCORE_TP_PCT=100, RESCORE_RUNNER_LOCK_PCT=50, RESCORE_RUNNER_TRAIL_PCT=35, RESCORE_TIGHTEN_BELOW=-999)
        d = rescore.decide(st(price=2.8, peak=3.0, stop=1.5, scaled=True), NEUTRAL, c)
        self.assertAlmostEqual(d["stop"], 3.0 * 0.65)
        self.assertEqual(d["scale_frac"], 0)

    def test_spike_sale_only_when_enabled_and_in_profit(self):
        off = rescore.decide(st(price=1.4, peak=1.4), SPIKE, cfg(RESCORE_SPIKE_SELL_FRAC=0.0))
        self.assertEqual(off["scale_frac"], 0)
        c = cfg(RESCORE_SPIKE_SELL_FRAC=0.5, RESCORE_SPIKE_M5_PCT=10, RESCORE_SPIKE_MIN_PNL_PCT=30)
        on = rescore.decide(st(price=1.4, peak=1.4), SPIKE, c)
        self.assertEqual(on["scale_frac"], 0.5); self.assertGreaterEqual(on["stop"], 1.02)
        self.assertEqual(rescore.decide(st(price=1.1, peak=1.1), SPIKE, c)["scale_frac"], 0)    # not up enough
        self.assertEqual(rescore.decide(st(price=1.4, peak=1.4, scaled=True), SPIKE, c)["scale_frac"], 0)

    def test_stop_never_moves_down(self):
        for f in (NEUTRAL, HEALTHY, WEAK):
            d = rescore.decide(st(price=1.0, peak=1.0, stop=0.95), f, cfg(RESCORE_EXIT_BELOW=-999))
            self.assertGreaterEqual(d["stop"], 0.95)

    def test_optional_early_scale(self):
        c = cfg(RESCORE_SCALE_AT_PCT=60, RESCORE_SCALE_FRAC=0.33, RESCORE_TP_PCT=100)
        d = rescore.decide(st(price=1.7, peak=1.7), NEUTRAL, c)
        self.assertAlmostEqual(d["scale_frac"], 0.33); self.assertGreaterEqual(d["stop"], 1.02)
        self.assertEqual(rescore.decide(st(price=1.7, peak=1.7), NEUTRAL, cfg(RESCORE_SCALE_AT_PCT=0))["scale_frac"], 0)

    def test_add_only_when_enabled_strong_and_early(self):
        self.assertEqual(rescore.decide(st(price=1.4, peak=1.4), HEALTHY, cfg(RESCORE_ADD_FRAC=0))["add_frac"], 0)
        c = cfg(RESCORE_ADD_FRAC=0.5, RESCORE_ADD_ABOVE=15, RESCORE_ADD_AT_PCT=30, RESCORE_ADD_MAX_HELD_MIN=120)
        self.assertEqual(rescore.decide(st(price=1.4, peak=1.4), HEALTHY, c)["add_frac"], 0.5)
        self.assertEqual(rescore.decide(st(price=1.4, peak=1.4, held_min=200), HEALTHY, c)["add_frac"], 0)
        self.assertEqual(rescore.decide(st(price=1.4, peak=1.4, added=True), HEALTHY, c)["add_frac"], 0)
        self.assertEqual(rescore.decide(st(price=1.4, peak=1.4), SPIKE, c)["add_frac"], 0)        # never add into a spike

    def test_entry_prior_fades(self):
        early = rescore.decide(st(held_min=0, prior_score=150), NEUTRAL, cfg())["score"]
        late = rescore.decide(st(held_min=90, prior_score=150), NEUTRAL, cfg())["score"]
        self.assertGreater(early, late)

    def test_live_features_from_dexscreener_row(self):
        pair = {"priceChange": {"m5": 10, "h1": 40}, "txns": {"m5": {"buys": 30, "sells": 10}},
                "volume": {"m5": 5000, "h1": 12000}, "liquidity": {"usd": 9000}}
        f = rescore.live_features(pair, entry_liq=10000)
        self.assertAlmostEqual(f["m5"], 0.10); self.assertAlmostEqual(f["m15"], 0.10)
        self.assertAlmostEqual(f["press"], 0.5); self.assertGreater(f["vtrend"], 0)
        self.assertAlmostEqual(f["liq_chg"], -0.1)
        f0 = rescore.live_features({})
        self.assertEqual(f0["press"], 0.0); self.assertIsNone(f0["liq_chg"])


class Manage(unittest.TestCase):
    def setUp(self):
        self._saved = dict(scan.CONFIG)
        scan.CONFIG.update({"FILL_MODEL": "flat", "SLIPPAGE_PCT": 0.0, "FEE_PCT": 0.0})
        self.db = sqlite3.connect(":memory:"); self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA); account.migrate(self.db)
        self.aid = account.active(self.db)["account_id"]
        self.db.execute("""INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,
                           status,last_price,last_liq,last_priced_at,peak_price,account_id)
                           VALUES('m1','TKN','P1',1,110,?,1.0,60,60,100000,'open',1.0,100000,?,1.0,?)""",
                        (1_000_000, 1_000_000, self.aid))
        self.db.commit()
        rescore._LAST.clear(); rescore._TICKS.clear()

    def tearDown(self):
        scan.CONFIG.clear(); scan.CONFIG.update(self._saved); self.db.close()

    def pos(self):
        return self.db.execute("SELECT * FROM positions WHERE mint='m1'").fetchone()

    def test_disabled_is_a_noop(self):
        r = rescore.manage(self.db, self.pos(), {}, 0.5, 100000, 1_000_100, say=lambda *_: None, c={"RESCORE_ENABLED": False})
        self.assertIsNone(r)
        self.assertIsNone(self.pos()["mgmt_stop"])

    def test_scale_out_banks_proceeds_and_book_stays_consistent(self):
        self.db.execute("UPDATE positions SET peak_price=1.7 WHERE mint='m1'"); self.db.commit()
        before = account.book(self.db)
        # price 1.7, neutral market data, early scale at +60% enabled -> scale 33%
        r = rescore.manage(self.db, self.pos(), {"priceChange": {"m5": 0, "h1": 0}}, 1.7, 100000,
                           1_000_000 + 1800, say=lambda *_: None, c=cfg(RESCORE_SCALE_AT_PCT=60, RESCORE_SCALE_FRAC=0.33))
        self.assertIsNone(r)
        p = self.pos()
        self.assertEqual(p["scaled_out"], 1)
        self.assertAlmostEqual(p["qty"], 60 * (1 - 0.33))
        self.assertAlmostEqual(p["partial_proceeds_usd"], 60 * 0.33 * 1.7)
        self.db.execute("UPDATE positions SET last_price=1.7 WHERE mint='m1'"); self.db.commit()
        b = account.book(self.db)
        self.assertAlmostEqual(b["unrealized"], 60 * 1.7 - 60, places=6)   # banked + remaining = whole bag
        self.assertGreater(b["equity"], before["equity"])
        ev = [e for e in alerts.pending_events(self.db) if e[1] == "SCALE"]
        self.assertEqual(len(ev), 1)
        payload = alerts.trade_payload(ev[0][2], "SCALE", self.db)
        self.assertEqual(payload["action"], "SELL_PARTIAL")

    def test_dyn_stop_fires_below_managed_stop(self):
        self.db.execute("UPDATE positions SET mgmt_stop=0.9 WHERE mint='m1'"); self.db.commit()
        r = rescore.manage(self.db, self.pos(), {}, 0.89, 100000, 1_000_100, say=lambda *_: None, c=cfg())
        self.assertTrue(r.startswith("dyn_stop"))

    def test_rescore_exit_on_collapsing_data(self):
        pair = {"priceChange": {"m5": -25, "h1": -50}, "txns": {"m5": {"buys": 2, "sells": 40}},
                "volume": {"m5": 100, "h1": 12000}}
        self.db.execute("UPDATE positions SET peak_price=1.3 WHERE mint='m1'"); self.db.commit()
        r = rescore.manage(self.db, self.pos(), pair, 0.95, 100000, 1_000_000 + 3600, say=lambda *_: None,
                           c=cfg(RESCORE_EXIT_BELOW=-40))
        self.assertTrue(r and r.startswith("rescore_exit"), r)

    def test_rescore_runs_once_per_interval(self):
        c = cfg()
        rescore.manage(self.db, self.pos(), {}, 1.0, 100000, 1_000_100, say=lambda *_: None, c=c)
        first = self.pos()["mgmt_at"]
        rescore.manage(self.db, self.pos(), {}, 1.0, 100000, 1_000_110, say=lambda *_: None, c=c)
        self.assertEqual(self.pos()["mgmt_at"], first)


class FastLoop(unittest.TestCase):
    """fast_exit.check_once with RESCORE_ENABLED: scale-out on a winner, fixed TP disabled, close PnL includes banked proceeds."""
    def setUp(self):
        self._saved = dict(scan.CONFIG)
        scan.CONFIG.update({"FILL_MODEL": "flat", "SLIPPAGE_PCT": 0.0, "FEE_PCT": 0.0, "TAKE_PROFIT_PCT": 100,
                            "STOP_LOSS_PCT": -25, "LIQ_COLLAPSE_USD": 2000, "MAX_HOLD_HOURS": 6,
                            "RESCORE_ENABLED": True, "RESCORE_FIXED_TP_PCT": None})
        rescore._LAST.clear(); rescore._TICKS.clear()

    def tearDown(self):
        scan.CONFIG.clear(); scan.CONFIG.update(self._saved)
        import fast_exit; fast_exit._LIQ_HIST.clear()

    def _db(self):
        import os, tempfile
        from common import now
        fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
        db = sqlite3.connect(path); db.row_factory = sqlite3.Row
        db.executescript(SCHEMA); account.migrate(db)
        aid = account.active(db)["account_id"]
        t0 = now() - 1800
        db.execute("""INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,
                      status,last_price,last_liq,last_priced_at,peak_price,account_id)
                      VALUES('w','WIN','pW',1,130,?,1.0,60,60,100000,'open',1,100000,?,1.0,?)""", (t0, t0, aid))
        db.commit(); db.close()
        return path

    def _run(self, path, price, row):
        from unittest.mock import patch
        import fast_exit
        pr = dict(row, pairAddress="pW", baseToken={"address": "w"}, priceUsd=str(price), liquidity={"usd": 100000})
        rescore._LAST.clear()
        with patch.object(fast_exit, "DB_PATH", path), patch.object(fast_exit, "fetch_fast_pairs", lambda a: {"pW": pr}), \
             patch.object(alerts, "post_batch", lambda *a, **k: 0):
            return fast_exit.check_once(say=lambda *_: None)

    def _pos(self, path):
        db = sqlite3.connect(path); db.row_factory = sqlite3.Row
        p = dict(db.execute("SELECT * FROM positions WHERE mint='w'").fetchone()); db.close(); return p

    def test_tp_point_with_quiet_data_sells_everything(self):
        import os
        scan.CONFIG.update({"RESCORE_TP_PCT": 100, "RESCORE_STRONG_ABOVE": 20})
        path = self._db()
        try:
            quiet = {"priceChange": {"m5": 0, "h1": 0}, "txns": {"m5": {"buys": 5, "sells": 5}}, "volume": {"m5": 100, "h1": 1200}}
            self._run(path, 2.2, quiet)
            p = self._pos(path)
            self.assertEqual(p["status"], "closed"); self.assertIn("rescore_tp", p["exit_reason"])
            self.assertAlmostEqual(p["pnl_usd"], 60 * 2.2 - 60, places=4)
        finally:
            os.remove(path)

    def test_healthy_winner_keeps_runner_then_trails_out_with_banked_pnl(self):
        import os
        scan.CONFIG.update({"RESCORE_TP_PCT": 100, "RESCORE_STRONG_ABOVE": 10, "RESCORE_TP_STRONG_SELL_FRAC": 0.5,
                            "RESCORE_RUNNER_LOCK_PCT": 50, "RESCORE_RUNNER_TRAIL_PCT": 35})
        path = self._db()
        try:
            hot = {"priceChange": {"m5": 8, "h1": 120}, "txns": {"m5": {"buys": 45, "sells": 5}}, "volume": {"m5": 3000, "h1": 12000}}
            self._run(path, 2.2, hot)       # +120%: fixed TP would sell all; healthy data keeps half as a runner
            p = self._pos(path)
            self.assertEqual(p["status"], "open"); self.assertEqual(p["scaled_out"], 1)
            self.assertGreaterEqual(p["mgmt_stop"], 1.5)
            self._run(path, 1.4, hot)       # below the +50% runner lock -> dyn_stop
            p = self._pos(path)
            self.assertEqual(p["status"], "closed"); self.assertIn("dyn_stop", p["exit_reason"])
            self.assertAlmostEqual(p["pnl_usd"], 60 * 0.5 * 2.2 + 60 * 0.5 * 1.4 - 60, places=4)
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
