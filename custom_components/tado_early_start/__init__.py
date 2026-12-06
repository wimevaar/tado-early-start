"""An adaptive early-start helper for tado X climate entities."""

from __future__ import annotations

from datetime import datetime, timedelta
import asyncio
import logging
from typing import Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    ATTR_READY_AT,
    ATTR_TARGET_TEMPERATURE,
    CALENDAR_POLL_INTERVAL_SECONDS,
    CONF_HISTORY_DAYS,
    CONF_HISTORY_TRAINING_ENABLED,
    CONF_DRY_RUN,
    DEFAULT_HISTORY_DAYS,
    DOMAIN,
    SERVICE_CANCEL,
    SERVICE_SCHEDULE,
    UPDATE_INTERVAL_SECONDS,
)
from .calendar_schedule import (
    async_sync_calendar_schedules,
    async_update_calendar,
    configured_calendar,
)
from .coordinator import EarlyStartCoordinator
from .history_training import async_import_history

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register integration services once."""
    hass.data.setdefault(DOMAIN, {"entries": {}, "schedules": {}})

    async def async_schedule(call: ServiceCall) -> None:
        value = call.data[ATTR_READY_AT]
        ready_at = value if isinstance(value, datetime) else dt_util.parse_datetime(value)
        if ready_at is None:
            raise ValueError("ready_at must be an ISO 8601 date and time")
        if ready_at.tzinfo is None:
            ready_at = ready_at.replace(tzinfo=dt_util.get_time_zone(hass.config.time_zone))

        entries = list(hass.data[DOMAIN]["entries"].values())
        if not entries:
            _LOGGER.warning("No tado Early Start room is configured")
            return

        requested_climate = call.data.get("climate_entity")
        for entry_data in entries:
            coordinator: EarlyStartCoordinator = entry_data["coordinator"]
            if requested_climate and coordinator.climate_entity != requested_climate:
                continue
            schedule_id = str(uuid4())
            climate_temp_unit = hass.config.units.temperature_unit
            native_target = TemperatureConverter.convert(
                float(call.data[ATTR_TARGET_TEMPERATURE]),
                UnitOfTemperature.CELSIUS,
                climate_temp_unit,
            )
            entry_data["schedules"][schedule_id] = {
                "id": schedule_id,
                "ready_at": ready_at,
                "target_temperature": float(call.data[ATTR_TARGET_TEMPERATURE]),
                "native_target_temperature": native_target,
                "status": "waiting",
                "climate_entity": coordinator.climate_entity,
            }
            await entry_data["store"].async_save(_serialize_schedules(entry_data["schedules"]))
            _LOGGER.info(
                "Scheduled %s to %.1f°C by %s (schedule %s)",
                coordinator.climate_entity,
                float(call.data[ATTR_TARGET_TEMPERATURE]),
                ready_at.isoformat(),
                schedule_id,
            )

    async def async_cancel(call: ServiceCall) -> None:
        climate_entity = call.data["climate_entity"]
        for entry_data in hass.data[DOMAIN]["entries"].values():
            for schedule_id, schedule in list(entry_data["schedules"].items()):
                if schedule["climate_entity"] == climate_entity:
                    entry_data["schedules"].pop(schedule_id, None)
            await entry_data["store"].async_save(_serialize_schedules(entry_data["schedules"]))

    hass.services.async_register(DOMAIN, SERVICE_SCHEDULE, async_schedule)
    hass.services.async_register(DOMAIN, SERVICE_CANCEL, async_cancel)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one room's adaptive heating estimate."""
    store = Store(hass, 1, f"{DOMAIN}_{entry.entry_id}_schedules")
    model_store = Store(hass, 1, f"{DOMAIN}_{entry.entry_id}_model")
    calendar_store = Store(hass, 1, f"{DOMAIN}_{entry.entry_id}_calendar")
    saved = await store.async_load() or {}
    model_data = await model_store.async_load() or {}
    coordinator = EarlyStartCoordinator(hass, entry, model_data.get("samples", []))
    await coordinator.async_refresh()
    schedules = {}
    for schedule_id, schedule in saved.items():
        ready_at = dt_util.parse_datetime(schedule.get("ready_at", ""))
        started_at = dt_util.parse_datetime(schedule.get("started_at", ""))
        training_started_at = dt_util.parse_datetime(schedule.get("training_started_at", ""))
        proposed_start_at = dt_util.parse_datetime(schedule.get("proposed_start_at", ""))
        finished_at = dt_util.parse_datetime(schedule.get("finished_at", ""))
        if ready_at is not None and (
            schedule.get("status") == "waiting"
            or (schedule.get("status") == "running" and started_at is not None)
            or schedule.get("status") == "dry_run"
            or (schedule.get("status") == "dry_run_complete" and finished_at is not None)
        ):
            schedule["ready_at"] = ready_at
            if started_at is not None:
                schedule["started_at"] = started_at
            if training_started_at is not None:
                schedule["training_started_at"] = training_started_at
            if proposed_start_at is not None:
                schedule["proposed_start_at"] = proposed_start_at
            if finished_at is not None:
                schedule["finished_at"] = finished_at
            schedules[schedule_id] = schedule
    entry_data: dict[str, Any] = {
        "coordinator": coordinator,
        "schedules": schedules,
        "store": store,
        "model_store": model_store,
        "model_data": model_data,
        "model_store_lock": asyncio.Lock(),
        "calendar_store": calendar_store,
        "serialize_schedules": _serialize_schedules,
    }
    # Resolve optional calendar settings once per entry setup. All listeners and
    # polls use the same snapshot; option changes trigger an entry reload.
    calendar_entity = configured_calendar(entry)
    entry_data["calendar_entity"] = calendar_entity
    coordinator.async_set_updated_data(
        {**(coordinator.data or {}), "calendar_entity": calendar_entity}
    )
    history_enabled = entry.options.get(
        CONF_HISTORY_TRAINING_ENABLED,
        entry.data.get(CONF_HISTORY_TRAINING_ENABLED, True),
    )
    history_already_imported = model_data.get("history_imported", False)
    if not history_enabled:
        coordinator.set_history_progress(
            "disabled", 0, message="Historical training is disabled in integration options."
        )
    elif history_already_imported:
        coordinator.set_history_progress(
            "complete",
            100,
            new_samples=coordinator.model.sample_count,
            message="Historical training was already imported.",
        )
    else:
        coordinator.set_history_progress(
            "pending", 0, message="Historical training will start in the background."
        )
    hass.data.setdefault(DOMAIN, {"entries": {}, "schedules": {}})
    hass.data[DOMAIN]["entries"][entry.entry_id] = entry_data

    if coordinator.auxiliary_heating_entity:
        async def auxiliary_state_changed(event) -> None:
            coordinator.handle_auxiliary_state_change(event.data.get("new_state"))

        entry.async_on_unload(
            async_track_state_change_event(
                hass, [coordinator.auxiliary_heating_entity], auxiliary_state_changed
            )
        )

    async def calendar_tick(_now: datetime) -> None:
        await async_update_calendar(hass, entry, entry_data)

    await async_update_calendar(hass, entry, entry_data)
    if calendar_entity:
        async def calendar_state_changed(event) -> None:
            await async_sync_calendar_schedules(
                hass, calendar_entity, coordinator, entry_data
            )

        entry.async_on_unload(
            async_track_state_change_event(hass, [calendar_entity], calendar_state_changed)
        )
    entry.async_on_unload(
        async_track_time_interval(
            hass,
            calendar_tick,
            timedelta(seconds=CALENDAR_POLL_INTERVAL_SECONDS),
        )
    )

    async def tick(_now: datetime) -> None:
        await coordinator.async_refresh()
        now = dt_util.utcnow()
        dry_run = entry.options.get(
            CONF_DRY_RUN, entry.data.get(CONF_DRY_RUN, False)
        )
        for schedule in list(entry_data["schedules"].values()):
            climate_entity = schedule["climate_entity"]
            if schedule["status"] == "waiting":
                data = coordinator.data or {}
                if schedule.get("start_immediately"):
                    lead_minutes = 0
                    start_at = now
                else:
                    lead_minutes, _source = coordinator.estimate_minutes(
                        schedule["target_temperature"],
                        current_temp=data.get("current_temperature"),
                        outdoor_temp=data.get("outdoor_temperature"),
                    )
                    start_at = schedule["ready_at"] - timedelta(minutes=lead_minutes)
                schedule["proposed_start_at"] = start_at
                schedule["proposed_lead_minutes"] = lead_minutes
                schedule["dry_run"] = bool(dry_run)
                if now < start_at:
                    await entry_data["store"].async_save(
                        _serialize_schedules(entry_data["schedules"])
                    )
                    continue
                if dry_run:
                    schedule["status"] = "dry_run"
                    schedule["simulation_started_at"] = now
                    _LOGGER.info(
                        "Dry run: would start %s at %s for %.1f°C (ready by %s)",
                        climate_entity,
                        start_at.isoformat(),
                        schedule["target_temperature"],
                        schedule["ready_at"].isoformat(),
                    )
                    await entry_data["store"].async_save(
                        _serialize_schedules(entry_data["schedules"])
                    )
                    continue
                state = hass.states.get(climate_entity)
                try:
                    if state is not None and state.state == "off":
                        await hass.services.async_call(
                            "climate",
                            "set_hvac_mode",
                            {"entity_id": climate_entity, "hvac_mode": "heat"},
                            blocking=True,
                        )
                    await hass.services.async_call(
                        "climate",
                        "set_temperature",
                        {
                            "entity_id": climate_entity,
                            "temperature": schedule["native_target_temperature"],
                        },
                        blocking=True,
                    )
                    schedule["status"] = "running"
                    schedule["dry_run"] = False
                    schedule["started_at"] = now
                    schedule["start_temperature_c"] = data.get("current_temperature")
                    schedule["outdoor_temperature_c"] = data.get("outdoor_temperature")
                    start_temperature = schedule["start_temperature_c"]
                    schedule["start_gap_c"] = (
                        max(0.0, schedule["target_temperature"] - start_temperature)
                        if start_temperature is not None
                        else 0.0
                    )
                    schedule["training_started_at"] = None
                    schedule["training_start_gap_c"] = None
                    schedule["training_outdoor_temperature_c"] = None
                    if not data.get("auxiliary_learning_blocked"):
                        schedule["training_started_at"] = now
                        schedule["training_start_gap_c"] = schedule["start_gap_c"]
                        schedule["training_outdoor_temperature_c"] = data.get(
                            "outdoor_temperature"
                        )
                    _LOGGER.info(
                        "Started %s at %.1f°C for ready time %s",
                        climate_entity,
                        schedule["target_temperature"],
                        schedule["ready_at"].isoformat(),
                    )
                except Exception:  # noqa: BLE001 - record the failure and keep HA running
                    schedule["status"] = "error"
                    _LOGGER.exception("Could not start early heating for %s", climate_entity)

            elif schedule["status"] == "running":
                data = coordinator.data or {}
                current = data.get("current_temperature")
                if data.get("auxiliary_learning_blocked"):
                    schedule["training_started_at"] = None
                    schedule["training_start_gap_c"] = None
                    schedule["training_outdoor_temperature_c"] = None
                elif schedule.get("training_started_at") is None and current is not None:
                    schedule["training_started_at"] = now
                    schedule["training_start_gap_c"] = max(
                        0.0, schedule["target_temperature"] - current
                    )
                    schedule["training_outdoor_temperature_c"] = data.get(
                        "outdoor_temperature"
                    )
                started_at = schedule["started_at"]
                elapsed = max(1.0, (now - started_at).total_seconds() / 60)
                complete = current is not None and current >= schedule["target_temperature"] - 0.05
                missed_deadline = now >= schedule["ready_at"]
                if complete or missed_deadline:
                    training_started_at = schedule.get("training_started_at")
                    training_gap = schedule.get("training_start_gap_c")
                    duration = (
                        max(1.0, (now - training_started_at).total_seconds() / 60)
                        if training_started_at is not None
                        else 0.0
                    )
                    if not complete and current is not None and coordinator.learned_rate:
                        if training_started_at is not None:
                            duration += max(
                                0.0, schedule["target_temperature"] - current
                            ) / coordinator.learned_rate
                    added_sample = False
                    if training_started_at is not None and training_gap is not None and (
                        complete or (current is not None and coordinator.learned_rate)
                    ):
                        added_sample = coordinator.add_training_sample(
                            training_gap,
                            schedule.get("training_outdoor_temperature_c"),
                            duration,
                        )
                    if added_sample:
                        async with entry_data["model_store_lock"]:
                            entry_data["model_data"]["samples"] = coordinator.training_samples
                            await entry_data["model_store"].async_save(
                                dict(entry_data["model_data"])
                            )
                    schedule["status"] = "complete" if complete else "missed"
                    schedule["finished_at"] = now
                    if training_started_at is None:
                        _LOGGER.info(
                            "Finished %s warm-up for %s without a Tado-only training window",
                            schedule["status"],
                            climate_entity,
                        )
                    else:
                        _LOGGER.info(
                            "Recorded %s warm-up for %s: %.1f minutes (%s)",
                            schedule["status"],
                            climate_entity,
                            duration,
                            "target reached" if complete else "deadline estimate",
                        )
            elif schedule["status"] == "dry_run":
                if now >= schedule["ready_at"]:
                    schedule["status"] = "dry_run_complete"
                    schedule["finished_at"] = now
                    _LOGGER.info(
                        "Dry run complete for %s: proposed start was %s",
                        climate_entity,
                        schedule.get("proposed_start_at", schedule["ready_at"]).isoformat(),
                    )
            await entry_data["store"].async_save(_serialize_schedules(entry_data["schedules"]))

    entry.async_on_unload(
        async_track_time_interval(
            hass, tick, timedelta(seconds=UPDATE_INTERVAL_SECONDS)
        )
    )
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    if history_enabled and not history_already_imported:
        history_days = int(
            entry.options.get(
                CONF_HISTORY_DAYS,
                entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS),
            )
        )
        history_task = hass.async_create_task(
            async_import_history(
                hass,
                coordinator,
                model_store,
                history_days,
                entry_data["model_data"],
                entry_data["model_store_lock"],
            ),
            f"{DOMAIN}_{entry.entry_id}_history_import",
        )
        entry.async_on_unload(history_task.cancel)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a room entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
    if unloaded:
        hass.data[DOMAIN]["entries"].pop(entry.entry_id, None)
    return unloaded


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload an entry when its estimate options change."""
    await hass.config_entries.async_reload(entry.entry_id)


def _serialize_schedules(schedules: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert scheduled datetimes to values supported by HA storage."""
    return {
        schedule_id: {
            **schedule,
            "ready_at": schedule["ready_at"].isoformat(),
            **(
                {"started_at": schedule["started_at"].isoformat()}
                if isinstance(schedule.get("started_at"), datetime)
                else {}
            ),
            **(
                {"training_started_at": schedule["training_started_at"].isoformat()}
                if isinstance(schedule.get("training_started_at"), datetime)
                else {}
            ),
            **(
                {"proposed_start_at": schedule["proposed_start_at"].isoformat()}
                if isinstance(schedule.get("proposed_start_at"), datetime)
                else {}
            ),
            **(
                {"simulation_started_at": schedule["simulation_started_at"].isoformat()}
                if isinstance(schedule.get("simulation_started_at"), datetime)
                else {}
            ),
            **(
                {"finished_at": schedule["finished_at"].isoformat()}
                if isinstance(schedule.get("finished_at"), datetime)
                else {}
            ),
        }
        for schedule_id, schedule in schedules.items()
    }
