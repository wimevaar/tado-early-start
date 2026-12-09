"""Pure deterministic cycle fixtures."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

pkg = ModuleType('cycle_test_package')
pkg.__path__ = [str(Path(__file__).parents[1] / 'custom_components/tado_early_start')]
sys.modules[pkg.__name__] = pkg
from cycle_test_package.cycle_data import CycleCollector, auxiliary_state, demand_state

T = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Cycles(unittest.TestCase):
    def test_auxiliary_only_accepts_supported_known_off(self):
        self.assertIs(auxiliary_state('switch.heater', 'off'), False)
        self.assertIs(auxiliary_state('switch.heater', 'on'), True)
        self.assertIs(auxiliary_state('climate.heater', 'heat', 'idle'), False)
        self.assertIs(auxiliary_state('climate.heater', 'off'), False)
        self.assertIsNone(auxiliary_state('climate.heater', 'heat', 'unknown'))
        self.assertIsNone(auxiliary_state('sensor.heater', 'off'))
        self.assertIsNone(auxiliary_state('switch.heater', 'unavailable'))

    def test_demand_precedence(self):
        for p in (1, 20, 100):
            self.assertTrue(demand_state(p, 'heat', 'idle'))
        self.assertFalse(demand_state(0, 'heat', 'heating'))
        self.assertTrue(demand_state(None, 'auto', 'heating'))
        self.assertIsNone(demand_state(None, 'auto', 'unknown'))
        self.assertIsNone(demand_state(1, 'off', 'off'))

    def test_sparse_rate_and_deadline(self):
        c = CycleCollector('live', 'room')
        c.update(T, 17.5, 20, None, True, measured=True)
        c.update(T+timedelta(minutes=150), 18.1, 20, None, True, measured=True)
        zero = T+timedelta(minutes=151)
        c.update(zero, 18.1, 20, None, False)
        c.advance(zero+timedelta(minutes=15))
        self.assertEqual(len(c.cycles), 1)
        self.assertEqual(c.cycles[0]['ended_at'], zero.isoformat())
        self.assertAlmostEqual(c.rates[0]['rate_c_per_minute'], 0.6/150)
        c.advance(zero+timedelta(minutes=20))
        self.assertEqual(len(c.cycles), 1)

    def test_short_pause_and_boundary(self):
        c = CycleCollector('live', 'room')
        c.update(T, 18, 19, None, True, measured=True)
        c.update(T+timedelta(minutes=1), 18, 19, None, False)
        c.update(T+timedelta(minutes=15, seconds=59), 18, 19, None, True)
        self.assertEqual(len(c.cycles), 0)
        c.update(T+timedelta(minutes=16), 18, 19, None, False)
        c.update(T+timedelta(minutes=31), 18, 19, None, True)
        self.assertEqual(len(c.cycles), 1)
        self.assertEqual(c.cycles[0]['ended_at'], (T+timedelta(minutes=16)).isoformat())
        self.assertIsNotNone(c.current)

    def test_auxiliary_cooldown(self):
        c = CycleCollector('live', 'room', True)
        c.update(T, 18, 19, None, True, False)
        c.update(T+timedelta(minutes=9, seconds=59), 18, 19, None, True, False)
        self.assertIsNone(c.current)
        c.update(T+timedelta(minutes=10), 18, 19, None, True, False)
        self.assertIsNotNone(c.current)
        c.update(T+timedelta(minutes=11), 18, 19, None, True, None)
        self.assertEqual(c.cycles[0]['reason'], 'interrupted')

    def test_flat_retained_and_no_rate(self):
        c = CycleCollector('live', 'room')
        c.update(T, 18, None, None, True, measured=True)
        c.update(T+timedelta(minutes=30), 17.9, None, None, True, measured=True)
        c.update(T+timedelta(minutes=31), 17.9, None, None, False)
        c.advance(T+timedelta(minutes=46))
        self.assertEqual(len(c.observations), 2)
        self.assertEqual(c.rates, [])

    def test_minimum_rate_and_nonoverlapping_windows(self):
        c = CycleCollector('live', 'room')
        for minute, value in ((0, 18), (300, 18.1), (600, 18.2)):
            c.update(T+timedelta(minutes=minute), value, None, None, True, measured=True)
        c.update(T+timedelta(minutes=601), 18.2, None, None, False)
        c.advance(T+timedelta(minutes=616))
        self.assertEqual(len(c.rates), 2)
        self.assertEqual(c.rates[0]['ended_at'], c.rates[1]['started_at'])
        self.assertAlmostEqual(c.rates[0]['rate_c_per_minute'], 0.02/60)

    def test_duration_boundary_and_target_change(self):
        c = CycleCollector('live', 'room')
        for minute, value, target in ((0, 18, 19), (1, 18.9, 19), (2, 18.9, 20), (722, 19.9, 20)):
            c.update(T+timedelta(minutes=minute), value, target, None, True, measured=True)
        c.update(T+timedelta(minutes=723), 19.9, 20, None, False)
        c.advance(T+timedelta(minutes=738))
        self.assertEqual([x['minutes'] for x in c.durations], [1, 720])

    def test_target_changes_without_measurements_split_duration(self):
        c = CycleCollector('live', 'room')
        c.update(T, 18, 19, None, True, measured=True)
        c.update(T+timedelta(minutes=1), 18, 20, None, True)
        c.update(T+timedelta(minutes=2), 18, 19, None, True)
        c.update(T+timedelta(minutes=3), 18.9, 19, None, True, measured=True)
        c.update(T+timedelta(minutes=4), 18.9, 19, None, False)
        c.advance(T+timedelta(minutes=19))
        self.assertEqual(c.durations, [])
