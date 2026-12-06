"""Read Tado Hijack calendar plans and keep early starts in sync."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CALENDAR_REFRESH_INTERVAL,
    CONF_CALENDAR_ENTITY,
    CONF_CALENDAR_REFRESH_BUTTON,
    CONF_DRY_RUN,
)
from .coordinator import EarlyStartCoordinator

_LOGGER = logging.getLogger(__name__)
_TEMPERATURE_RE = re.compile(r"^\s*(-?\d+(?:[.,]\d+)?)\s*°?\s*C\s*$", re.IGNORECASE)
_LOOKAHEAD_DAYS = 7


def configured_calendar(entry: ConfigEntry) -> str | None:
    """Return the calendar selected in options, falling back to entry data."""
    return entry.options.get(CONF_CALENDAR_ENTITY, entry.data.get(CONF_CALENDAR_ENTITY))


async def async_update_calendar(hass: HomeAssistant, entry: ConfigEntry, entry_data: dict[str, Any]) -> None:
    """Refresh a selected Tado plan when due, then reconcile calendar schedules."""
    calendar_entity = configured_calendar(entry)
    entry_data["dry_run"] = bool(
        entry.options.get(CONF_DRY_RUN, entry.data.get(CONF_DRY_RUN, False))
    )
    if calendar_entity:
        # Dry run must not invoke even the Tado Hijack fetch button. It can still
        # read the already available HA calendar events to calculate proposals.
        if not entry_data["dry_run"]:
            await async_refresh_plan_if_due(hass, entry, entry_data["calendar_store"])
    await async_sync_calendar_schedules(
        hass, calendar_entity, entry_data["coordinator"], entry_data
    )


async def async_refresh_plan_if_due(
    hass: HomeAssistant, entry: ConfigEntry, store: Store
) -> None:
    """Press the selected room's Tado Hijack fetch button at most once per day."""
    button_entity = entry.options.get(
        CONF_CALENDAR_REFRESH_BUTTON, entry.data.get(CONF_CALENDAR_REFRESH_BUTTON)
    )
    if not button_entity or hass.states.get(button_entity) is None:
        return

    saved = await store.async_load() or {}
    last_refresh = dt_util.parse_datetime(saved.get("last_refresh", ""))
    now = dt_util.utcnow()
    calendar_entity = configured_calendar(entry)
    if (
        last_refresh is not None
        and saved.get("button_entity") == button_entity
        and saved.get("calendar_entity") == calendar_entity
        and now - last_refresh < timedelta(seconds=CALENDAR_REFRESH_INTERVAL)
    ):
        return

    try:
        await hass.services.async_call(
            "button", "press", {"entity_id": button_entity}, blocking=True
        )
    except Exception:  # noqa: BLE001 - a plan refresh must not stop room control
        _LOGGER.exception("Could not refresh the Tado weekly plan using %s", button_entity)
        return

    await store.async_save(
        {
            "last_refresh": now.isoformat(),
            "button_entity": button_entity,
            "calendar_entity": calendar_entity,
        }
    )
    _LOGGER.debug("Refreshed the Tado weekly plan using %s", button_entity)


async def async_sync_calendar_schedules(
    hass: HomeAssistant,
    calendar_entity: str | None,
    coordinator: EarlyStartCoordinator,
    entry_data: dict[str, Any],
) -> None:
    """Create, update, and remove pending schedules from rising setpoint events."""
    if not calendar_entity:
        await _remove_pending_calendar_schedules(entry_data, None)
        return
    await _remove_pending_calendar_schedules(entry_data, calendar_entity)
    calendar_state = hass.states.get(calendar_entity)
    if calendar_state is None:
        await _remove_pending_calendar_schedules(entry_data, None)
        return
    if calendar_state.state in ("unavailable", "unknown"):
        return

    now = dt_util.utcnow()
    start = now - timedelta(days=1)
    end = now + timedelta(days=_LOOKAHEAD_DAYS)
    try:
        response = await hass.services.async_call(
            "calendar",
            "get_events",
            {
                "entity_id": calendar_entity,
                "start_date_time": dt_util.as_local(start).isoformat(),
                "end_date_time": dt_util.as_local(end).isoformat(),
            },
            blocking=True,
            return_response=True,
        )
    except Exception:  # noqa: BLE001 - retain pending schedules through calendar outages
        _LOGGER.exception("Could not read Tado calendar events from %s", calendar_entity)
        return

    calendar_result = response.get(calendar_entity) if isinstance(response, dict) else None
    if calendar_result is None and isinstance(response, dict) and "events" in response:
        calendar_result = response
    if not isinstance(calendar_result, dict) or not isinstance(calendar_result.get("events"), list):
        _LOGGER.warning("Calendar %s returned an unexpected event response", calendar_entity)
        return

    events: list[dict[str, Any] | None] = []
    for raw_event in calendar_result["events"]:
        parsed = _parse_event(raw_event, hass)
        if parsed is None:
            _LOGGER.debug("Skipping an invalid or temperature-free event from %s", calendar_entity)
            events.append(None)
            continue
        events.append(parsed)
    valid_events = sorted((event for event in events if event is not None), key=lambda event: event["start"])
    if len(valid_events) != len(events):
        # Do not infer a temperature transition across an event we could not parse.
        events = valid_events
        # Keep a marker at the relevant point by refusing to reconcile on partial data.
        _LOGGER.warning("Calendar %s contained invalid events; keeping existing schedules", calendar_entity)
        return
    events = valid_events

    targets: dict[str, tuple[datetime, float]] = {}
    present_schedule_ids: set[str] = set()
    previous: dict[str, Any] | None = None
    for event in events:
        if previous is not None:
            contiguous = abs((event["start"] - previous["end"]).total_seconds()) <= 60
            if contiguous and event["temperature"] > previous["temperature"]:
                schedule_id = f"calendar:{calendar_entity}:{event['start'].isoformat()}"
                present_schedule_ids.add(schedule_id)
                if event["start"] > now:
                    targets[schedule_id] = (event["start"], event["temperature"])
        previous = event

    schedules = entry_data["schedules"]
    climate_entity = coordinator.climate_entity
    configured_temperature_unit = hass.config.units.temperature_unit
    changed = False
    for schedule_id, (ready_at, target_temperature) in targets.items():
        native_target = TemperatureConverter.convert(
            target_temperature, UnitOfTemperature.CELSIUS, configured_temperature_unit
        )
        existing = schedules.get(schedule_id)
        if existing is not None and existing.get("status") not in {
            "waiting",
            "dry_run",
            "dry_run_complete",
        }:
            if (
                existing.get("status") != "error"
                or existing.get("target_temperature") == target_temperature
            ):
                continue
        if (
            existing is not None
            and existing.get("status") in {"waiting", "dry_run", "dry_run_complete"}
            and existing.get("ready_at") == ready_at
            and existing.get("target_temperature") == target_temperature
            and existing.get("climate_entity") == climate_entity
        ):
            # Keep the proposed timestamp and dry-run status while the source
            # event is unchanged; otherwise a poll would restart the proposal.
            continue
        schedule = {
            "id": schedule_id,
            "ready_at": ready_at,
            "target_temperature": target_temperature,
            "native_target_temperature": native_target,
            "status": "waiting",
            "climate_entity": climate_entity,
            "schedule_source": "calendar",
            "calendar_entity": calendar_entity,
        }
        if existing is not None:
            schedule["dry_run"] = bool(
                entry_data.get("dry_run", False)
            )
        if existing != schedule:
            schedules[schedule_id] = schedule
            changed = True

    for schedule_id, schedule in list(schedules.items()):
        if (
            schedule.get("schedule_source") == "calendar"
            and schedule.get("status") in {"waiting", "dry_run", "dry_run_complete"}
            and (
                schedule.get("calendar_entity") != calendar_entity
                or (
                    schedule_id not in targets
                    and not (
                        schedule_id in present_schedule_ids
                        and schedule.get("status") in {"dry_run", "dry_run_complete"}
                        and isinstance(schedule.get("ready_at"), datetime)
                        and schedule["ready_at"] > now
                    )
                )
            )
        ):
            schedules.pop(schedule_id)
            changed = True

    if changed:
        await entry_data["store"].async_save(entry_data["serialize_schedules"](schedules))
        _LOGGER.debug(
            "Synchronized %s rising setpoint(s) from %s",
            len(targets),
            calendar_entity,
        )


async def _remove_pending_calendar_schedules(
    entry_data: dict[str, Any], calendar_entity: str | None
) -> None:
    """Remove waiting calendar starts when a calendar is cleared or disappears."""
    schedules = entry_data["schedules"]
    removed = False
    for schedule_id, schedule in list(schedules.items()):
        if (
            schedule.get("schedule_source") == "calendar"
            and schedule.get("status") in {"waiting", "dry_run", "dry_run_complete"}
            and (calendar_entity is None or schedule.get("calendar_entity") != calendar_entity)
        ):
            schedules.pop(schedule_id)
            removed = True
    if removed:
        await entry_data["store"].async_save(entry_data["serialize_schedules"](schedules))


def _parse_event(raw_event: Any, hass: HomeAssistant) -> dict[str, Any] | None:
    """Extract a valid, timed setpoint block from a calendar.get_events result."""
    if not isinstance(raw_event, dict):
        return None
    start = _parse_local_datetime(raw_event.get("start"), hass)
    end = _parse_local_datetime(raw_event.get("end"), hass)
    if start is None or end is None or end <= start:
        return None

    temperature = _temperature_from_summary(raw_event.get("summary"))
    if temperature is None:
        temperature = _temperature_from_plan(raw_event.get("description"), start)
    if temperature is None:
        return None
    return {"start": start, "end": end, "temperature": temperature}


def _parse_local_datetime(value: Any, hass: HomeAssistant) -> datetime | None:
    """Parse an ISO calendar date-time and interpret naive values in HA's zone."""
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_time_zone(hass.config.time_zone))
    return parsed


def _temperature_from_summary(value: Any) -> float | None:
    """Parse Tado Hijack summaries such as '18 °C'."""
    if not isinstance(value, str):
        return None
    match = _TEMPERATURE_RE.fullmatch(value)
    if match is None:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None


def _temperature_from_plan(description: Any, event_start: datetime) -> float | None:
    """Fallback to the Tado Hijack JSON plan in event descriptions."""
    if not isinstance(description, str):
        return None
    try:
        blocks = json.loads(description)
    except (TypeError, ValueError):
        return None
    if not isinstance(blocks, list):
        return None
    event_minute = event_start.hour * 60 + event_start.minute
    for block in blocks:
        if not isinstance(block, dict):
            continue
        start = _minute_of_day(block.get("start"))
        end = _minute_of_day(block.get("end"))
        try:
            temperature = float(block.get("temperature"))
        except (TypeError, ValueError):
            continue
        if start is None or end is None:
            continue
        contains_start = start <= event_minute < end if end > start else event_minute >= start
        if contains_start:
            return temperature
    return None


def _minute_of_day(value: Any) -> int | None:
    """Parse a Tado weekly-plan time such as '06:30'."""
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

