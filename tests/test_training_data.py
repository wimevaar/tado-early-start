"""Deterministic tests for cutoffs, provenanced labels and hold-out selection."""
import importlib.util
import sys
import unittest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parents[1] / "custom_components/tado_early_start"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


training = load("training_data")
regression = load("regression")
NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


class TrainingTests(unittest.TestCase):
    def test_unknown_breaks_a_segment_without_synthetic_label(self):
        collector = training.Collector("live", "room")
        for minute, value, heating in [(0, 18, True), (5, 18.2, True), (10, None, False), (15, 20, True)]:
            self.assertEqual(collector.observe(NOW + timedelta(minutes=minute), value, 20, None, heating), (None, None))

    def test_clean_samples_have_deterministic_provenance(self):
        collector = training.Collector("recorder", "room")
        for minute in range(0, 20, 5):
            collector.observe(NOW + timedelta(minutes=minute), 18 + minute / 10, 20, 5, True)
        duration, rate = collector.observe(NOW + timedelta(minutes=20), 20, 20, 5, True)
        self.assertEqual(duration["minutes"], 20)
        self.assertEqual(rate["rate_c_per_minute"], 0.1)
        self.assertEqual(duration["dataset_version"], 2)
        self.assertEqual(training.merge_samples([duration, duration]), [duration])

    def test_regression_needs_independent_validation_and_stays_in_domain(self):
        rows = [
            {"gap_c": gap, "minutes": gap * 20, "outdoor_c": None,
             "ended_at": (NOW + timedelta(days=day)).isoformat()}
            for day in range(6) for gap in (1, 2, 3)
        ]
        self.assertIsNone(regression.WarmupRegression(rows[:6]).predict(2, None))
        selected = regression.WarmupRegression(rows)
        self.assertAlmostEqual(selected.predict(2, None), 40, delta=5)
        self.assertIsNone(selected.predict(7, None))

    def test_manual_heat_and_schedule_use_same_observation_gate(self):
        for mode in ("heat", "auto"):
            self.assertTrue(training.heating_observation(SimpleNamespace(
                state=mode, attributes={"hvac_action": "heating"},
            )))
        self.assertFalse(training.heating_observation(SimpleNamespace(
            state="heat", attributes={"hvac_action": "idle"},
        )))

    def test_partial_warmup_keeps_the_start_temperature(self):
        collector = training.Collector("live", "room")
        collector.observe(NOW, 17.0, 19.0, None, True, demand=17)
        collector.observe(NOW + timedelta(minutes=5), 17.0, 19.0, None, True, demand=20)
        collector.reset()
        first, second = collector.take_observations()
        self.assertEqual(first["started_at"], second["started_at"])
        self.assertEqual(second["indoor_c"], 17)
        self.assertEqual(second["demand_percent"], 20)

    def test_absolute_temperature_candidate_requires_later_validation(self):
        rows = [
            {"gap_c": gap, "start_temperature_c": start, "outdoor_c": None,
             "minutes": 20 * gap + 5 * (start - 16) + 10,
             "ended_at": (NOW + timedelta(days=day)).isoformat()}
            for day in range(6) for gap in (1, 2, 3) for start in (16, 18)
        ]
        self.assertIsNone(regression.WarmupRegression(rows[:6]).start_temperature_prediction(2, 18))
        selected = regression.WarmupRegression(rows)
        self.assertAlmostEqual(selected.start_temperature_prediction(2, 18), 60, delta=1)
        self.assertIsNone(selected.start_temperature_prediction(2, 22))
