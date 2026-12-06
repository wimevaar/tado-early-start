"""Estimated time until a room reaches its current tado target."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import EarlyStartCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    """Set up the room's predicted heating time sensor."""
    entry_data = hass.data[DOMAIN]["entries"][entry.entry_id]
    coordinator: EarlyStartCoordinator = entry_data["coordinator"]
    async_add_entities(
        [
            MinutesToTargetSensor(coordinator, entry),
            HistoryTrainingSensor(coordinator, entry),
            WarmupModelSensor(coordinator, entry),
            NextStartProposalSensor(coordinator, entry, entry_data["schedules"]),
            CalendarSyncSensor(coordinator, entry),
        ]
    )


class MinutesToTargetSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Publish the expected minutes to the configured tado target temperature."""

    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, coordinator: EarlyStartCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_minutes_to_target"
        self._attr_name = "Estimated heat-up time"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.get("minutes_to_target") if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict[str, float | str | None]:
        data = self.coordinator.data or {}
        return {
            "current_temperature": data.get("current_temperature"),
            "target_temperature": data.get("target_temperature"),
            "learned_heat_rate_c_per_minute": data.get("learned_rate"),
            "estimate_source": data.get("rate_source"),
            "outdoor_temperature": data.get("outdoor_temperature"),
            "regression_training_samples": data.get("training_samples", 0),
            "climate_entity": self.coordinator.climate_entity,
        }


class HistoryTrainingSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Show historical Recorder import state and progress."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, coordinator: EarlyStartCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_history_training"
        self._attr_name = "Historical training"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    @property
    def native_value(self) -> str:
        data = self.coordinator.data or {}
        return str(data.get("history_training_status", "not_started"))

    @property
    def extra_state_attributes(self) -> dict[str, int | str]:
        data = self.coordinator.data or {}
        return {
            "progress_percent": int(data.get("history_training_progress", 0)),
            "events_processed": int(data.get("history_events_processed", 0)),
            "events_total": int(data.get("history_events_total", 0)),
            "new_warmup_samples": int(data.get("history_new_samples", 0)),
            "new_heating_rate_samples": int(data.get("history_new_rate_samples", 0)),
            "message": str(data.get("history_message", "")),
        }


class WarmupModelSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Publish the trained equation and its in-sample fit quality."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_icon = "mdi:chart-bell-curve"

    def __init__(self, coordinator: EarlyStartCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_warmup_model"
        self._attr_name = "Warm-up model"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    def _model_details(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        details = self.coordinator.model.describe_model(
            data.get("outdoor_temperature"), self.coordinator.max_lead_minutes
        )
        if details["status"] != "ready" and self.coordinator.historical_rate is not None:
            minutes_per_degree = 1.0 / self.coordinator.historical_rate
            details.update(
                {
                    "status": "historical_rate_ready",
                    "model_type": "historical_heating_rate",
                    "equation": (
                        f"y = clamp(0, {self.coordinator.max_lead_minutes}, "
                        f"{minutes_per_degree:.3f} × ΔT)"
                    ),
                }
            )
        return details

    @property
    def native_value(self) -> str:
        return str(self._model_details()["equation"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        details = self._model_details()
        source = data.get("rate_source", "fallback")
        details["active_estimator"] = source
        details["learned_heat_rate_c_per_minute"] = data.get("learned_rate")
        details["historical_rate_sample_count"] = self.coordinator.historical_rate_sample_count
        details["historical_heat_rate_c_per_minute"] = self.coordinator.historical_rate
        if source in ("regression", "weather_regression") and details["status"] == "ready":
            details["active_estimator_equation"] = details["equation"]
        elif source in ("observed_heating_rate", "historical_heating_rate") and data.get(
            "learned_rate"
        ):
            minutes_per_degree = 1.0 / float(data["learned_rate"])
            details["active_estimator_equation"] = (
                f"y = clamp(0, {self.coordinator.max_lead_minutes}, "
                f"{minutes_per_degree:.3f} × ΔT)"
            )
        elif source == "already_at_temperature":
            details["active_estimator_equation"] = "y = 0 (target already reached)"
        else:
            details["active_estimator_equation"] = (
                f"y = clamp(0, {self.coordinator.max_lead_minutes}, "
                f"{self.coordinator.fallback_minutes_per_degree:.3f} × ΔT)"
            )
        return details


class NextStartProposalSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Show when the next pending schedule would start early."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_icon = "mdi:clock-fast"

    def __init__(
        self,
        coordinator: EarlyStartCoordinator,
        entry: ConfigEntry,
        schedules: dict[str, dict[str, Any]],
    ) -> None:
        super().__init__(coordinator)
        self._schedules = schedules
        self._attr_unique_id = f"{entry.entry_id}_next_start_proposal"
        self._attr_name = "Next early start proposal"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    def _next_schedule(self) -> dict[str, Any] | None:
        def dated(statuses: set[str]) -> list[dict[str, Any]]:
            return [
                schedule
                for schedule in self._schedules.values()
                if schedule.get("status") in statuses
                and isinstance(schedule.get("proposed_start_at"), datetime)
            ]

        for statuses in (
            {"waiting"},
            {"dry_run", "running"},
            {"dry_run_complete"},
        ):
            candidates = dated(statuses)
            if candidates:
                return min(candidates, key=lambda item: item["proposed_start_at"])
        return None

    @property
    def native_value(self) -> datetime | None:
        schedule = self._next_schedule()
        if schedule is None:
            return None
        return dt_util.as_utc(schedule["proposed_start_at"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        schedule = self._next_schedule()
        if schedule is None:
            return {}
        ready_at = schedule.get("ready_at")
        return {
            "target_temperature": schedule.get("target_temperature"),
            "ready_at": ready_at.isoformat() if isinstance(ready_at, datetime) else None,
            "proposed_start_at": schedule["proposed_start_at"].isoformat(),
            "proposed_lead_minutes": schedule.get("proposed_lead_minutes"),
            "schedule_source": schedule.get("schedule_source", "manual"),
            "schedule_status": schedule.get("status"),
            "dry_run": bool(schedule.get("dry_run", False)),
            "climate_entity": schedule.get("climate_entity"),
        }


class CalendarSyncSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Show calendar parsing, synchronization, and fetch-button status."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-sync"

    def __init__(self, coordinator: EarlyStartCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_calendar_sync"
        self._attr_name = "Calendar sync"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    @property
    def native_value(self) -> str:
        return str((self.coordinator.data or {}).get("calendar_sync_state", "not_configured"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "message": data.get("calendar_sync_message", "Waiting for the first calendar check."),
            "calendar_entity": data.get("calendar_entity"),
            "event_count": data.get("calendar_event_count", 0),
            "invalid_event_count": data.get("calendar_invalid_event_count", 0),
            "last_fetch_attempt": data.get("calendar_last_fetch_attempt"),
            "last_fetch_success": data.get("calendar_last_fetch_success"),
            "last_fetch_error": data.get("calendar_last_fetch_error"),
        }
