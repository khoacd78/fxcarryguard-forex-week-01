"""Unit tests for FXCarryGuard (predicted-forex-week-01)."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402


class TestFXCarryGuard(unittest.TestCase):
    def test_mppm_cash_par_and_variance_penalty(self) -> None:
        self.assertAlmostEqual(bot.compute_mppm([0.0, 0.0, 0.0, 0.0, 0.0]), 0.0, places=9)
        steady = bot.compute_mppm([0.002, 0.002, 0.002, 0.002, 0.002])
        noisy = bot.compute_mppm([0.022, -0.018, 0.022, -0.018, 0.002])
        self.assertGreater(steady, 0.0)
        self.assertGreater(steady, noisy)
        self.assertEqual(bot.compute_mppm([-1.0, 0.01]), -100.0)

    def test_session_calendar_windows(self) -> None:
        # Sun Dec 27 18:45 UTC = 13:45 ET -> before 17:00 ET week open
        self.assertEqual(bot.check_fx_session(datetime(2026, 12, 27, 18, 45, tzinfo=timezone.utc)), (False, "pre_week_open", False))
        # Sun Dec 27 22:20 UTC = 17:20 ET -> open for Monday trading day
        self.assertEqual(bot.check_fx_session(datetime(2026, 12, 27, 22, 20, tzinfo=timezone.utc)), (True, "open", False))
        self.assertEqual(bot.fx_trading_day_key(datetime(2026, 12, 27, 22, 20, tzinfo=timezone.utc)), "2026-12-28")
        # Mon Dec 28 22:00 UTC = 17:00 ET -> daily rollover pause
        self.assertEqual(bot.check_fx_session(datetime(2026, 12, 28, 22, 0, tzinfo=timezone.utc)), (False, "daily_rollover_pause", False))
        # Thu Dec 31 21:40 UTC = 16:40 ET -> pre-holiday flatten window
        self.assertEqual(bot.check_fx_session(datetime(2026, 12, 31, 21, 40, tzinfo=timezone.utc)), (True, "pre_holiday_flatten", True))
        # Fri Jan 1 12:00 UTC -> New Year's holiday closure
        self.assertEqual(bot.check_fx_session(datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)), (False, "new_year_holiday_closure", False))
        # Sun Jan 3 22:30 UTC = 17:30 ET -> reopened for Monday Jan 4
        self.assertEqual(bot.check_fx_session(datetime(2027, 1, 3, 22, 30, tzinfo=timezone.utc)), (True, "open", False))
        self.assertEqual(bot.fx_trading_day_key(datetime(2027, 1, 3, 22, 30, tzinfo=timezone.utc)), "2027-01-04")
        # Mon Jan 4 21:56 UTC = 16:56 ET -> final cutoff
        self.assertEqual(bot.check_fx_session(datetime(2027, 1, 4, 21, 56, tzinfo=timezone.utc)), (False, "race_ending_cutoff", False))

    def test_usd_value_and_sign(self) -> None:
        self.assertAlmostEqual(bot.unit_value_usd("EUR-USD.KRAKEN", 1.07), 1.07)
        self.assertAlmostEqual(bot.unit_value_usd("USD-CAD.KRAKEN", 1.43), 1.0)
        self.assertEqual(bot.usd_exposure_sign("EUR-USD.KRAKEN"), -1.0)
        self.assertEqual(bot.usd_exposure_sign("USD-CAD.KRAKEN"), 1.0)

    def test_qty_increment_rounding(self) -> None:
        self.assertEqual(bot.format_qty_step(123.456789123, "0.00000001"), "123.45678912")
        self.assertEqual(bot.format_qty_step(123.9, "1"), "123")
        self.assertEqual(bot.format_qty_step(0.0, "0.00000001"), "0")

    def test_order_safety_guard(self) -> None:
        allowed = {"EUR-USD.KRAKEN"}
        good = {
            "client_order_id": "mf1.a1b2c3d4.100",
            "symbol": "EUR-USD.KRAKEN",
            "asset_class": "fx",
            "side": "buy",
            "type": "market",
            "qty": "100",
            "time_in_force": "gtc",
        }
        bot.assert_order_safe(good, allowed, "a1b2c3d4")
        bad_class = dict(good, asset_class="crypto")
        with self.assertRaises(ValueError):
            bot.assert_order_safe(bad_class, allowed, "a1b2c3d4")
        bad_tag = dict(good, client_order_id="bad-tag")
        with self.assertRaises(ValueError):
            bot.assert_order_safe(bad_tag, allowed, "a1b2c3d4")
        bad_sym = dict(good, symbol="BTC-USD")
        with self.assertRaises(ValueError):
            bot.assert_order_safe(bad_sym, allowed, "a1b2c3d4")

    def test_mean_reversion_signal_and_veto(self) -> None:
        bars_5m = [1.0680, 1.06802, 1.06805, 1.06806]
        bars_1h = [1.0700 + 0.0005 * math.sin(i * 0.25) for i in range(120)]
        # Sharp 24h dip with stabilized 5m tape -> long mean-reversion entry
        sig = bot.compute_fx_signal("EUR-USD.KRAKEN", 1.06805, 1.06809, bars_5m, bars_1h, entry_z=1.5)
        self.assertEqual(sig.direction, 1)
        self.assertEqual(sig.reason, "mr_long_entry")

        # Wide spread blocks entry
        sig_sp = bot.compute_fx_signal("EUR-USD.KRAKEN", 1.0675, 1.0685, bars_5m, bars_1h, entry_z=1.5)
        self.assertEqual(sig_sp.direction, 0)
        self.assertEqual(sig_sp.reason, "spread_too_wide")

        # Large 72h breakout (+2.3%) vetoes fading
        bars_trend = [1.0500 + 0.0003 * i for i in range(120)]
        sig_tr = bot.compute_fx_signal("EUR-USD.KRAKEN", 1.0860, 1.08604, [1.0860, 1.0860, 1.0860], bars_trend, entry_z=1.5)
        self.assertEqual(sig_tr.direction, 0)
        self.assertEqual(sig_tr.reason, "trend_breakout_veto")

    def test_usd_and_gross_caps(self) -> None:
        sigs = {
            "EUR-USD.KRAKEN": bot.SignalSnapshot("EUR-USD.KRAKEN", 1.07, 0.3, -2.0, 1.0, 0.004, 0.0, 0.0, 0.0, 0.0, 1, False, "mr_long_entry"),
            "GBP-USD.KRAKEN": bot.SignalSnapshot("GBP-USD.KRAKEN", 1.27, 0.9, -2.0, 1.0, 0.004, 0.0, 0.0, 0.0, 0.0, 1, False, "mr_long_entry"),
            "AUD-USD.KRAKEN": bot.SignalSnapshot("AUD-USD.KRAKEN", 0.65, 1.5, -2.0, 1.0, 0.004, 0.0, 0.0, 0.0, 0.0, 1, False, "mr_long_entry"),
            "USD-CAD.KRAKEN": bot.SignalSnapshot("USD-CAD.KRAKEN", 1.43, 0.9, 2.0, 1.0, 0.004, 0.0, 0.0, 0.0, 0.0, -1, False, "mr_short_entry"),
        }
        targets = bot.build_target_notionals(sigs, equity=100000.0, risk_scale=1.0)
        gross = sum(abs(v) for v in targets.values())
        net_usd = sum(v * bot.usd_exposure_sign(k) for k, v in targets.items())
        self.assertLessEqual(gross, 80000.0 + 1e-6)
        self.assertLessEqual(abs(net_usd), 40000.0 + 1e-6)

    def test_risk_state_daily_stop_and_profit_lock(self) -> None:
        tmp = Path(__file__).resolve().parent / "_tmp_state.json"
        st = bot.BotState("https://api.predicted.gg", "k", "a1b2c3d4", ["EUR-USD.KRAKEN"], tmp)
        t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        scale, _ = bot.evaluate_risk_state(st, 100000.0, t0)
        self.assertEqual(scale, 1.0)
        scale_up, note_up = bot.evaluate_risk_state(st, 100400.0, t0)
        self.assertEqual(scale_up, 0.5)
        self.assertIn("profit_lock", note_up)
        scale_dn, note_dn = bot.evaluate_risk_state(st, 99400.0, t0)
        self.assertEqual(scale_dn, 0.0)
        self.assertIn("daily_loss_stop", note_dn)


if __name__ == "__main__":
    unittest.main()
