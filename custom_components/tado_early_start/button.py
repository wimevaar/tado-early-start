"""Buttons for tado Early Start."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from .const import CONF_HISTORY_TRAINING_ENABLED, DOMAIN
from .history_training import start_history_import


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    """Set up the room's historical-training button."""
    entry_data = hass.data[DOMAIN]["entries"][entry.entry_id]
    async_add_entities([HistoryRetrainButton(entry, entry_data)])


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
