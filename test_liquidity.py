#!/usr/bin/env python3
"""Unit tests for the missing-liquidity DexScreener pair fallback (PAPER TRADING ONLY; no network)."""
import unittest
from unittest.mock import patch

import scan


def m(**kw):
    base = dict(mint="Mint111", pair="Pair111", dex="pumpfun", price=1.0, liq=None,
                age_min=20, buys_1h=40, sells_1h=30, vol_5m=100)
    base.update(kw)
    return base


PAIR_WITH_LIQ = {
    "chainId": "solana",
    "pairAddress": "Pair111",
    "dexId": "pumpswap",
    "liquidity": {"usd": 8000},
    "quoteToken": {"address": scan.SOL_MINT},
}
OTHER_POOL = {
    "chainId": "solana",
    "pairAddress": "Pair222",
    "dexId": "raydium",
    "liquidity": {"usd": 12000},
    "quoteToken": {"address": scan.SOL_MINT},
}


class LiqFallback(unittest.TestCase):
    def test_fill_from_fresh_pair_read(self):
        tok = m()
        with patch("scan.get_json", return_value={"pair": PAIR_WITH_LIQ}) as g:
            self.assertTrue(scan.fill_missing_liquidity(tok))
        self.assertEqual(tok["liq"], 8000)
        self.assertEqual(tok["liq_src"], "dexscreener:pair")
        self.assertTrue(any("latest/dex/pairs/solana/Pair111" in c.args[0] for c in g.call_args_list))

    def test_fill_from_other_pool_when_pair_has_no_depth(self):
        tok = m()
        def fake(url, src, params=None):
            if "token-pairs" in url:
                return [dict(PAIR_WITH_LIQ, liquidity=None), OTHER_POOL]
            return {"pairs": [dict(PAIR_WITH_LIQ, liquidity=None)]}
        with patch("scan.get_json", side_effect=fake):
            self.assertTrue(scan.fill_missing_liquidity(tok))
        self.assertEqual(tok["liq"], 12000)
        self.assertEqual(tok["pair"], "Pair222")
        self.assertEqual(tok["liq_src"], "dexscreener:token-pairs")

    def test_still_unknown_when_no_depth(self):
        tok = m()
        with patch("scan.get_json", return_value={"pairs": []}):
            self.assertFalse(scan.fill_missing_liquidity(tok))
        self.assertIsNone(tok["liq"])

    def test_worth_refresh_skips_too_new_or_thin(self):
        self.assertFalse(scan._worth_liq_refresh(m(age_min=2)))
        self.assertFalse(scan._worth_liq_refresh(m(buys_1h=5, sells_1h=5)))
        self.assertFalse(scan._worth_liq_refresh(m(liq=8000)))
        self.assertTrue(scan._worth_liq_refresh(m()))

    def test_zero_liq_still_unknown_in_score(self):
        # CPMM fills need depth: a true-zero / missing value must stay liquidity_unknown
        score, flags, skips = scan.score_token(
            dict(price=1.0, liq=0, age_min=20, vol_5m=100, vol_1h=1000,
                 buys_1h=40, sells_1h=30),
            dict(mint_auth_enabled=False, freeze_auth_enabled=False, top10_pct=10, creator_pct=0,
                 insider_pct=0, lp_locked_pct=100, rugged=False, danger=[], warn=[]),
        )
        self.assertIn("liquidity_unknown", [s.split("(")[0] for s in skips])


if __name__ == "__main__":
    unittest.main()
