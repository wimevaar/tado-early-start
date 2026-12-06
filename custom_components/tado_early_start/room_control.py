"""Durable, fail-closed scheduling and dispatch for one room."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from uuid import uuid4

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import CONF_DRY_RUN, CONF_MAX_LEAD_MINUTES, DEFAULT_MAX_LEAD_MINUTES
from .hijack_adapter import HijackAdapter, fresh, number, stamp, zone_clear
from .room_runtime import RoomSnapshot, evaluate_room

_LOGGER = logging.getLogger(__name__)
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
    for old_id, original in raw.items():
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
        key = old_id if source == "calendar" else f"manual:{ready.isoformat()}"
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
        self.adapter = HijackAdapter(hass, coordinator.climate_entity)
        self.closed = False
        self.storage_failed = False
        self.dispatch = None
        self.started = dt_util.utcnow()
        self.native_plan = []
        self.native_stamp = None
        self.native_rises = set()
        self.calendar_valid = False

    def option(self, key, default=None):
        return self.entry.options.get(key, self.entry.data.get(key, default))

    async def save(self):
        payload = {
            **self.state,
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
        async with self.lock:
            count = 0
            for record in self.records.values():
                if record["status"] == "waiting":
                    record["status"] = "cancelled"
                    count += 1
            try:
                if count:
                    await self.save()
            finally:
                task = self.revoke()
        if task:
            await task
        return count

    async def pause(self, value):
        async with self.lock:
            self.state["paused"] = value
            try:
                await self.save()
            finally:
                task = self.revoke() if value else None
        if task:
            await task

    def revoke(self):
        if self.dispatch and not self.dispatch.done():
            request_id = self.state["journal"]["request_id"]
            return self.hass.async_create_task(self._revoke(request_id))
        return None

    async def _revoke(self, request_id):
        try:
            async with asyncio.timeout(5):
                await self.adapter.call("early_start_revoke", request_id=request_id)
        except Exception:
            _LOGGER.warning("Unable to confirm revocation of an Early Start request")

    def publish(self, reason):
        data = self.coordinator.data or {}
        journal = self.state.get("journal") or {}
        fields = {
            "control_reason": reason, "control_paused": self.state.get("paused", False),
            "timer_expires_at": journal.get("expires_at"), "write_state": journal.get("status"),
        }
        if any(data.get(k) != v for k, v in fields.items()):
            self.coordinator.async_set_updated_data({**data, **fields})

    async def evaluate(self, *, dispatch=True):
        if self.closed:
            return
        try:
            async with asyncio.timeout(5):
                status = await self.adapter.status()
        except TimeoutError:
            status = None
        async with self.lock:
            if self.closed:
                return
            await self._evaluate(status, dispatch)

    async def _evaluate(self, status, dispatch):
        now = dt_util.utcnow()
        changed = False
        active = self.option("active_control", False)
        data = self.coordinator.data or {}
        samples = self.hass.states.get(self.coordinator.temperature_sensor)
        sample_stamp = getattr(samples, "last_reported", None)
        indoor = data.get("current_temperature")
        indoor_valid = fresh(sample_stamp, now, 10) and sample_stamp >= self.started
        if samples and (samples.attributes.get("restored") or samples.state in ("unknown", "unavailable")):
            indoor_valid = False
        gate = self.option("operator_gate_entity")
        permission = self.hass.states.get(gate) if gate else None
        gate_open = bool(permission and permission.state == "off")
        zone_time = stamp(status["observed_at"].get("zone")) if status else None
        presence_time = stamp(status["observed_at"].get("presence")) if status else None
        journal = self.state.get("journal")
        if journal:
            expires = stamp(journal.get("expires_at"))
            if (
                expires and now >= expires and zone_clear(status)
                and fresh(zone_time, now, 10) and zone_time > expires
                and not (self.dispatch and not self.dispatch.done())
            ):
                self.state["journal"] = journal = None
                changed = True
        if self.state.get("legacy_unverified") and zone_clear(status) and fresh(zone_time, now, 10) and zone_time > self.started:
            self.state["legacy_unverified"] = False
            changed = True
        base = "F1_OBSERVATION"
        plan_valid = (
            fresh(self.native_stamp, now, 1440)
            and status is not None
            and stamp(status.get("plan_updated_at")) == self.native_stamp
            and type(status.get("plan_revision")) is int
        )
        candidates = []
        windows = []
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
            target = record["target_temperature"]
            lead, estimate_source = (
                self.coordinator.estimate_minutes(target, current_temp=indoor)
                if number(indoor, -10, 50) else (0, "temperature_unavailable")
            )
            limit = self.option(CONF_MAX_LEAD_MINUTES, DEFAULT_MAX_LEAD_MINUTES)
            record["proposed_start_at"] = ready - timedelta(minutes=min(lead, limit))
            record["proposed_lead_minutes"] = min(lead, limit)
            record["estimate_source"] = estimate_source
            record["dry_run"] = self.option(CONF_DRY_RUN, False)
            window_start = ready - timedelta(minutes=min(lead, limit, 15))
            is_manual = record["schedule_source"] == "manual"
            windows.append((window_start, ready, is_manual))

            bound = self.option("confirmed_binding")
            matches = bool(status and bound == [status["config_entry_id"], str(status["zone_id"])])
            duplicate = sum(
                room["coordinator"].climate_entity == self.coordinator.climate_entity
                for room in self.hass.data["tado_early_start"]["entries"].values()
            ) > 1
            target_min = status.get("target_min_c") if status else None
            target_max = status.get("target_max_c") if status else None
            target_step = status.get("target_step_c") if status else None
            valid_target = (
                number(target_min, 0, 40) and number(target_max, target_min, 40)
                and number(target_step, 0.01, 5) and number(target, target_min, target_max)
            )
            if valid_target:
                units = (target - target_min) / target_step
                target = round(target_min + (int(units) + (units % 1 > 0.500000001)) * target_step, 6)
                valid_target = number(target, target_min, target_max)
            calendar_evidence = plan_valid and self.calendar_valid and (
                record["ready_at"], record["target_temperature"]
            ) in self.native_rises
            expiry = min(
                (block.start for block in self.native_plan if now < block.start < ready),
                default=ready,
            ) if is_manual and plan_valid else ready
            f = evaluate_room(
                RoomSnapshot(
                    now, ready, target, indoor,
                    status.get("scheduled_target_c") if status and number(status.get("scheduled_target_c"), 0, 40) else None,
                    status["effective_presence"] if status and fresh(presence_time, now, 15) and "effective_presence" in status else None,
                    "SCHEDULE" if zone_clear(status) and not journal and not self.state.get("legacy_unverified") else None,
                    gate_open, 1 if status and active and matches else None,
                    zone_unique=not duplicate, paused=self.state.get("paused", False),
                    dry_run=self.option(CONF_DRY_RUN, False),
                    evidence_valid=bool(
                        (is_manual or calendar_evidence) and valid_target and indoor_valid and fresh(zone_time, now, 10)
                        and number(status.get("scheduled_target_c"), 0, 40)
                        and number(status.get("effective_target_c"), 0, 40)
                        and not self.storage_failed
                    ),
                    provider_supported=bool(status and status.get("direct_cloud_route") is True
                                            and status["budget"].get("status") == "available"),
                ), lead, limit,
            )
            record["control_reason"] = f.code
            if f.eligible and now >= window_start:
                candidates.append((not is_manual, ready, key, target, expiry))
            base = f.code
        if changed and not self.storage_failed:
            await self.save()
        self.publish("F3_PENDING_CONFIRMATION" if journal else base)
        if not dispatch or not candidates or self.storage_failed:
            return
        candidates.sort()
        calendar, ready, key, target, expiry = candidates[0]
        if calendar and any(manual and start < ready and end > now for start, end, manual in windows):
            self.publish("F7_MANUAL_RESERVED")
            return
        send_before = min(expiry - timedelta(seconds=60), now + timedelta(seconds=15))
        if send_before <= now:
            return
        request_id = str(uuid4())
        self.state["journal"] = {
            "request_id": request_id, "status": "prepared", "expires_at": expiry.isoformat(),
            "send_before": send_before.isoformat(), "schedule_id": key,
        }
        self.records[key]["status"] = "sent"
        await self.save()
        self.dispatch = self.hass.async_create_task(self._dispatch(
            request_id, target, send_before, expiry, status, gate,
            status["plan_revision"] if plan_valid else None,
        ))

    async def _dispatch(self, request_id, target, send_before, expiry, status, gate, plan_revision):
        result = "uncertain"
        try:
            if self.closed or self.state.get("paused") or dt_util.utcnow() >= send_before:
                result = "rejected"
            else:
                async with asyncio.timeout(15):
                    reply = await self.adapter.call(
                        "early_start_timed_heat", request_id=request_id, temperature_c=target,
                        send_before_utc=send_before.isoformat(), expires_at_utc=expiry.isoformat(),
                        expected_zone_revision=status["zone_revision"],
                        expected_presence_revision=status["presence_revision"], operator_gate_entity=gate,
                        **({"expected_plan_revision": plan_revision} if plan_revision is not None else {}),
                    )
                if isinstance(reply, dict) and reply.get("status") in ("accepted", "rejected"):
                    result = reply["status"]
        except Exception:
            await self._revoke(request_id)
        async with self.lock:
            self.state["journal"]["status"] = result
            if result == "rejected":
                self.state["journal"] = None
            await self.save()
            self.publish(f"F8_{result.upper()}")

    async def close(self):
        self.closed = True
        if task := self.revoke():
            await task
        if self.dispatch:
            await asyncio.gather(self.dispatch, return_exceptions=True)
