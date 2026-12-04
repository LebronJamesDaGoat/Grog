#!/usr/bin/env python3
"""Unit tests for scan.score_token market gates (PAPER TRADING ONLY; no network)."""
import unittest
import scan

C = scan.C

def m(**kw):
    base = dict(price=1.0, liq=20_000, age_min=60, vol_5m=1_000, vol_1h=15_000,
                buys_1h=200, sells_1h=150)
    base.update(kw)
    return base

RC = dict(mint_auth_enabled=False, freeze_auth_enabled=False, top10_pct=10, creator_pct=0,
          insider_pct=0, lp_locked_pct=100, rugged=False, danger=[], warn=[])


def first(skips):
    return (skips[0].split("(")[0] if skips else None)


class MomentumGate(unittest.TestCase):
    def test_true_momentum_skip_when_earlier_gates_pass(self):
        score, flags, skips = scan.score_token(m(vol_5m=10_000), RC)  # 50% of 20k liq
        self.assertEqual(first(skips), "momentum_chase")
        self.assertEqual(len(skips), 1)

    def test_no_momentum_tag_when_too_new(self):
        score, flags, skips = scan.score_token(m(age_min=2, vol_5m=10_000), RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertIn("too_new", kinds)
        self.assertNotIn("momentum_chase", kinds)
        self.assertEqual(first(skips), "too_new")

    def test_no_momentum_tag_when_low_liquidity(self):
        score, flags, skips = scan.score_token(m(liq=2_000, vol_5m=5_000), RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertIn("low_liquidity", kinds)
        self.assertNotIn("momentum_chase", kinds)
        self.assertEqual(first(skips), "low_liquidity")

    def test_no_momentum_tag_when_thin_activity(self):
        score, flags, skips = scan.score_token(m(buys_1h=5, sells_1h=5, vol_5m=10_000), RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertIn("thin_activity", kinds)
        self.assertNotIn("momentum_chase", kinds)

    def test_no_momentum_tag_when_sell_pressure(self):
        # 20 buys / 80 sells = 0.20, below MIN_BUY_RATIO_1H, with otherwise valid market data
        score, flags, skips = scan.score_token(m(buys_1h=20, sells_1h=80, vol_5m=10_000), RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertIn("sell_pressure", kinds)
        self.assertNotIn("momentum_chase", kinds)
        self.assertEqual(first(skips), "sell_pressure")

    def test_passes_when_volume_below_threshold(self):
        # 5m vol = 10% of liq, all earlier gates ok; later rug/helius gates may still add skips
        # if REQUIRE_HOLDER_DATA and we only pass a stub rc — rc here is complete, so this should pass market+rc
        hz = dict(status="ok", top10_pct=10, creator_pct=0, early_buy_pct=1, early_wallets=20,
                  early_hold_pct=0, creator_sold_alloc_pct=0, mint_auth_enabled=False, freeze_auth_enabled=False)
        score, flags, skips = scan.score_token(m(vol_5m=2_000), RC, hz)
        self.assertFalse(any(s.startswith("momentum_chase") for s in skips), skips)
        # may still skip on holder data depending on REQUIRE_HOLDER_DATA; market gates must be clean
        market = {"no_price_data","liquidity_unknown","no_liq_data","bonding_curve","low_liquidity","age_unknown","too_new","too_old",
                  "txn_data_unknown","thin_activity","sell_pressure","suspicious_buy_ratio","momentum_chase"}
        self.assertFalse({s.split("(")[0] for s in skips} & market, skips)


if __name__ == "__main__":
    unittest.main()
