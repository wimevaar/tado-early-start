"""Verify actual Hijack day/slot shape and discontinuities."""
import importlib
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PACKAGE = "_early_start_pure"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).parents[1] / "custom_components/tado_early_start")]
sys.modules[PACKAGE] = package
native_plan = importlib.import_module(f"{PACKAGE}.native_plan")
NOW = datetime(2026, 12, 6, 4, tzinfo=timezone.utc)
UTC = timezone.utc

DAY = [
    {"start": "00:00", "end": "07:00", "power": "OFF"},
    {"start": "07:00", "end": "24:00", "temperature": 20},
]


class PlanTest(unittest.TestCase):
    def test_published_timetable_mappings(self):
        for timetable, keys in (
            ("one_day", ("monday_to_sunday",)),
            ("three_day", ("monday_to_friday", "saturday", "sunday")),
            ("seven_day", ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")),
        ):
            with self.subTest(timetable=timetable):
                blocks = native_plan.expand_plan({"timetable": timetable, "plan": dict.fromkeys(keys, DAY)}, NOW, UTC)
                future = native_plan.rises(blocks, NOW)
                self.assertEqual(len(future), 8)
                self.assertEqual(future[0].start.hour, 7)

    def test_overlap_gap_and_unknown_target_fail(self):
        for variant in (
            [DAY[0], {**DAY[1], "start": "06:00"}],
            [DAY[0], {**DAY[1], "start": "08:00"}],
            [DAY[0], {"start": "07:00", "end": "24:00", "power": "ON"}],
        ):
            with self.assertRaises(ValueError):
                native_plan.expand_plan({"timetable": "one_day", "plan": {"monday_to_sunday": variant}}, NOW, UTC)

    def test_dst_day_is_quarantined_without_losing_other_days(self):
        before_dst = datetime(2026, 10, 24, 4, tzinfo=UTC)
        local = ZoneInfo("Europe/Amsterdam")
        blocks = native_plan.expand_plan({"timetable": "one_day", "plan": {"monday_to_sunday": DAY}}, before_dst, local)
        days = {block.start.astimezone(local).day for block in native_plan.rises(blocks, before_dst)}
        self.assertIn(24, days)
        self.assertIn(26, days)
        self.assertNotIn(25, days)
