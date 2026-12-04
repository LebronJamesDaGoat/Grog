#!/usr/bin/env python3
"""Unit tests for paper-account position sizing and the unrealized-P&L step-down (PAPER TRADING ONLY; no network)."""
import json
import sqlite3
import unittest

import account
import scan
from common import SCHEMA


def fresh_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    account.migrate(db)
    return db


def add_open(db, aid, mint, size, last, entry=None, qty=None):
    entry = entry if entry is not None else last
    qty = qty if qty is not None else (size / entry if entry else size)
    db.execute(
        """INSERT INTO positions(mint,symbol,pair,scan_id,score,opened_at,entry_price,size_usd,qty,entry_liq,
             status,last_price,last_liq,last_priced_at,account_id)
             VALUES(?,?,?,?,?,?,?,?,?,?,'open',?,?,?,?)""",
        (mint, mint, mint, 1, 70, 1, entry, size, qty, 100_000, last, 100_000, 1, aid),
    )
    db.commit()


class SizeStepdown(unittest.TestCase):
    def setUp(self):
        self._saved = {k: scan.CONFIG[k] for k in list(scan.CONFIG)}
        # Flat zero-haircut fills so unrealized = qty*last - size, no CPMM impact.
        scan.CONFIG["FILL_MODEL"] = "flat"
        scan.CONFIG["SLIPPAGE_PCT"] = 0.0
        scan.CONFIG["FEE_PCT"] = 0.0
        scan.CONFIG["RISK_PCT_OF_EQUITY"] = 6.0
        scan.CONFIG["MAX_OPEN_EXPOSURE_PCT"] = 50.0
        scan.CONFIG["SIZE_STEPDOWN_PCT"] = 4.5
        scan.CONFIG["SIZE_STEPDOWN_ENTER_UNREAL_PCT"] = -5.0
        scan.CONFIG["SIZE_STEPDOWN_EXIT_UNREAL_PCT"] = -2.0
        scan.CONFIG["MIN_POSITION_USD"] = 5.0
        self.db = fresh_db()
        self.aid = account.active(self.db)["account_id"]

    def tearDown(self):
        scan.CONFIG.clear()
        scan.CONFIG.update(self._saved)
        self.db.close()

    def size(self):
        return account.size_for(self.db, say=lambda *_: None)

    def test_base_size_is_6_percent(self):
        size, why, b = self.size()
        self.assertIsNone(why)
        self.assertAlmostEqual(size, 60.0)
        self.assertEqual(b["risk_pct"], 6.0)
        self.assertEqual(b["size_mode"], "full")
        self.assertEqual(account.active(self.db)["size_mode"], "full")

    def test_exposure_cap_is_50_percent(self):
        # 7 x $60 = $420 open, equity $1,000, cap $500 -> 8th is $60; after 8 x $60 = $480,
        # remaining room $20 is still above the $5 floor, then a 9th of $20 fills the cap.
        for i in range(7):
            add_open(self.db, self.aid, f"m{i}", 60.0, last=1.0, entry=1.0, qty=60.0)
        size, why, b = self.size()
        self.assertIsNone(why)
        self.assertAlmostEqual(size, 60.0)
        self.assertAlmostEqual(b["open_cost"], 420.0)
        add_open(self.db, self.aid, "m7", 60.0, last=1.0, entry=1.0, qty=60.0)
        size, why, b = self.size()
        self.assertIsNone(why)
        self.assertAlmostEqual(size, 20.0)
        self.assertAlmostEqual(b["open_cost"], 480.0)
        add_open(self.db, self.aid, "m8", 20.0, last=1.0, entry=1.0, qty=20.0)
        size, why, b = self.size()
        self.assertEqual(size, 0.0)
        self.assertEqual(why, "sizing_blocked(exposure_cap)")
        self.assertAlmostEqual(b["open_cost"], 500.0)

    def test_never_exceeds_cash_or_drops_below_min(self):
        size, why, b = self.size()
        self.assertLessEqual(size, b["cash"])
        # equity $80 -> 6% = $4.80, below the $5 floor
        self.db.execute("UPDATE accounts SET start_balance=80, reference_equity=80 WHERE account_id=?", (self.aid,))
        self.db.commit()
        size, why, b = self.size()
        self.assertEqual(size, 0.0)
        self.assertEqual(why, "sizing_blocked(min_size)")
        self.assertAlmostEqual(b["equity"], 80.0)

    def test_enter_stepdown_at_or_below_minus_5_percent(self):
        # unreal = -1000/21, equity = 20000/21, unreal/equity = -5% exactly.
        unreal = -1000.0 / 21.0
        add_open(self.db, self.aid, "loser", 100.0, last=1.0 + unreal / 100.0, entry=1.0, qty=100.0)
        size, why, b = self.size()
        self.assertIsNone(why)
        self.assertEqual(b["size_mode"], "stepdown")
        self.assertEqual(b["risk_pct"], 4.5)
        self.assertAlmostEqual(b["unreal_pct_of_equity"], -5.0, places=6)
        self.assertAlmostEqual(size, round(b["equity"] * 0.045, 2))
        self.assertEqual(account.active(self.db)["size_mode"], "stepdown")
        evs = self.db.execute("SELECT * FROM account_events WHERE event='size_mode_stepdown'").fetchall()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["status"], "logged")
        detail = json.loads(evs[0]["detail"])
        self.assertEqual(detail["from"], "full")
        self.assertEqual(detail["to"], "stepdown")
        self.assertEqual(detail["risk_pct"], 4.5)

    def test_hysteresis_stays_stepdown_until_above_minus_2_percent(self):
        # Enter at ~-6.38% (unreal -$60 on a $100 cost, equity $940).
        add_open(self.db, self.aid, "loser", 100.0, last=0.40, entry=1.0, qty=100.0)
        size, why, b = self.size()
        self.assertEqual(b["size_mode"], "stepdown")
        self.assertEqual(b["risk_pct"], 4.5)

        # Recover to exactly -2% of equity: unreal = -0.02 * 1000 / 1.02 = -1000/51, equity=1000/1.02
        unreal = -1000.0 / 51.0
        self.db.execute("UPDATE positions SET last_price=? WHERE mint='loser'", (1.0 + unreal / 100.0,))
        self.db.commit()
        size, why, b = self.size()
        self.assertAlmostEqual(b["unreal_pct_of_equity"], -2.0, places=6)
        self.assertEqual(b["size_mode"], "stepdown", "exactly -2% must stay in stepdown")
        self.assertEqual(b["risk_pct"], 4.5)
        self.assertEqual(len(self.db.execute("SELECT 1 FROM account_events WHERE event='size_mode_full'").fetchall()), 0)

        # A tick above -2% reverts to 6%.
        unreal = -1000.0 / 51.0 + 0.01
        self.db.execute("UPDATE positions SET last_price=? WHERE mint='loser'", (1.0 + unreal / 100.0,))
        self.db.commit()
        size, why, b = self.size()
        self.assertGreater(b["unreal_pct_of_equity"], -2.0)
        self.assertEqual(b["size_mode"], "full")
        self.assertEqual(b["risk_pct"], 6.0)
        self.assertAlmostEqual(size, round(b["equity"] * 0.06, 2))
        evs = self.db.execute("SELECT * FROM account_events WHERE event='size_mode_full'").fetchall()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["status"], "logged")

    def test_mode_survives_restart_and_does_not_reenter_until_threshold(self):
        add_open(self.db, self.aid, "loser", 100.0, last=0.40, entry=1.0, qty=100.0)
        self.size()
        self.assertEqual(account.active(self.db)["size_mode"], "stepdown")
        # Simulate a job restart: new connection view of the same DB (here, re-read the row).
        acct = account.active(self.db)
        self.assertEqual(acct["size_mode"], "stepdown")
        self.assertEqual(acct["size_mode_seq"], 1)
        # Unrealized still bad; a second size_for must not log another enter event.
        self.size()
        self.assertEqual(len(self.db.execute("SELECT 1 FROM account_events WHERE event='size_mode_stepdown'").fetchall()), 1)
        # Recover only to -3% (still below the -2% exit): stay stepped down.
        # unreal/equity = -0.03 => unreal = -0.03*1000/1.03
        unreal = -1000.0 * 0.03 / 1.03
        self.db.execute("UPDATE positions SET last_price=? WHERE mint='loser'", (1.0 + unreal / 100.0,))
        self.db.commit()
        size, why, b = self.size()
        self.assertAlmostEqual(b["unreal_pct_of_equity"], -3.0, places=5)
        self.assertEqual(b["size_mode"], "stepdown")
        self.assertEqual(b["risk_pct"], 4.5)


if __name__ == "__main__":
    unittest.main()
