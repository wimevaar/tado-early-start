"""Home Assistant service boundary for Tado Hijack's early-start contract."""

from datetime import datetime, timedelta, timezone
from math import isfinite

from homeassistant.helpers import entity_registry as er

DOMAIN = "tado_hijack"
SERVICES = ("early_start_status", "early_start_timed_heat", "early_start_revoke")


def number(value, lower, upper):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and lower <= value <= upper
    )


def stamp(value):
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(timezone.utc) if result.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def fresh(observed, now, minutes):
    return observed is not None and -timedelta(seconds=30) <= now - observed <= timedelta(minutes=minutes)


class HijackAdapter:
    def __init__(self, hass, entity_id):
        self.hass = hass
        self.entity_id = entity_id

    @property
    def registry_entry(self):
        return er.async_get(self.hass).async_get(self.entity_id)

    async def call(self, service, **data):
        return await self.hass.services.async_call(
            DOMAIN, service, {"entity_id": self.entity_id, **data},
            blocking=True, return_response=True,
        )

    async def status(self):
        entity = self.registry_entry
        if not entity or entity.platform != DOMAIN or not all(
            self.hass.services.has_service(DOMAIN, service) for service in SERVICES
        ):
            return None
        try:
            data = await self.call("early_start_status")
        except Exception:
            return None
        if (
            not isinstance(data, dict)
            or type(data.get("contract")) is not int
            or data["contract"] != 1
            or data.get("entity_id") != self.entity_id
            or data.get("config_entry_id") != entity.config_entry_id
            or not isinstance(data.get("zone_id"), (str, int))
            or isinstance(data.get("zone_id"), bool)
            or data.get("generation") not in ("X", "CLASSIC")
            or any(not isinstance(data.get(key), dict) for key in ("queue", "budget", "observed_at"))
            or any(type(data.get(key)) is not int for key in ("zone_revision", "presence_revision"))
        ):
            return None
        return data


def zone_clear(data):
    return (
        data is not None
        and data.get("zone_mode") == "SCHEDULE"
        and data.get("off") is False
        and data.get("window_open") is False
        and "overlay" in data and data["overlay"] is None
        and all(data["queue"].get(key) is False for key in ("pending", "active", "recovery"))
    )
