#!/usr/bin/env python3
"""Tests for following a position to its new pool after a bonding-curve migration (PAPER TRADING ONLY; no network)."""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import account
import fast_exit
import poolmig
import scan
from common import SCHEMA, now

SOL = scan.SOL_MINT


def pool(addr, mint, dex, price, liq, created, quote=SOL):
    return {"chainId": "solana", "pairAddress": addr, "dexId": dex, "baseToken": {"address": mint, "symbol": "T"},
            "quoteToken": {"address": quote}, "priceUsd": str(price), "pairCreatedAt": created,
            "liquidity": {"usd": liq} if liq is not None else None}


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = dict(scan.CONFIG)
        scan.CONFIG.update(FILL_MODEL="flat", SLIPPAGE_PCT=0.0, FEE_PCT=0.0, STOP_LOSS_PCT=-25.0, TAKE_PROFIT_PCT=100.0,
                           MAX_HOLD_HOURS=6, LIQ_COLLAPSE_USD=2000, MAX_MISSES=3, MIGRATION_MIN_LIQ_USD=1000.0,
                           MIGRATION_COOLDOWN_SEC=60, MIGRATION_MAX_LOOKUPS_PER_TICK=3)
        poolmig._LAST_LOOKUP.clear(); fast_exit._LIQ_HIST.clear(); fast_exit._PRICED_ONCE.clear()
        fd, self.path = tempfile.mkstemp(suffix=".db"); os.close(fd)
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        db.executescript(SCHEMA); account.migrate(db)
        self.aid = account.active(db)["account_id"]
        db.close()

    def tearDown(self):
        scan.CONFIG.clear(); scan.CONFIG.update(self._saved)
        os.remove(self.path)

    def add_pos(self, pair, dex, created=1_000, mint="M1", entry_liq=10000):
        db = sqlite3.connect(self.path)
        db.execute("""INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,status,
                      last_price,last_liq,last_priced_at,account_id,pair_dex,pair_created_ms,miss_count)
                      VALUES(?, 'TKN',?,1,80,?,1.0,40,40,?,'open',1,?,?,?,?,?,0)""",
                   (mint, pair, now(), entry_liq, entry_liq, now(), self.aid, dex, created))
        db.commit(); db.close()

    def pos(self):
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        p = db.execute("SELECT * FROM positions").fetchone()
        ev = db.execute("SELECT * FROM account_events WHERE event='pool_migration' ORDER BY id").fetchall()
        db.close()
        return p, ev

    def tick(self, by_pair):
        with patch.object(fast_exit, "DB_PATH", self.path), patch.object(fast_exit, "fetch_fast_pairs",
                                                                         lambda addrs: {a: by_pair[a] for a in addrs if a in by_pair}):
            return fast_exit.check_once(say=lambda *_: None)


class FastLoopMigration(Base):
    def test_curve_migrates_to_new_pumpswap_pool(self):
        self.add_pos("CURVE", "pumpfun")
        by = {"CURVE": pool("CURVE", "M1", "pumpfun", 1.0, None, 1_000)}                  # frozen curve still listed
        all_pools = [by["CURVE"], pool("AMM", "M1", "pumpswap", 0.95, 8000, 2_000),
                     pool("DUST", "M1", "raydium", 0.9, 5, 3_000)]
        with patch.object(poolmig, "fetch_token_pools", return_value=all_pools) as f:
            self.tick({**by, "AMM": all_pools[1]})
        p, ev = self.pos()
        self.assertEqual(f.call_count, 1)
        self.assertEqual(p["pair"], "AMM")
        self.assertEqual(p["status"], "open")
        self.assertEqual(p["miss_count"], 0)
        self.assertAlmostEqual(p["last_price"], 0.95)
        self.assertEqual(p["entry_liq"], 8000)                      # drain baseline re-based to the new pool
        self.assertEqual(p["pair_dex"], "pumpswap")
        self.assertEqual(len(ev), 1)
        d = json.loads(ev[0]["detail"])
        self.assertEqual((d["old_pair"], d["new_pair"]), ("CURVE", "AMM"))
        self.assertEqual(ev[0]["status"], "logged")

    def test_missing_pair_with_new_pool_migrates(self):
        self.add_pos("CURVE", "pumpfun")
        pools = [pool("CURVE", "M1", "pumpfun", 1.0, None, 1_000), pool("AMM", "M1", "raydium", 0.9, 9000, 5_000)]
        with patch.object(poolmig, "fetch_token_pools", return_value=pools):
            self.tick({"AMM": pools[1]})                              # stored pair absent from latest/dex/pairs
        p, ev = self.pos()
        self.assertEqual(p["pair"], "AMM")
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev[0]["detail"])["stored_pair_state"], "missing")

    def test_missing_pair_no_new_pool_keeps_dead_coin_logic(self):
        self.add_pos("CURVE", "pumpfun")
        pools = [pool("CURVE", "M1", "pumpfun", 1.0, None, 1_000), pool("OLD", "M1", "raydium", 5.0, 50000, 500)]  # older pool
        with patch.object(poolmig, "fetch_token_pools", return_value=pools):
            n, closed, bought = self.tick({})
        p, ev = self.pos()
        self.assertEqual(p["pair"], "CURVE")
        self.assertEqual(ev, [])
        self.assertEqual(closed, 0)
        # the 4-min scan still counts the miss and eventually closes it at 0
        for _ in range(3):
            poolmig._LAST_LOOKUP.clear()
            with patch.object(poolmig, "fetch_token_pools", return_value=pools), \
                 patch("scan.pairprice.fetch_pairs_by_address", return_value={}):
                db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
                scan.reprice_and_close(db, 1); db.close()
        p, ev = self.pos()
        self.assertEqual(p["status"], "closed")
        self.assertIn("pair_unavailable", p["exit_reason"])
        self.assertEqual(ev, [])

    def test_healthy_pair_with_bigger_other_pool_never_switches_or_looks_up(self):
        self.add_pos("RAY", "raydium", created=1_000)
        big = pool("BIG", "M1", "pumpswap", 0.5, 900000, 9_000)
        by = {"RAY": pool("RAY", "M1", "raydium", 0.9, 5000, 1_000), "BIG": big}
        with patch.object(poolmig, "fetch_token_pools", side_effect=AssertionError("must not look up")) as f:
            self.tick(by)
        p, ev = self.pos()
        self.assertEqual(f.call_count, 0)
        self.assertEqual(p["pair"], "RAY")
        self.assertAlmostEqual(p["last_price"], 0.9)                 # priced on the stored pair, not the bigger pool
        self.assertEqual(ev, [])

    def test_lookup_cooldown_limits_calls(self):
        self.add_pos("CURVE", "pumpfun")
        by = {"CURVE": pool("CURVE", "M1", "pumpfun", 1.0, None, 1_000)}
        with patch.object(poolmig, "fetch_token_pools", return_value=[by["CURVE"]]) as f:
            self.tick(by); self.tick(by); self.tick(by)
        self.assertEqual(f.call_count, 1)

    def test_second_migration_gets_its_own_event(self):
        self.add_pos("A", "pumpfun")
        p1 = [pool("A", "M1", "pumpfun", 1, None, 1_000), pool("B", "M1", "pumpswap", 1.0, 5000, 2_000)]
        with patch.object(poolmig, "fetch_token_pools", return_value=p1):
            self.tick({"B": p1[1]})
        poolmig._LAST_LOOKUP.clear()
        p2 = p1 + [pool("C", "M1", "raydium", 1.0, 9000, 3_000)]
        with patch.object(poolmig, "fetch_token_pools", return_value=p2):
            self.tick({})                                              # B vanished from the pairs endpoint
        p, ev = self.pos()
        self.assertEqual(p["pair"], "C")
        self.assertEqual([e["arm_seq"] for e in ev], [1, 2])


class ScanMigration(Base):
    def test_scan_reprice_follows_curve_to_new_pool(self):
        self.add_pos("CURVE", "pumpfun")
        pools = [pool("CURVE", "M1", "pumpfun", 1.0, None, 1_000), pool("AMM", "M1", "pumpswap", 0.9, 7000, 2_000)]
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        with patch("scan.pairprice.fetch_pairs_by_address", return_value={"CURVE": pools[0]}), \
             patch.object(poolmig, "fetch_token_pools", return_value=pools):
            scan.reprice_and_close(db, 1)
        db.close()
        p, ev = self.pos()
        self.assertEqual(p["pair"], "AMM")
        self.assertAlmostEqual(p["last_price"], 0.9)
        self.assertEqual(len(ev), 1)

    def test_scan_does_not_switch_healthy_pair(self):
        self.add_pos("RAY", "raydium")
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        with patch("scan.pairprice.fetch_pairs_by_address", return_value={"RAY": pool("RAY", "M1", "raydium", 0.9, 5000, 1_000)}), \
             patch.object(poolmig, "fetch_token_pools", side_effect=AssertionError("no lookup")):
            scan.reprice_and_close(db, 1)
        db.close()
        p, ev = self.pos()
        self.assertEqual(p["pair"], "RAY")
        self.assertEqual(ev, [])


class PickNewPool(unittest.TestCase):
    P = {"id": 1, "mint": "M1", "pair": "CURVE", "opened_at": 1, "pair_dex": "pumpfun", "pair_created_ms": 1_000}

    def test_rules(self):
        c = {"MIGRATION_MIN_LIQ_USD": 1000}
        stored = pool("CURVE", "M1", "pumpfun", 1, None, 1_000)
        ok = pool("OK", "M1", "pumpswap", 1, 4000, 2_000)
        rows = [stored, ok,
                pool("OLDER", "M1", "raydium", 1, 90000, 500),                     # created before the stored pair
                pool("DUST", "M1", "raydium", 1, 10, 3_000),                       # below min liquidity
                pool("CURVE2", "M1", "meteoradbc", 1, 90000, 4_000),               # curve -> curve is not a graduation
                pool("WRONGQ", "M1", "raydium", 1, 90000, 5_000, quote="Other"),   # quote not SOL/USDC
                pool("WRONGB", "OTHERMINT", "raydium", 1, 90000, 6_000)]           # different base token
        self.assertEqual(poolmig.pick_new_pool(self.P, stored, rows, c)["pairAddress"], "OK")
        rows.append(pool("BEST", "M1", "raydium", 1, 20000, 7_000))
        self.assertEqual(poolmig.pick_new_pool(self.P, stored, rows, c)["pairAddress"], "BEST")   # highest liquidity wins
        self.assertIsNone(poolmig.pick_new_pool(self.P, stored, [stored], c))


if __name__ == "__main__":
    unittest.main()
