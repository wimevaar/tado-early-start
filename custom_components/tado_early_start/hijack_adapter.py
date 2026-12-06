"""Use published Hijack 5.14 entity states and the existing timed set_mode action."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

from homeassistant.helpers import entity_registry as er

DOMAIN = "tado_hijack"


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


def reported(state, now, minutes, boot=None):
    observed = getattr(state, "last_reported", None)
    if (
        state is None or state.state in ("unknown", "unavailable")
        or state.attributes.get("restored") or not fresh(observed, now, minutes)
        or (boot is not None and observed < boot)
    ):
        return None
    return state


def hijack_room_entities(hass, entity_id, domain, key):
    """Match published unique-ID formats instead of translated names."""
    registry = er.async_get(hass)
    climate = registry.async_get(entity_id)
    if not climate or climate.platform != DOMAIN:
        return []
    prefix = f"{climate.config_entry_id}_climate_heating_"
    if not climate.unique_id.startswith(prefix):
        return []
    zone = climate.unique_id.removeprefix(prefix)
    if not zone.isdecimal():
        return []
    expected = (
        f"{climate.config_entry_id}_zone_{zone}_{key}"
        if domain == "calendar" else f"{climate.config_entry_id}_{key}_{zone}"
    )
    matched = registry.async_get_entity_id(domain, DOMAIN, expected)
    row = registry.async_get(matched) if matched else None
    if row and row.config_entry_id == climate.config_entry_id and not row.disabled_by:
        return [row]
    return []


@dataclass(frozen=True)
class Evidence:
    supported: bool
    home: bool | None
    zone_state: object | None
    zone_mode: object | None
    held: bool
    quota: bool
    observed_timer: datetime | None
    route_ready: bool


class HijackRoom:
    def __init__(self, hass, entity_id):
        self.hass = hass
        self.entity_id = entity_id

    @property
    def registry_entry(self):
        registry = er.async_get(self.hass)
        entry = registry.async_get(self.entity_id)
        if entry and entry.platform == DOMAIN and entry.unique_id.startswith(
            f"{entry.config_entry_id}_climate_heating_"
        ):
            return entry
        return None

    def _home_signals(self, entry):
        return [
            row for row in er.async_entries_for_config_entry(er.async_get(self.hass), entry.config_entry_id)
            if row.platform == DOMAIN and not row.disabled_by
        ]

    def _get(self, entries, domain, suffix):
        matches = [row for row in entries if row.domain == domain and row.unique_id.endswith(f"_{suffix}")]
        return self.hass.states.get(matches[0].entity_id) if len(matches) == 1 else None

    def _quota(self, rows, now, boot, reserve_extra):
        api = reported(self._get(rows, "sensor", "api_status"), now, 10, boot)
        remaining = reported(self._get(rows, "sensor", "api_remaining"), now, 10, boot)
        limit = reported(self._get(rows, "sensor", "api_limit"), now, 10, boot)
        reserve = self._get(rows, "sensor", "quota_safety_reserve")
        try:
            return bool(api and api.state == "connected" and remaining and limit and reserve
                        and 0 < int(remaining.state) <= int(limit.state)
                        and int(remaining.state) > int(reserve.state) + reserve_extra)
        except (ValueError, TypeError):
            return False

    def plan_budget(self, now, boot):
        room = self.registry_entry
        return bool(room and self._quota(self._home_signals(room), now, boot, 2))

    def _routing_unambiguous(self, entry):
        # set_mode resolves in coordinator order and its fallback may strip a name
        # suffix. A matching name can otherwise pick a zone from a different home.
        entries = self.hass.config_entries.async_entries(DOMAIN)
        possible_routes = [
            row.entry_id for row in entries
            if row.disabled_by is None or getattr(row, "runtime_data", None) is not None
        ]
        if possible_routes != [entry.config_entry_id]:
            return False

        def base(entity_id):
            name, _, suffix = entity_id.rpartition("_")
            return name if name and suffix and suffix[-1].isdigit() else entity_id

        registry = er.async_get(self.hass)
        aliases = [
            row.entity_id for row in er.async_entries_for_config_entry(registry, entry.config_entry_id)
            if row.domain == "climate" and base(row.entity_id) == base(self.entity_id)
        ]
        return aliases == [self.entity_id]

    def presence_entities(self):
        room = self.registry_entry
        if not room:
            return []
        rows = self._home_signals(room)
        return [row.entity_id for row in rows if (
            row.domain == "binary_sensor" and row.unique_id.endswith("_presence_state")
            or row.domain == "select" and row.unique_id.endswith("_presence_mode")
        )]

    def tado_presence(self, now, boot=None):
        room = self.registry_entry
        if not room:
            return None
        rows = self._home_signals(room)
        mode = reported(self._get(rows, "select", "presence_mode"), now, 15, boot)
        if mode and mode.state in ("HOME", "AWAY"):
            return mode.state == "HOME"
        state = reported(self._get(rows, "binary_sensor", "presence_state"), now, 15, boot)
        if state and state.state in ("on", "off"):
            return state.state == "on"
        return None

    def evidence(self, now, boot):
        room = self.registry_entry
        if not room:
            return Evidence(False, None, None, None, True, False, None, False)
        rows = self._home_signals(room)
        home = self.tado_presence(now, boot)
        route = self._routing_unambiguous(room)
        zone_state = reported(self.hass.states.get(self.entity_id), now, 10, boot)
        zones = hijack_room_entities(self.hass, self.entity_id, "sensor", "mode")
        zone = reported(self.hass.states.get(zones[0].entity_id) if zones else None, now, 10, boot)
        windows = hijack_room_entities(self.hass, self.entity_id, "binary_sensor", "cloud_open_window")
        window = reported(self.hass.states.get(windows[0].entity_id) if windows else None, now, 10, boot)
        held = bool(
            not zone_state or zone_state.state != "auto" or not zone or zone.state != "schedule"
            or (windows and (not window or window.state != "off"))
        )
        timer = None
        if zone and zone.attributes.get("override_termination") == "TIMER":
            timer = stamp(zone.attributes.get("override_expires_at"))
            seconds = zone.attributes.get("remaining_time_in_seconds")
            if timer is None and type(seconds) is int and seconds > 0:
                timer = zone.last_updated + timedelta(seconds=seconds)
        return Evidence(
            self.hass.services.has_service(DOMAIN, "set_mode"), home, zone_state, zone, held,
            self._quota(rows, now, boot, 1), timer, route,
        )

    async def timed_heat(self, target_c, duration):
        if not number(target_c, 5, 30) or type(duration) is not int or not 1 <= duration <= 1440:
            raise ValueError("Invalid timed heating request")
        # A nonzero integer duration takes precedence over the public overlay selector.
        await self.hass.services.async_call(
            DOMAIN, "set_mode", {
                "entity_id": self.entity_id, "hvac_mode": "heat", "overlay": "manual",
                "temperature": target_c, "duration": duration, "refresh_after": False,
            },
            blocking=True,
        )

    async def resume_schedule(self):
        """Use Hijack's existing single-zone return to schedule action."""
        await self.hass.services.async_call(
            DOMAIN, "set_mode", {
                "entity_id": self.entity_id, "hvac_mode": "auto",
                "overlay": "manual", "refresh_after": False,
            },
            blocking=True,
        )
