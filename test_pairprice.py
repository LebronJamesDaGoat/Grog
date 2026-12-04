#!/usr/bin/env python3
"""Tests for pair-specific pricing, the churn filter and the wrong-pool restatements (PAPER TRADING ONLY; no network)."""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import account
import fast_exit
import pairprice
import restate
import scan
from common import SCHEMA, now

GOOD_RC = dict(mint_auth_enabled=False, freeze_auth_enabled=False, top10_pct=10, creator_pct=0,
               insider_pct=0, lp_locked_pct=100, rugged=False, danger=[], warn=[])


def row(pair, mint, price, liq=10000):
    return {"chainId": "solana", "pairAddress": pair, "baseToken": {"address": mint, "symbol": mint},
            "quoteToken": {"address": scan.SOL_MINT}, "priceUsd": str(price), "liquidity": {"usd": liq} if liq else None}


def fresh_db(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    account.migrate(db)
    return db


class PairLookup(unittest.TestCase):
    def test_requests_use_pairs_endpoint_in_batches_of_30(self):
        calls = []

        def fake_get(url, timeout=None):
            calls.append(url)
            addrs = url.rsplit("/", 1)[1].split(",")
            r = MagicMock(); r.status_code = 200
            r.json.return_value = {"pairs": [row(a, "M" + a, 1.0) for a in addrs]}
            return r
        addrs = [f"P{i}" for i in range(65)]
        with patch.object(pairprice._sess, "get", side_effect=fake_get), patch("pairprice.limiter.acquire"):
            out = pairprice.fetch_pairs_by_address(addrs)
        self.assertEqual(len(out), 65)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c.startswith("https://api.dexscreener.com/latest/dex/pairs/solana/") for c in calls))
        self.assertTrue(all(len(c.rsplit("/", 1)[1].split(",")) <= 30 for c in calls))

    def test_missing_pair_is_absent_and_never_replaced(self):
        def fake_get(url, timeout=None):
            r = MagicMock(); r.status_code = 200
            r.json.return_value = {"pairs": [row("OTHER", "M1", 9.0)]}      # a different pool of the same mint
            return r
        with patch.object(pairprice._sess, "get", side_effect=fake_get), patch("pairprice.limiter.acquire"), \
             patch("pairprice.time.sleep"):
            out = pairprice.fetch_pairs_by_address(["HELD"])
        self.assertEqual(out, {})
        self.assertIsNone(pairprice.pair_for(out, "HELD", "M1"))

    def test_pair_for_rejects_wrong_base_token(self):
        by = {"A": row("A", "OTHERMINT", 1.0)}
        self.assertIsNone(pairprice.pair_for(by, "A", "M1"))
        self.assertIsNotNone(pairprice.pair_for(by, "A", "OTHERMINT"))


class FastExitUsesStoredPair(unittest.TestCase):
    def setUp(self):
        self._saved = dict(scan.CONFIG)
        scan.CONFIG.update(FILL_MODEL="flat", SLIPPAGE_PCT=0.0, FEE_PCT=0.0, STOP_LOSS_PCT=-25.0,
                           TAKE_PROFIT_PCT=100.0, MAX_HOLD_HOURS=6, LIQ_COLLAPSE_USD=2000)
        fast_exit._LIQ_HIST.clear(); fast_exit._PRICED_ONCE.clear()
        fd, self.path = tempfile.mkstemp(suffix=".db"); os.close(fd)
        db = fresh_db(self.path)
        self.aid = account.active(db)["account_id"]
        t = now()
        # EPEP-style: held pool HELD (crashed), same mint also has a frozen pool STALE with a flat price
        db.execute("""INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,
                      status,last_price,last_liq,last_priced_at,account_id) VALUES('M1','EPEP','HELD',1,80,?,1.0,40,40,10000,'open',1,10000,?,?)""",
                   (t, t, self.aid))
        db.commit(); db.close()

    def tearDown(self):
        scan.CONFIG.clear(); scan.CONFIG.update(self._saved)
        os.remove(self.path)

    def test_stop_fires_on_held_pair_not_on_other_pool(self):
        seen = {}
        def fake(addrs):
            seen["addrs"] = list(addrs)
            return {"HELD": row("HELD", "M1", 0.5, 10000), "STALE": row("STALE", "M1", 1.0, 0)}
        with patch.object(fast_exit, "DB_PATH", self.path), patch.object(fast_exit, "fetch_fast_pairs", fake):
            n, closed, bought = fast_exit.check_once(say=lambda *_: None)
        self.assertEqual(seen["addrs"], ["HELD"])                  # only the stored pair is requested
        self.assertEqual(closed, 1)
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        p = db.execute("SELECT * FROM positions WHERE symbol='EPEP'").fetchone()
        self.assertEqual(p["status"], "closed")
        self.assertTrue("stop_loss" in p["exit_reason"] or "dyn_stop" in p["exit_reason"], p["exit_reason"])
        self.assertAlmostEqual(p["last_price"], 0.5)

    def test_missing_stored_pair_does_not_price_off_another_pool(self):
        def fake(addrs):
            return {"STALE": row("STALE", "M1", 1.0, 0)}            # held pair absent from the response
        with patch.object(fast_exit, "DB_PATH", self.path), patch.object(fast_exit, "fetch_fast_pairs", fake):
            n, closed, bought = fast_exit.check_once(say=lambda *_: None)
        self.assertEqual(closed, 0)
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        p = db.execute("SELECT * FROM positions WHERE symbol='EPEP'").fetchone()
        self.assertEqual(p["status"], "open")
        self.assertEqual(p["last_price"], 1)                       # untouched, not the STALE pool's 1.0 re-stamp

    def test_close_all_uses_stored_pair(self):
        db = fresh_db(self.path)
        with patch.object(fast_exit, "fetch_fast_pairs",
                          lambda addrs: {"HELD": row("HELD", "M1", 0.4, 10000), "STALE": row("STALE", "M1", 1.0, 0)}):
            self.assertEqual(account.close_all(db, self.aid, "account_reset", say=lambda *_: None), 1)
        p = db.execute("SELECT * FROM positions WHERE symbol='EPEP'").fetchone()
        self.assertAlmostEqual(p["last_price"], 0.4)
        self.assertAlmostEqual(p["pnl_usd"], 40 * 0.4 - 40)


class ScanPairPricing(unittest.TestCase):
    def setUp(self):
        self._saved = dict(scan.CONFIG)
        scan.CONFIG.update(FILL_MODEL="flat", SLIPPAGE_PCT=0.0, FEE_PCT=0.0)

    def tearDown(self):
        scan.CONFIG.clear(); scan.CONFIG.update(self._saved)

    def test_reprice_counts_miss_and_does_not_fall_back(self):
        db = fresh_db()
        aid = account.active(db)["account_id"]
        db.execute("""INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,
                      status,last_price,last_liq,last_priced_at,account_id,miss_count)
                      VALUES('M1','X','HELD',1,80,?,1.0,40,40,10000,'open',1,10000,?,?,0)""", (now(), now(), aid))
        db.commit()
        with patch("scan.pairprice.fetch_pairs_by_address", return_value={"STALE": row("STALE", "M1", 5.0)}):
            self.assertEqual(scan.reprice_and_close(db, 1), 0)
        p = db.execute("SELECT * FROM positions").fetchone()
        self.assertEqual(p["miss_count"], 1)
        self.assertEqual(p["status"], "open")
        self.assertEqual(p["last_price"], 1)

    def test_fill_missing_liquidity_adopts_chosen_pool_price(self):
        # stale pump.fun curve pair has no depth; the real pool trades at a different price
        tok = dict(mint="M1", pair="CURVE", dex="pumpfun", price=2.8e-5, liq=None, age_min=20,
                   buys_1h=40, sells_1h=30, vol_5m=1, vol_1h=5, buys_5m=1, sells_5m=1)
        real = dict(row("REAL", "M1", 1.7e-5, 9000), dexId="meteora", volume={"m5": 10, "h1": 1000},
                    txns={"m5": {"buys": 3, "sells": 2}, "h1": {"buys": 50, "sells": 40}})
        def fake(url, src, params=None):
            if "token-pairs" in url:
                return [dict(row("CURVE", "M1", 2.8e-5, 0)), real]
            return {"pairs": [row("CURVE", "M1", 2.8e-5, 0)]}
        with patch("scan.get_json", side_effect=fake):
            self.assertTrue(scan.fill_missing_liquidity(tok))
        self.assertEqual(tok["pair"], "REAL")
        self.assertEqual(tok["liq"], 9000)
        self.assertAlmostEqual(tok["price"], 1.7e-5)               # price comes from the chosen pool, not the curve
        self.assertEqual(tok["buys_1h"], 50)
        self.assertEqual(tok["age_min"], 20)                       # token age kept


class ChurnFilter(unittest.TestCase):
    def mk(self, vol_1h, liq=10000):
        return dict(price=1.0, liq=liq, age_min=30, vol_5m=100, vol_1h=vol_1h, buys_1h=40, sells_1h=30)

    def test_config_default_is_5(self):
        self.assertEqual(scan.CONFIG["CHURN_VOL_LIQ_MAX"], 5)

    def test_skips_above_5x(self):
        _, _, skips = scan.score_token(self.mk(50_001), GOOD_RC)
        self.assertTrue(any(s.startswith("churn_vol_liq") for s in skips), skips)

    def test_exactly_5x_and_below_pass(self):
        for v in (50_000, 20_000, 0):
            _, _, skips = scan.score_token(self.mk(v), GOOD_RC)
            self.assertFalse(any(s.startswith("churn_vol_liq") for s in skips), (v, skips))

    def test_multiple_is_config_driven(self):
        with patch.dict(scan.CONFIG, {"CHURN_VOL_LIQ_MAX": 2}):
            _, _, skips = scan.score_token(self.mk(25_000), GOOD_RC)
        self.assertTrue(any(s.startswith("churn_vol_liq") for s in skips))


class Restatement(unittest.TestCase):
    def setUp(self):
        self.db = fresh_db()
        a1 = account.active(self.db)["account_id"]
        self.db.execute("UPDATE accounts SET status='archived' WHERE account_id=?", (a1,))
        self.db.execute("""INSERT INTO accounts(account_id,start_balance,started_at,status,reference_equity,review_armed,arm_seq)
                           VALUES(2,1000,1,'active',1000,1,1)""")
        qty = 1751037.324719894
        self.db.execute("""INSERT INTO positions(id,mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,status,closed_at,
                           exit_price,exit_reason,pnl_usd,pnl_pct,account_id) VALUES(41,'EPEPM','EPEP',?,1,100,1,2.7258128268416646e-05,47.73,?,11709.11,
                           'closed',2,2.6291791294517306e-05,'max_hold(6h)',-1.6920921095546149,-3.5,2)""", (restate.ITEMS[0]["pair"], qty))
        self.db.execute("""INSERT INTO positions(id,mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,status,
                           last_price,last_liq,account_id,entry_spot_price) VALUES(63,'QM','QRAFT',?,1,90,1,2.8673244117222898e-05,42.45,1480474.2646648046,
                           9985.08,'open',2.815e-05,NULL,2,2.815e-05)""", (restate.ITEMS[1]["pair"],))
        self.db.commit()
        self._saved = dict(scan.CONFIG)
        scan.CONFIG.update(FILL_MODEL="cpmm", FEE_PCT=1.0)

    def tearDown(self):
        scan.CONFIG.clear(); scan.CONFIG.update(self._saved)

    def realized(self):
        return account.book(self.db, self.db.execute("SELECT * FROM accounts WHERE account_id=2").fetchone())["realized"]

    def test_epep_restated_once(self):
        before = self.realized()
        out = restate.apply(self.db, say=lambda *_: None)
        self.assertIn((41, "applied"), out)
        p = self.db.execute("SELECT * FROM positions WHERE id=41").fetchone()
        self.assertAlmostEqual(p["exit_price"], 1.825794e-06, places=12)
        self.assertAlmostEqual(p["pnl_usd"], -44.532966, places=3)
        self.assertAlmostEqual(self.realized() - before, -42.840874, places=3)
        ev = self.db.execute("SELECT * FROM account_events WHERE event='restatement' AND arm_seq=41").fetchone()
        self.assertEqual(ev["account_id"], 2)
        self.assertEqual(ev["status"], "applied")
        # idempotent: second run (and a second connect/migrate) changes nothing
        after = self.realized()
        self.assertEqual(restate.apply(self.db, say=lambda *_: None), [])
        account.migrate(self.db)
        self.assertEqual(self.realized(), after)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM account_events WHERE event='restatement' AND arm_seq=41").fetchone()[0], 1)

    def test_rebase_open_position_to_held_pool_spot(self):
        restate.apply(self.db, say=lambda *_: None)
        p = self.db.execute("SELECT * FROM positions WHERE id=63").fetchone()
        exp_entry, _ = account.entry_fill(1.6687e-05, 9985.08, 42.45)
        self.assertAlmostEqual(p["entry_price"], exp_entry, places=14)
        self.assertAlmostEqual(p["qty"] * p["entry_price"], 42.45, places=6)   # cost basis unchanged
        self.assertEqual(p["status"], "open")

    def test_guard_mismatch_is_skipped_not_forced(self):
        self.db.execute("UPDATE positions SET exit_price=1e-9 WHERE id=41"); self.db.commit()
        out = restate.apply(self.db, say=lambda *_: None)
        self.assertIn((41, "skipped:guard"), out)
        self.assertEqual(self.db.execute("SELECT exit_price FROM positions WHERE id=41").fetchone()[0], 1e-9)

    def test_account_1_never_touched(self):
        item = dict(restate.ITEMS[0], account_id=1)
        self.assertEqual(restate.apply(self.db, say=lambda *_: None, items=[item]), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM account_events WHERE account_id=1 AND event='restatement'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
