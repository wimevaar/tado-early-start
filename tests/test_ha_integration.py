"""Exercise the room controller with Home Assistant's state machine and services."""

import asyncio
from datetime import timedelta
import importlib.util
import inspect
from hashlib import sha256
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

HA_AVAILABLE = importlib.util.find_spec("homeassistant") is not None
if HA_AVAILABLE:
    from homeassistant.core import HomeAssistant
    from homeassistant.const import UnitOfTemperature
    from homeassistant.util import dt as dt_util
    from custom_components.tado_early_start import async_setup, async_setup_entry, async_unload_entry
    from custom_components.tado_early_start.calendar_budget import RefreshBudget
    from custom_components.tado_early_start.calendar_schedule import native_plan_diagnostic
    from custom_components.tado_early_start.config_flow import TadoEarlyStartConfigFlow
    from custom_components.tado_early_start.coordinator import EarlyStartCoordinator
    from custom_components.tado_early_start.history_training import run_import
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.storage import Store
    from custom_components.tado_early_start.room_control import Room, load_records


class Registry:
    """Minimal registry records matching Hijack 5.14's shipped entity formats."""

    def __init__(self):
        self.by_id = {}

    def add(self, entity_id, uid):
        record = SimpleNamespace(
            id=f"ha_{uid}", config_entry_id="home", unique_id=uid, disabled_by=None,
            platform="tado_hijack", entity_id=entity_id, domain=entity_id.split(".")[0], device_id=None,
        )
        self.by_id[entity_id] = record
        return record

    def async_get(self, entity_id):
        return self.by_id.get(entity_id)

    def async_get_entity_id(self, domain, platform, unique_id):
        return next((row.entity_id for row in self.by_id.values()
                     if (row.domain, row.platform, row.unique_id) == (domain, platform, unique_id)), None)


class MemoryStore:
    def __init__(self):
        self.records = []
        self.pending = None
        self.resume = None

    async def async_load(self):
        return self.records[-1] if self.records else None

    async def async_save(self, payload):
        if self.pending is not None:
            self.pending.set()
            await self.resume.wait()
        self.records.append(payload)


@unittest.skipUnless(HA_AVAILABLE, "Home Assistant is available in the HA CI job")
class TestRoomIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.hass.config_entries = SimpleNamespace(
            async_entries=lambda domain: [SimpleNamespace(entry_id="home", disabled_by=None)],
        )
        self.registry = Registry()
        patcher = patch("custom_components.tado_early_start.hijack_adapter.er.async_get", return_value=self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("custom_components.tado_early_start.hijack_adapter.er.async_entries_for_config_entry",
                        side_effect=lambda *args: list(self.registry.by_id.values()))
        patcher.start()
        self.addCleanup(patcher.stop)
        climate = self.registry.add("climate.kitchen", "home_climate_heating_1")
        self.coordinator = SimpleNamespace(
            climate_entity=climate.entity_id, temperature_sensor="sensor.indoor",
            data={"current_temperature": 18}, estimate_minutes=lambda *args, **kw: (30, "fallback")
        )
        self.coordinator.async_set_updated_data = lambda data: setattr(self.coordinator, "data", data)
        self.entry = SimpleNamespace(options={
            "active_control": True, "confirmed_climate_id": climate.id,
            "operator_gate_entity": "input_boolean.heating_permission",
        }, data={})
        self.store = MemoryStore()
        self.room = Room(self.hass, self.entry, self.coordinator, self.store, {}, {})
        self.addAsyncCleanup(self.room.close)
        await async_setup(self.hass, {})
        self.hass.data["tado_early_start"]["entries"]["kitchen"] = {
            "room": self.room, "coordinator": self.coordinator,
        }
        self.calls = []

        async def handler(call):
            self.calls.append(dict(call.data))

        self.hass.services.async_register("tado_hijack", "set_mode", handler)
        for domain, key, value in (
            ("binary_sensor", "presence_state", "on"), ("select", "presence_mode", "AUTO"),
            ("binary_sensor", "full_cloud_mode", "on"), ("binary_sensor", "proxy_local_entities", "off"),
            ("switch", "polling_active", "on"), ("sensor", "proxy_url", "unknown"),
            ("sensor", "api_status", "connected"), ("sensor", "api_remaining", "100"),
            ("sensor", "api_limit", "1000"), ("sensor", "quota_safety_reserve", "2"),
        ):
            entity_id = f"{domain}.{key}"
            self.registry.add(entity_id, f"home_{key}")
            self.hass.states.async_set(entity_id, value)
        self.registry.add("sensor.zone_mode", "home_mode_1")
        self.hass.states.async_set("sensor.zone_mode", "schedule")
        self.hass.states.async_set("sensor.indoor", "18", {"unit_of_measurement": "°C"})
        unit = self.hass.config.units.temperature_unit
        from homeassistant.util.unit_conversion import TemperatureConverter

        native = lambda value: TemperatureConverter.convert(value, UnitOfTemperature.CELSIUS, unit)
        self.hass.states.async_set("climate.kitchen", "auto", {
            "min_temp": native(5), "max_temp": native(25),
            "target_temp_step": native(20.5)-native(20), "temperature": native(18),
        })
        self.hass.states.async_set("input_boolean.heating_permission", "on")
        self.hass.states.async_set("input_boolean.home_permission", "on")
        self.target = dt_util.utcnow() + timedelta(minutes=5)

    async def _schedule(self, target=21):
        await self.hass.services.async_call(
            "tado_early_start", "schedule",
            {"ready_at": self.target.isoformat(), "target_temperature": target, "climate_entity": "climate.kitchen"},
            blocking=True,
        )

    async def test_real_service_path_uses_one_timer_and_no_retry(self):
        await self._schedule("21")
        await asyncio.gather(self.room.evaluate(), self.room.evaluate())
        await self.room.dispatch_task
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], {
            "entity_id": "climate.kitchen", "temperature": 21.0, "hvac_mode": "heat",
            "duration": 4, "overlay": "manual", "refresh_after": False,
        })
        self.assertIn("warming_until", self.store.records[-1])
        await self.room.evaluate()
        self.assertEqual(len(self.calls), 1)

    async def test_away_or_disabled_heating_permission_and_manual_override_veto(self):
        await self._schedule()
        for entity, state, reset in (
            ("input_boolean.heating_permission", "off", "on"),
            ("select.presence_mode", "AWAY", "AUTO"),
            ("sensor.zone_mode", "manual", "schedule"),
            ("sensor.api_status", "throttled", "connected"),
        ):
            self.hass.states.async_set(entity, state)
            await self.room.evaluate()
            self.assertIsNone(self.room.dispatch_task)
            self.hass.states.async_set(entity, reset)
        self.assertFalse(self.calls)

    async def test_pause_between_durable_prepare_and_service_dispatch(self):
        await self._schedule()
        self.store.pending = asyncio.Event()
        self.store.resume = asyncio.Event()
        await self.room.evaluate()
        await self.store.pending.wait()
        pause_task = asyncio.create_task(self.room.pause(True))
        await asyncio.sleep(0)
        self.store.resume.set()
        await asyncio.gather(self.room.dispatch_task, pause_task)
        self.assertFalse(self.calls)
        self.assertTrue(self.room.state["paused"])

    async def test_long_model_lead_drives_timer(self):
        self.target = dt_util.utcnow() + timedelta(minutes=27)
        await self._schedule()
        await self.room.evaluate()
        await self.room.dispatch_task
        self.assertEqual(self.calls[0]["duration"], 26)

    async def test_tado_leads_and_fallback_is_optional(self):
        self.entry.options["presence_entity"] = "input_boolean.home_permission"
        self.hass.states.async_set("input_boolean.home_permission", "off")
        await self._schedule()
        await self.room.evaluate()
        await self.room.dispatch_task
        self.assertEqual(len(self.calls), 1)
        self.hass.states.async_set("binary_sensor.presence_state", "unavailable")
        await self.room.evaluate(dispatch=False)
        self.assertEqual(self.calls[-1]["hvac_mode"], "auto")

    async def test_unconfirmed_submission_blocks_new_opportunities_after_restart(self):
        await self._schedule()
        await self.room.evaluate()
        await self.room.dispatch_task
        durable = self.store.records[-1]
        records, _ = load_records(durable["records"], dt_util.utcnow(), "climate.kitchen")
        restored = Room(self.hass, self.entry, self.coordinator, self.store, durable, records)
        self.addAsyncCleanup(restored.close)
        self.hass.data["tado_early_start"]["entries"]["kitchen"]["room"] = restored
        sensor = self.hass.states.get("sensor.indoor")
        self.hass.states.async_set(sensor.entity_id, sensor.state, sensor.attributes)
        await restored.schedule(self.target + timedelta(minutes=1), 22)
        await restored.evaluate()
        self.assertIsNone(restored.dispatch_task)
        self.assertEqual(len(self.calls), 1)

    async def test_plan_refresh_is_durable_and_not_confirmed_by_button_return(self):
        option = self.entry.options
        option["enable_plan_refresh"] = False
        self.registry.add("button.plan", "home_refresh_zone_plan_1")
        self.hass.states.async_set("button.plan", "unknown")
        presses = AsyncMock()
        async def press(call):
            await presses(call.data["entity_id"])
        self.hass.services.async_register("button", "press", press)
        budget = RefreshBudget(self.hass)
        budget.store = MemoryStore()
        self.assertEqual(await budget.refresh(self.room, None, force=False), "cache_only")
        self.assertEqual(presses.await_count, 0)
        first = await budget.refresh(self.room, None, force=True)
        self.assertEqual(first, "refresh_requested")
        restarted = RefreshBudget(self.hass)
        restarted.store = budget.store
        self.assertEqual(await restarted.refresh(self.room, None, force=True), "refresh_cooldown")
        self.assertEqual(presses.await_count, 1)
        self.assertEqual(len(budget.store.records[-1]["home"]), 1)

    async def test_integration_setup_and_unload_use_new_runtime_store(self):
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        self.assertEqual(TadoEarlyStartConfigFlow.VERSION, 1)
        listeners = []
        entry = SimpleNamespace(
            entry_id="setup_smoke", title="Kitchen", pref_disable_polling=False,
            options={"history_training_enabled": False},
            data={"climate_entity": "climate.kitchen", "temperature_sensor": "sensor.indoor"},
            async_on_unload=listeners.append, add_update_listener=lambda _: lambda: None,
        )
        self.assertTrue(await async_setup_entry(self.hass, entry))
        room = self.hass.data["tado_early_start"]["entries"][entry.entry_id]["room"]
        self.assertFalse(room.option("active_control", False))
        coordinator = room.coordinator
        coordinator.set_training_dataset({"comfort_cycles": [
            {"source": "recorder", "ended_at": dt_util.utcnow().isoformat(),
             "gap_c": .8, "minutes": duration}
            for duration in (50, 60, 90, 120)
        ]})
        self.assertEqual(coordinator.estimate_minutes(18, current_temp=17), (12, "fallback"))
        coordinator.comfort_trial_enabled = True
        self.assertEqual(coordinator.estimate_minutes(18, current_temp=17), (60, "comfort_history"))
        self.assertEqual(
            coordinator.estimate_minutes(18, current_temp=17, apply_max_lead=False),
            (102, "comfort_history"),
        )
        self.assertEqual(coordinator.estimate_minutes(18, current_temp=14), (48, "fallback"))
        self.assertEqual(coordinator.estimate_minutes(18, current_temp=17.8), (0, "already_at_temperature"))
        self.assertTrue(await async_unload_entry(self.hass, entry))
        for unsubscribe in listeners:
            result = unsubscribe()
            if inspect.isawaitable(result):
                await result

    async def test_setup_detects_away_event_and_ignores_old_model_store(self):
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        listeners = []
        entry = SimpleNamespace(
            entry_id="setup_away", title="Kitchen", pref_disable_polling=False,
            options={**self.entry.options, "history_training_enabled": False},
            data={"climate_entity": "climate.kitchen", "temperature_sensor": "sensor.indoor"},
            async_on_unload=listeners.append, add_update_listener=lambda _: lambda: None,
        )
        old = Store(self.hass, 1, "tado_early_start_setup_away_model_v2")
        fingerprint = sha256(json.dumps([
            self.registry.async_get("climate.kitchen").id, "sensor.indoor", None, None, None, "input_boolean.heating_permission",
        ]).encode()).hexdigest()[:24]
        await old.async_save({"datasets": {fingerprint: {"samples": [{
            "gap_c": 2, "outdoor_c": None, "minutes": 35, "source": "live",
            "ended_at": dt_util.utcnow().isoformat(),
        }]}}})
        self.assertTrue(await async_setup_entry(self.hass, entry))
        room = self.hass.data["tado_early_start"]["entries"][entry.entry_id]["room"]
        try:
            self.assertEqual(room.coordinator.model.sample_count, 0)
            room.state["warming_until"] = (dt_util.utcnow() + timedelta(minutes=8)).isoformat()
            self.hass.states.async_set("binary_sensor.presence_state", "off")
            await self.hass.async_block_till_done()
            self.assertEqual([call["hvac_mode"] for call in self.calls], ["auto"])
        finally:
            await async_unload_entry(self.hass, entry)
            for unsubscribe in listeners:
                result = unsubscribe()
                if inspect.isawaitable(result):
                    await result

    async def test_away_resumes_once_without_target_or_duration(self):
        await self._schedule()
        await self.room.evaluate()
        await self.room.dispatch_task
        self.hass.states.async_set("binary_sensor.presence_state", "off")
        await self.room.evaluate(dispatch=False)
        await self.room.evaluate(dispatch=False)
        self.assertEqual(self.calls[1:], [{
            "entity_id": "climate.kitchen", "hvac_mode": "auto",
            "overlay": "manual", "refresh_after": False,
        }])
        self.assertNotIn("warming_until", self.room.state)

    async def test_away_can_leave_timer_running(self):
        self.entry.options["away_action"] = "let_timer_finish"
        await self._schedule()
        await self.room.evaluate()
        await self.room.dispatch_task
        self.hass.states.async_set("select.presence_mode", "AWAY")
        await self.room.evaluate(dispatch=False)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("warming_until", self.room.state)

    async def test_other_hijack_home_and_registry_alias_block_dispatch(self):
        await self._schedule()
        home = SimpleNamespace(entry_id="home", disabled_by=None)
        other = SimpleNamespace(entry_id="other", disabled_by=None)
        self.hass.config_entries.async_entries = lambda domain: [home, other]
        await self.room.evaluate()
        self.assertIsNone(self.room.dispatch_task)
        self.hass.config_entries.async_entries = lambda domain: [home]
        self.registry.add("climate.kitchen_2", "home_climate_heating_2")
        await self.room.evaluate()
        self.assertIsNone(self.room.dispatch_task)
        self.assertFalse(self.calls)

    async def test_clock_rollback_and_stale_zone_reports_block_dispatch(self):
        await self._schedule()
        now = dt_util.utcnow()
        self.room.state["wall_high_water"] = (now + timedelta(minutes=5)).isoformat()
        await self.room.evaluate()
        self.assertIsNone(self.room.dispatch_task)
        self.assertEqual(self.coordinator.data["control_reason"], "clock_behind")
        self.room.state.pop("wall_high_water")
        self.hass.states.async_set(
            "sensor.zone_mode", "schedule", force_update=True,
            timestamp=(now - timedelta(minutes=12)).timestamp()
        )
        await self.room.evaluate()
        self.assertIsNone(self.room.dispatch_task)
        self.assertEqual(self.coordinator.data["control_reason"], "zone_not_on_schedule")

    async def test_legacy_calendar_cancellation_keeps_canonical_occurrence(self):
        from datetime import timezone

        local = self.target.astimezone(timezone(timedelta(hours=1)))
        records, _ = load_records(
            {"calendar:legacy": {
                "status": "cancelled", "target_temperature": 21,
                "ready_at": local.isoformat(), "schedule_source": "calendar",
                "calendar_entity": "calendar.week_plan",
            }},
            dt_util.utcnow(), "climate.kitchen", legacy_store=True,
        )
        self.assertEqual(list(records), [f"calendar:calendar.week_plan:{self.target.isoformat()}"])
        self.assertEqual(next(iter(records.values()))["status"], "cancelled")

    async def test_hijack_error_does_not_retry_later(self):
        async def unavailable(call):
            self.calls.append(dict(call.data))
            raise HomeAssistantError("Hijack temporarily offline")
        self.hass.services.async_register("tado_hijack", "set_mode", unavailable)
        await self._schedule()
        await self.room.evaluate()
        await self.room.dispatch_task
        self.assertEqual(self.coordinator.data["control_reason"], "timer_request_failed")
        await self.room.schedule(self.target + timedelta(minutes=1), 22)
        await self.room.evaluate()
        self.assertEqual(len(self.calls), 1)

    async def test_recorder_publish_is_atomic_and_failed_import_keeps_previous_model(self):
        self.hass.config.components.add("recorder")
        indoor = self.coordinator.temperature_sensor
        climate = self.coordinator.climate_entity
        entry = SimpleNamespace(
            entry_id="recorder_test", pref_disable_polling=False, options={},
            async_on_unload=self.addAsyncCleanup,
            data={"climate_entity": climate, "temperature_sensor": indoor},
        )
        coordinator = EarlyStartCoordinator(self.hass, entry)
        self.room.coordinator = coordinator
        beginning = dt_util.utcnow() - timedelta(minutes=45)
        previous = beginning - timedelta(minutes=5)
        events = {
            indoor: [SimpleNamespace(
                entity_id=indoor, last_updated=previous, state="18",
                attributes={"unit_of_measurement": "°C"},
            )],
            climate: [SimpleNamespace(
                entity_id=climate, last_updated=previous, state="auto",
                attributes={"hvac_action": "idle", "temperature": 17, "temperature_unit": "°C"},
            )],
        }
        for minutes in range(0, 25, 5):
            at = beginning + timedelta(minutes=minutes)
            events[climate].append(SimpleNamespace(
                entity_id=climate, last_updated=at, state="heat",
                attributes={"hvac_action": "heating", "temperature": 20, "temperature_unit": "°C"},
            ))
            events[indoor].append(SimpleNamespace(
                entity_id=indoor, last_updated=at, state=str(18 + minutes / 10),
                attributes={"unit_of_measurement": "°C"},
            ))
        events[climate].append(SimpleNamespace(
            entity_id=climate, last_updated=beginning + timedelta(minutes=21), state="heat",
            attributes={"hvac_action": "idle", "temperature": 20, "temperature_unit": "°C"},
        ))
        store = MemoryStore()
        data = {
            "room": self.room, "fingerprint": "test", "indoor_binding": indoor,
            "model_store": store, "model_data": {}, "model_store_lock": asyncio.Lock(),
        }

        def published_after_save():
            self.assertEqual(len(store.records), 1)
            self.assertIs(data["model_data"], store.records[0])

        execute = AsyncMock(side_effect=[[], events, [], RuntimeError("Recorder stopped")])
        with (
            patch("custom_components.tado_early_start.history_training.get_instance",
                  return_value=SimpleNamespace(async_add_executor_job=execute)),
            patch.object(coordinator, "publish_training_diagnostics",
                         side_effect=published_after_save) as publish,
        ):
            await run_import(self.hass, data, 1)
            publish.assert_called_once_with()
            committed = data["model_data"]
            dataset = committed["datasets"]["test"]
            self.assertEqual(dataset["samples"][0]["minutes"], 20)
            self.assertEqual(dataset["samples"][0]["source"], "recorder")
            self.assertEqual(dataset["samples"][0]["start_temperature_c"], 18)
            self.assertEqual(dataset["comfort_cycles"][0]["minutes"], 20)
            self.assertEqual(dataset["comfort_cycles"][0]["source"], "recorder")
            model = coordinator.model
            diagnostics = coordinator.training_diagnostics
            with self.assertLogs("custom_components.tado_early_start.history_training", level="ERROR"):
                await run_import(self.hass, data, 1)
            publish.assert_called_once_with()
        self.assertEqual(len(store.records), 1)
        self.assertIs(data["model_data"], committed)
        self.assertIs(coordinator.model, model)
        self.assertIs(coordinator.training_diagnostics, diagnostics)


@unittest.skipUnless(HA_AVAILABLE, "Home Assistant is available in the HA CI job")
class TestCalendarDiagnostics(unittest.TestCase):
    def test_stale_cache_and_current_parser_failure_are_distinct(self):
        now = dt_util.utcnow()

        stale, stale_message = native_plan_diagnostic(
            now - timedelta(days=2), now, None
        )
        parser_error, parser_message = native_plan_diagnostic(
            now, now, "Daily blocks must cover one day without overlaps"
        )

        self.assertEqual(stale, "stale")
        self.assertIn("older than 24 hours", stale_message)
        self.assertEqual(parser_error, "invalid_native_plan")
        self.assertIn("updated recently but could not be parsed", parser_message)
        self.assertIn("without overlaps", parser_message)
