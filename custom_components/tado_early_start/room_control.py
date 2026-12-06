"""Durable, fail-closed scheduling and dispatch for one room."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import UnitOfTemperature
from homeassistant.util.unit_conversion import TemperatureConverter
from homeassistant.util import dt as dt_util

from .const import CONF_DRY_RUN
from .coordinator import temperature_state_to_c
from .hijack_adapter import HijackRoom, fresh, number, reported, stamp
from .room_runtime import select_opportunity, timer_minutes

_TERMINAL = {"cancelled", "expired", "sent", "skipped", "interrupted"}


def parse_ready(value, tz):
    parsed = value if isinstance(value, datetime) else stamp(value)
    if parsed is None and isinstance(value, str) and ("T" in value or " " in value):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            pass
    if parsed is None:
        raise HomeAssistantError("ready_at must be an ISO 8601 date and time")
    if parsed.utcoffset() is None:
        first = parsed.replace(tzinfo=tz, fold=0)
        second = parsed.replace(tzinfo=tz, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise HomeAssistantError("ready_at must use an offset during a DST transition")
        parsed = first
    return parsed.astimezone(timezone.utc)


def load_records(raw, now, entity_id, *, legacy_store=False):
    """Import v1 schedules without treating running legacy records as owned."""
    if not isinstance(raw, dict):
        raise ValueError("Invalid schedules store")
    records = {}
    legacy = False
    for original in raw.values():
        if not isinstance(original, dict):
            raise ValueError("Invalid schedule record")
        record = dict(original)
        ready = stamp(record.get("ready_at"))
        if ready is None or not number(record.get("target_temperature"), -10, 50):
            raise ValueError("Invalid schedule time or target")
        status = record.get("status")
        source = record.get("schedule_source")
        legacy |= status == "running"
        if source == "calendar_change" or ready < now - timedelta(days=1):
            continue
        if status in {"waiting", "dry_run"}:
            if source == "calendar" and legacy_store:
                continue
            status = "waiting" if ready > now else "expired"
        elif status == "running":
            status = "sent"
        elif status not in _TERMINAL:
            status = "skipped"
        key = (
            f"calendar:{record.get('calendar_entity')}:{ready.isoformat()}"
            if source == "calendar" else f"manual:{ready.isoformat()}"
        )
        if key in records and records[key]["status"] in _TERMINAL:
            continue
        records[key] = {
            "id": key, "ready_at": ready, "status": status, "climate_entity": entity_id,
            "target_temperature": record["target_temperature"],
            "schedule_source": "calendar" if source == "calendar" else "manual",
            "calendar_entity": record.get("calendar_entity"),
        }
    return records, legacy


class Room:
    def __init__(self, hass, entry, coordinator, store, state, records):
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.store = store
        self.state = state
        self.records = records
        self.lock = asyncio.Lock()
        self.closed = False
        self.revision = 0
        self.dispatch_task = None
        self.adapter = HijackRoom(hass, coordinator.climate_entity)
        self.storage_failed = False
        self.started = dt_util.utcnow()
        self.native_plan = []
        self.native_stamp = None
        self.native_calendar_id = None
        self.native_rises = set()
        self.calendar_revision = None
        self.training_scope = None

    def option(self, key, default=None):
        return self.entry.options.get(key, self.entry.data.get(key, default))

    async def save(self):
        now = dt_util.utcnow()
        previous = stamp(self.state.get("wall_high_water"))
        if previous is None or now > previous:
            self.state["wall_high_water"] = now.isoformat()
        payload = {
            **deepcopy(self.state),
            "records": {
                key: {
                    k: record.get(k)
                    for k in ("id", "status", "target_temperature", "schedule_source", "calendar_entity")
                } | {"ready_at": record["ready_at"].isoformat()}
                for key, record in self.records.items()
            },
        }
        try:
            await self.store.async_save(payload)
        except Exception:
            self.storage_failed = True
            raise

    async def schedule(self, ready, target):
        async with self.lock:
            if self.closed or self.storage_failed:
                raise HomeAssistantError("Room scheduler unavailable")
            if ready <= dt_util.utcnow():
                raise HomeAssistantError("ready_at expired")
            key = f"manual:{ready.isoformat()}"
            old = self.records.get(key)
            if old and (old["status"] in _TERMINAL or old["target_temperature"] == target):
                return
            if old is None and sum(
                row["status"] == "waiting" and row["schedule_source"] == "manual"
                for row in self.records.values()
            ) >= 128:
                raise HomeAssistantError("Room has 128 pending manual schedules")
            self.records[key] = {
                "id": key, "ready_at": ready, "status": "waiting",
                "target_temperature": target, "schedule_source": "manual",
                "climate_entity": self.coordinator.climate_entity,
            }
            await self.save()

    async def cancel(self):
        self.revision += 1
        async with self.lock:
            self._require_storage()
            waiting = [row for row in self.records.values() if row["status"] == "waiting"]
            for record in waiting:
                record["status"] = "cancelled"
            if waiting:
                await self.save()
        return len(waiting)

    async def pause(self, value):
        self.revision += 1
        async with self.lock:
            self._require_storage()
            self.state["paused"] = value
            await self.save()

    def _require_storage(self):
        if self.closed or self.storage_failed:
            raise HomeAssistantError("Room scheduler storage is unavailable")

    def permission(self):
        gate = self.option("operator_gate_entity")
        state = self.hass.states.get(gate) if gate else None
        return state.state if state and state.state in ("on", "off") else "unknown"

    def _active(self):
        entry = self.adapter.registry_entry
        return bool(
            self.option("active_control", False) and entry
            and self.option("confirmed_climate_id") == entry.id
        )

    def _signal(self, key, required, now):
        entity_id = self.option(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if not state or state.state != required or state.attributes.get("restored"):
            return False
        return state.domain == "input_boolean" or reported(state, now, 15, self.started) is not None

    def _allowed(self, evidence, now):
        return (
            self._active() and not self.closed and not self.storage_failed
            and not self.state.get("paused") and not self.option(CONF_DRY_RUN, False)
            and not self.state.get("legacy_unverified") and not self._clock_behind(now)
            and self._signal("home_permission_entity", "on", now)
            and self._signal("operator_gate_entity", "off", now)
            and evidence.supported and evidence.route_ready and evidence.home
            and not evidence.held and evidence.quota
            and sum(
                row["coordinator"].climate_entity == self.coordinator.climate_entity
                for row in self.hass.data["tado_early_start"]["entries"].values()
            ) == 1
        )

    def _target_for(self, climate, target):
        if not climate or not number(target, 5, 30):
            return None, None
        attrs = climate.attributes
        unit = self.hass.config.units.temperature_unit
        convert = TemperatureConverter.convert
        try:
            low = convert(attrs["min_temp"], unit, UnitOfTemperature.CELSIUS)
            high = convert(attrs["max_temp"], unit, UnitOfTemperature.CELSIUS)
            step = convert(attrs["min_temp"] + attrs["target_temp_step"], unit, UnitOfTemperature.CELSIUS) - low
            current = convert(attrs["temperature"], unit, UnitOfTemperature.CELSIUS)
        except (KeyError, TypeError, ValueError):
            return None, None
        if not number(step, 0.01, 5) or not number(current, 0, 40) or not number(target, low, high):
            return None, None
        steps = (target - low) / step
        normalized = round(low + (int(steps) + (steps % 1 > 0.500000001)) * step, 6)
        return (normalized, current) if number(normalized, max(5, low), min(30, high)) else (None, None)

    def _calendar_ok(self, record, now):
        if record["schedule_source"] != "calendar":
            return True
        native = self.hass.states.get(self.native_calendar_id) if self.native_calendar_id else None
        source_id = record.get("calendar_entity")
        source = self.hass.states.get(source_id) if source_id else None
        return bool(
            source and source.last_updated == self.calendar_revision
            and native and native.state not in ("unknown", "unavailable")
            and stamp(native.attributes.get("updated_at")) == self.native_stamp
            and fresh(self.native_stamp, now, 1440)
            and (record["ready_at"], record["target_temperature"]) in self.native_rises
        )

    def _window(self, record, now, evidence, indoor):
        target, current = self._target_for(evidence.zone_state, record["target_temperature"])
        if target is None or max(current, indoor) >= target - 0.05 or not self._calendar_ok(record, now):
            return None
        ready = record["ready_at"]
        expiry = ready
        if record["schedule_source"] == "manual" and fresh(self.native_stamp, now, 1440):
            expiry = min((block.start for block in self.native_plan if now < block.start < ready), default=ready)
        lead, _ = self.coordinator.estimate_minutes(target, current_temp=indoor)
        return ready - timedelta(minutes=min(15, lead)), expiry, target

    async def evaluate(self, *, dispatch=True):
        async with self.lock:
            if self.closed:
                return
            now = dt_util.utcnow()
            changed = False
            data = self.coordinator.data or {}
            indoor = data.get("current_temperature")
            sensor = reported(self.hass.states.get(self.coordinator.temperature_sensor), now, 10, self.started)
            indoor_valid = bool(sensor and number(indoor, -10, 50))
            evidence = self.adapter.evidence(now, self.started)
            journal = self.state.get("journal")
            if journal and journal.get("status") != "prepared" and not self.storage_failed:
                timer = evidence.observed_timer
                command_time = stamp(journal.get("command_at"))
                target, current = self._target_for(evidence.zone_state, journal["target_c"])
                expires_by = None
                if command_time and type(journal.get("requested_minutes")) is int:
                    expires_by = command_time + timedelta(minutes=journal["requested_minutes"], seconds=60)
                ready = stamp(journal.get("ready_at"))
                if (
                    journal["status"] in ("submitted", "uncertain")
                    and command_time and timer and evidence.zone_mode
                    and evidence.zone_mode.last_updated >= command_time
                    and evidence.zone_mode.state != "schedule"
                    and target is not None and abs(current - target) <= 0.05 and now < timer
                ):
                    if expires_by and ready and timer <= min(expires_by, ready + timedelta(seconds=30)):
                        journal["status"] = "timer_observed"
                        journal["observed_expiry"] = timer.isoformat()
                    else:
                        journal["status"] = "late_timer_observed"
                        journal["late_expiry"] = timer.isoformat()
                    changed = True
                elif journal["status"] == "submitted" and expires_by and now >= expires_by:
                    journal["status"] = "uncertain"
                    changed = True
                expiry = stamp(journal.get("observed_expiry"))
                if (
                    expiry and now >= expiry and not evidence.held
                    and evidence.zone_mode.last_updated >= expiry
                ):
                    self.state["journal"] = journal = None
                    changed = True
            candidates = []
            manuals = []
            for key, record in list(self.records.items()):
                ready = record["ready_at"]
                if ready < now - timedelta(days=1):
                    del self.records[key]
                    changed = True
                    continue
                if record["status"] != "waiting":
                    continue
                if ready <= now:
                    record["status"] = "expired"
                    changed = True
                    continue
                if not indoor_valid:
                    record.pop("proposed_start_at", None)
                    continue
                target = record["target_temperature"]
                lead, estimate_source = self.coordinator.estimate_minutes(target, current_temp=indoor)
                record.update(
                    proposed_start_at=ready - timedelta(minutes=lead),
                    proposed_lead_minutes=lead, execution_lead_minutes=min(15, lead),
                    estimate_source=estimate_source, dry_run=self.option(CONF_DRY_RUN, False),
                )
                if not (window := self._window(record, now, evidence, indoor)):
                    continue
                start, expiry, _ = window
                manual = record["schedule_source"] == "manual"
                if manual:
                    manuals.append((start, expiry))
                if start <= now and now + timedelta(seconds=90) <= expiry:
                    candidates.append((not manual, ready, key))
            if changed and not self.storage_failed:
                await self.save()
            reason = self._reason(evidence, indoor_valid, journal, now)
            if (
                dispatch and candidates and not journal and self._allowed(evidence, now)
                and (self.dispatch_task is None or self.dispatch_task.done())
            ):
                key = select_opportunity(candidates, manuals, now)
                if key is None:
                    reason = "manual_conflict"
                else:
                    self.dispatch_task = self.hass.async_create_task(self._dispatch(key, self.revision))
                    reason = "preparing_timer"
            self._publish(reason, journal, sensor)

    def _clock_behind(self, now):
        high_water = stamp(self.state.get("wall_high_water"))
        return high_water is not None and now + timedelta(seconds=30) < high_water

    def _reason(self, evidence, indoor_valid, journal, now):
        if self.storage_failed:
            return "storage_unavailable"
        if self.state.get("paused"):
            return "paused"
        if self.option(CONF_DRY_RUN, False):
            return "dry_run"
        if not self._active():
            return "observation"
        if journal:
            return journal["status"]
        if self.state.get("legacy_unverified"):
            return "legacy_override_unverified"
        if self._clock_behind(now):
            return "clock_behind"
        if not self._signal("operator_gate_entity", "off", now):
            return "vacation_blocked"
        if not evidence.home or not self._signal("home_permission_entity", "on", now):
            return "home_unconfirmed"
        if not evidence.route_ready or not evidence.supported:
            return "unsupported_hijack_route"
        if not evidence.quota:
            return "quota_unavailable"
        if evidence.held:
            return "zone_not_on_schedule"
        return "waiting" if indoor_valid else "temperature_unavailable"

    def _publish(self, reason, journal, sensor):
        data = self.coordinator.data or {}
        diagnostics = {
            "control_reason": reason, "control_paused": self.state.get("paused", False),
            "operator_gate_state": self.permission(),
            "temperature_observed_at": sensor.last_reported.isoformat() if sensor else None,
            "timer_observed_expiry": (journal.get("observed_expiry") or journal.get("late_expiry")) if journal else None,
            "timer_requested_at": journal.get("command_at") if journal else None,
            "timer_requested_minutes": journal.get("requested_minutes") if journal else None,
        }
        self.coordinator.async_set_updated_data({**data, **diagnostics})

    def _preflight(self, record, revision):
        now = dt_util.utcnow()
        evidence = self.adapter.evidence(now, self.started)
        sensor = reported(self.hass.states.get(self.coordinator.temperature_sensor), now, 10, self.started)
        indoor = temperature_state_to_c(sensor)
        if revision != self.revision or not self._allowed(evidence, now) or not number(indoor, -10, 50):
            return None
        window = self._window(record, now, evidence, indoor)
        if not window:
            return None
        start, expiry, target = window
        duration = timer_minutes(now, expiry)
        if now < start or duration < 1:
            return None
        return now, duration, target

    async def _dispatch(self, key, revision):
        async with self.lock:
            record = self.records.get(key)
            if self.state.get("journal") or not record or record["status"] != "waiting":
                return
            preflight = self._preflight(record, revision)
            if not preflight:
                return
            now, duration, target = preflight
            journal = {
                "request_id": str(uuid4()), "schedule_id": key,
                "status": "prepared", "command_at": now.isoformat(),
                "target_c": target, "requested_minutes": duration,
                "ready_at": record["ready_at"].isoformat(),
            }
            record["status"] = "sent"
            self.state["journal"] = journal
            await self.save()
            preflight = self._preflight(record, revision)
            if not preflight or preflight[2] != target:
                self.state["journal"] = None
                record["status"] = "skipped"
                await self.save()
                return
            command_time, duration, target = preflight
        try:
            async with asyncio.timeout(15):
                await self.adapter.timed_heat(target, duration)
        except Exception:
            outcome = "uncertain"
        else:
            outcome = "submitted"
        async with self.lock:
            journal["status"] = outcome
            journal["command_at"] = command_time.isoformat()
            journal["requested_minutes"] = duration
            await self.save()
            self._publish(outcome, journal, None)

    async def acknowledge(self):
        async with self.lock:
            self._require_storage()
            if not self.state.get("paused"):
                raise HomeAssistantError("Pause Early Start before acknowledging a pending command")
            if self.dispatch_task and not self.dispatch_task.done():
                raise HomeAssistantError("Wait until the current Home Assistant service call returns")
            evidence = self.adapter.evidence(dt_util.utcnow(), self.started)
            if evidence.held:
                raise HomeAssistantError("Confirm the room is back on its tado schedule first")
            self.state["journal"] = None
            self.state["legacy_unverified"] = False
            await self.save()

    def observe_training(self, collector):
        now = dt_util.utcnow()
        data = self.coordinator.data or {}
        sensor = self.hass.states.get(self.coordinator.temperature_sensor)
        climate = self.hass.states.get(self.coordinator.climate_entity)
        at = getattr(sensor, "last_reported", None)
        if (
            not fresh(at, now, 10) or at < self.started
            or sensor.attributes.get("restored")
            or not climate or not fresh(getattr(climate, "last_reported", None), now, 10)
            or climate.state not in ("auto", "heat")
            or climate.attributes.get("hvac_action") != "heating"
            or data.get("auxiliary_learning_blocked")
            or (self.option("operator_gate_entity") and self.permission() != "off")
        ):
            collector.reset()
            return None, None
        evidence = self.adapter.evidence(now, self.started)
        if evidence.supported and not evidence.home:
            collector.reset()
            return None, None
        journal = self.state.get("journal")
        scope = "schedule"
        target = data.get("target_temperature")
        if journal:
            expiry = stamp(journal.get("observed_expiry"))
            ready = stamp(journal.get("ready_at"))
            if (
                journal["status"] != "timer_observed" or not expiry or not ready or at > min(ready, expiry)
                or not evidence.observed_timer or abs((expiry - evidence.observed_timer).total_seconds()) > 60
                or not number(target, journal["target_c"] - 0.05, journal["target_c"] + 0.05)
            ):
                collector.reset()
                return None, None
            scope = journal["request_id"]
        elif climate.state != "auto" or (evidence.supported and evidence.held):
            collector.reset()
            return None, None
        if scope != self.training_scope:
            collector.reset()
            self.training_scope = scope
        return collector.observe(
            at, data.get("current_temperature"), target,
            data.get("outdoor_temperature"), True,
        )

    async def close(self):
        self.closed = True
        self.revision += 1
        if self.dispatch_task:
            await asyncio.gather(self.dispatch_task, return_exceptions=True)
