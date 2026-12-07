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
from .training_data import Collector, heating_observation, merge_observations, merge_samples

_LOGGER = logging.getLogger(__name__)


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
    days = min(90, max(1, int(days)))
    start = end - timedelta(days=days)
    collector = Collector("recorder", data["fingerprint"])
    comfort = ComfortCollector("recorder")
    comfort_cycles = []
    seen = set()
    durations, rates, observations = [], [], []
    last = {}
    auxiliary_since = None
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
                previous = last.get(kind)
                last[kind] = at, state
                if kind == "aux":
                    is_off = state.state in ("off", "idle") or (
                        state.state in ("heat", "auto") and state.attributes.get("hvac_action") == "idle"
                    )
                    if not is_off:
                        auxiliary_since = None
                        collector.reset()
                    elif auxiliary_since is None:
                        auxiliary_since = at
                if kind == "climate":
                    if previous and (
                        previous[1].attributes.get("temperature") != state.attributes.get("temperature")
                    ):
                        collector.reset()
                    if not heating_observation(state):
                        collector.reset()
                if kind == "permission" and state.state != "on":
                    collector.reset()
                end_of_timestamp = (
                    index_in_batch + 1 == len(events) or events[index_in_batch + 1][0] != at
                )
                if at >= start and end_of_timestamp:
                    climate_state = last.get("climate", (None, None))[1]
                    indoor_at, indoor_state = last.get("indoor", (None, None))
                    demand_at, demand_state = last.get("demand", (None, None))
                    action = climate_state.attributes.get("hvac_action") if climate_state else None
                    cycle = comfort.observe(
                        at,
                        temperature_state_to_c(indoor_state)
                        if indoor_at is not None and at - indoor_at <= timedelta(hours=1) else None,
                        _target(hass, climate_state) if climate_state and climate_state.state in ("auto", "heat") else None,
                        action == "heating" if action in ("heating", "idle", "off") else None,
                        clean=not ids["aux"] or not is_auxiliary_heating_active(last.get("aux", (None, None))[1]),
                        has_auxiliary=bool(ids["aux"]),
                        demand=coordinator.heating_power_percent(demand_state)
                        if demand_at is not None and at - demand_at <= timedelta(minutes=10) else None,
                    )
                    if cycle:
                        comfort_cycles.append(cycle)
                if kind != "indoor" or at < start:
                    continue
                climate_at, climate = last.get("climate", (None, None))
                heating = bool(
                    heating_observation(climate) and at - climate_at <= timedelta(minutes=10)
                    and (not ids["permission"] or ("permission" in last and last["permission"][1].state == "on"))
                    and (not ids["aux"] or (auxiliary_since is not None and at - auxiliary_since >= timedelta(minutes=10)))
                )
                outdoor_at, outdoor = last.get("outdoor", (None, None))
                demand_at, demand_state = last.get("demand", (None, None))
                demand = (
                    coordinator.heating_power_percent(demand_state)
                    if demand_at is not None and at - demand_at <= timedelta(minutes=10) else None
                )
                target = _target(hass, climate) if heating else None
                duration, rate = collector.observe(
                    at, temperature_state_to_c(state), target,
                    temperature_state_to_c(outdoor)
                    if outdoor_at is not None and at - outdoor_at <= timedelta(hours=1) else None,
                    heating, demand=demand,
                )
                if duration:
                    durations.append(duration)
                if rate:
                    rates.append(rate)
            observations = merge_observations(observations + collector.take_observations())
            comfort_cycles = merge_samples(comfort_cycles)
            durations = merge_samples(durations)
            rates = merge_samples(rates, hourly=True)
            progress("processing", int(95 * (index + 1) / days), new_samples=len(durations))
            await asyncio.sleep(0)
        if events_missing(seen, ids):
            progress("unavailable", 0, message="Recorder has no history for a required source.")
            return
        await commit_training(data, durations, rates, observations, comfort_cycles=comfort_cycles, import_complete=True)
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


async def commit_training(data, durations, rates, observations=(), *, comfort_cycles=(), import_complete=False):
    room = data["room"]
    async with data["model_store_lock"]:
        if room.closed:
            return
        model_data = data["model_data"]
        profile = data["fingerprint"]
        datasets = dict(model_data.get("datasets", {}))
        previous = datasets.get(profile, {})
        cutoff = (dt_util.utcnow() - timedelta(days=90)).isoformat()

        def keep(key):
            return [
                row for row in previous.get(key, [])
                if row["ended_at"] >= cutoff
            ]

        dataset = {
            "observations": merge_observations(keep("observations") + list(observations)),
            "samples": merge_samples(keep("samples") + durations),
            "comfort_cycles": merge_samples(keep("comfort_cycles") + list(comfort_cycles)),
            "rates": merge_samples(keep("rates") + rates, hourly=True),
            "history_training_version": HISTORY_TRAINING_VERSION if import_complete else previous.get("history_training_version", 0),
        }
        datasets[profile] = dataset
        payload = {"datasets": datasets}
        await data["model_store"].async_save(payload)
        model_data.clear()
        model_data.update(payload)
        room.coordinator.set_training_dataset(dataset)
