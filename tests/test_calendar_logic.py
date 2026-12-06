"""Unit tests for calendar parsing and setpoint transition rules."""

from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from zoneinfo import ZoneInfo

_MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "tado_early_start"
    / "calendar_logic.py"
)
_SPEC = importlib.util.spec_from_file_location("calendar_logic_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_CALENDAR_LOGIC = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _CALENDAR_LOGIC
_SPEC.loader.exec_module(_CALENDAR_LOGIC)

CalendarEvent = _CALENDAR_LOGIC.CalendarEvent
find_rising_transitions = _CALENDAR_LOGIC.find_rising_transitions
obsolete_pending_schedule_ids = _CALENDAR_LOGIC.obsolete_pending_schedule_ids
parse_event = _CALENDAR_LOGIC.parse_event
temperature_from_plan = _CALENDAR_LOGIC.temperature_from_plan


class CalendarParsingTests(unittest.TestCase):
    """Check event shapes, timezone conversion, and weekly-plan boundaries."""

    def setUp(self) -> None:
        self.zone = ZoneInfo("Europe/Amsterdam")

    def test_summary_temperature_takes_precedence(self) -> None:
        event = parse_event(
            {
                "start": "2026-01-05T06:30:00+01:00",
                "end": "2026-01-05T10:00:00+01:00",
                "summary": "18 °C",
                "description": json.dumps([{"start": "06:30", "end": "10:00", "temperature": 19}]),
            },
            self.zone,
        )

        self.assertIsNotNone(event)
        self.assertEqual(event.temperature, 18)
        self.assertEqual(event.start.hour, 6)
        self.assertEqual(event.start.utcoffset().total_seconds(), 3600)

    def test_utc_event_is_converted_before_matching_local_plan(self) -> None:
        event = parse_event(
            {
                "start": "2026-01-05T05:30:00Z",
                "end": "2026-01-05T09:00:00Z",
                "description": json.dumps([{"start": "06:30", "end": "10:00", "temperature": 18}]),
            },
            self.zone,
        )

        self.assertIsNotNone(event)
        self.assertEqual((event.start.hour, event.start.minute), (6, 30))
        self.assertEqual(event.temperature, 18)

    def test_overnight_block_matches_after_midnight(self) -> None:
        plan = json.dumps(
            [
                {"start": "22:00", "end": "06:30", "temperature": 15},
                {"start": "06:30", "end": "10:00", "temperature": 18},
            ]
        )

        self.assertEqual(
            temperature_from_plan(plan, datetime(2026, 1, 5, 2, 0, tzinfo=self.zone)),
            15,
        )

    def test_ambiguous_overlapping_plan_blocks_are_rejected(self) -> None:
        plan = json.dumps(
            [
                {"start": "00:00", "end": "08:00", "temperature": 15},
                {"start": "06:00", "end": "10:00", "temperature": 18},
            ]
        )

        self.assertIsNone(
            temperature_from_plan(plan, datetime(2026, 1, 5, 7, 0, tzinfo=self.zone))
        )

    def test_invalid_and_non_finite_events_are_rejected(self) -> None:
        cases = [
            {"start": "all day", "end": "2026-01-05T10:00:00+01:00", "summary": "18 °C"},
            {
                "start": "2026-01-05",
                "end": "2026-01-06",
                "summary": "18 °C",
            },
            {
                "start": "2026-01-05T10:00:00+01:00",
                "end": "2026-01-05T09:00:00+01:00",
                "summary": "18 °C",
            },
            {
                "start": "2026-01-05T06:00:00+01:00",
                "end": "2026-01-05T10:00:00+01:00",
                "description": "[]",
            },
            {
                "start": "2026-01-05T06:00:00+01:00",
                "end": "2026-01-05T10:00:00+01:00",
                "description": (
                    '[{"start":"06:00","end":"10:00","temperature":"NaN"}]'
                ),
            },
        ]

        for raw_event in cases:
            with self.subTest(raw_event=raw_event):
                self.assertIsNone(parse_event(raw_event, self.zone))

    def test_naive_times_in_dst_gap_or_repeated_hour_are_rejected(self) -> None:
        for start in ("2026-03-29T02:30:00", "2026-10-25T02:30:00"):
            with self.subTest(start=start):
                self.assertIsNone(
                    parse_event(
                        {
                            "start": start,
                            "end": "2026-10-25T04:00:00",
                            "summary": "18 °C",
                        },
                        self.zone,
                    )
                )

    def test_daylight_saving_offset_is_normalized_to_home_zone(self) -> None:
        event = parse_event(
            {
                "start": "2026-03-29T01:30:00Z",
                "end": "2026-03-29T03:00:00Z",
                "summary": "18 C",
            },
            self.zone,
        )

        self.assertIsNotNone(event)
        self.assertEqual((event.start.hour, event.start.minute), (3, 30))
        self.assertEqual(event.start.utcoffset().total_seconds(), 7200)


class SetpointTransitionTests(unittest.TestCase):
    """Only contiguous increases should create preheat work."""

    def setUp(self) -> None:
        self.zone = ZoneInfo("Europe/Amsterdam")
        self.now = datetime(2026, 1, 5, 5, 0, tzinfo=self.zone)

    def make_event(self, start: str, end: str, temperature: float) -> CalendarEvent:
        return CalendarEvent(
            datetime.fromisoformat(f"2026-01-05T{start}:00+01:00"),
            datetime.fromisoformat(f"2026-01-05T{end}:00+01:00"),
            temperature,
        )

    def test_only_future_contiguous_rises_are_planned(self) -> None:
        events = [
            self.make_event("00:00", "02:00", 18),
            self.make_event("02:00", "03:00", 18),
            self.make_event("03:00", "04:00", 16),
            self.make_event("04:00", "05:00", 17),
            self.make_event("05:10", "06:00", 20),
            self.make_event("06:00", "07:00", 21),
        ]

        transitions = find_rising_transitions(events, self.now, 0.5, {})

        self.assertEqual([item.event.temperature for item in transitions], [21])
        self.assertFalse(transitions[0].active_now)

    def test_current_block_rise_requires_a_previous_snapshot(self) -> None:
        previous = self.make_event("04:00", "05:00", 18)
        current = self.make_event("05:00", "07:00", 20)

        self.assertEqual(find_rising_transitions([previous, current], self.now, 0.5, {}), [])
        self.assertEqual(
            find_rising_transitions([previous, current], self.now, 0.5, {current.key: 20}),
            [],
        )

        changed = find_rising_transitions(
            [previous, current], self.now, 0.5, {current.key: 19}
        )
        self.assertEqual(len(changed), 1)
        self.assertTrue(changed[0].active_now)
        self.assertEqual(changed[0].event.temperature, 20)

    def test_sub_step_change_does_not_trigger(self) -> None:
        previous = self.make_event("04:00", "05:00", 18)
        current = self.make_event("05:00", "07:00", 18.4)

        self.assertEqual(find_rising_transitions([previous, current], self.now, 0.5, {}), [])

    def test_calendar_edits_and_deletions_remove_only_pending_work(self) -> None:
        event = self.make_event("06:00", "07:00", 20)
        schedules = {
            "still-valid": {
                "status": "waiting",
                "schedule_source": "calendar",
                "calendar_entity": "calendar.room",
            },
            "deleted": {
                "status": "waiting",
                "schedule_source": "calendar",
                "calendar_entity": "calendar.room",
            },
            "changed-active-event": {
                "status": "dry_run",
                "schedule_source": "calendar_change",
                "calendar_entity": "calendar.room",
                "calendar_event_key": event.key,
                "target_temperature": 20,
            },
            "already-running": {
                "status": "running",
                "schedule_source": "calendar",
                "calendar_entity": "calendar.room",
            },
            "manual": {"status": "waiting", "schedule_source": "manual"},
        }

        obsolete = obsolete_pending_schedule_ids(
            schedules,
            calendar_entity="calendar.room",
            now=self.now,
            target_schedule_ids={"still-valid"},
            present_schedule_ids={"still-valid"},
            current_event_keys=set(),
            snapshot={},
        )

        self.assertEqual(obsolete, {"deleted", "changed-active-event"})
        self.assertNotIn("already-running", obsolete)
        self.assertNotIn("manual", obsolete)


if __name__ == "__main__":
    unittest.main()
