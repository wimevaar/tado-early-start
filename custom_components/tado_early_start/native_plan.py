"""Normalize the documented Hijack weekly-plan calendar attributes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from .calendar_logic import _minute_of_day

_WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_SLOTS = {
    "one_day": ("monday_to_sunday",) * 7,
    "three_day": ("monday_to_friday",) * 5 + _WEEK[5:],
    "seven_day": _WEEK,
}


@dataclass(frozen=True)
class Block:
    start: datetime
    end: datetime
    temperature: float | None


def _instant(day, minute, tz):
    local = datetime.combine(day, time()) + timedelta(minutes=minute)
    first = local.replace(tzinfo=tz, fold=0)
    second = local.replace(tzinfo=tz, fold=1)
    if first.utcoffset() != second.utcoffset():
        return None
    utc = first.astimezone(timezone.utc)
    if utc.astimezone(tz).replace(tzinfo=None) != local:
        return None
    return utc


def expand_plan(attributes, now, tz):
    """Raise for invalid coverage, quarantine ambiguous local days."""
    slots = _SLOTS.get(attributes.get("timetable"))
    plan = attributes.get("plan")
    if not slots or not isinstance(plan, dict) or set(plan) != set(slots):
        raise ValueError("Invalid weekly plan mapping")
    parsed = {}
    for slot, raw in plan.items():
        if not isinstance(raw, list) or not raw:
            raise ValueError("Missing daily blocks")
        blocks = []
        for raw_block in raw:
            if not isinstance(raw_block, dict):
                raise ValueError("Invalid block")
            start = _minute_of_day(raw_block.get("start"))
            end = _minute_of_day(raw_block.get("end"))
            target = raw_block.get("temperature")
            if (
                start is None or end is None
                or (start >= end and not (start > 0 and end == 0))
                or (raw_block.get("power") != "OFF"
                    and (type(target) not in (int, float) or not 0 <= target <= 40))
                or (raw_block.get("power") == "OFF" and target is not None)
            ):
                raise ValueError("Invalid block boundaries or temperature")
            blocks.append((start, end, target))
        blocks.sort(key=lambda block: block[0])
        # Hijack emits the end of the final daily block as 00:00. In this
        # position it means midnight at the end of the day (24:00), not the
        # start of the same day. Keep 00:00 valid everywhere else.
        if blocks[-1][1] == 0 and blocks[-1][0] > 0:
            blocks[-1] = (blocks[-1][0], 1440, blocks[-1][2])
        if blocks[0][0] != 0 or blocks[-1][1] != 1440 or any(
            prev[1] != curr[0] for prev, curr in zip(blocks, blocks[1:])
        ):
            raise ValueError("Daily blocks must cover one day without overlaps")
        parsed[slot] = blocks
    today = now.astimezone(tz).date()
    result = []
    for offset in range(-1, 8):
        day = today + timedelta(days=offset)
        start_day = _instant(day, 0, tz)
        end_day = _instant(day, 1440, tz)
        if start_day is None or end_day is None or end_day - start_day != timedelta(days=1):
            continue
        blocks = [
            Block(_instant(day, start, tz), _instant(day, end, tz), target)
            for start, end, target in parsed[slots[day.weekday()]]
        ]
        if all(block.start is not None and block.end is not None for block in blocks):
            result.extend(blocks)
    return result


def rises(blocks, now):
    return [
        current for previous, current in zip(blocks, blocks[1:])
        if current.start == previous.end and current.start > now
        and current.temperature is not None
        and (previous.temperature is None or current.temperature > previous.temperature)
    ]
