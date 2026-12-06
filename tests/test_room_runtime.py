"""Check runtime arbitration without Home Assistant."""
import importlib.util
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "room_runtime", Path(__file__).parents[1] / "custom_components/tado_early_start/room_runtime.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


class TestRoomEvaluation(unittest.TestCase):
    def test_timer_is_bounded_and_rounds_down(self):
        for seconds, minutes in [(-1, 0), (0, 0), (89, 0), (90, 1), (119, 1), (1200, 19), (21600, 359)]:
            with self.subTest(seconds=seconds):
                self.assertEqual(MODULE.timer_minutes(NOW, NOW + timedelta(seconds=seconds)), minutes)

    def test_manual_requests_win_and_can_reserve_future_overlap(self):
        ready = NOW + timedelta(minutes=5)
        calendar = (True, ready, "calendar")
        manual = (False, ready + timedelta(minutes=2), "manual")
        self.assertEqual(MODULE.select_opportunity([calendar, manual], [], NOW), "manual")
        self.assertIsNone(MODULE.select_opportunity([calendar], [(NOW + timedelta(minutes=2), ready)], NOW))
        self.assertEqual(MODULE.select_opportunity([calendar], [(ready, manual[1])], NOW), "calendar")

    def test_ties_have_a_stable_id_order(self):
        self.assertEqual(MODULE.select_opportunity([(False, NOW, "b"), (False, NOW, "a")], [], NOW), "a")
