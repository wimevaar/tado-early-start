"""Estimated time until a room reaches its current tado target."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EarlyStartCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    """Set up the room's predicted heating time sensor."""
    coordinator: EarlyStartCoordinator = hass.data[DOMAIN]["entries"][entry.entry_id][
        "coordinator"
    ]
    async_add_entities(
        [MinutesToTargetSensor(coordinator, entry), HistoryTrainingSensor(coordinator, entry)]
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
            "message": str(data.get("history_message", "")),
        }
