"""Read Tado Hijack calendar plans and keep early starts in sync."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_CALENDAR_ENTITY,
    CONF_CALENDAR_REFRESH_BUTTON,
    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
    CONF_DRY_RUN,
    DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
    DOMAIN,
    MIN_CALENDAR_REFRESH_INTERVAL_MINUTES,
)
from .coordinator import EarlyStartCoordinator
from .calendar_logic import (
    CalendarEvent,
    find_rising_transitions,
    obsolete_pending_schedule_ids,
    parse_event,
)

_LOGGER = logging.getLogger(__name__)
_LOOKAHEAD_DAYS = 7


def configured_calendar(entry: ConfigEntry) -> str | None:
    """Return the calendar selected in options, falling back to entry data."""
    return entry.options.get(CONF_CALENDAR_ENTITY, entry.data.get(CONF_CALENDAR_ENTITY))


async def async_update_calendar(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entry_data: dict[str, Any],
    *,
    force_refresh: bool = False,
) -> None:
    """Refresh a selected Tado plan when due, then reconcile calendar schedules."""
    # Config-entry option changes reload this entry. Using the setup snapshot
    # prevents one poll from seeing a half-updated option while a state listener
    # still uses the calendar selected during setup.
    calendar_entity = entry_data.get("calendar_entity", configured_calendar(entry))
    entry_data["dry_run"] = bool(
        entry.options.get(CONF_DRY_RUN, entry.data.get(CONF_DRY_RUN, False))
    )
    if calendar_entity:
        # Dry run must not invoke even the Tado Hijack fetch button. It can still
        # read the already available HA calendar events to calculate proposals.
        if not entry_data["dry_run"]:
            await async_refresh_plan_if_due(
                hass, entry, entry_data, force=force_refresh
            )
    await async_sync_calendar_schedules(
        hass, calendar_entity, entry_data["coordinator"], entry_data
    )


async def async_refresh_plan_if_due(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entry_data: dict[str, Any],
    *,
    force: bool = False,
) -> None:
    """Press the selected room's Tado Hijack fetch button when due."""
    button_entity = entry.options.get(
        CONF_CALENDAR_REFRESH_BUTTON, entry.data.get(CONF_CALENDAR_REFRESH_BUTTON)
    )
    if not button_entity:
        return

    store: Store = entry_data["calendar_store"]
    saved = await store.async_load() or {}
    entry_data["calendar_last_fetch_attempt"] = saved.get("last_attempt")
    entry_data["calendar_last_fetch_success"] = saved.get("last_refresh")
    entry_data["calendar_last_fetch_error"] = saved.get("last_error")
    _publish_fetch_status(entry_data)
    if hass.states.get(button_entity) is None:
        entry_data["calendar_last_fetch_error"] = (
            "Selected Fetch Weekly Plan button is unavailable"
        )
        _publish_fetch_status(entry_data)
        return
    last_attempt = dt_util.parse_datetime(saved.get("last_attempt", ""))
    now = dt_util.utcnow()
    calendar_entity = entry_data.get("calendar_entity", configured_calendar(entry))
    refresh_interval = max(
        MIN_CALENDAR_REFRESH_INTERVAL_MINUTES,
        int(
            entry.options.get(
                CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                entry.data.get(
                    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                    DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
                ),
            )
        ),
    )
    if (
        not force
        and last_attempt is not None
        and saved.get("button_entity") == button_entity
        and saved.get("calendar_entity") == calendar_entity
        and now - last_attempt < timedelta(minutes=refresh_interval)
    ):
        return

    # Avoid duplicate calls when multiple rooms accidentally select one button.
    recent_attempts = hass.data.setdefault(DOMAIN, {}).setdefault(
        "button_refresh_attempts", {}
    )
    shared_attempt = recent_attempts.get(button_entity)
    if not force and shared_attempt is not None and now - shared_attempt < timedelta(
        minutes=refresh_interval
    ):
        await store.async_save(
            {
                **saved,
                "last_attempt": shared_attempt.isoformat(),
                "button_entity": button_entity,
                "calendar_entity": calendar_entity,
            }
        )
        _publish_fetch_status(entry_data)
        return

    recent_attempts[button_entity] = now
    attempt_data = {
        **saved,
        "last_attempt": now.isoformat(),
        "button_entity": button_entity,
        "calendar_entity": calendar_entity,
    }
    await store.async_save(attempt_data)
    entry_data["calendar_last_fetch_attempt"] = now.isoformat()
    _publish_fetch_status(entry_data)

    try:
        await hass.services.async_call(
            "button", "press", {"entity_id": button_entity}, blocking=True
        )
    except Exception:  # noqa: BLE001 - a plan refresh must not stop room control
        _LOGGER.exception("Could not refresh the Tado weekly plan using %s", button_entity)
        entry_data["calendar_last_fetch_error"] = "Fetch Weekly Plan button call failed"
        await store.async_save(
            {**attempt_data, "last_error": entry_data["calendar_last_fetch_error"]}
        )
        _set_calendar_status(
            entry_data["coordinator"],
            "Fetch Weekly Plan failed; retry is limited by the configured interval.",
        )
        _publish_fetch_status(entry_data)
        return

    entry_data["calendar_last_fetch_error"] = None
    entry_data["calendar_last_fetch_success"] = now.isoformat()
    await store.async_save({**attempt_data, "last_refresh": now.isoformat(), "last_error": None})
    _publish_fetch_status(entry_data)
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
        _set_calendar_status(
            coordinator, "No calendar selected.", state="not_configured"
        )
        return
    await _remove_pending_calendar_schedules(entry_data, calendar_entity)
    calendar_state = hass.states.get(calendar_entity)
    if calendar_state is None:
        await _remove_pending_calendar_schedules(entry_data, None)
        _set_calendar_status(
            coordinator,
            f"Calendar entity {calendar_entity} was not found.",
            state="unavailable",
        )
        return
    if calendar_state.state in ("unavailable", "unknown"):
        _set_calendar_status(
            coordinator,
            f"Calendar entity {calendar_entity} is {calendar_state.state}.",
            state="unavailable",
        )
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
        _set_calendar_status(
            coordinator,
            "Could not read calendar events; pending schedules were kept.",
            state="error",
        )
        return

    calendar_result = response.get(calendar_entity) if isinstance(response, dict) else None
    if calendar_result is None and isinstance(response, dict) and "events" in response:
        calendar_result = response
    if not isinstance(calendar_result, dict) or not isinstance(calendar_result.get("events"), list):
        _LOGGER.warning("Calendar %s returned an unexpected event response", calendar_entity)
        _set_calendar_status(
            coordinator,
            "Calendar returned an unexpected event response; pending schedules were kept.",
            state="error",
        )
        return

    events: list[CalendarEvent | None] = []
    for raw_event in calendar_result["events"]:
        parsed = parse_event(raw_event, dt_util.get_time_zone(hass.config.time_zone))
        if parsed is None:
            _LOGGER.debug("Skipping an invalid or temperature-free event from %s", calendar_entity)
            events.append(None)
            continue
        events.append(parsed)
    valid_events = sorted(
        (event for event in events if event is not None),
        key=lambda event: event.start,
    )
    if len(valid_events) != len(events):
        invalid_event_count = len(events) - len(valid_events)
        # Do not infer a temperature transition across an event we could not parse.
        # Keep a marker at the relevant point by refusing to reconcile on partial data.
        _LOGGER.warning(
            "Calendar %s contained invalid events; keeping existing schedules",
            calendar_entity,
        )
        _set_calendar_status(
            coordinator,
            f"Calendar returned {invalid_event_count} invalid or unrecognized event(s); pending schedules were kept.",
            state="invalid_events",
            event_count=len(events),
            invalid_event_count=invalid_event_count,
        )
        return
    events = valid_events

    next_event = next(
        (event for event in events if event.start > now),
        None,
    )
    data = coordinator.data or {}
    coordinator.async_set_updated_data(
        {
            **data,
            "calendar_next_target_temperature": (
                next_event.temperature if next_event is not None else None
            ),
            "calendar_next_target_start": (
                next_event.start.isoformat() if next_event is not None else None
            ),
        }
    )

    calendar_store: Store = entry_data["calendar_store"]
    saved_calendar = await calendar_store.async_load() or {}
    previous_snapshot = (
        saved_calendar.get("events_snapshot", {})
        if saved_calendar.get("calendar_entity") == calendar_entity
        else {}
    )
    snapshot = {event.key: event.temperature for event in events}
    climate_state = hass.states.get(coordinator.climate_entity)
    try:
        hysteresis_c = max(
            0.1,
            float(
                climate_state.attributes.get("target_temp_step", 0.5)
                if climate_state is not None
                else 0.5
            ),
        )
    except (TypeError, ValueError):
        hysteresis_c = 0.5

    targets: dict[str, tuple[datetime, float, bool]] = {}
    immediate_targets: dict[str, tuple[CalendarEvent, float]] = {}
    present_schedule_ids: set[str] = set()
    current_event_keys: set[str] = set()
    for event in events:
        current_event_keys.add(event.key)

    for transition in find_rising_transitions(events, now, hysteresis_c, previous_snapshot):
        event = transition.event
        if transition.active_now:
            immediate_id = f"calendar-change:{calendar_entity}:{event.key}:{event.temperature:.2f}"
            immediate_targets[immediate_id] = (event, event.temperature)
        else:
            schedule_id = f"calendar:{calendar_entity}:{event.start.isoformat()}"
            present_schedule_ids.add(schedule_id)
            targets[schedule_id] = (event.start, event.temperature, False)

    schedules = entry_data["schedules"]
    climate_entity = coordinator.climate_entity
    configured_temperature_unit = hass.config.units.temperature_unit
    changed = False
    for schedule_id, (ready_at, target_temperature, start_immediately) in targets.items():
        native_target = TemperatureConverter.convert(
            target_temperature, UnitOfTemperature.CELSIUS, configured_temperature_unit
        )
        existing = schedules.get(schedule_id)
        if (
            existing is not None
            and existing.get("status") == "cancelled"
            and existing.get("target_temperature") != target_temperature
        ):
            schedules.pop(schedule_id)
            existing = None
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
            "start_immediately": start_immediately,
        }
        if existing is not None:
            schedule["dry_run"] = bool(
                entry_data.get("dry_run", False)
            )
        if existing != schedule:
            schedules[schedule_id] = schedule
            changed = True

    for schedule_id, (event, target_temperature) in immediate_targets.items():
        native_target = TemperatureConverter.convert(
            target_temperature, UnitOfTemperature.CELSIUS, configured_temperature_unit
        )
        existing = schedules.get(schedule_id)
        if existing is not None:
            continue
        schedules[schedule_id] = {
            "id": schedule_id,
            "ready_at": now,
            "target_temperature": target_temperature,
            "native_target_temperature": native_target,
            "status": "waiting",
            "climate_entity": climate_entity,
            "schedule_source": "calendar_change",
            "calendar_entity": calendar_entity,
            "calendar_event_key": event.key,
            "start_immediately": True,
        }
        changed = True

    obsolete_ids = obsolete_pending_schedule_ids(
        schedules,
        calendar_entity=calendar_entity,
        now=now,
        target_schedule_ids=set(targets),
        present_schedule_ids=present_schedule_ids,
        current_event_keys=current_event_keys,
        snapshot=snapshot,
    )
    for schedule_id in obsolete_ids:
        schedules.pop(schedule_id)
        changed = True

    if changed:
        await entry_data["store"].async_save(entry_data["serialize_schedules"](schedules))
        _LOGGER.debug(
            "Synchronized %s rising setpoint(s) and %s active schedule change(s) from %s",
            len(targets),
            len(immediate_targets),
            calendar_entity,
        )

    fetch_error = entry_data.get("calendar_last_fetch_error")
    status_message = (
        f"Read {len(events)} calendar event(s); synchronized {len(targets)} future "
        f"rise(s) and {len(immediate_targets)} active change(s)."
    )
    if fetch_error:
        status_message += f" The latest Fetch Weekly Plan attempt failed: {fetch_error}."
    last_sync = dt_util.utcnow().isoformat()
    entry_data["calendar_last_sync"] = last_sync
    _set_calendar_status(
        coordinator,
        status_message,
        state="fetch_error" if fetch_error else "ok",
        event_count=len(events),
        invalid_event_count=0,
        last_sync=last_sync,
    )

    if (
        saved_calendar.get("calendar_entity") != calendar_entity
        or saved_calendar.get("events_snapshot") != snapshot
        or saved_calendar.get("last_sync") != last_sync
    ):
        await calendar_store.async_save(
            {
                **saved_calendar,
                "calendar_entity": calendar_entity,
                "events_snapshot": snapshot,
                "last_sync": last_sync,
            }
        )


async def _remove_pending_calendar_schedules(
    entry_data: dict[str, Any], calendar_entity: str | None
) -> None:
    """Remove waiting calendar starts when a calendar is cleared or disappears."""
    schedules = entry_data["schedules"]
    removed = False
    for schedule_id, schedule in list(schedules.items()):
        if (
            schedule.get("schedule_source") in {"calendar", "calendar_change"}
            and schedule.get("status")
            in {"waiting", "dry_run", "dry_run_complete", "cancelled"}
            and (calendar_entity is None or schedule.get("calendar_entity") != calendar_entity)
        ):
            schedules.pop(schedule_id)
            removed = True
    if removed:
        await entry_data["store"].async_save(entry_data["serialize_schedules"](schedules))


def _set_calendar_status(
    coordinator: EarlyStartCoordinator,
    message: str,
    *,
    state: str = "error",
    event_count: int = 0,
    invalid_event_count: int = 0,
    last_sync: str | None = None,
) -> None:
    """Publish the latest calendar synchronization result to diagnostic sensors."""
    data = coordinator.data or {}
    updated_data = {
        **data,
        "calendar_sync_state": state,
        "calendar_sync_message": message,
        "calendar_event_count": event_count,
        "calendar_invalid_event_count": invalid_event_count,
    }
    if last_sync is not None:
        updated_data["calendar_last_sync"] = last_sync
    coordinator.async_set_updated_data(updated_data)


def _publish_fetch_status(entry_data: dict[str, Any]) -> None:
    """Publish fetch-button attempts and errors for the calendar diagnostic sensor."""
    coordinator: EarlyStartCoordinator = entry_data["coordinator"]
    data = coordinator.data or {}
    coordinator.async_set_updated_data(
        {
            **data,
            "calendar_last_fetch_attempt": entry_data.get("calendar_last_fetch_attempt"),
            "calendar_last_fetch_success": entry_data.get("calendar_last_fetch_success"),
            "calendar_last_fetch_error": entry_data.get("calendar_last_fetch_error"),
        }
    )

