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
        # CPMM fills need depth: a true-zero / missing DexScreener liquidity.usd is no_liq_data
        score, flags, skips = scan.score_token(
            dict(price=1.0, liq=0, age_min=20, vol_5m=100, vol_1h=1000,
                 buys_1h=40, sells_1h=30),
            dict(mint_auth_enabled=False, freeze_auth_enabled=False, top10_pct=10, creator_pct=0,
                 insider_pct=0, lp_locked_pct=100, rugged=False, danger=[], warn=[]),
        )
        self.assertIn("no_liq_data", [s.split("(")[0] for s in skips])


class EntryPoolSkip(unittest.TestCase):
    RC = dict(mint_auth_enabled=False, freeze_auth_enabled=False, top10_pct=10, creator_pct=0,
              insider_pct=0, lp_locked_pct=100, rugged=False, danger=[], warn=[])

    def _m(self, **kw):
        base = dict(price=1.0, liq=20_000, age_min=60, vol_5m=1_000, vol_1h=15_000,
                    buys_1h=200, sells_1h=150, dex="pumpswap", src="dexscreener", liq_src="dexscreener")
        base.update(kw)
        return base

    def test_entry_pool_skip_helpers(self):
        self.assertEqual(scan.entry_pool_skip("pumpfun", 12_000), "bonding_curve(pumpfun)")
        self.assertEqual(scan.entry_pool_skip("moonshot", None), "bonding_curve(moonshot)")
        self.assertEqual(scan.entry_pool_skip("pumpswap", None), "no_liq_data")
        self.assertEqual(scan.entry_pool_skip("pumpswap", 0), "no_liq_data")
        self.assertEqual(scan.entry_pool_skip("raydium", 8000), None)
        self.assertIsNone(scan.entry_pool_skip("pumpswap", 8000))

    def test_score_skips_pumpfun_even_with_gt_liq(self):
        # ABBOTT-like: dexId pumpfun, DexScreener liquidity omitted, GT reserve filled in
        score, flags, skips = scan.score_token(
            self._m(dex="pumpfun", liq=15_000, liq_src="geckoterminal", src="dexscreener"), self.RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertIn("bonding_curve", kinds)
        self.assertIn("no_liq_data", kinds)

    def test_score_skips_gt_only_liq_on_amm(self):
        score, flags, skips = scan.score_token(
            self._m(dex="raydium", liq=15_000, liq_src="geckoterminal", src="geckoterminal"), self.RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertNotIn("bonding_curve", kinds)
        self.assertIn("no_liq_data", kinds)

    def test_score_allows_pumpswap_with_dex_liq(self):
        score, flags, skips = scan.score_token(self._m(dex="pumpswap"), self.RC)
        kinds = [s.split("(")[0] for s in skips]
        self.assertNotIn("bonding_curve", kinds)
        self.assertNotIn("no_liq_data", kinds)
        self.assertNotIn("low_liquidity", kinds)

    def test_gt_only_metrics_are_not_treated_as_dex_liq(self):
        # mint not on DexScreener: metrics_from_gt, liq_src must not count as liquidity.usd
        self.assertIsNone(scan.dexscreener_liq_usd(dict(liq=12_000, src="geckoterminal", liq_src="geckoterminal")))
        # After fill_missing_liquidity adopts a DexScreener pool, src may still be geckoterminal but liq_src is dexscreener:*
        self.assertEqual(scan.dexscreener_liq_usd(dict(liq=12_000, src="geckoterminal", liq_src="dexscreener:pair")), 12_000)
        self.assertEqual(scan.dexscreener_liq_usd(dict(liq=12_000, src="dexscreener", liq_src="dexscreener")), 12_000)
        self.assertIsNone(scan.dexscreener_liq_usd(dict(liq=12_000, src="dexscreener", liq_src="geckoterminal")))


if __name__ == "__main__":
    unittest.main()
