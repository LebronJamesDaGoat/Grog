#!/usr/bin/env python3
"""Unit tests for entry confirmation and liquidity-drain exits (PAPER TRADING ONLY; no network)."""
import sqlite3
import unittest
from unittest.mock import patch

import account
import confirm
import fast_exit
import scan
from common import SCHEMA


def fresh_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    account.migrate(db)
    return db


C = {
    "CONFIRM_MAX_DOWN_PCT": 10.0,
    "CONFIRM_MAX_UP_PCT": 25.0,
    "CONFIRM_MAX_LIQ_DROP_PCT": 10.0,
    "CONFIRM_MIN_BUY_RATIO_5M": 0.45,
    "MAX_VOL5M_TO_LIQ": 0.30,
    "LIQ_DRAIN_FROM_ENTRY_PCT": 25.0,
    "LIQ_DRAIN_FAST_PCT": 15.0,
    "LIQ_DRAIN_FAST_SEC": 30,
}


class ConfirmDecision(unittest.TestCase):
    def test_holds_within_bands(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 93, 9_200, 12, 6, 500, C)
        self.assertTrue(ok)
        self.assertIsNone(why)

    def test_skips_price_down_10(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 90, 10_000, 10, 5, 100, C)
        self.assertFalse(ok)
        self.assertIn("price_down", why)

    def test_keeps_baton_like_plus_20(self):
        # baton was +20.6% at ~154s; 25% cap keeps it, 3% fill-drift would not
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 120.6, 10_000, 12, 5, 100, C)
        self.assertTrue(ok)
        self.assertIsNone(why)

    def test_skips_already_ran_25(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 125, 10_000, 10, 5, 100, C)
        self.assertFalse(ok)
        self.assertIn("price_up", why)

    def test_skips_liq_drop_10(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 100, 9_000, 10, 5, 100, C)
        self.assertFalse(ok)
        self.assertIn("liq_drop", why)

    def test_keeps_buy_ratio_just_over_45(self):
        # BUFFETT / baton-style nearly even 5m book (ratio ~0.49)
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 108, 10_000, 1663, 1700, 100, C)
        self.assertTrue(ok)

    def test_skips_sell_pressure(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 100, 10_000, 20, 40, 100, C)
        self.assertFalse(ok)
        self.assertIn("sell_pressure_5m", why)

    def test_missing_price(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, None, 10_000, 10, 5, 100, C)
        self.assertFalse(ok)
        self.assertEqual(why, "confirm_failed:price_unavailable")

    def test_momentum_chase(self):
        ok, why = confirm.confirm_decision(100, 10_000, 10, 5, 100, 10_000, 10, 5, 4_000, C)
        self.assertFalse(ok)
        self.assertIn("momentum_chase", why)


class LiqDrain(unittest.TestCase):
    def test_from_entry_25(self):
        # GTA6-style cliff vs entry $10,607 -> first tick at or below $7,955
        r = confirm.liq_drain_reason(10_607, 7_955, [], 1_000, C)
        self.assertIsNotNone(r)
        self.assertTrue(r.startswith("liq_drain("))
        self.assertIn("from entry", r)

    def test_just_above_entry_threshold_is_held(self):
        r = confirm.liq_drain_reason(10_000, 7_501, [], 1_000, C)
        self.assertIsNone(r)

    def test_fast_15_in_30s(self):
        ticks = [(970, 10_000), (980, 9_800)]
        r = confirm.liq_drain_reason(10_000, 8_400, ticks, 1_000, C)
        self.assertIsNotNone(r)
        self.assertIn("in 30s", r)

    def test_slow_21pct_over_4min_is_not_fast_drain(self):
        # baton was down ~21% liq over 4 minutes — must not trip the 15%/30s rule
        ticks = [(t, 10_000) for t in range(700, 760, 10)]  # all older than 30s at t=1000
        r = confirm.liq_drain_reason(10_000, 7_900, ticks, 1_000, C)
        # 21% from entry is still under the 25% entry rule, and ticks are outside the 30s window
        self.assertIsNone(r)

    def test_missing_liq_is_noop(self):
        self.assertIsNone(confirm.liq_drain_reason(10_000, None, [], 1, C))
        self.assertIsNone(confirm.liq_drain_reason(None, 1_000, [], 1, C))


class QueueAndApply(unittest.TestCase):
    def setUp(self):
        self._saved = {k: scan.CONFIG[k] for k in list(scan.CONFIG)}
        scan.CONFIG["FILL_MODEL"] = "flat"
        scan.CONFIG["SLIPPAGE_PCT"] = 0.0
        scan.CONFIG["FEE_PCT"] = 0.0
        scan.CONFIG["RISK_PCT_OF_EQUITY"] = 4.0
        scan.CONFIG["MAX_OPEN_EXPOSURE_PCT"] = 40.0
        scan.CONFIG["CONFIRM_WAIT_SEC"] = 90
        scan.CONFIG["CONFIRM_EXPIRE_SEC"] = 180
        self.db = fresh_db()
        self.aid = account.active(self.db)["account_id"]
        self.db.execute(
            """INSERT INTO evaluations(scan_id,ts,mint,symbol,name,pair,dex,sources,price,liquidity_usd,
                 fdv,mcap,age_min,lp_locked_pct,rc_danger,rc_warn,rc_status,flags,score,decision,reasons)
                 VALUES(1,1,'mint1','ABC','ABC','pair1','raydium','[]',1,10000,0,0,10,100,0,0,'ok','[]',100,'pass','')"""
        )
        self.db.commit()

    def tearDown(self):
        scan.CONFIG.clear()
        scan.CONFIG.update(self._saved)
        self.db.close()

    def _m(self, mint="mint1"):
        return {"mint": mint, "symbol": "ABC", "pair": "pair1", "price": 0.0001,
                "buys_5m": 10, "sells_5m": 5, "vol_5m": 200}

    def test_queue_and_reject_duplicate(self):
        pid = confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 90, say=lambda *_: None)
        self.assertTrue(pid)
        row = self.db.execute("SELECT * FROM pending_entries WHERE id=?", (pid,)).fetchone()
        self.assertEqual(len(confirm.due(self.db, t=row["ready_at"] - 1)), 0)
        self.assertEqual(len(confirm.due(self.db, t=row["ready_at"])), 1)
        again = confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 90, say=lambda *_: None)
        self.assertIsNone(again)

    def test_apply_buys_when_still_holding(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 0, say=lambda *_: None)
        row = confirm.due(self.db, t=confirm.now() if hasattr(confirm, "now") else __import__("common").now())[0]
        pair = {"priceUsd": "0.000105", "liquidity": {"usd": 9800},
                "txns": {"m5": {"buys": 12, "sells": 6}}, "volume": {"m5": 200}}
        status, size = confirm.apply_confirm(self.db, row, pair, say=lambda *_: None)
        self.assertEqual(status, "bought")
        self.assertAlmostEqual(size, 40.0)
        pos = self.db.execute("SELECT * FROM positions WHERE mint='mint1'").fetchone()
        self.assertEqual(pos["status"], "open")
        self.assertEqual(self.db.execute("SELECT status FROM pending_entries WHERE mint='mint1'").fetchone()[0], "bought")

    def test_apply_skips_price_down(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 0, say=lambda *_: None)
        row = confirm.due(self.db, t=__import__("common").now())[0]
        pair = {"priceUsd": "0.000089", "liquidity": {"usd": 10000},
                "txns": {"m5": {"buys": 10, "sells": 5}}, "volume": {"m5": 100}}
        status, size = confirm.apply_confirm(self.db, row, pair, say=lambda *_: None)
        self.assertEqual(status, "skipped")
        self.assertIsNone(size)
        self.assertIsNone(self.db.execute("SELECT 1 FROM positions WHERE mint='mint1'").fetchone())
        self.assertIn("price_down", self.db.execute("SELECT skip_reason FROM pending_entries WHERE mint='mint1'").fetchone()[0])

    def test_apply_waits_when_pair_missing(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 0, say=lambda *_: None)
        row = confirm.due(self.db, t=__import__("common").now())[0]
        status, size = confirm.apply_confirm(self.db, row, None, say=lambda *_: None)
        self.assertIsNone(status)
        self.assertEqual(self.db.execute("SELECT status FROM pending_entries WHERE mint='mint1'").fetchone()[0], "pending")

    def test_expire_stale(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 90, say=lambda *_: None)
        # ready_at = pass_at+90; expire when now >= ready_at + 180
        n = confirm.expire_stale(self.db, t=__import__("common").now() + 90 + 180, say=lambda *_: None)
        self.assertEqual(n, 1)
        self.assertEqual(self.db.execute("SELECT status FROM pending_entries WHERE mint='mint1'").fetchone()[0], "skipped")

    def test_apply_skips_bonding_curve_even_with_liq(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 0, say=lambda *_: None)
        row = confirm.due(self.db, t=__import__("common").now())[0]
        pair = {"priceUsd": "0.000105", "liquidity": {"usd": 9800}, "dexId": "pumpfun",
                "txns": {"m5": {"buys": 12, "sells": 6}}, "volume": {"m5": 200}}
        status, size = confirm.apply_confirm(self.db, row, pair, say=lambda *_: None)
        self.assertEqual(status, "skipped")
        self.assertIsNone(self.db.execute("SELECT 1 FROM positions WHERE mint='mint1'").fetchone())
        self.assertEqual(self.db.execute("SELECT skip_reason FROM pending_entries WHERE mint='mint1'").fetchone()[0],
                         "bonding_curve(pumpfun)")

    def test_apply_skips_missing_dex_liquidity(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 0, say=lambda *_: None)
        row = confirm.due(self.db, t=__import__("common").now())[0]
        # ABBOTT-like: pumpswap would be allowed, but liquidity.usd is missing (do not fall back to pass_liq)
        pair = {"priceUsd": "0.000105", "liquidity": None, "dexId": "pumpswap",
                "txns": {"m5": {"buys": 12, "sells": 6}}, "volume": {"m5": 200}}
        status, size = confirm.apply_confirm(self.db, row, pair, say=lambda *_: None)
        self.assertEqual(status, "skipped")
        self.assertIsNone(self.db.execute("SELECT 1 FROM positions WHERE mint='mint1'").fetchone())
        self.assertEqual(self.db.execute("SELECT skip_reason FROM pending_entries WHERE mint='mint1'").fetchone()[0],
                         "no_liq_data")

    def test_apply_buys_pumpswap_with_liq(self):
        confirm.queue(self.db, 1, self.aid, self._m(), 100, 0.0001, 10_000, 1, 0, say=lambda *_: None)
        row = confirm.due(self.db, t=__import__("common").now())[0]
        pair = {"priceUsd": "0.000105", "liquidity": {"usd": 9800}, "dexId": "pumpswap",
                "txns": {"m5": {"buys": 12, "sells": 6}}, "volume": {"m5": 200}}
        status, size = confirm.apply_confirm(self.db, row, pair, say=lambda *_: None)
        self.assertEqual(status, "bought")
        self.assertTrue(self.db.execute("SELECT 1 FROM positions WHERE mint='mint1'").fetchone())


class CheckOnce(unittest.TestCase):
    def setUp(self):
        self._saved = {k: scan.CONFIG[k] for k in list(scan.CONFIG)}
        scan.CONFIG["FILL_MODEL"] = "flat"
        scan.CONFIG["SLIPPAGE_PCT"] = 0.0
        scan.CONFIG["FEE_PCT"] = 0.0
        scan.CONFIG["TAKE_PROFIT_PCT"] = 100
        scan.CONFIG["STOP_LOSS_PCT"] = -25
        scan.CONFIG["LIQ_COLLAPSE_USD"] = 2000
        scan.CONFIG["MAX_HOLD_HOURS"] = 6
        scan.CONFIG["LIQ_DRAIN_FROM_ENTRY_PCT"] = 25.0
        scan.CONFIG["LIQ_DRAIN_FAST_PCT"] = 15.0
        scan.CONFIG["LIQ_DRAIN_FAST_SEC"] = 30
        self.db_path_patch = None

    def tearDown(self):
        scan.CONFIG.clear()
        scan.CONFIG.update(self._saved)
        fast_exit._LIQ_HIST.clear()

    def test_liq_drain_closes_before_stop_and_confirm_buys(self):
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            account.migrate(db)
            aid = account.active(db)["account_id"]
            t0 = __import__("common").now()
            db.execute(
                """INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,
                     status,last_price,last_liq,last_priced_at,account_id)
                     VALUES('rug','RUG','pairR',1,80,?,?,40,40,10000,'open',1,10000,?,?)""",
                (t0, 1.0, t0, aid),
            )
            db.execute(
                """INSERT INTO evaluations(scan_id,ts,mint,symbol,name,pair,dex,sources,price,liquidity_usd,
                     fdv,mcap,age_min,lp_locked_pct,rc_danger,rc_warn,rc_status,flags,score,decision,reasons)
                     VALUES(2,?, 'good','GOOD','GOOD','pairG','raydium','[]',1,10000,0,0,10,100,0,0,'ok','[]',100,'queued','confirm_wait(90s)')""",
                (t0,),
            )
            db.execute(
                """INSERT INTO pending_entries(scan_id,account_id,mint,symbol,pair,score,pass_price,pass_liq,
                     pass_buys_5m,pass_sells_5m,pass_vol_5m,pass_at,ready_at,status,payload)
                     VALUES(2,?, 'good','GOOD','pairG',100,1.0,10000,10,5,200,?,?,'pending','{}')""",
                (aid, t0, t0),  # already due
            )
            db.commit()
            db.close()

            pairs = {
                "pairR": {"pairAddress": "pairR", "baseToken": {"address": "rug"}, "priceUsd": "0.80",
                          "liquidity": {"usd": 7000}},  # -20% price (not yet stop) but liq -30%
                "pairG": {"pairAddress": "pairG", "baseToken": {"address": "good"}, "priceUsd": "1.05",
                          "liquidity": {"usd": 9800},
                          "txns": {"m5": {"buys": 12, "sells": 5}}, "volume": {"m5": 200}},
            }

            def fake_fetch(addrs):
                return {a: pairs[a] for a in addrs if a in pairs}

            with patch.object(fast_exit, "DB_PATH", path), patch.object(fast_exit, "fetch_fast_pairs", fake_fetch):
                n, closed, bought = fast_exit.check_once(say=lambda *_: None)
            self.assertEqual(n, 1)
            self.assertEqual(closed, 1)
            self.assertEqual(bought, 1)
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            rug = db.execute("SELECT * FROM positions WHERE mint='rug'").fetchone()
            self.assertEqual(rug["status"], "closed")
            self.assertIn("liq_drain", rug["exit_reason"])
            self.assertNotIn("stop_loss", rug["exit_reason"])
            good = db.execute("SELECT * FROM positions WHERE mint='good'").fetchone()
            self.assertEqual(good["status"], "open")
            db.close()
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
