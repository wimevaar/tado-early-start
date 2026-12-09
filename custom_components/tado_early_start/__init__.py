"""Home Assistant setup and public services for Tado Early Start."""

from datetime import timedelta
import asyncio
import logging
from hashlib import sha256
import json

from homeassistant.const import EVENT_STATE_CHANGED, EVENT_STATE_REPORTED, Platform
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_point_in_utc_time, async_track_state_change_event, async_track_time_interval,
)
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
from .cycle_data import DATASET_SCHEMA_VERSION, CycleCollector
from .hijack_adapter import fresh, number
from .history_training import (
    TrainingStore, collect_state, commit_training, migrate_dataset_store, restore_training, training_sources,
)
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
    model_store = TrainingStore(
        hass, 1, f"{prefix}_model_v3", atomic_writes=True, serialize_in_event_loop=False,
    )
    loaded_model_data = await model_store.async_load() or {}
    legacy = None
    if loaded_model_data.get("store_schema_version", 0) < DATASET_SCHEMA_VERSION:
        legacy = await Store(hass, 1, f"{prefix}_model_v2").async_load()
    model_data = await hass.async_add_executor_job(migrate_dataset_store, loaded_model_data, legacy)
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
    training_ids = training_sources(coordinator)
    datasets = model_data["datasets"]
    power = registry.async_get(coordinator.heating_power_sensor) if coordinator.heating_power_sensor else None
    demand_binding = power.id if power else coordinator.heating_power_sensor
    initial = datasets.get(fingerprint, {})
    if initial.get("demand_binding", demand_binding) != demand_binding:
        fingerprint = sha256(json.dumps([*sources, demand_binding]).encode()).hexdigest()[:24]
    dataset, coordinator.model, coordinator.training_diagnostics = await hass.async_add_executor_job(
        restore_training, datasets.get(fingerprint, {}), coordinator.fallback_minutes_per_degree,
    )
    dataset["demand_binding"] = demand_binding
    dataset["dataset_schema_version"] = DATASET_SCHEMA_VERSION
    if dataset != datasets.get(fingerprint) or model_data != loaded_model_data:
        model_data = {**model_data, "datasets": {**datasets, fingerprint: dataset}}
        await model_store.async_save(model_data)
    coordinator.set_training_rates(dataset["published_model"].get("rates", []))
    coordinator.set_comfort_cycles(dataset.get("comfort_cycles", []))
    live = CycleCollector(
        "live", fingerprint, bool(training_ids["aux"]), sources[1], defer_derivation=True,
    )
    live.recover_interrupted(dataset.get("open_cycle"), dataset.get("observations", []))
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
        "tasks": set(), "fingerprint": fingerprint, "indoor_binding": sources[1],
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
    tracked = {entity for entity in training_ids.values() if entity}
    evidence_states = {entity: hass.states.get(entity) for entity in tracked}
    unsaved_comfort = []
    deadline_unsub = None
    flush_task = None
    dirty = False

    async def flush_evidence():
        nonlocal dirty
        while dirty or unsaved_comfort:
            dirty = False
            batches = (
                (live.observations, len(live.observations)),
                (live.pending_derivations, len(live.pending_derivations)),
                (unsaved_comfort, len(unsaved_comfort)),
            )
            observations, closures, samples = (
                rows[:size] for rows, size in batches
            )
            try:
                await commit_training(
                    entry_data, (), (), observations, live_closures=closures,
                    comfort_cycles=samples, live_open=live.open_cycle(),
                )
            except Exception:
                dirty = True
                _LOGGER.exception("Could not save heating evidence for %s", coordinator.climate_entity)
                return
            for rows, size in batches:
                del rows[:size]

    @callback
    def queue_flush():
        nonlocal flush_task
        if (dirty or unsaved_comfort) and (flush_task is None or flush_task.done()):
            flush_task = hass.async_create_task(flush_evidence())

    @callback
    def cancel_deadline():
        nonlocal deadline_unsub
        if deadline_unsub is not None:
            deadline_unsub()
            deadline_unsub = None

    @callback
    def schedule_deadline():
        cancel_deadline()
        if (deadline := live.deadline) is not None:
            def due(_now):
                nonlocal deadline_unsub, dirty
                deadline_unsub = None
                if room.closed:
                    return
                live.advance(deadline)
                dirty = True
                queue_flush()
                schedule_deadline()
                update_cycle_diagnostics()
            deadline_unsub = async_track_point_in_utc_time(hass, callback(due), deadline)

    @callback
    def update_cycle_diagnostics():
        opened = live.open_cycle()
        details = {"state": "idle"}
        if opened:
            points = live.current["observations"]
            start = live.current["start"]
            end = live.pending_zero or dt_util.utcnow()
            first = points[0] if points else None
            if live.pending_zero:
                end_text = live.pending_zero.isoformat()
                last = next((point for point in reversed(points) if point["ended_at"] <= end_text), None)
            else:
                last = points[-1] if points else None
            details = {
                "state": "confirming_end" if live.pending_zero else "heating",
                "started_at": opened["started_at"],
                "duration_minutes": max(0, (end - start).total_seconds() / 60),
                "delta_c": last["indoor_c"] - first["indoor_c"]
                if first is not None and last is not None and last is not first else None,
            }
        coordinator.cycle_diagnostics = details

    @callback
    def learn_at(at, *, measured=False):
        nonlocal dirty
        was_open = live.current is not None
        collect_state(live, coordinator, training_ids, evidence_states, at, measured=measured)
        if was_open or live.current is not None or live.pending_derivations or live.observations:
            dirty = True
            queue_flush()
        schedule_deadline()
        update_cycle_diagnostics()

    @callback
    def training_entity(event_data):
        return event_data["entity_id"] in tracked

    @callback
    def evidence_changed(event):
        if room.closed:
            return
        entity = event.data["entity_id"]
        state = event.data["new_state"]
        evidence_states[entity] = state
        learn_at(state.last_updated if state is not None else event.time_fired,
                 measured=entity == training_ids["indoor"])

    @callback
    def indoor_report(event_data):
        return event_data["entity_id"] == training_ids["indoor"]

    @callback
    def evidence_reported(event):
        if not room.closed:
            evidence_states[training_ids["indoor"]] = event.data["new_state"]
            learn_at(event.data["last_reported"], measured=True)

    async def finish_evidence():
        cancel_deadline()
        if flush_task is not None:
            await flush_task
        if dirty or unsaved_comfort:
            await flush_evidence()

    entry_data["finish_evidence"] = finish_evidence
    entry.async_on_unload(cancel_deadline)
    entry.async_on_unload(hass.bus.async_listen(EVENT_STATE_CHANGED, evidence_changed, event_filter=training_entity))
    entry.async_on_unload(hass.bus.async_listen(EVENT_STATE_REPORTED, evidence_reported, event_filter=indoor_report))
    learn_at(dt_util.utcnow())

    async def tick(_now=None):
        if tick_lock.locked() or room.closed:
            return
        async with tick_lock:
            queue_flush()
            update_cycle_diagnostics()
            await coordinator.async_refresh()
            if room.closed:
                return
            current = coordinator.data or {}
            now = dt_util.utcnow()
            climate = hass.states.get(coordinator.climate_entity)
            indoor = hass.states.get(coordinator.temperature_sensor)
            action = climate.attributes.get("hvac_action") if climate else None
            mode = climate.state if climate else None
            room_temperature = (
                current.get("current_temperature")
                if indoor and not indoor.attributes.get("restored") and fresh(indoor.last_reported, now, 10)
                else None
            )
            aux_id = coordinator.auxiliary_heating_entity
            power_id = coordinator.heating_power_sensor
            power = hass.states.get(power_id) if power_id else None
            sample = comfort.observe(
                now, room_temperature,
                current.get("target_temperature") if mode in ("heat", "auto") else None,
                action == "heating" if action in ("heating", "idle", "off") else None,
                clean=not aux_id or not is_auxiliary_heating_active(hass.states.get(aux_id)),
                has_auxiliary=bool(aux_id),
                demand=coordinator.heating_power_percent(power)
                if power and fresh(power.last_reported, now, 10) else None,
            )
            if sample:
                unsaved_comfort.append(sample)
                queue_flush()
            await room.evaluate()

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
        coordinator.set_history_progress("disabled", 0)
    elif int(dataset.get("history_training_version", 0)) >= HISTORY_TRAINING_VERSION:
        coordinator.set_history_progress("complete", 100)
    else:
        coordinator.set_history_progress("not_started", 0)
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
    await entry_data["finish_evidence"]()
    entries.pop(entry.entry_id, None)
    return True


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)
