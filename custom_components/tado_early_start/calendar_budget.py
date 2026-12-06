"""Shared durable budget for optional room-plan button presses."""

import asyncio
from datetime import timedelta

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_CALENDAR_REFRESH_BUTTON, CONF_CALENDAR_REFRESH_INTERVAL_MINUTES, CONF_DRY_RUN, DOMAIN
from .hijack_adapter import fresh, hijack_room_entities, stamp


class RefreshBudget:
    def __init__(self, hass):
        self.hass = hass
        self.store = Store(hass, 1, f"{DOMAIN}_plan_refresh_attempts")
        self.attempts = None
        self.lock = asyncio.Lock()
        self.pending = {}
        self.inflight = set()

    async def refresh(self, room, plan_state, *, force):
        now = dt_util.utcnow()
        button = room.option(CONF_CALENDAR_REFRESH_BUTTON)
        source = room.adapter.registry_entry
        # Automatic plan refresh is opt-in. An explicit Synchronize Calendar
        # action may still fetch a stale plan, subject to the same validated
        # Hijack route, quota, and durable cooldown checks below.
        if not source or (not force and not room.option("enable_plan_refresh", False)):
            return "cache_only"
        if room.closed or room.state.get("paused") or room.option(CONF_DRY_RUN, False):
            return "cache_only"
        if not button and force:
            buttons = hijack_room_entities(self.hass, source.entity_id, "button", "refresh_zone_plan")
            if len(buttons) == 1:
                button = buttons[0].entity_id
        if not button:
            return "cache_only"
        source_plan = stamp(plan_state.attributes.get("updated_at")) if plan_state else None
        source_key = (source.config_entry_id, button)
        async with self.lock:
            pending = self.pending.get(source_key)
            if pending:
                pressed, prior = pending
                if source_plan and (prior is None or source_plan > prior):
                    del self.pending[source_key]
                    return "refresh_confirmed"
                if now < pressed + timedelta(seconds=60):
                    return "refresh_requested"
                cooldown = timedelta(minutes=max(60, room.option(CONF_CALENDAR_REFRESH_INTERVAL_MINUTES, 60)))
                if now < pressed + cooldown:
                    return "refresh_unconfirmed"
                del self.pending[source_key]
            if not force and fresh(source_plan, now, 1440):
                return "cache_only"
            buttons = hijack_room_entities(self.hass, source.entity_id, "button", "refresh_zone_plan")
            if len(buttons) != 1 or buttons[0].entity_id != button:
                return "invalid_refresh_button"
            if not room.adapter.plan_budget(now, room.started):
                return "refresh_budget_unavailable"
            if source.config_entry_id in self.inflight or any(
                entry_id == source.config_entry_id and now < pressed + timedelta(seconds=60)
                for (entry_id, _), (pressed, _) in self.pending.items()
            ):
                return "refresh_in_progress"
            try:
                if self.attempts is None:
                    self.attempts = await self.store.async_load() or {}
                entry = self.attempts.get(source.config_entry_id, [])
                retained = [
                    row for row in entry
                    if (at := stamp(row.get("at"))) and now - at <= timedelta(hours=24)
                ]
                debounce = timedelta(minutes=max(60, room.option(CONF_CALENDAR_REFRESH_INTERVAL_MINUTES, 60)))
                if len(retained) >= 4 or any(
                    row["button"] == button and now - stamp(row["at"]) < debounce for row in retained
                ):
                    return "refresh_cooldown"
                updated = {
                    **self.attempts, source.config_entry_id: [
                        *retained, {"button": button, "at": now.isoformat()},
                    ],
                }
                await self.store.async_save(updated)
                self.attempts = updated
            except Exception:
                return "refresh_store_unavailable"
            if room.closed or room.state.get("paused") or not room.adapter.plan_budget(dt_util.utcnow(), room.started):
                return "cache_only"
            self.pending[source_key] = now, source_plan
            self.inflight.add(source.config_entry_id)
        try:
            async with asyncio.timeout(10):
                await self.hass.services.async_call(
                    "button", "press", {"entity_id": button}, blocking=True
                )
        except Exception:
            return "refresh_unconfirmed"
        finally:
            self.inflight.discard(source.config_entry_id)
        return "refresh_requested"
