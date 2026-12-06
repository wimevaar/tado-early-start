"""Parse calendar blocks and identify meaningful setpoint increases."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
import json
import math
import re
from typing import Any

_TEMPERATURE_RE = re.compile(r"^\s*(-?\d+(?:[.,]\d+)?)\s*°?\s*C\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class CalendarEvent:
    """One timed calendar block with a temperature in Celsius."""

    start: datetime
    end: datetime
    temperature: float

    @property
    def key(self) -> str:
        """A stable key for this occurrence, independent of its temperature."""
        return f"{self.start.isoformat()}|{self.end.isoformat()}"


@dataclass(frozen=True)
class SetpointTransition:
    """A meaningful rise into a future or currently active calendar block."""

    event: CalendarEvent
    active_now: bool


def parse_event(raw_event: Any, local_timezone: tzinfo) -> CalendarEvent | None:
    """Parse a HA calendar event and normalize its times to the HA timezone."""
    if not isinstance(raw_event, dict):
        return None

    start = _parse_datetime(raw_event.get("start"), local_timezone)
    end = _parse_datetime(raw_event.get("end"), local_timezone)
    if start is None or end is None or end <= start:
        return None

    temperature = temperature_from_summary(raw_event.get("summary"))
    if temperature is None:
        temperature = temperature_from_plan(raw_event.get("description"), start)
    if temperature is None or not math.isfinite(temperature):
        return None

    return CalendarEvent(start, end, temperature)


def find_rising_transitions(
    events: list[CalendarEvent],
    now: datetime,
    minimum_rise_c: float,
    previous_snapshot: dict[str, float],
) -> list[SetpointTransition]:
    """Find contiguous rises, including changes to a block active right now."""
    transitions: list[SetpointTransition] = []
    ordered = sorted(events, key=lambda event: event.start)

    for previous, current in zip(ordered, ordered[1:]):
        contiguous = abs((current.start - previous.end).total_seconds()) <= 60
        if not contiguous or current.temperature - previous.temperature < minimum_rise_c - 0.001:
            continue

        if current.start > now:
            transitions.append(SetpointTransition(current, active_now=False))
            continue

        if current.start <= now < current.end:
            old_temperature = previous_snapshot.get(current.key)
            if (
                old_temperature is not None
                and current.temperature - old_temperature >= minimum_rise_c - 0.001
            ):
                transitions.append(SetpointTransition(current, active_now=True))

    return transitions


def obsolete_pending_schedule_ids(
    schedules: dict[str, dict[str, Any]],
    *,
    calendar_entity: str,
    now: datetime,
    target_schedule_ids: set[str],
    present_schedule_ids: set[str],
    current_event_keys: set[str],
    snapshot: dict[str, float],
) -> set[str]:
    """Find pending calendar schedules whose source event was changed or removed."""
    obsolete: set[str] = set()
    pending_statuses = {"waiting", "dry_run", "dry_run_complete", "cancelled"}

    for schedule_id, schedule in schedules.items():
        if schedule.get("status") not in pending_statuses:
            continue

        source = schedule.get("schedule_source")
        if source == "calendar_change":
            event_key = schedule.get("calendar_event_key")
            if (
                schedule.get("calendar_entity") != calendar_entity
                or event_key not in current_event_keys
                or abs(
                    float(snapshot.get(event_key, float("inf")))
                    - float(schedule.get("target_temperature", float("nan")))
                )
                > 0.001
            ):
                obsolete.add(schedule_id)
            continue

        if source != "calendar":
            continue
        if schedule.get("calendar_entity") != calendar_entity:
            obsolete.add(schedule_id)
            continue

        keep_completed_dry_run = (
            schedule_id in present_schedule_ids
            and schedule.get("status") in {"dry_run", "dry_run_complete"}
            and isinstance(schedule.get("ready_at"), datetime)
            and schedule["ready_at"] > now
        )
        if schedule_id not in target_schedule_ids and not keep_completed_dry_run:
            obsolete.add(schedule_id)

    return obsolete


def temperature_from_summary(value: Any) -> float | None:
    """Parse Tado Hijack summaries such as ``18 °C``."""
    if not isinstance(value, str):
        return None
    match = _TEMPERATURE_RE.fullmatch(value)
    if match is None:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None


def temperature_from_plan(description: Any, event_start: datetime) -> float | None:
    """Read the setpoint for an event from a Tado Hijack JSON week plan."""
    if not isinstance(description, str):
        return None
    try:
        blocks = json.loads(description)
    except (TypeError, ValueError):
        return None
    if not isinstance(blocks, list):
        return None

    event_minute = event_start.hour * 60 + event_start.minute
    matches: list[float] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        start = _minute_of_day(block.get("start"))
        end = _minute_of_day(block.get("end"))
        try:
            temperature = float(block.get("temperature"))
        except (TypeError, ValueError):
            continue
        if start is None or end is None or not math.isfinite(temperature):
            continue

        if end > start:
            contains_start = start <= event_minute < end
        else:
            # A block such as 22:00–06:30 spans midnight.
            contains_start = event_minute >= start or event_minute < end
        if contains_start:
            matches.append(temperature)

    # Overlapping plan blocks are ambiguous; fail closed instead of guessing.
    return matches[0] if len(matches) == 1 else None


def _parse_datetime(value: Any, local_timezone: tzinfo) -> datetime | None:
    """Parse ISO datetimes, treating naive values as local and normalizing zones."""
    if not isinstance(value, str) or ("T" not in value and " " not in value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        first_fold = parsed.replace(tzinfo=local_timezone, fold=0)
        second_fold = parsed.replace(tzinfo=local_timezone, fold=1)
        # A naive wall time in a DST gap or repeated hour has no unique instant.
        if first_fold.utcoffset() != second_fold.utcoffset():
            return None
        round_trip = first_fold.astimezone(timezone.utc).astimezone(local_timezone)
        if round_trip.replace(tzinfo=None) != parsed:
            return None
        return first_fold
    return parsed.astimezone(local_timezone)


def _minute_of_day(value: Any) -> int | None:
    """Parse a weekly-plan time such as ``06:30`` or ``24:00``."""
    if not isinstance(value, str):
        return None
    try:
        hour_text, minute_text = value.split(":", maxsplit=1)
        hour, minute = int(hour_text), int(minute_text)
    except (TypeError, ValueError):
        return None
    if not 0 <= hour <= 24 or not 0 <= minute <= 59 or (hour == 24 and minute != 0):
        return None
    return hour * 60 + minute
