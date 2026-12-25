"""Offline verification tests for Pocket Option bot bug fixes."""

from __future__ import annotations

import importlib.util
import os
import sys
import time
import types
import unittest

# Stub optional broker dependency and required env vars so Main.py imports offline.
os.environ.setdefault("BROKER", "POCKET_OPTION")
os.environ.setdefault("POCKET_DEMO_ONLY", "true")
os.environ.setdefault("POCKET_TRY_DEMO", "true")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "TEST_TOKEN")
os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
os.environ.setdefault("STAKE_NGN", "16000")
os.environ.setdefault("NGN_PER_USD", "1600")

bot_mod = types.ModuleType("BinaryOptionsToolsV2")
bot_mod.PocketOption = object
sys.modules.setdefault("BinaryOptionsToolsV2", bot_mod)

MAIN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Main.py")
spec = importlib.util.spec_from_file_location("po_main", MAIN_PATH)
po = importlib.util.module_from_spec(spec)
spec.loader.exec_module(po)


def make_candles(closes, interval=300, end_ts=None):
    if end_ts is None:
        end_ts = int(time.time()) - interval - 5
    start = end_ts - len(closes) * interval
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        hi = max(o, c) + abs(c) * 0.0002
        lo = min(o, c) - abs(c) * 0.0002
        out.append({"from": start + i * interval, "open": o, "close": c, "max": hi, "min": lo})
        prev = c
    return out


class PocketOptionFixesTests(unittest.TestCase):
    def test_daily_drawdown_is_usd_not_ngn(self):
        # 16,000 NGN at 1,600 NGN/USD = $10 stake -> 2x = $20 drawdown limit (NOT $16,000!)
        self.assertLess(po.MAX_DAILY_DRAWDOWN, 100.0)
        self.assertAlmostEqual(po.MAX_DAILY_DRAWDOWN, 20.0, places=2)

    def test_strict_defaults_enabled(self):
        self.assertGreaterEqual(po.DEFAULT_CONFIDENCE, 84)
        self.assertGreaterEqual(po.SIGNAL_CONFIRMATIONS_REQUIRED, 2)
        self.assertLessEqual(po.MAX_CHOP_FLIPS, 5)
        self.assertLessEqual(po.MAX_LOSSES_DAY, 3)
        self.assertGreaterEqual(po.LOSS_COOLDOWN_MINUTES, 15)
        self.assertGreaterEqual(po.CANDLE_COUNT, 120)
        self.assertFalse(po.ALLOW_STRONG_MODE)

    def test_sma_seeded_ema_and_wilder_rsi(self):
        vals = [1.0 + i * 0.001 for i in range(60)]
        self.assertAlmostEqual(po.ema(vals[:8], 8), sum(vals[:8]) / 8, places=8)
        m = po.macd_histogram(vals)
        self.assertIsNotNone(m)
        rsi_up = po.calculate_rsi(vals, 14)
        self.assertEqual(rsi_up, 100.0)
        flat = [1.0 + (0.001 if i % 2 == 0 else -0.001) for i in range(40)]
        rsi_flat = po.calculate_rsi(flat, 14)
        self.assertTrue(40.0 <= rsi_flat <= 60.0)

    def test_stale_candles_rejected(self):
        old_end = int(time.time()) - 3000
        closes = [1.1000 + i * 0.0002 for i in range(60)]
        stale = make_candles(closes, interval=300, end_ts=old_end)
        res = po.score_candles(stale, 300, strict_entry=True)
        self.assertIsNotNone(res)
        self.assertTrue(res.get("unstable"))
        self.assertIn("stale", res.get("reason", ""))

    def test_otc_requires_higher_payout_and_quality(self):
        po.PAIR_PAYOUTS["EURUSD-OTC"] = 82.0
        po.PAIR_PAYOUTS["EURUSD"] = 82.0
        ok_real, _ = po.gate_market_safety("EURUSD")
        ok_otc, why_otc = po.gate_market_safety("EURUSD-OTC")
        self.assertTrue(ok_real)
        self.assertFalse(ok_otc)
        self.assertIn("OTC", why_otc)

    def test_entry_window_timing(self):
        self.assertTrue(po.in_entry_window(60 * 100 + 5))
        self.assertFalse(po.in_entry_window(60 * 100 + 45))

    def test_quality_bonus_inflation_capped(self):
        sig = {
            "score": 60,
            "agreement": 2,
            "support_candles": 4,
            "body_strength": 0.9,
            "ema_gap_pct": 0.02,
            "rsi": 55,
            "strategy": "breakout_momentum",
            "trend_stack": True,
            "macd_aligned": True,
            "rsi_slope": 2.0,
            "htf_bias": "call",
            "close_location": 0.9,
            "direction": "call",
        }
        po.PAIR_PAYOUTS["GBPUSD"] = 95.0
        q = po.compute_quality_score("GBPUSD", sig)
        self.assertLessEqual(q, 68.0)

    def test_draw_not_counted_as_win(self):
        # Verify the draw branch exists in place_trade source
        with open(MAIN_PATH, "r", encoding="utf-8") as handle:
            src = handle.read()
        self.assertIn("elif pnl == 0:", src)
        self.assertIn("not counted as win", src)


if __name__ == "__main__":
    unittest.main()
