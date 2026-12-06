"""Import previous heating runs from Home Assistant Recorder history."""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
import asyncio
import logging
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.core import HomeAssistant, State
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .coordinator import (
    EarlyStartCoordinator,
    is_auxiliary_heating_active,
    temperature_state_to_c,
)
from .const import (
    AUXILIARY_HEATING_COOLDOWN_MINUTES,
    CONF_HISTORY_DAYS,
    DEFAULT_HISTORY_DAYS,
    DOMAIN,
    HISTORY_TRAINING_VERSION,
)

_LOGGER = logging.getLogger(__name__)


def start_history_import(hass: HomeAssistant, entry, entry_data: dict[str, Any]):
    """Start one background import unless this room is already processing it."""
    current_task = entry_data.get("history_import_task")
    if current_task is not None and not current_task.done():
        return None
    days = int(
        entry.options.get(
            CONF_HISTORY_DAYS,
            entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS),
        )
    )
    task = hass.async_create_task(
        async_import_history(
            hass,
            entry_data["coordinator"],
            entry_data["model_store"],
            days,
            entry_data["model_data"],
            entry_data["model_store_lock"],
        ),
        f"{DOMAIN}_{entry.entry_id}_history_import",
    )
    entry_data["history_import_task"] = task
    entry.async_on_unload(task.cancel)
    return task


async def async_import_history(
    hass: HomeAssistant,
    coordinator: EarlyStartCoordinator,
    model_store,
    days: int,
    model_data: dict[str, Any] | None = None,
    model_store_lock: asyncio.Lock | None = None,
) -> None:
    """Query Recorder in its executor and report parse progress as it proceeds."""
    if "recorder" not in hass.config.components:
        coordinator.set_history_progress(
            "unavailable", 0, message="Recorder is not loaded; historical training was skipped."
        )
        return

    climate_entity = coordinator.climate_entity
    indoor_entity = coordinator.temperature_sensor
    outdoor_entity = coordinator.outdoor_temperature_sensor
    auxiliary_entity = coordinator.auxiliary_heating_entity
    entity_ids = [climate_entity, indoor_entity]
    if outdoor_entity:
        entity_ids.append(outdoor_entity)
    if auxiliary_entity:
        entity_ids.append(auxiliary_entity)

    start_time = dt_util.utcnow() - timedelta(days=days)
    end_time = dt_util.utcnow()
    coordinator.set_history_progress(
        "querying", 1, message=f"Reading up to {days} days of Recorder history."
    )
    try:
        history_by_entity = await get_instance(hass).async_add_executor_job(
            partial(
                history.get_significant_states,
                hass,
                start_time,
                end_time,
                entity_ids=entity_ids,
                include_start_time_state=True,
                significant_changes_only=False,
                minimal_response=False,
                no_attributes=False,
            )
        )
    except Exception:  # noqa: BLE001 - history must not prevent integration startup
        coordinator.set_history_progress(
            "error", 0, message="Recorder history could not be read; see the Home Assistant log."
        )
        _LOGGER.exception("Could not load Recorder history for %s", climate_entity)
        return

    events: list[tuple[datetime, str, State]] = []
    for entity_id in entity_ids:
        for state in history_by_entity.get(entity_id, []):
            if isinstance(state, State):
                events.append((state.last_updated, entity_id, state))
    events.sort(key=lambda event: (event[0], event[1] != auxiliary_entity))
    total = len(events)
    if total == 0:
        await _async_save_model(
            model_store, coordinator, model_data, model_store_lock, imported=True
        )
        coordinator.set_history_progress(
            "complete", 100, new_samples=0, message="No matching history was found."
        )
        return

    coordinator.set_history_progress(
        "processing", 5, total=total, message=f"Processing {total} recorded state changes."
    )
    current_temp: float | None = None
    outdoor_temp: float | None = None
    climate_mode: str | None = None
    climate_target: float | None = None
    hvac_action: str | None = None
    auxiliary_heating_active = False
    auxiliary_state_known = auxiliary_entity is None
    auxiliary_off_since: datetime | None = None
    episode: dict[str, float | datetime | None] | None = None
    previous_heating = False
    rate_observations: list[tuple[datetime, float, float | None]] = []
    last_rate_sample_at: datetime | None = None
    interval_had_auxiliary_heat = False
    interval_had_target_change = False
    new_samples = 0
    new_rate_samples: list[dict[str, float | None]] = []
    update_every = max(1, total // 100)
    starting_samples = coordinator.training_samples
    processed = 0

    try:
        for index, (timestamp, entity_id, state) in enumerate(events, start=1):
            processed = index
            was_baseline = timestamp < start_time
            prior_target = climate_target
            if entity_id == indoor_entity:
                current_temp = _state_temperature(state)
            elif entity_id == outdoor_entity:
                outdoor_temp = _state_temperature(state)
            elif entity_id == auxiliary_entity:
                auxiliary_heating_active = is_auxiliary_heating_active(state)
                auxiliary_state_known = True
                if auxiliary_heating_active:
                    auxiliary_off_since = None
                    interval_had_auxiliary_heat = True
                    rate_observations.clear()
                    last_rate_sample_at = None
                elif auxiliary_entity:
                    auxiliary_off_since = timestamp
            elif entity_id == climate_entity:
                climate_mode = state.state
                climate_target = _climate_target_c(state, hass)
                hvac_action = state.attributes.get("hvac_action")

            heating = _heating_requested(climate_mode, climate_target, hvac_action, current_temp)
            target_changed = (
                entity_id == climate_entity
                and prior_target is not None
                and climate_target is not None
                and abs(climate_target - prior_target) >= 0.3
            )
            if target_changed:
                interval_had_target_change = True
                rate_observations.clear()
                last_rate_sample_at = None

            if auxiliary_entity is None:
                auxiliary_blocks_learning = False
            elif not auxiliary_state_known or auxiliary_heating_active:
                auxiliary_blocks_learning = True
                auxiliary_off_since = None if auxiliary_heating_active else auxiliary_off_since
            else:
                if auxiliary_off_since is None:
                    auxiliary_off_since = timestamp
                auxiliary_blocks_learning = (
                    timestamp - auxiliary_off_since
                    < timedelta(minutes=AUXILIARY_HEATING_COOLDOWN_MINUTES)
                )

            # Compare readings over a wider window. Some room sensors update
            # every few minutes in 0.01 C steps, so a single pair is usually
            # too small to distinguish warming from sensor precision.
            if entity_id == indoor_entity:
                if current_temp is None:
                    rate_observations.clear()
                    last_rate_sample_at = None
                else:
                    observation_allowed = (
                        heating
                        and not auxiliary_blocks_learning
                    )
                    if not observation_allowed:
                        rate_observations.clear()
                        last_rate_sample_at = None
                    else:
                        if interval_had_auxiliary_heat or interval_had_target_change:
                            rate_observations.clear()
                            last_rate_sample_at = None

                        rate_observations = [
                            observation
                            for observation in rate_observations
                            if timestamp - observation[0] <= timedelta(minutes=60)
                        ]
                        previous_readings = [
                            observation
                            for observation in rate_observations
                            if timedelta(minutes=20)
                            <= timestamp - observation[0]
                            <= timedelta(minutes=60)
                            and observation[2] is not None
                            and climate_target is not None
                            and abs(float(observation[2]) - climate_target) < 0.3
                        ]
                        can_sample = (
                            last_rate_sample_at is None
                            or timestamp - last_rate_sample_at >= timedelta(minutes=15)
                        )
                        if previous_readings and can_sample:
                            previous_time, previous_temp, _ = min(
                                previous_readings,
                                key=lambda observation: abs(
                                    (timestamp - observation[0]).total_seconds() / 60 - 30
                                ),
                            )
                            elapsed_minutes = (timestamp - previous_time).total_seconds() / 60
                            delta = current_temp - previous_temp
                            rate = delta / elapsed_minutes if elapsed_minutes > 0 else 0.0
                            if delta >= 0.1 and 0.005 <= rate <= 0.20:
                                new_rate_samples.append(
                                    {"rate_c_per_minute": rate, "outdoor_c": outdoor_temp}
                                )
                                if len(new_rate_samples) > 200:
                                    del new_rate_samples[0]
                                last_rate_sample_at = timestamp
                        rate_observations.append(
                            (timestamp, current_temp, climate_target)
                        )
                    interval_had_auxiliary_heat = False
                    interval_had_target_change = False
            if not was_baseline:
                if not heating or target_changed:
                    episode = None
                if heating and auxiliary_blocks_learning:
                    # Wait until supplemental heat and its residual warm-up have passed.
                    episode = None
                if (
                    heating
                    and not auxiliary_blocks_learning
                    and current_temp is not None
                    and climate_target is not None
                    and (not previous_heating or target_changed)
                ):
                    gap = climate_target - current_temp
                    if 0.3 <= gap <= 20:
                        episode = {
                            "started_at": timestamp,
                            "start_gap_c": gap,
                            "outdoor_c": outdoor_temp,
                            "target_c": climate_target,
                        }
                if episode is not None and current_temp is not None:
                    episode_target = float(episode["target_c"])
                    started_at = episode["started_at"]
                    elapsed = (timestamp - started_at).total_seconds() / 60
                    if current_temp >= episode_target - 0.05 and 1 <= elapsed <= 360:
                        if _add_unique_training_sample(
                            coordinator,
                            float(episode["start_gap_c"]),
                            episode["outdoor_c"],
                            elapsed,
                        ):
                            new_samples += 1
                        episode = None

            previous_heating = heating and not auxiliary_blocks_learning
            if index % update_every == 0 or index == total:
                percent = 5 + round(90 * index / total)
                coordinator.set_history_progress(
                    "processing",
                    percent,
                    processed=index,
                    total=total,
                    new_samples=new_samples,
                    new_rate_samples=len(new_rate_samples),
                    message=f"Processed {index} of {total} recorded state changes.",
                )
                await asyncio.sleep(0)
    except asyncio.CancelledError:
        coordinator.model.samples = starting_samples
        coordinator.set_history_progress(
            "cancelled",
            5 + round(90 * processed / total),
            processed=processed,
            total=total,
            message="Historical training was interrupted and can be retried after setup.",
        )
        raise
    except Exception:  # noqa: BLE001 - expose failures instead of leaving a stale processing state
        coordinator.model.samples = starting_samples
        coordinator.set_history_progress(
            "error",
            5 + round(90 * processed / total),
            processed=processed,
            total=total,
            message="Historical training stopped unexpectedly; see the Home Assistant log.",
        )
        _LOGGER.exception("Could not process Recorder history for %s", climate_entity)
        return

    try:
        await _async_save_model(
            model_store,
            coordinator,
            model_data,
            model_store_lock,
            imported=True,
            historical_rates=new_rate_samples,
        )
    except Exception:  # noqa: BLE001 - make persistence failures visible as well
        coordinator.set_history_progress(
            "error",
            95,
            processed=total,
            total=total,
            new_samples=new_samples,
            message="Historical training could not be saved; see the Home Assistant log.",
        )
        _LOGGER.exception("Could not save Recorder training results for %s", climate_entity)
        return
    coordinator.set_history_progress(
        "complete",
        100,
        processed=total,
        total=total,
        new_samples=new_samples,
        new_rate_samples=len(new_rate_samples),
        message=(
            f"Historical import complete: {new_samples} completed warm-up runs and "
            f"{len(new_rate_samples)} clean heating-rate measurements learned."
        ),
    )
    _LOGGER.info(
        "Imported %s historical warm-up samples for %s from %s days of Recorder data",
        new_samples,
        climate_entity,
        days,
    )


async def _async_save_model(
    model_store,
    coordinator: EarlyStartCoordinator,
    model_data: dict[str, Any] | None,
    model_store_lock: asyncio.Lock | None,
    *,
    imported: bool = False,
    historical_rates: list[dict[str, float | None]] | None = None,
) -> None:
    """Persist samples while keeping existing model metadata intact."""
    if model_data is None:
        model_data = {}

    async def save() -> None:
        updated_data = {**model_data, "samples": coordinator.training_samples}
        if imported:
            updated_data["history_imported"] = True
            updated_data["history_training_version"] = HISTORY_TRAINING_VERSION
        if historical_rates is not None:
            updated_data["historical_rate_samples"] = historical_rates
        await model_store.async_save(updated_data)
        model_data.clear()
        model_data.update(updated_data)

    if model_store_lock is None:
        await save()
    else:
        async with model_store_lock:
            await save()
    if historical_rates is not None:
        coordinator.set_historical_rates(historical_rates)


def _state_temperature(state: State) -> float | None:
    """Convert a historical sensor state into Celsius."""
    return temperature_state_to_c(state)


def _add_unique_training_sample(
    coordinator: EarlyStartCoordinator,
    gap_c: float,
    outdoor_c: float | None,
    minutes: float,
) -> bool:
    """Avoid duplicating the same recorded warm-up on a manual retrain."""
    for sample in coordinator.training_samples:
        same_gap = abs(float(sample["gap_c"]) - gap_c) <= 0.03
        same_duration = abs(float(sample["minutes"]) - minutes) <= 1.0
        previous_outdoor = sample.get("outdoor_c")
        same_outdoor = (
            previous_outdoor is None and outdoor_c is None
        ) or (
            previous_outdoor is not None
            and outdoor_c is not None
            and abs(float(previous_outdoor) - outdoor_c) <= 0.5
        )
        if same_gap and same_duration and same_outdoor:
            return False
    return coordinator.add_training_sample(gap_c, outdoor_c, minutes)


def _climate_target_c(state: State, hass: HomeAssistant) -> float | None:
    """Read and convert a historical climate setpoint."""
    try:
        return TemperatureConverter.convert(
            float(state.attributes.get("temperature")),
            state.attributes.get("temperature_unit", hass.config.units.temperature_unit),
            UnitOfTemperature.CELSIUS,
        )
    except (TypeError, ValueError):
        return None


def _heating_requested(
    climate_mode: str | None,
    target: float | None,
    hvac_action: str | None,
    current_temp: float | None,
) -> bool:
    """Infer whether historical climate state indicates a request for heat."""
    if hvac_action == "heating":
        return True
    return (
        climate_mode in ("heat", "auto")
        and target is not None
        and current_temp is not None
        and target > current_temp
    )
