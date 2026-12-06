"""Persisted room pause control."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    room = hass.data[DOMAIN]["entries"][entry.entry_id]["room"]
    async_add_entities([PauseSwitch(entry, room)])


class PauseSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "pause"
    _attr_icon = "mdi:pause-circle-outline"

    def __init__(self, entry, room):
        self._room = room
        self._attr_unique_id = f"{entry.entry_id}_pause"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
            manufacturer="tado", model="Early Start helper",
        )

    @property
    def is_on(self):
        return self._room.state.get("paused", False)

    @property
    def available(self):
        return not self._room.storage_failed

    async def async_turn_on(self, **kwargs):
        await self._room.pause(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        await self._room.pause(False)
        self.async_write_ha_state()
