"""Contract-independent tests for pure room evaluation."""
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

MODULE_PATH = Path(__file__).parents[1] / "custom_components/tado_early_start/room_runtime.py"
SPEC = importlib.util.spec_from_file_location("room_runtime", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
RoomSnapshot, evaluate_room = MODULE.RoomSnapshot, MODULE.evaluate_room

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

def snapshot(**changes):
    values = dict(now=NOW, ready_at=NOW + timedelta(minutes=30), target_c=21.0,
        indoor_c=18.0, scheduled_target_c=18.0, effective_presence="HOME",
        zone_mode="SCHEDULE", permission=True, contract_version=1)
    values.update(changes)
    return RoomSnapshot(**values)

class TestRoomEvaluation(unittest.TestCase):
    def test_allowed_start_is_bounded_to_fifteen_minutes(self):
        result = evaluate_room(snapshot(), 60, 60)
        self.assertTrue(result.eligible)
        self.assertEqual(result.timer_minutes, 15)
        self.assertEqual(result.start_at, NOW + timedelta(minutes=15))

    def test_priority_blockers_fail_closed(self):
        cases = [
            ({"paused": True}, "F1_PAUSED"), ({"dry_run": True}, "F1_DRY_RUN"),
            ({"zone_unique": False}, "F1_DUPLICATE_ZONE"), ({"contract_version": None}, "F1_NO_CONTRACT"),
            ({"effective_presence": None}, "F2_NOT_AUTHORIZED"), ({"permission": None}, "F2_NOT_AUTHORIZED"),
            ({"overlay": True}, "F3_ZONE_HELD"), ({"pending_external": True}, "F3_ZONE_HELD"),
            ({"zone_mode": "OFF"}, "F3_ZONE_HELD"), ({"indoor_c": float("nan")}, "F4_INVALID_EVIDENCE"),
        ]
        for changes, code in cases:
            with self.subTest(changes=changes):
                self.assertEqual(evaluate_room(snapshot(**changes), 10).code, code)

    def test_ready_boundary_never_starts(self):
        self.assertFalse(evaluate_room(snapshot(ready_at=NOW), 10).eligible)
        self.assertFalse(evaluate_room(snapshot(ready_at=NOW + timedelta(seconds=30)), 10).eligible)

if __name__ == "__main__":
    unittest.main()
