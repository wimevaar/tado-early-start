"""An adaptive early-start helper for tado X climate entities."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    ATTR_READY_AT,
    ATTR_TARGET_TEMPERATURE,
    CONF_HISTORY_DAYS,
    CONF_HISTORY_TRAINING_ENABLED,
    DEFAULT_HISTORY_DAYS,
    DOMAIN,
    SERVICE_CANCEL,
    SERVICE_SCHEDULE,
    UPDATE_INTERVAL_SECONDS,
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
    saved = await store.async_load() or {}
    model_data = await model_store.async_load() or {}
    coordinator = EarlyStartCoordinator(hass, entry, model_data.get("samples", []))
    await coordinator.async_refresh()
    schedules = {}
    for schedule_id, schedule in saved.items():
        ready_at = dt_util.parse_datetime(schedule.get("ready_at", ""))
        started_at = dt_util.parse_datetime(schedule.get("started_at", ""))
        if ready_at is not None and (
            schedule.get("status") == "waiting"
            or (schedule.get("status") == "running" and started_at is not None)
        ):
            schedule["ready_at"] = ready_at
            if started_at is not None:
                schedule["started_at"] = started_at
            schedules[schedule_id] = schedule
    entry_data: dict[str, Any] = {
        "coordinator": coordinator,
        "schedules": schedules,
        "store": store,
        "model_store": model_store,
    }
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

    async def tick(_now: datetime) -> None:
        await coordinator.async_refresh()
        now = dt_util.utcnow()
        for schedule in list(entry_data["schedules"].values()):
            climate_entity = schedule["climate_entity"]
            if schedule["status"] == "waiting":
                data = coordinator.data or {}
                lead_minutes, _source = coordinator.estimate_minutes(
                    schedule["target_temperature"],
                    current_temp=data.get("current_temperature"),
                    outdoor_temp=data.get("outdoor_temperature"),
                )
                start_at = schedule["ready_at"] - timedelta(minutes=lead_minutes)
                if now < start_at:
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
                    schedule["started_at"] = now
                    schedule["start_temperature_c"] = data.get("current_temperature")
                    schedule["outdoor_temperature_c"] = data.get("outdoor_temperature")
                    start_temperature = schedule["start_temperature_c"]
                    schedule["start_gap_c"] = (
                        max(0.0, schedule["target_temperature"] - start_temperature)
                        if start_temperature is not None
                        else 0.0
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
                started_at = schedule["started_at"]
                elapsed = max(1.0, (now - started_at).total_seconds() / 60)
                complete = current is not None and current >= schedule["target_temperature"] - 0.05
                missed_deadline = now >= schedule["ready_at"]
                if complete or missed_deadline:
                    duration = elapsed
                    if not complete and current is not None and coordinator.learned_rate:
                        duration += max(0.0, schedule["target_temperature"] - current) / coordinator.learned_rate
                    added_sample = False
                    if complete or (current is not None and coordinator.learned_rate):
                        added_sample = coordinator.add_training_sample(
                            schedule.get("start_gap_c", 0.0),
                            schedule.get("outdoor_temperature_c"),
                            duration,
                        )
                    if added_sample:
                        await entry_data["model_store"].async_save(
                            {"samples": coordinator.training_samples}
                        )
                    schedule["status"] = "complete" if complete else "missed"
                    schedule["finished_at"] = now
                    _LOGGER.info(
                        "Recorded %s warm-up for %s: %.1f minutes (%s)",
                        schedule["status"],
                        climate_entity,
                        duration,
                        "target reached" if complete else "deadline estimate",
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
            async_import_history(hass, coordinator, model_store, history_days),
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
                {"finished_at": schedule["finished_at"].isoformat()}
                if isinstance(schedule.get("finished_at"), datetime)
                else {}
            ),
        }
        for schedule_id, schedule in schedules.items()
    }
