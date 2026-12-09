"""Recorder replay and atomic commits for the live and historical datasets."""

import asyncio
from collections import Counter
from datetime import timedelta, timezone
from functools import partial
from itertools import groupby
import logging

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.db_schema import RecorderRuns
from homeassistant.components.recorder.util import session_scope
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError
from homeassistant.util.unit_conversion import TemperatureConverter

from .comfort import ComfortCollector
from .const import CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS, HISTORY_TRAINING_VERSION
from .coordinator import is_auxiliary_heating_active, temperature_state_to_c
from .hijack_adapter import stamp
from .cycle_data import DATASET_SCHEMA_VERSION, CycleCollector, auxiliary_state, demand_state
from .regression import WarmupRegression
from .training_data import MAX_RATE, MIN_RATE, RATE_EPSILON, merge_observations, merge_samples, training_samples, valid

_LOGGER = logging.getLogger(__name__)
ARCHIVE_FIELDS = ("observations", "cycles", "samples", "rates", "comfort_cycles")
_UNCHANGED = object()


class TrainingStore(Store):
    """Report a write failure to the caller so an uncommitted batch can be retried."""

    async def _async_write_data(self, data):
        try:
            await super()._async_write_data(data)
        except (SerializationError, WriteError) as err:
            raise OSError(f"Could not save {self.key}") from err


def migrate_dataset_store(payload, legacy=None):
    """Keep earlier binding namespaces and original row provenance."""
    payload = dict(payload) if isinstance(payload, dict) else {}
    if payload.get("store_schema_version", 0) >= DATASET_SCHEMA_VERSION:
        return payload
    datasets = dict(payload.get("datasets", {}))
    for fingerprint, old in datasets.items():
        datasets[fingerprint] = {
            **old, "dataset_schema_version": DATASET_SCHEMA_VERSION,
        }
    if legacy is not None:
        payload["legacy_model_v2"] = legacy
    payload["datasets"] = datasets
    payload["store_schema_version"] = DATASET_SCHEMA_VERSION
    return payload


def training_sources(coordinator):
    return {
        "climate": coordinator.climate_entity,
        "indoor": coordinator.temperature_sensor,
        "outdoor": coordinator.outdoor_temperature_sensor,
        "aux": coordinator.auxiliary_heating_entity,
        "demand": coordinator.heating_power_sensor,
    }


def _target(unit, climate):
    if climate is None or climate.state in ("unknown", "unavailable"):
        return None
    try:
        return TemperatureConverter.convert(
            float(climate.attributes["temperature"]),
            climate.attributes.get("temperature_unit", unit),
            UnitOfTemperature.CELSIUS,
        )
    except (KeyError, TypeError, ValueError):
        return None


def collect_state(collector, coordinator, sources, states, at, *, measured=False):
    """Translate the same HA state evidence for both ingestion paths."""
    def state(kind):
        value = states.get(sources[kind])
        return value if value is not None and not value.attributes.get("restored") else None

    climate = state("climate")
    indoor = state("indoor")
    aux = state("aux")
    action = climate.attributes.get("hvac_action") if climate else None
    percent = coordinator.heating_power_percent(state("demand"))
    collector.update(
        at, temperature_state_to_c(indoor),
        _target(coordinator.hass.config.units.temperature_unit, climate),
        temperature_state_to_c(state("outdoor")),
        demand_state(percent, climate.state if climate else None, action),
        auxiliary_state(sources["aux"], aux.state if aux else None,
                        aux.attributes.get("hvac_action") if aux else None),
        measured=measured, demand_percent=percent, hvac_action=action,
    )


def start_history_import(hass, entry, entry_data):
    task = entry_data.get("history_import_task")
    if task and not task.done():
        return task
    days = entry.options.get(CONF_HISTORY_DAYS, entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))
    task = hass.async_create_task(run_import(hass, entry_data, days))
    entry_data["history_import_task"] = task
    return task


def _recorder_boundaries(hass, start, end):
    """Locate gaps between Recorder runs within the import interval."""
    with session_scope(hass=hass, read_only=True) as session:
        runs = session.query(RecorderRuns.start, RecorderRuns.end, RecorderRuns.closed_incorrect).filter(
            RecorderRuns.start < end,
            (RecorderRuns.end > start) | (RecorderRuns.end.is_(None)),
        ).all()
    boundaries = {}
    for began, finished, incorrect in runs:
        for at, trustworthy in ((began, False), (finished, not incorrect)):
            if at is None:
                continue
            at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
            if start <= at < end:
                boundaries[at] = boundaries.get(at, False) or trustworthy
    return sorted(boundaries.items())


def _replay_batch(coordinator, sources, collector, comfort, states, rows, boundaries, begin):
    """Replay one bounded query, seeding persistent state without measuring it."""
    events = [(at, None, trustworthy) for at, trustworthy in boundaries]
    for entity, records in rows.items():
        for state in records:
            if state.last_updated < begin:
                states[entity] = state
            else:
                events.append((state.last_updated, entity, state))
    if collector.last_at is None and states and begin not in dict(boundaries):
        collect_state(collector, coordinator, sources, states, begin)
    indoor_records = 0
    comfort_cycles = []
    for at, group in groupby(sorted(events, key=lambda event: event[0]), key=lambda event: event[0]):
        measured = []
        for _, entity, state in group:
            if entity is None:
                states.clear()
                collector.interrupt(at, "recorder_gap", known_until_boundary=state)
                comfort.reset()
            elif entity == sources["indoor"]:
                measured.append(state)
            else:
                states[entity] = state
        if measured:
            for state in measured:
                states[sources["indoor"]] = state
                collect_state(collector, coordinator, sources, states, at, measured=True)
            indoor_records += len(measured)
        else:
            collect_state(collector, coordinator, sources, states, at)

        climate = states.get(sources["climate"])
        aux = states.get(sources["aux"])
        action = climate.attributes.get("hvac_action") if climate else None
        row = comfort.observe(
            at, temperature_state_to_c(states.get(sources["indoor"])),
            _target(coordinator.hass.config.units.temperature_unit, climate)
            if climate and climate.state in ("auto", "heat") else None,
            action == "heating" if action in ("heating", "idle", "off") else None,
            clean=not sources["aux"] or not is_auxiliary_heating_active(aux),
            has_auxiliary=bool(sources["aux"]),
            demand=coordinator.heating_power_percent(states.get(sources["demand"])),
        )
        if row:
            comfort_cycles.append(row)
    return indoor_records, sum(map(len, rows.values())), comfort_cycles


async def run_import(hass, data, days):
    coordinator = data["room"].coordinator
    progress = coordinator.set_history_progress
    if "recorder" not in hass.config.components:
        progress("unavailable", 0)
        return
    sources = training_sources(coordinator)
    entity_ids = sorted({entity for entity in sources.values() if entity})
    end = dt_util.utcnow()
    days = max(1, int(days))
    start = end - timedelta(days=days)
    collector = CycleCollector("recorder", data["fingerprint"], bool(sources["aux"]), data["indoor_binding"])
    comfort = ComfortCollector("recorder")
    observations, durations, rates, cycles, comfort_cycles = [], [], [], [], []
    states = {}
    indoor_records = 0
    processed = 0
    progress("querying", 0)
    try:
        recorder = get_instance(hass)
        boundaries = await recorder.async_add_executor_job(_recorder_boundaries, hass, start, end)
        for index in range(days):
            day = start + timedelta(days=index)
            next_day = day + timedelta(days=1)
            # Recorder uses strict lower/upper bounds. Include the lower edge
            # while tagging the initial synthetic boundary state as context only.
            rows = await recorder.async_add_executor_job(partial(
                history.get_significant_states, hass, day - timedelta(microseconds=1), next_day,
                entity_ids=entity_ids, include_start_time_state=index == 0,
                significant_changes_only=False, minimal_response=False, no_attributes=False,
            ))
            measured, event_count, shadow = await hass.async_add_executor_job(
                _replay_batch, coordinator, sources, collector, comfort, states, rows,
                [(at, trustworthy) for at, trustworthy in boundaries if day <= at < next_day], day,
            )
            indoor_records += measured
            processed += event_count
            comfort_cycles.extend(shadow)
            for archive, batch in ((observations, collector.observations), (durations, collector.durations),
                                   (rates, collector.rates), (cycles, collector.cycles)):
                archive.extend(batch)
                batch.clear()
            progress("processing", int(95 * (index + 1) / days), processed=processed)
        if not (indoor_records or cycles or collector.current):
            progress("unavailable", 0)
            return
        collector.advance(end)
        commit = hass.async_create_task(commit_training(
            data, durations + collector.durations, rates + collector.rates, observations,
            cycles=cycles + collector.cycles, comfort_cycles=comfort_cycles,
            recorder_open=collector.open_cycle(), import_complete=True,
        ))
        try:
            result = await asyncio.shield(commit)
        except asyncio.CancelledError:
            await commit
            raise
    except Exception:
        progress("error", 0)
        _LOGGER.exception("Recorder training failed for %s", coordinator.climate_entity)
        return
    if result is not None:
        progress("complete", 100, processed=processed, total=processed,
                 new_samples=result["new_duration_samples"], new_rate_samples=result["new_rate_samples"])


def _qualified_rates(rows):
    by_source = []
    for source in ("live", "recorder"):
        samples = [row for row in rows if row["source"] == source]
        if len(samples) >= 3 and len({row["ended_at"][:10] for row in samples}) >= 2:
            by_source.extend(samples)
    return by_source


def _eligible(dataset):
    durations = training_samples([
        row for row in dataset.get("samples", [])
        if stamp(row["ended_at"]) is not None
        and valid(row.get("gap_c"), 0.1, 20) and valid(row.get("minutes"), 1, 720)
    ])
    rates = training_samples([
        row for row in dataset.get("rates", [])
        if stamp(row["ended_at"]) is not None
        and valid(row.get("rate_c_per_minute"), MIN_RATE - RATE_EPSILON, MAX_RATE + RATE_EPSILON)
    ])
    return durations, rates


def _restore_model(snapshot, fallback):
    model = WarmupRegression(
        snapshot.get("samples"), snapshot.get("validation_fallback", fallback), snapshot.get("validation_rates"),
    )
    model.validate()
    return model


def _train(dataset, fallback, previous, trigger, *, initialize=False):
    durations, rates = _eligible(dataset)
    older_durations, older_rates = ([], []) if initialize else _eligible(previous)

    def new_count(rows, old):
        def label(row):
            return tuple(row.get(field) for field in (
                "started_at", "ended_at", "gap_c", "minutes", "rate_c_per_minute", "outdoor_c",
            ))
        keys = {label(row) for row in old}
        return sum(label(row) not in keys for row in rows)

    added_durations = new_count(durations, older_durations)
    added_rates = new_count(rates, older_rates)
    snapshot = dict(previous.get("published_model", {}))
    stats = {
        "timestamp": dt_util.utcnow().isoformat(), "result": "no_change", "trigger": trigger,
        "new_duration_samples": added_durations, "new_rate_samples": added_rates,
    }
    candidate = None
    if added_durations or added_rates:
        try:
            candidate = WarmupRegression(durations, fallback, rates)
            regression_ready = candidate.validate()
            published_rates = _qualified_rates(rates)
            old_rates = snapshot.get("rates", [])
            sources = {row["source"] for row in published_rates}
            published_rates.extend(row for row in old_rates if row["source"] not in sources)
            if regression_ready:
                snapshot.update(samples=durations, validation_rates=rates, validation_fallback=fallback)
            else:
                candidate = None
            if regression_ready or published_rates != old_rates:
                snapshot.update(
                    rates=published_rates, version=snapshot.get("version", 0) + 1,
                    source=trigger,
                )
                stats["result"] = "published"
            else:
                stats["result"] = "unqualified"
        except Exception:
            _LOGGER.exception("Could not validate the room training archive")
            snapshot = previous.get("published_model", {})
            candidate = None
            stats["result"] = "error"
    dataset["published_model"] = snapshot
    dataset["last_training"] = stats
    dataset["training_requests"] = previous.get("training_requests", 0) + 1
    return candidate


def restore_training(dataset, fallback):
    """Evaluate an existing archive once on migration, or restore its snapshot."""
    dataset = dict(dataset)
    candidate = None
    if "published_model" not in dataset:
        candidate = _train(dataset, fallback, {}, "migration", initialize=True)
    return dataset, candidate or _restore_model(dataset["published_model"], fallback), training_diagnostics(dataset)


def training_diagnostics(dataset):
    cycles = dataset.get("cycles", [])
    rejections = Counter()
    for row in dataset.get("observations", []):
        rejections.update(row.get("quality_flags", []))
    for cycle in cycles:
        rejections.update(cycle.get("rejections", {}))
        for flag in cycle.get("quality_flags", []):
            if flag != "sensor_jump":
                rejections[flag] += 1
    snapshot = dataset.get("published_model", {})
    return {
        "archive_counts": {field: len(dataset.get(field, [])) for field in ARCHIVE_FIELDS},
        "rejection_counts": dict(rejections),
        "last_closed_cycle": cycles[-1] if cycles else None,
        "last_training": dataset.get("last_training"),
        "training_requests": dataset.get("training_requests", 0),
        "model_version": snapshot.get("version"),
        "model_source": snapshot.get("source", "fallback"),
    }


def _reconcile_open(dataset):
    provisional = dataset.get("recorder_open_cycle")
    if not provisional:
        return
    start, end = provisional["started_at"], provisional["last_evidence_at"]
    intervals = [
        (row["started_at"], row["ended_at"])
        for row in dataset.get("cycles", [])
    ]
    if live := dataset.get("open_cycle"):
        intervals.append((live["started_at"], live["last_evidence_at"]))
    overlaps = [(left, right) for left, right in intervals if left <= end and right >= start]
    if overlaps:
        left, _ = min(overlaps)
        dataset["recorder_open_cycle"] = None
        dataset["reconciled_recorder_cycle"] = {
            **provisional, "reconciled_with": left,
        }


def _prepare_commit(previous, durations, rates, observations, cycles, comfort_cycles, live_closures,
                    live_open, recorder_open, import_complete, fallback, fingerprint):
    if live_closures:
        collector = CycleCollector("live", fingerprint)
        for closure in live_closures:
            collector.derive_closed_cycle(*closure)
        cycles.extend(collector.cycles)
        durations.extend(collector.durations)
        rates.extend(collector.rates)
    dataset = dict(previous)
    if observations:
        dataset["observations"] = merge_observations(previous.get("observations", []) + observations)
    for field, rows in (("cycles", cycles), ("comfort_cycles", comfort_cycles)):
        if rows:
            dataset[field] = merge_samples(previous.get(field, []) + rows)
    if live_open is not _UNCHANGED:
        dataset["open_cycle"] = live_open
    if recorder_open is not _UNCHANGED:
        dataset["recorder_open_cycle"] = recorder_open
    dataset["dataset_schema_version"] = DATASET_SCHEMA_VERSION
    candidate = None
    if import_complete:
        dataset["history_training_version"] = HISTORY_TRAINING_VERSION
        dataset["samples"] = merge_samples(previous.get("samples", []) + durations)
        dataset["rates"] = merge_samples(previous.get("rates", []) + rates)
        candidate = _train(dataset, fallback, previous, "recorder")
    elif cycles:
        # A burst of live events can close several cycles while a save is in
        # flight. Each closure sees all samples committed up to that closure.
        prior = previous
        for cycle in cycles:
            cycle_id = cycle["cycle_id"]
            for field, rows in (("samples", durations), ("rates", rates)):
                dataset[field] = merge_samples(prior.get(field, []) + [
                    row for row in rows if row["cycle_id"] == cycle_id
                ])
            candidate = _train(dataset, fallback, prior, "live") or candidate
            prior = dict(dataset)
    _reconcile_open(dataset)
    return dataset, candidate, training_diagnostics(dataset)


async def commit_training(data, durations, rates, observations=(), *, cycles=(), comfort_cycles=(),
                          live_closures=(), live_open=_UNCHANGED, recorder_open=_UNCHANGED,
                          import_complete=False):
    room = data["room"]
    coordinator = room.coordinator
    async with data["model_store_lock"]:
        if import_complete and room.closed:
            return
        model_data = data["model_data"]
        profile = data["fingerprint"]
        datasets = dict(model_data.get("datasets", {}))
        previous = datasets.get(profile, {})
        dataset, candidate, diagnostics = await coordinator.hass.async_add_executor_job(
            _prepare_commit, previous, list(durations), list(rates), list(observations),
            list(cycles), list(comfort_cycles), list(live_closures), live_open, recorder_open, import_complete,
            coordinator.fallback_minutes_per_degree, profile,
        )
        datasets[profile] = dataset
        payload = {**model_data, "datasets": datasets}
        await data["model_store"].async_save(payload)
        data["model_data"] = payload
        if candidate is not None:
            coordinator.model = candidate
        if dataset.get("published_model") != previous.get("published_model"):
            coordinator.set_training_rates(dataset.get("published_model", {}).get("rates", []))
        if comfort_cycles:
            coordinator.set_comfort_cycles(dataset["comfort_cycles"])
        coordinator.training_diagnostics = diagnostics
        coordinator.publish_training_diagnostics()
        return dataset.get("last_training")
