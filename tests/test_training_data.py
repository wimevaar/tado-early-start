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
# Load the pure comfort module without importing Home Assistant.
from types import ModuleType
package = ModuleType("test_tado_comfort")
package.__path__ = [str(ROOT)]
sys.modules[package.__name__] = package
from test_tado_comfort import comfort
regression = load("regression")
NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


class TrainingTests(unittest.TestCase):
    def test_archive_retains_distinct_observations_and_samples(self):
        observations = [dict(ended_at=(NOW + timedelta(seconds=i)).isoformat(), source="recorder", fingerprint="room", indoor_c=18) for i in range(20001)]
        self.assertEqual(len(training.merge_observations(observations)), 20001)
        samples = [dict(id=str(i), source="recorder", started_at=NOW.isoformat(), ended_at=(NOW + timedelta(seconds=i)).isoformat()) for i in range(250)]
        self.assertEqual(len(training.merge_samples(samples, hourly=True)), 250)

    def test_regression_duration_bounds_and_archive_size(self):
        rows = [{"gap_c": 0.1, "minutes": 720, "outdoor_c": None} for _ in range(250)]
        model = regression.WarmupRegression(rows)
        self.assertEqual(model.sample_count, 250)
        self.assertTrue(model.add_sample(0.1, None, 1))
        self.assertFalse(model.add_sample(0.099, None, 1))
        self.assertFalse(model.add_sample(0.1, None, 721))
        self.assertEqual(model.sample_count, 251)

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

    def test_comfort_starts_on_setpoint_change_before_warmth_is_detected(self):
        collector = comfort.ComfortCollector("recorder")
        collector.observe(NOW, 17.0, 17.0, False, clean=True)
        started = NOW + timedelta(minutes=1)
        collector.observe(started, 17.0, 18.0, False, clean=True)
        collector.observe(started + timedelta(minutes=16), 17.1, 18.0, True, clean=True)
        self.assertIsNone(collector.observe(
            started + timedelta(minutes=39), 17.7, 18.0, True, clean=True,
        ))
        row = collector.observe(started + timedelta(minutes=40), 17.8, 18.0, True, clean=True)
        self.assertEqual(row["minutes"], 40)
        self.assertEqual(row["started_at"], started.isoformat())

    def test_comfort_censors_before_auxiliary_heat_or_changed_setpoint(self):
        for clean, target in ((False, 18.), (True, 16.)):
            c = comfort.ComfortCollector("live")
            c.observe(NOW, 17., 17., False, clean=True)
            c.observe(NOW + timedelta(minutes=1), 17., 18., True, clean=True)
            c.observe(NOW + timedelta(minutes=21), 17.4, 18., True, clean=True)
            row = c.observe(NOW + timedelta(minutes=22), 17.9, target, True, clean=clean)
            self.assertIsNone(row["minutes"])
            self.assertEqual(row["observed_minutes"], 20)

    def test_comfort_shadow_uses_uncapped_time_and_rejects_extrapolation(self):
        rows = [dict(gap_c=.8, minutes=m) for m in (50, 60, 90, 120)]
        rows.append(dict(gap_c=.8, minutes=None))
        self.assertEqual(comfort.comfort_hint(rows, 17., 18.)["comfort_shadow_minutes"], 102)
        self.assertIsNone(comfort.comfort_hint(rows, 14., 18.)["comfort_shadow_minutes"])
        self.assertEqual(comfort.comfort_hint(rows, 17.8, 18.)["comfort_shadow_minutes"], 0)

    def test_eight_incomplete_trajectories_train_temperature_response(self):
        cycles = [
            {"minutes": None, "target_c": 19., "trajectory": [(0., 16.9), (30., 17.8), (60., 18.6)]}
            for _ in range(8)
        ]
        self.assertIsNone(comfort.comfort_hint(cycles[:7], 16.9, 19.)["comfort_shadow_minutes"])
        estimate = comfort.comfort_hint(cycles, 16.9, 19.)
        self.assertEqual(estimate["comfort_training_trajectories"], 8)
        self.assertEqual(estimate["comfort_completed_cycles"], 0)
        self.assertEqual(estimate["comfort_estimator"], "comfort_trajectory")
        self.assertGreater(estimate["comfort_shadow_minutes"], 60)

    def test_completed_and_partial_trajectories_share_the_training_threshold(self):
        partial = {"minutes": None, "target_c": 19., "trajectory": [(0., 16.9), (60., 18.6)]}
        complete = {"minutes": 75., "target_c": 19., "trajectory": [(0., 16.9), (75., 18.8)]}
        estimate = comfort.comfort_hint([partial]*5 + [complete]*3, 16.9, 19.)
        self.assertEqual(estimate["comfort_training_trajectories"], 8)
        self.assertEqual(estimate["comfort_completed_cycles"], 3)
        self.assertEqual(estimate["comfort_estimator"], "comfort_trajectory")
