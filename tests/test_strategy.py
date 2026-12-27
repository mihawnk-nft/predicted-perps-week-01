"""Stdlib unit tests for the predicted-perps-week-01 strategy."""
import math
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "python"))
from strategy import (  # noqa: E402
    MAX_GROSS, RACE_END_TS, RACE_START_TS, SymbolState, bind_nonce,
    cap_gross, chunk_deltas, cumulative_risk_scale, ema, fill_pace_target,
    funding_scale, hourly_vol, mppm, realised_vol_scale, signal_score,
    target_weight,
)

BTC = "BTC-PERP.HYPERLIQUID"
MID_RACE = (RACE_START_TS + RACE_END_TS) // 2


def trend_closes(n=240, start=100.0, drift=0.001):
    return [start * (1.0 + drift) ** i for i in range(n)]


class TestSignal(unittest.TestCase):
    def test_ema_constant(self):
        self.assertAlmostEqual(ema([5.0] * 20, 9), 5.0)

    def test_score_needs_history(self):
        self.assertEqual(signal_score([100.0] * 100), 0.0)

    def test_score_uptrend_positive_downtrend_negative(self):
        self.assertGreater(signal_score(trend_closes(drift=0.0015)), 0.35)
        self.assertLess(signal_score(trend_closes(drift=-0.0015)), -0.35)

    def test_score_flat_near_zero(self):
        closes = [100.0 + (0.05 if i % 2 else -0.05) for i in range(240)]
        self.assertLess(abs(signal_score(closes)), 0.35)

    def test_vol_scale_clamped(self):
        wild = [100.0 * (1.03 if i % 2 else 0.97) ** 1 for i in range(240)]
        wild = [100.0]
        for i in range(239):
            wild.append(wild[-1] * (1.03 if i % 2 else 0.97))
        self.assertGreaterEqual(realised_vol_scale(wild), 0.35)
        self.assertLessEqual(realised_vol_scale(trend_closes(drift=0.0001)), 1.0)
        self.assertGreater(hourly_vol(wild), hourly_vol(trend_closes()))


class TestTargetWeight(unittest.TestCase):
    def test_long_on_uptrend_short_on_downtrend(self):
        w, _ = target_weight(BTC, trend_closes(drift=0.0015), SymbolState(), MID_RACE)
        self.assertGreater(w, 0)
        self.assertLessEqual(w, 0.195 + 1e-9)
        w, _ = target_weight(BTC, trend_closes(drift=-0.0015), SymbolState(), MID_RACE)
        self.assertLess(w, 0)
        self.assertGreaterEqual(w, -0.195 - 1e-9)

    def test_flat_market_no_position(self):
        closes = [100.0 + (0.05 if i % 2 else -0.05) for i in range(240)]
        w, reason = target_weight(BTC, closes, SymbolState(), MID_RACE)
        self.assertEqual(w, 0.0)
        self.assertEqual(reason, "no-trend")

    def test_stop_loss_long_and_short(self):
        closes = trend_closes(drift=0.0015)
        st = SymbolState(qty=1.0, entry_price=closes[-1] * 1.05)
        w, reason = target_weight(BTC, closes, st, MID_RACE, current_weight=0.15)
        self.assertEqual((w, reason), (0.0, "stop-loss"))
        st = SymbolState(qty=-1.0, entry_price=closes[-1] * 0.95)
        w, reason = target_weight(BTC, closes, st, MID_RACE, current_weight=-0.15)
        self.assertEqual((w, reason), (0.0, "stop-loss"))

    def test_day_stop_and_deadline_flatten(self):
        closes = trend_closes(drift=0.0015)
        st = SymbolState(qty=1.0, entry_price=closes[-1])
        w, reason = target_weight(BTC, closes, st, MID_RACE,
                                  current_weight=0.15, halted=True)
        self.assertEqual((w, reason), (0.0, "day-stop"))
        w, reason = target_weight(BTC, closes, st, RACE_END_TS - 3600,
                                  current_weight=0.15)
        self.assertEqual((w, reason), (0.0, "flatten-before-deadline"))

    def test_cooldown_blocks_entry(self):
        st = SymbolState(cooldown_until_ts=MID_RACE + 3600)
        w, reason = target_weight(BTC, trend_closes(drift=0.0015), st, MID_RACE)
        self.assertEqual((w, reason), (0.0, "cooldown"))

    def test_no_new_entry_in_last_12h(self):
        w, reason = target_weight(BTC, trend_closes(drift=0.0015), SymbolState(),
                                  RACE_END_TS - 6 * 3600)
        self.assertEqual((w, reason), (0.0, "no-new-entry-late"))

    def test_hold_between_decisions(self):
        st = SymbolState(qty=1.0, entry_price=trend_closes()[-1])
        w, reason = target_weight(BTC, trend_closes(), st, MID_RACE,
                                  current_weight=0.12, decide=False)
        self.assertEqual((w, reason), (0.12, "hold-between-decisions"))


class TestRiskOverlays(unittest.TestCase):
    def test_cumulative_risk_scale(self):
        self.assertEqual(cumulative_risk_scale(0.0), 1.0)
        self.assertEqual(cumulative_risk_scale(-0.01), 0.75)
        self.assertEqual(cumulative_risk_scale(-0.02), 0.50)
        self.assertEqual(cumulative_risk_scale(0.03), 0.80)

    def test_funding_scale(self):
        self.assertEqual(funding_scale(0.8, 0.0001), 0.70)    # long pays
        self.assertEqual(funding_scale(-0.8, -0.0001), 0.70)  # short pays
        self.assertEqual(funding_scale(0.8, -0.0001), 1.0)    # long receives
        self.assertEqual(funding_scale(0.8, None), 1.0)
        self.assertEqual(funding_scale(0.8, 0.00001), 1.0)    # below cap

    def test_cap_gross(self):
        capped = cap_gross({"a": 0.3, "b": -0.3, "c": 0.2})
        self.assertAlmostEqual(sum(abs(v) for v in capped.values()), MAX_GROSS)
        self.assertLess(MAX_GROSS, 0.40)  # liquidation out of reach
        small = cap_gross({"a": 0.1, "b": -0.05})
        self.assertEqual(small, {"a": 0.1, "b": -0.05})

    def test_chunk_deltas_under_order_cap(self):
        chunks = chunk_deltas(0.39)   # full BTC flip
        self.assertTrue(all(abs(c) <= 0.20 + 1e-9 for c in chunks))
        self.assertAlmostEqual(sum(chunks), 0.39)
        self.assertEqual(chunk_deltas(0.0), [])
        self.assertEqual(len(chunk_deltas(-0.15)), 1)


class TestGatesAndScoring(unittest.TestCase):
    def test_fill_pace(self):
        self.assertEqual(fill_pace_target(RACE_START_TS), 0)
        self.assertEqual(fill_pace_target(RACE_END_TS), 14)
        mid = fill_pace_target(MID_RACE)
        self.assertTrue(6 <= mid <= 8)

    def test_mppm_par_and_sign(self):
        self.assertAlmostEqual(mppm([0.0] * 8), 0.0)
        self.assertGreater(mppm([0.001] * 8), 0)
        self.assertLess(mppm([-0.001] * 8), 0)
        # gamma=10: same mean, more variance scores worse
        steady = mppm([0.001] * 8)
        swingy = mppm([0.011, -0.009] * 4)
        self.assertGreater(steady, swingy)

    def test_mppm_ruin_floor(self):
        self.assertEqual(mppm([-1.0, 0.01]), -100.0)

    def test_bind_nonce_format_and_determinism(self):
        nonce = bind_nonce("predicted-perps-week-01", "acct123", "agt_abc")
        self.assertTrue(re.fullmatch(r"mf1:[a-z2-7]{40}", nonce))
        self.assertEqual(nonce, bind_nonce("predicted-perps-week-01",
                                           "acct123", "agt_abc"))
        self.assertNotEqual(nonce, bind_nonce("predicted-perps-week-01",
                                              "acct123", "agt_xyz"))


if __name__ == "__main__":
    unittest.main()
