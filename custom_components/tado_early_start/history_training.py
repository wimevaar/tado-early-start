"""Reconstruct isolated Recorder observations and commit one complete import."""

import asyncio
from datetime import timedelta
from functools import partial
import logging

from homeassistant.components.recorder import get_instance, history
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS, HISTORY_TRAINING_VERSION
from .comfort import ComfortCollector
from .coordinator import is_auxiliary_heating_active, temperature_state_to_c
from .cycle_data import CycleCollector, auxiliary_state, demand_state as resolve_demand
from .training_data import merge_observations, merge_samples

_LOGGER = logging.getLogger(__name__)
DATASET_SCHEMA_VERSION = 3


def migrate_dataset_store(payload):
    """Version stored archives in place while preserving every legacy row."""
    payload = dict(payload) if isinstance(payload, dict) else {}
    datasets = payload.get("datasets")
    if not isinstance(datasets, dict):
        datasets = {}
    migrated = {}
    for fingerprint, old in datasets.items():
        if not isinstance(old, dict):
            continue
        dataset = dict(old)
        for field in ("observations", "samples", "rates", "comfort_cycles", "cycles"):
            rows = dataset.get(field, [])
            dataset[field] = list(rows) if isinstance(rows, (list, tuple)) else []
        dataset["dataset_schema_version"] = DATASET_SCHEMA_VERSION
        migrated[fingerprint] = dataset
    payload["datasets"] = migrated
    payload["store_schema_version"] = DATASET_SCHEMA_VERSION
    return payload


def start_history_import(hass, entry, entry_data):
    task = entry_data.get("history_import_task")
    if task and not task.done():
        return task
    days = entry.options.get(CONF_HISTORY_DAYS, entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))
    task = hass.async_create_task(run_import(hass, entry_data, days))
    entry_data["history_import_task"] = task
    return task


async def run_import(hass, data, days):
    room = data["room"]
    coordinator = room.coordinator
    progress = coordinator.set_history_progress
    if "recorder" not in hass.config.components:
        progress("unavailable", 0, message="Recorder is not loaded.")
        return
    ids = {
        "climate": coordinator.climate_entity, "indoor": coordinator.temperature_sensor,
        "outdoor": coordinator.outdoor_temperature_sensor, "aux": coordinator.auxiliary_heating_entity,
    }
    ids["demand"] = coordinator.heating_power_sensor
    ids["permission"] = room.option("operator_gate_entity")
    sources = {entity_id: kind for kind, entity_id in ids.items() if entity_id}
    end = dt_util.utcnow()
    days = max(1, int(days))
    start = end - timedelta(days=days)
    collector = CycleCollector("recorder", data["fingerprint"], bool(ids["aux"]))
    comfort = ComfortCollector("recorder")
    comfort_cycles = []
    seen = set()
    durations, rates, observations, cycles = [], [], [], []
    last = {}
    progress("querying", 0, message="Reading Recorder history.")
    try:
        for index in range(days):
            day = start + timedelta(days=index)
            rows = await get_instance(hass).async_add_executor_job(partial(
                history.get_significant_states, hass, day, day + timedelta(days=1),
                entity_ids=list(sources), include_start_time_state=index == 0,
                significant_changes_only=False, minimal_response=False, no_attributes=False,
            ))
            events = sorted([
                (state.last_updated, sources[entity], state)
                for entity, states in rows.items() if entity in sources for state in states
            ], key=lambda event: (event[0], event[1] == "indoor"))
            for index_in_batch, (at, kind, state) in enumerate(events):
                if kind in last and last[kind][0] >= at:
                    continue
                seen.add(kind)
                last[kind] = at, state
                end_of_timestamp = (
                    index_in_batch + 1 == len(events) or events[index_in_batch + 1][0] != at
                )
                if at >= start and end_of_timestamp:
                    climate_state = last.get("climate", (None, None))[1]
                    indoor_at, indoor_state = last.get("indoor", (None, None))
                    demand_at, demand_state = last.get("demand", (None, None))
                    action = climate_state.attributes.get("hvac_action") if climate_state else None
                    auxiliary = last.get("aux", (None, None))[1]
                    auxiliary_clean = auxiliary_state(
                        ids["aux"], auxiliary.state if auxiliary else None,
                        auxiliary.attributes.get("hvac_action") if auxiliary else None,
                    )
                    percent = coordinator.heating_power_percent(demand_state)
                    demand = resolve_demand(percent,
                        climate_state.state if climate_state else None, action)
                    indoor_is_event = any(event[0] == at and event[1] == "indoor" for event in events)
                    collector.update(
                        at,
                        temperature_state_to_c(indoor_state) if indoor_is_event else None,
                        _target(hass, climate_state) if climate_state else None,
                        temperature_state_to_c(last.get("outdoor", (None, None))[1]),
                        demand, auxiliary_clean, measured=indoor_is_event,
                        demand_percent=percent, hvac_action=action,
                    )
                    cycle = comfort.observe(
                        at,
                        temperature_state_to_c(indoor_state) if indoor_at is not None else None,
                        _target(hass, climate_state) if climate_state and climate_state.state in ("auto", "heat") else None,
                        action == "heating" if action in ("heating", "idle", "off") else None,
                        clean=not ids["aux"] or not is_auxiliary_heating_active(last.get("aux", (None, None))[1]),
                        has_auxiliary=bool(ids["aux"]),
                        demand=percent,
                    )
                    if cycle:
                        comfort_cycles.append(cycle)
            observations = merge_observations(observations + collector.observations)
            durations = merge_samples(durations + collector.durations)
            rates = merge_samples(rates + collector.rates)
            cycles = merge_samples(cycles + collector.cycles)
            collector.observations.clear(); collector.durations.clear(); collector.rates.clear(); collector.cycles.clear()
            comfort_cycles = merge_samples(comfort_cycles)
            durations = merge_samples(durations)
            rates = merge_samples(rates)
            progress("processing", int(95 * (index + 1) / days), new_samples=len(durations))
            await asyncio.sleep(0)
        if events_missing(seen, ids):
            progress("unavailable", 0, message="Recorder has no history for a required source.")
            return
        collector.advance(end)
        cycles = merge_samples(cycles + collector.cycles)
        durations = merge_samples(durations + collector.durations)
        rates = merge_samples(rates + collector.rates)
        observations = merge_observations(observations + collector.observations)
        await commit_training(data, durations, rates, observations, cycles=cycles, comfort_cycles=comfort_cycles, import_complete=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        progress("error", 0, message="History could not be rebuilt; previous model retained.")
        _LOGGER.exception("Recorder training failed for %s", coordinator.climate_entity)
        return
    progress("complete", 100, new_samples=len(durations), new_rate_samples=len(rates))


def events_missing(seen, ids):
    required = {"indoor", "climate"} | {key for key in ("aux", "permission") if ids[key]}
    return bool(seen and required - seen)


def _target(hass, state):
    try:
        return TemperatureConverter.convert(
            float(state.attributes["temperature"]),
            state.attributes.get("temperature_unit", hass.config.units.temperature_unit),
            UnitOfTemperature.CELSIUS,
        )
    except (KeyError, TypeError, ValueError):
        return None


async def commit_training(data, durations, rates, observations=(), *, cycles=(), comfort_cycles=(), import_complete=False):
    room = data["room"]
    async with data["model_store_lock"]:
        if room.closed:
            return
        model_data = data["model_data"]
        profile = data["fingerprint"]
        datasets = dict(model_data.get("datasets", {}))
        previous = datasets.get(profile, {})
        def keep(key):
            return list(previous.get(key, []))

        dataset = {**previous,
            "observations": merge_observations(keep("observations") + list(observations)),
            "cycles": merge_samples(keep("cycles") + list(cycles)),
            "samples": merge_samples(keep("samples") + durations),
            "comfort_cycles": merge_samples(keep("comfort_cycles") + list(comfort_cycles)),
            "rates": merge_samples(keep("rates") + rates),
            "history_training_version": HISTORY_TRAINING_VERSION if import_complete else previous.get("history_training_version", 0),
            "dataset_schema_version": DATASET_SCHEMA_VERSION,
        }
        datasets[profile] = dataset
        payload = {"datasets": datasets}
        await data["model_store"].async_save(payload)
        model_data.clear()
        model_data.update(payload)
        room.coordinator.set_training_dataset(dataset)
