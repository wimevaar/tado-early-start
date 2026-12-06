"""Buttons for tado Early Start."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as dt_util

from .calendar_schedule import async_update_calendar
from .const import CONF_HISTORY_TRAINING_ENABLED, DOMAIN
from .coordinator import EarlyStartCoordinator
from .history_training import start_history_import


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    """Set up the room's historical-training button."""
    entry_data = hass.data[DOMAIN]["entries"][entry.entry_id]
    async_add_entities(
        [
            CalculateStartTimeButton(entry, entry_data),
            SynchronizeCalendarButton(hass, entry, entry_data),
            CancelPlannedStartButton(entry, entry_data),
            HistoryRetrainButton(entry, entry_data),
            AcknowledgeTimerButton(entry, entry_data),
        ]
    )


async def _recalculate_pending_schedules(
    entry: ConfigEntry, entry_data: dict, *, refresh_measurements: bool
) -> tuple[datetime, int, int]:
    """Refresh waiting proposals without applying a Tado setpoint."""
    coordinator = entry_data["coordinator"]
    if refresh_measurements:
        await coordinator.async_refresh()
    room = entry_data["room"]
    await room.evaluate()
    pending = sum(record["status"] == "waiting" for record in room.records.values())
    if (coordinator.data or {}).get("current_temperature") is None:
        return dt_util.utcnow(), 0, pending
    return dt_util.utcnow(), pending, 0


class RoomActionButton(ButtonEntity):
    """Base class for room-specific controls."""

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, entry_data: dict, key: str) -> None:
        self._entry = entry
        self._entry_data = entry_data
        self._coordinator: EarlyStartCoordinator = entry_data["coordinator"]
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    def _publish_action(self, action: str, now: datetime, affected: int) -> None:
        """Expose the result of the last manual action on the proposal sensor."""
        data = self._coordinator.data or {}
        self._coordinator.async_set_updated_data(
            {
                **data,
                "last_manual_action": action,
                "last_manual_action_at": now.isoformat(),
                "last_manual_action_schedules_affected": affected,
            }
        )


class CalculateStartTimeButton(RoomActionButton):
    """Recalculate proposed starts using the latest room measurements."""

    entity_description = ButtonEntityDescription(
        key="calculate_start_time",
        translation_key="calculate_start_time",
        icon="mdi:calculator-variant",
    )

    def __init__(self, entry: ConfigEntry, entry_data: dict) -> None:
        super().__init__(entry, entry_data, "calculate_start_time")

    async def async_press(self) -> None:
        """Update proposals without directly controlling the Tado climate."""
        now, affected, skipped = await _recalculate_pending_schedules(
            self._entry, self._entry_data, refresh_measurements=True
        )
        if skipped and not affected:
            action = "temperature_unavailable"
        elif skipped:
            action = "calculated_partial"
        elif not affected:
            action = "no_pending_schedules"
        else:
            action = "calculated"
        self._publish_action(action, now, affected)


class SynchronizeCalendarButton(RoomActionButton):
    """Fetch and reconcile the selected weekly-plan calendar now."""

    entity_description = ButtonEntityDescription(
        key="synchronize_calendar",
        translation_key="synchronize_calendar",
        icon="mdi:calendar-sync",
    )

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, entry_data: dict
    ) -> None:
        super().__init__(entry, entry_data, "synchronize_calendar")
        self._hass = hass

    async def async_press(self) -> None:
        """Force a plan fetch (unless dry run) and refresh calendar events."""
        await self._coordinator.async_refresh()
        await async_update_calendar(
            self._hass, self._entry, self._entry_data, force_refresh=True
        )
        now, affected, _skipped = await _recalculate_pending_schedules(
            self._entry, self._entry_data, refresh_measurements=False
        )
        self._publish_action("synchronized", now, affected)


class CancelPlannedStartButton(RoomActionButton):
    """Remove pending planned starts for this room."""

    entity_description = ButtonEntityDescription(
        key="cancel_planned_start",
        translation_key="cancel_planned_start",
        icon="mdi:calendar-remove",
    )

    def __init__(self, entry: ConfigEntry, entry_data: dict) -> None:
        super().__init__(entry, entry_data, "cancel_planned_start")

    async def async_press(self) -> None:
        """Cancel waiting starts without changing a currently running Tado setpoint."""
        count = await self._entry_data["room"].cancel()
        self._publish_action("cancelled" if count else "nothing_to_cancel", dt_util.utcnow(), count)


class AcknowledgeTimerButton(RoomActionButton):
    """Clear uncertainty after an operator has inspected the tado zone."""

    entity_description = ButtonEntityDescription(
        key="acknowledge_timer", translation_key="acknowledge_timer",
        icon="mdi:check-decagram-outline", entity_category=EntityCategory.CONFIG,
    )

    def __init__(self, entry, entry_data):
        super().__init__(entry, entry_data, "acknowledge_timer")

    async def async_press(self):
        await self._entry_data["room"].acknowledge()
        self._publish_action("timer_acknowledged", dt_util.utcnow(), 0)


class HistoryRetrainButton(ButtonEntity):
    """Re-read Recorder data and replace imported heating-rate measurements."""

    entity_description = ButtonEntityDescription(
        key="history_retrain",
        translation_key="history_retrain",
        icon="mdi:database-refresh",
        entity_category=EntityCategory.CONFIG,
    )

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, entry_data: dict) -> None:
        self._entry = entry
        self._entry_data = entry_data
        self._attr_unique_id = f"{entry.entry_id}_history_retrain"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    async def async_press(self) -> None:
        """Start a historical import using the configured Recorder window."""
        enabled = self._entry.options.get(
            CONF_HISTORY_TRAINING_ENABLED,
            self._entry.data.get(CONF_HISTORY_TRAINING_ENABLED, True),
        )
        coordinator = self._entry_data["coordinator"]
        if not enabled:
            coordinator.set_history_progress(
                "disabled",
                0,
                message="Historical training is disabled in this room's settings.",
            )
            return
        current_task = self._entry_data.get("history_import_task")
        if current_task is not None and not current_task.done():
            return
        coordinator.set_history_progress(
            "pending", 0, message="Historical training was requested from the button."
        )
        start_history_import(self.hass, self._entry, self._entry_data)
