"""Home Assistant setup and public services for Tado Early Start."""

from datetime import timedelta
import asyncio
import logging
from hashlib import sha256
import json

from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .calendar_budget import RefreshBudget
from .calendar_schedule import async_update_calendar, configured_calendar
from .const import (
    ATTR_READY_AT, ATTR_TARGET_TEMPERATURE, CALENDAR_POLL_INTERVAL_SECONDS,
    CONF_HISTORY_TRAINING_ENABLED, DOMAIN, HISTORY_TRAINING_VERSION,
    SERVICE_CANCEL, SERVICE_SCHEDULE, UPDATE_INTERVAL_SECONDS,
)
from .comfort import ComfortCollector
from .coordinator import EarlyStartCoordinator, is_auxiliary_heating_active
from .coordinator import temperature_state_to_c
from .cycle_data import CycleCollector, auxiliary_state, demand_state
from .hijack_adapter import fresh, number
from .history_training import commit_training, migrate_dataset_store
from .room_control import Room, load_records, parse_ready

_LOGGER = logging.getLogger(__name__)
_PLATFORMS = [Platform.SENSOR, Platform.BUTTON, Platform.SWITCH]


async def async_setup(hass, config):
    storage = hass.data.setdefault(DOMAIN, {"entries": {}})
    storage["refresh_budget"] = RefreshBudget(hass)
    entries = storage["entries"]

    def selected(call):
        entity_id = call.data.get("climate_entity")
        rooms = [
            entry["room"] for entry in entries.values()
            if entity_id is None or entry["coordinator"].climate_entity == entity_id
        ]
        if not rooms or (entity_id is not None and len(rooms) != 1):
            raise HomeAssistantError("Select exactly one configured climate entity")
        return rooms

    async def schedule(call):
        ready = parse_ready(
            call.data.get(ATTR_READY_AT), dt_util.get_time_zone(hass.config.time_zone)
        )
        now = dt_util.utcnow()
        target = call.data.get(ATTR_TARGET_TEMPERATURE)
        if isinstance(target, str):
            try:
                target = float(target)
            except ValueError:
                raise HomeAssistantError("Specify a numeric target temperature in Celsius") from None
        if not now < ready <= now + timedelta(days=7) or not number(target, 5, 30):
            raise HomeAssistantError("Specify a target of 5–30 °C and a future time within seven days")
        failures = []
        for room in selected(call):
            try:
                await room.schedule(ready, target)
            except Exception:
                failures.append(room.coordinator.climate_entity)
        if failures:
            raise HomeAssistantError(f"Could not save schedule for: {', '.join(failures)}")

    async def cancel(call):
        if not call.data.get("climate_entity"):
            raise HomeAssistantError("climate_entity is required for cancel")
        for room in selected(call):
            await room.cancel()

    hass.services.async_register(DOMAIN, SERVICE_SCHEDULE, schedule)
    hass.services.async_register(DOMAIN, SERVICE_CANCEL, cancel)
    return True


async def async_setup_entry(hass, entry):
    prefix = f"{DOMAIN}_{entry.entry_id}"
    store = Store(hass, 1, f"{prefix}_runtime")
    calendar_store = Store(hass, 1, f"{prefix}_calendar")
    model_store = Store(hass, 1, f"{prefix}_model_v3")
    loaded_model_data = await model_store.async_load() or {}
    model_data = migrate_dataset_store(loaded_model_data)
    if model_data != loaded_model_data:
        await model_store.async_save(model_data)
    calendar_data = await calendar_store.async_load() or {}
    coordinator = EarlyStartCoordinator(hass, entry)
    registry = er.async_get(hass)
    confirmed_id = entry.options.get("confirmed_climate_id")
    if confirmed_id and (binding := registry.async_get(confirmed_id)):
        coordinator.climate_entity = binding.entity_id
    coordinator.heating_power_sensor = None
    if zone := registry.async_get(coordinator.climate_entity):
        if zone.device_id:
            power = [
                entity.entity_id for entity in er.async_entries_for_device(registry, zone.device_id)
                if entity.domain == "sensor" and entity.platform == zone.platform
                and entity.config_entry_id == zone.config_entry_id and not entity.disabled_by
                and "heating_power" in entity.unique_id
            ]
            if len(power) == 1:
                coordinator.heating_power_sensor = power[0]
    sources = []
    for entity_id in (
        coordinator.climate_entity, coordinator.temperature_sensor,
        coordinator.outdoor_temperature_sensor, coordinator.auxiliary_heating_entity,
        entry.options.get("presence_entity", entry.data.get("presence_entity")),
        entry.options.get("operator_gate_entity"),
    ):
        source = registry.async_get(entity_id) if entity_id else None
        sources.append(source.id if source else entity_id)
    fingerprint = sha256(json.dumps(sources).encode()).hexdigest()[:24]
    dataset = model_data.get("datasets", {}).get(fingerprint, {})
    coordinator.set_training_dataset(dataset)
    live = CycleCollector("live", fingerprint, bool(coordinator.auxiliary_heating_entity))
    last_live_measurement = None
    comfort = ComfortCollector("live")
    now = dt_util.utcnow()
    storage_failed = False
    saved = None
    try:
        saved = await store.async_load()
        if saved is None:
            legacy = await Store(hass, 1, f"{prefix}_schedules").async_load()
            records, _ = load_records(legacy if legacy is not None else {}, now, coordinator.climate_entity, legacy_store=True)
            state = {"paused": False, "schema": 1}
        else:
            if not isinstance(saved, dict) or saved.get("schema") != 1:
                raise ValueError("Invalid runtime store")
            records, _ = load_records(saved["records"], now, coordinator.climate_entity)
            state = {key: value for key, value in saved.items() if key != "records"}
            state.pop("journal", None)
            state.pop("legacy_unverified", None)
    except (ValueError, KeyError, TypeError, HomeAssistantError):
        _LOGGER.exception("Invalid Early Start runtime data for %s", entry.title)
        storage_failed = True
        state = {"paused": True, "schema": 1}
        records = {}
    room = Room(hass, entry, coordinator, store, state, records)
    room.storage_failed = storage_failed
    if saved is None and not storage_failed:
        await room.save()
    entry_data = {
        "coordinator": coordinator, "room": room, "schedules": records,
        "model_store": model_store, "model_data": model_data,
        "model_store_lock": asyncio.Lock(), "history_import_task": None,
        "calendar_store": calendar_store, "calendar_entity": configured_calendar(entry),
        "calendar_last_sync": calendar_data.get("last_sync"),
        "tasks": set(), "fingerprint": fingerprint,
    }
    await coordinator.async_refresh()
    coordinator.async_set_updated_data({
        **(coordinator.data or {}),
        "calendar_entity": entry_data["calendar_entity"],
        "calendar_last_sync": entry_data["calendar_last_sync"],
    })
    hass.data[DOMAIN]["entries"][entry.entry_id] = entry_data

    async def refresh_calendar(_event=None):
        await async_update_calendar(hass, entry, entry_data)

    tick_lock = asyncio.Lock()

    async def tick(_now=None):
        nonlocal last_live_measurement
        if tick_lock.locked() or room.closed:
            return
        async with tick_lock:
            await coordinator.async_refresh()
            if room.closed:
                return
            current = coordinator.data or {}
            now = dt_util.utcnow()
            climate = hass.states.get(coordinator.climate_entity)
            indoor = hass.states.get(coordinator.temperature_sensor)
            action = climate.attributes.get("hvac_action") if climate else None
            mode = climate.state if climate else None
            if indoor is None or indoor.attributes.get("restored") or not fresh(indoor.last_reported, now, 10):
                room_temperature = None
            else:
                room_temperature = current.get("current_temperature")
            aux_id = coordinator.auxiliary_heating_entity
            power_id = coordinator.heating_power_sensor
            power = hass.states.get(power_id) if power_id else None
            power_at = getattr(power, "last_reported", None)
            percent = coordinator.heating_power_percent(power) if power else None
            if power_at is not None and not fresh(power_at, now, 10):
                percent = None
            demand = demand_state(percent, mode, action)
            aux_id = coordinator.auxiliary_heating_entity
            aux = hass.states.get(aux_id) if aux_id else None
            aux_clean = auxiliary_state(
                aux_id, aux.state if aux else None,
                aux.attributes.get("hvac_action") if aux else None,
            )
            indoor_at = getattr(indoor, "last_reported", None)
            measurement_id = (indoor_at, indoor.state if indoor else None)
            measured = bool(
                indoor and indoor_at and not indoor.attributes.get("restored")
                and measurement_id != last_live_measurement
            )
            if measured:
                last_live_measurement = measurement_id
            live.update(
                indoor_at if measured else now,
                temperature_state_to_c(indoor) if measured else None,
                current.get("target_temperature") if mode in ("heat", "auto") else None,
                current.get("outdoor_temperature"), demand, aux_clean,
                measured=measured, demand_percent=percent, hvac_action=action,
            )
            sample = comfort.observe(
                now, room_temperature,
                current.get("target_temperature") if mode in ("heat", "auto") else None,
                action == "heating" if action in ("heating", "idle", "off") else None,
                clean=not aux_id or not is_auxiliary_heating_active(hass.states.get(aux_id)),
                has_auxiliary=bool(aux_id),
                demand=coordinator.heating_power_percent(power)
                if power and fresh(power.last_reported, now, 10) else None,
            )
            await room.evaluate()
            if room.closed:
                return
            observations, live.observations = live.observations, []
            durations, live.durations = live.durations, []
            rates, live.rates = live.rates, []
            cycles, live.cycles = live.cycles, []
            if durations or rates or observations or cycles or sample:
                await commit_training(
                    entry_data, durations, rates, observations, cycles=cycles,
                    comfort_cycles=[sample] if sample else [],
                )

    @callback
    def queue_refresh(event):
        if room.closed or any(not task.done() for task in entry_data["tasks"]):
            return
        task = hass.async_create_task(refresh_calendar(event))
        entry_data["tasks"].add(task)
        task.add_done_callback(entry_data["tasks"].discard)

    presence_entities = room.adapter.presence_entities()
    if fallback := room.option("presence_entity"):
        presence_entities.append(fallback)
    if presence_entities:
        async def presence_changed(_event):
            await room.evaluate(dispatch=False)

        entry.async_on_unload(async_track_state_change_event(
            hass, list(set(presence_entities)), presence_changed
        ))
    if calendar := entry_data["calendar_entity"]:
        entry.async_on_unload(async_track_state_change_event(hass, [calendar], queue_refresh))
    if coordinator.auxiliary_heating_entity:
        async def heater_changed(event):
            coordinator.handle_auxiliary_state_change(event.data.get("new_state"))
        entry.async_on_unload(async_track_state_change_event(
            hass, [coordinator.auxiliary_heating_entity], heater_changed
        ))
    entry.async_on_unload(async_track_time_interval(
        hass, refresh_calendar, timedelta(seconds=CALENDAR_POLL_INTERVAL_SECONDS)
    ))
    entry.async_on_unload(async_track_time_interval(
        hass, tick, timedelta(seconds=UPDATE_INTERVAL_SECONDS)
    ))
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await refresh_calendar()
    await room.evaluate()
    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    if not room.option(CONF_HISTORY_TRAINING_ENABLED, False):
        coordinator.set_history_progress("disabled", 0, message="Historical training is disabled.")
    elif int(dataset.get("history_training_version", 0)) >= HISTORY_TRAINING_VERSION:
        coordinator.set_history_progress("complete", 100, message="Historical training was already imported.")
    else:
        coordinator.set_history_progress("not_started", 0, message="Recorder import is available on request.")
    return True


async def async_unload_entry(hass, entry):
    entries = hass.data[DOMAIN]["entries"]
    entry_data = entries[entry.entry_id]
    room = entry_data["room"]
    room.closed = True
    if not await hass.config_entries.async_unload_platforms(entry, _PLATFORMS):
        room.closed = False
        return False
    close = hass.async_create_task(room.close())
    tasks = set(entry_data["tasks"])
    if history_task := entry_data.get("history_import_task"):
        tasks.add(history_task)
    for task in tasks:
        task.cancel()
    await asyncio.gather(close, *tasks, return_exceptions=True)
    entries.pop(entry.entry_id, None)
    return True


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)
