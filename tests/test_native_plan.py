"""Verify actual Hijack day/slot shape and discontinuities."""
import importlib
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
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

# Captured from calendar.tado_as44_9_zone_plan (Hijack 5.14, 2026-12-06).
# Each weekday contains the same five native blocks; Hijack encodes the final
# block's midnight boundary as 00:00 rather than 24:00.
LIVE_DAY = [
    {"start": "00:00", "end": "06:45", "temperature": 16.5},
    {"start": "06:45", "end": "07:30", "temperature": 18},
    {"start": "07:30", "end": "21:00", "temperature": 15},
    {"start": "21:00", "end": "22:00", "temperature": 17.5},
    {"start": "22:00", "end": "00:00", "temperature": 18},
]
LIVE_ATTRIBUTES = {
    "timetable": "seven_day",
    "updated_at": "2026-12-06T19:01:53.509559+00:00",
    "plan": {
        day: LIVE_DAY
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    },
}


class PlanTest(unittest.TestCase):
    def test_live_hijack_plan_accepts_midnight_end_and_produces_rises(self):
        local = ZoneInfo("Europe/Amsterdam")
        updated_at = datetime.fromisoformat(LIVE_ATTRIBUTES["updated_at"])
        now = updated_at + timedelta(minutes=5)
        blocks = native_plan.expand_plan(LIVE_ATTRIBUTES, now, local)
        future = native_plan.rises(blocks, now)

        self.assertTrue(future)
        self.assertEqual(future[0].start.astimezone(local).strftime("%H:%M"), "21:00")
        self.assertEqual(future[0].temperature, 17.5)
        final = next(
            block for block in blocks
            if block.start.astimezone(local).strftime("%H:%M") == "22:00"
            and block.start.astimezone(local).date() == datetime(2026, 12, 6).date()
        )
        self.assertEqual(final.end.astimezone(local).strftime("%H:%M"), "00:00")
        self.assertEqual(final.end.astimezone(local).date(), datetime(2026, 12, 7).date())

    def test_live_midnight_boundary_matches_explicit_24_hour_form(self):
        local = ZoneInfo("Europe/Amsterdam")
        equivalent = {
            **LIVE_ATTRIBUTES,
            "plan": {
                day: [*LIVE_DAY[:-1], {**LIVE_DAY[-1], "end": "24:00"}]
                for day in LIVE_ATTRIBUTES["plan"]
            },
        }

        actual = native_plan.expand_plan(LIVE_ATTRIBUTES, NOW, local)
        explicit = native_plan.expand_plan(equivalent, NOW, local)

        self.assertEqual(actual, explicit)

    def test_zero_midnight_is_only_a_day_end_for_final_block(self):
        bad = [
            {"start": "00:00", "end": "00:00", "temperature": 18},
            {"start": "06:45", "end": "07:30", "temperature": 18},
            {"start": "07:30", "end": "22:00", "temperature": 15},
            {"start": "22:00", "end": "00:00", "temperature": 18},
        ]
        # The zero-length first block stays invalid; only a final block's
        # 00:00 end gets the day-end interpretation.
        with self.assertRaises(ValueError):
            native_plan.expand_plan({"timetable": "one_day", "plan": {"monday_to_sunday": bad}}, NOW, UTC)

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
