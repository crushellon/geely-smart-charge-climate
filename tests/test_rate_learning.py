"""Standard library tests for the learning engine."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

path = Path(__file__).resolve().parents[1] / "custom_components/geely_smart_charge_climate/rate_learning.py"
spec = importlib.util.spec_from_file_location("rate_learning_test", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
RateLearner = module.RateLearner


class RateLearningTests(unittest.TestCase):
    def setUp(self):
        self.t = datetime(2026, 11, 21, 0, 0, tzinfo=timezone.utc)

    def observe(self, learner, key, soc, minutes, charging=True, eligible=True, soc_minutes=None):
        at = self.t + timedelta(minutes=minutes)
        soc_at = self.t + timedelta(minutes=soc_minutes) if soc_minutes is not None else at
        learner.observe(session_id=key, soc=soc, charging=charging, at=at,
                        soc_at=soc_at, eligible=eligible)

    def session(self, learner, key, start, end, minutes):
        self.observe(learner, key, start, 0)
        self.observe(learner, key, end, minutes)
        # Later power/OFF verification must not add time to the sample.
        self.observe(learner, key, end, minutes + 5, charging=False, soc_minutes=minutes)
        self.assertTrue(learner.finish(session_id=key, target_reached=True))

    def test_default_nominal_7_effective_6_5(self):
        self.assertAlmostEqual(module.effective_fallback_kw(7), 6.5)

    def test_completed_session_learning_and_persistence(self):
        learner = RateLearner()
        self.session(learner, "one", 52, 80, 180)
        self.assertIsNone(learner.learned_rate)
        self.session(learner, "two", 40, 80, 250)
        self.assertIsNone(learner.learned_rate)
        self.session(learner, "three", 60, 80, 120)
        self.assertAlmostEqual(learner.learned_rate, 88 * 60 / 550)
        self.assertEqual(learner.samples[0]["minutes"], 180)
        self.assertEqual(len(learner.samples), 3)
        restored = RateLearner.from_storage(learner.to_storage())
        self.assertEqual(restored.samples, learner.samples)
        self.assertFalse(restored.active)

    def test_no_sample_until_session_finishes(self):
        learner = RateLearner()
        self.observe(learner, "one", 40, 0)
        self.observe(learner, "one", 50, 60)
        self.observe(learner, "one", 65, 150)
        self.assertEqual(learner.samples, [])
        self.assertTrue(learner.finish(session_id="one", target_reached=True))
        self.assertEqual(len(learner.samples), 1)
        self.assertFalse(learner.finish(session_id="one", target_reached=True))

    def test_short_or_incomplete_session_rejected(self):
        learner = RateLearner()
        self.observe(learner, "short", 42, 0)
        self.observe(learner, "short", 46, 20)
        self.assertFalse(learner.finish(session_id="short", target_reached=True))
        self.observe(learner, "missed", 40, 30)
        self.observe(learner, "missed", 70, 210)
        self.assertFalse(learner.finish(session_id="missed", target_reached=False))
        self.assertEqual(learner.samples, [])

    def test_excludes_near_full_taper_and_stop_delay(self):
        learner = RateLearner()
        self.observe(learner, "full", 48, 0)
        self.observe(learner, "full", 90, 260)
        self.observe(learner, "full", 99, 350)
        self.observe(learner, "full", 100, 390, charging=False)
        self.assertTrue(learner.finish(session_id="full", target_reached=True))
        self.assertEqual(learner.samples[0]["end_soc"], 90)
        self.assertEqual(learner.samples[0]["minutes"], 260)

    def test_interrupted_and_public_sessions_rejected(self):
        learner = RateLearner()
        self.observe(learner, "paused", 40, 0)
        self.observe(learner, "paused", 50, 60)
        self.observe(learner, "paused", 50, 61, charging=False)
        self.observe(learner, "paused", 50, 65)
        self.observe(learner, "paused", 80, 250)
        self.assertFalse(learner.finish(session_id="paused", target_reached=True))
        self.observe(learner, "public", 40, 0)
        self.observe(learner, "public", 60, 120, eligible=False)
        self.observe(learner, "public", 80, 240)
        self.assertFalse(learner.finish(session_id="public", target_reached=True))

    def test_no_sample_after_reset_in_current_session(self):
        learner = RateLearner(blocked_id="current")
        self.observe(learner, "current", 50, 0)
        self.observe(learner, "current", 80, 180)
        self.assertFalse(learner.finish(session_id="current", target_reached=True))

    def test_ignores_legacy_storage_and_bad_rows(self):
        restored = RateLearner.from_storage({"samples": [9.2, 8.0], "sessions": [
            {"start_soc": 40, "end_soc": 80, "minutes": 0},
            {"start_soc": 40, "end_soc": 99, "minutes": 250},
        ]})
        self.assertEqual(restored.samples, [])

    def test_retains_last_ten_sessions(self):
        learner = RateLearner()
        for i in range(12):
            self.session(learner, str(i), 50, 80, 180)
        self.assertEqual(len(learner.samples), 10)
        self.assertEqual(learner.samples[0]["session_id"], "2")


if __name__ == "__main__":
    unittest.main()
