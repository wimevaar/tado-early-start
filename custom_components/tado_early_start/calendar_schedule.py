"""Reconcile future opportunities from Home Assistant's calendar cache."""

from datetime import timedelta, timezone
from dataclasses import replace
import asyncio
import logging

from homeassistant.util import dt as dt_util

from .calendar_logic import CalendarEvent, find_rising_transitions, parse_event
from .const import CONF_CALENDAR_ENTITY, DOMAIN
from .hijack_adapter import fresh, hijack_room_entities, stamp
from .native_plan import expand_plan, rises

_LOGGER = logging.getLogger(__name__)


def native_plan_diagnostic(native_stamp, now, parse_error):
    """Separate an old or undated cache from a current plan parse failure."""
    if native_stamp is None or not fresh(native_stamp, now, 1440):
        return (
            "stale",
            "The Hijack weekly plan is missing a valid update timestamp or is older than 24 hours.",
        )
    return (
        "invalid_native_plan",
        "The Hijack weekly plan was updated recently but could not be parsed: "
        f"{parse_error or 'invalid plan structure'}.",
    )


def configured_calendar(entry):
    return entry.options.get(CONF_CALENDAR_ENTITY, entry.data.get(CONF_CALENDAR_ENTITY))


async def async_update_calendar(hass, entry, entry_data, *, force_refresh=False):
    """Read the selected HA calendar without spending cloud quota."""
    room = entry_data["room"]
    if room.closed or entry_data.get("calendar_reading"):
        return
    entry_data["calendar_reading"] = True
    try:
        await _update(hass, entry_data, entry_data["calendar_entity"], force_refresh)
    finally:
        entry_data["calendar_reading"] = False


async def _update(hass, entry_data, entity_id, force_refresh):
    room = entry_data["room"]
    now = dt_util.utcnow()
    thermostat = room.coordinator
    state = hass.states.get(entity_id) if entity_id else None
    status = "not_configured"
    message = "No calendar selected."
    events = None
    native = None
    native_stamp = None
    native_parse_error = None
    native_state = None
    native_entries = hijack_room_entities(hass, room.coordinator.climate_entity, "calendar", "zone_plan")
    native_id = native_entries[0].entity_id if len(native_entries) == 1 else None
    if native_id and (native_state := hass.states.get(native_id)) and native_state.state not in ("unknown", "unavailable"):
        native_stamp = stamp(native_state.attributes.get("updated_at"))
        if fresh(native_stamp, now, 1440):
            try:
                native = expand_plan(native_state.attributes, now, dt_util.get_time_zone(hass.config.time_zone))
            except ValueError as err:
                native_parse_error = str(err)
                _LOGGER.warning("Could not parse current Hijack plan %s: %s", native_id, err)
    budget = hass.data[DOMAIN]["refresh_budget"]
    fetch_status = await budget.refresh(
        room, hass.states.get(native_id) if native_id else None, force=force_refresh
    ) if entity_id else "cache_only"
    if entity_id and entity_id == native_id:
        if native is None:
            if native_state is None or native_state.state in ("unknown", "unavailable"):
                status = "unavailable"
                message = "The Hijack weekly-plan calendar is unavailable."
            else:
                status, message = native_plan_diagnostic(native_stamp, now, native_parse_error)
        else:
            events = [CalendarEvent(block.start, block.end, block.temperature) for block in native if block.temperature is not None]
            status = "ok"
            message = "Read the native weekly-plan cache."
    elif state is not None and state.state not in ("unknown", "unavailable"):
        tz = dt_util.get_time_zone(hass.config.time_zone)
        try:
            async with asyncio.timeout(10):
                result = await hass.services.async_call(
                    "calendar", "get_events",
                    {
                        "entity_id": entity_id,
                        "start_date_time": (now - timedelta(days=1)).isoformat(),
                        "end_date_time": (now + timedelta(days=7)).isoformat(),
                    },
                    blocking=True, return_response=True,
                )
            payload = result.get(entity_id, result)
            raw = payload["events"]
            if not isinstance(raw, list):
                raise ValueError("Expected event list")
            events = [parse_event(event, tz) for event in raw]
            if any(event is None for event in events):
                raise ValueError("An event is not a timed temperature block")
            events = [
                replace(event, start=event.start.astimezone(timezone.utc), end=event.end.astimezone(timezone.utc))
                for event in events
            ]
            events.sort(key=lambda event: event.start)
            if any(first.end > second.start for first, second in zip(events, events[1:])):
                raise ValueError("Calendar events overlap")
        except Exception:
            events = None
            status = "invalid_events"
            message = "The calendar could not be read as a complete temperature plan."
            _LOGGER.debug("Could not reconcile calendar %s", entity_id, exc_info=True)
        else:
            status = "ok"
            message = "Read the local calendar cache."
            if state.attributes.get("updated_at") and not fresh(stamp(state.attributes["updated_at"]), now, 1440):
                status = "stale"
                message = "The cached weekly plan is older than 24 hours."
    elif entity_id:
        status = "unavailable"
        message = "The selected calendar is unavailable."

    async with room.lock:
        if room.closed:
            return
        room.native_calendar_id = native_id
        room.native_rises = (
            {(block.start, block.temperature) for block in rises(native or [], now)}
            if status == "ok" else set()
        )
        room.calendar_revision = state.last_updated if state and status == "ok" else None
        room.native_stamp = native_stamp if native is not None else None
        if events is not None or not entity_id:
            events = events or []
            native_rises = rises(native or [], now)
            if entity_id == native_id:
                future = native_rises
            else:
                future = [
                    transition.event for transition in find_rising_transitions(events, now, 0.1, {})
                    if not transition.active_now
                ]
            desired = {f"calendar:{entity_id}:{block.start.isoformat()}": block for block in future}
            changed = False
            for key, record in list(room.records.items()):
                if record["schedule_source"] == "calendar" and record["status"] == "waiting" and key not in desired:
                    del room.records[key]
                    changed = True
            for key, event in desired.items():
                old = room.records.get(key)
                if old and (old["status"] != "waiting" or old["target_temperature"] == event.temperature):
                    continue
                room.records[key] = {
                    "id": key, "status": "waiting", "schedule_source": "calendar",
                    "ready_at": event.start, "target_temperature": event.temperature,
                    "climate_entity": thermostat.climate_entity, "calendar_entity": entity_id,
                }
                changed = True
            previous_sync = stamp(room.state.get("calendar_last_sync"))
            if status == "ok" and (changed or not fresh(previous_sync, now, 60)):
                room.state["calendar_last_sync"] = now.isoformat()
                changed = True
            if changed and not room.storage_failed:
                await room.save()
        target = next((event for event in events or [] if event.start > now), None)
        thermostat.async_set_updated_data({
            **(thermostat.data or {}),
            "calendar_last_sync": room.state.get("calendar_last_sync") or entry_data["calendar_last_sync"],
            "calendar_sync_state": status,
            "calendar_fetch_status": fetch_status,
            "calendar_sync_message": message,
            "calendar_next_target_temperature": target.temperature if target else None,
            "calendar_next_target_start": target.start.isoformat() if target else None,
        })
