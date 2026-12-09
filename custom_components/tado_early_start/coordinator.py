"""Room temperature sampling and heat-up time estimation."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
import logging
from statistics import median

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    AUXILIARY_HEATING_COOLDOWN_MINUTES,
    CONF_AUXILIARY_HEATING_ENTITY,
    CONF_CALENDAR_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_COMFORT_TRIAL,
    CONF_FALLBACK_MINUTES_PER_DEGREE,
    CONF_MAX_LEAD_MINUTES,
    CONF_OUTDOOR_TEMPERATURE_SENSOR,
    CONF_TEMPERATURE_SENSOR,
    DEFAULT_FALLBACK_MINUTES_PER_DEGREE,
    DEFAULT_MAX_LEAD_MINUTES,
    DOMAIN,
    UPDATE_INTERVAL_SECONDS,
)
from .comfort import comfort_hint
from .regression import WarmupRegression
from .hijack_adapter import fresh, number, stamp
from .training_data import MAX_RATE, MIN_RATE, RATE_EPSILON

_LOGGER = logging.getLogger(__name__)


def temperature_state_to_c(state: State | None) -> float | None:
    """Read a temperature sensor or weather entity state in Celsius."""
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    attributes = state.attributes
    # Recorder may return a LazyState, which exposes entity_id but does not
    # implement State.domain. Use the stable entity ID to support both.
    if state.entity_id.startswith("weather."):
        value = attributes.get("temperature")
        unit = attributes.get(
            "temperature_unit",
            attributes.get("unit_of_measurement"),
        )
    else:
        value = state.state
        unit = attributes.get("unit_of_measurement")
    try:
        return TemperatureConverter.convert(
            float(value), unit, UnitOfTemperature.CELSIUS
        )
    except (TypeError, ValueError):
        return None


def is_auxiliary_heating_active(state) -> bool:
    """Return whether an optional supplemental heater is actively heating."""
    if state is None or state.state in ("unknown", "unavailable") or state.attributes.get("restored"):
        return True
    if state.state == "off":
        return False
    if state.entity_id.startswith("climate."):
        action = state.attributes.get("hvac_action")
        return action != "idle"
    return state.state != "off"


class EarlyStartCoordinator(DataUpdateCoordinator[dict[str, float | int | str | None]]):
    """Track recent room warming and estimate time to the requested setpoint."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        training_samples: list[dict] | None = None,
        historical_rates: list[dict] | None = None,
    ) -> None:
        self.climate_entity = entry.data[CONF_CLIMATE_ENTITY]
        self.temperature_sensor = entry.data[CONF_TEMPERATURE_SENSOR]
        self.calendar_entity = entry.options.get(
            CONF_CALENDAR_ENTITY, entry.data.get(CONF_CALENDAR_ENTITY)
        )
        self.auxiliary_heating_entity = entry.options.get(
            CONF_AUXILIARY_HEATING_ENTITY,
            entry.data.get(CONF_AUXILIARY_HEATING_ENTITY),
        )
        self.outdoor_temperature_sensor = entry.options.get(
            CONF_OUTDOOR_TEMPERATURE_SENSOR,
            entry.data.get(CONF_OUTDOOR_TEMPERATURE_SENSOR),
        )
        self.fallback_minutes_per_degree = float(
            entry.options.get(
                CONF_FALLBACK_MINUTES_PER_DEGREE,
                DEFAULT_FALLBACK_MINUTES_PER_DEGREE,
            )
        )
        self.max_lead_minutes = int(
            entry.options.get(CONF_MAX_LEAD_MINUTES, DEFAULT_MAX_LEAD_MINUTES)
        )
        self.comfort_trial_enabled = bool(entry.options.get(CONF_COMFORT_TRIAL, False))
        self._previous: tuple[datetime, float] | None = None
        self._auxiliary_off_since: datetime | None = None
        self._rates: deque[tuple[datetime, float]] = deque(maxlen=60)
        self._historical_rates: deque[dict[str, float | None]] = deque()
        self.set_historical_rates(historical_rates or [])
        self.model = WarmupRegression(training_samples)
        self._comfort_cycles = []
        self.training_diagnostics = {}
        self.cycle_diagnostics = {"state": "idle"}
        self._history_progress: dict[str, float | int | str] = {
            "history_training_status": "not_started",
            "history_training_progress": 0,
            "history_events_processed": 0,
            "history_events_total": 0,
            "history_new_samples": 0,
            "history_message": "",
        }
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )

    heating_power_sensor: str | None = None

    @staticmethod
    def heating_power_percent(state) -> float | None:
        if state is None or state.attributes.get("unit_of_measurement") != "%":
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        return value if number(value, 0, 100) else None

    async def _async_update_data(self) -> dict[str, float | int | str | None]:
        """Sample current room temperature and learn a rate while heat is requested."""
        now = dt_util.utcnow()
        temp_state = self.hass.states.get(self.temperature_sensor)
        climate_state = self.hass.states.get(self.climate_entity)
        outdoor_state = (
            self.hass.states.get(self.outdoor_temperature_sensor)
            if self.outdoor_temperature_sensor
            else None
        )
        auxiliary_state = (
            self.hass.states.get(self.auxiliary_heating_entity)
            if self.auxiliary_heating_entity
            else None
        )
        auxiliary_heating_active = bool(
            self.auxiliary_heating_entity
            and is_auxiliary_heating_active(auxiliary_state)
        )
        if auxiliary_heating_active:
            self._auxiliary_off_since = None
            auxiliary_learning_blocked = True
        elif self.auxiliary_heating_entity:
            if self._auxiliary_off_since is None:
                self._auxiliary_off_since = now
            auxiliary_learning_blocked = now - self._auxiliary_off_since < timedelta(
                minutes=AUXILIARY_HEATING_COOLDOWN_MINUTES
            )
        else:
            auxiliary_learning_blocked = False
        current_temp: float | None = None
        target_temp: float | None = None
        outdoor_temp: float | None = None
        current_temp = temperature_state_to_c(temp_state)
        if climate_state is not None:
            try:
                target_temp = TemperatureConverter.convert(
                    float(climate_state.attributes.get("temperature")),
                    climate_state.attributes.get(
                        "temperature_unit", self.hass.config.units.temperature_unit
                    ),
                    UnitOfTemperature.CELSIUS,
                )
            except (TypeError, ValueError):
                target_temp = None
        outdoor_temp = temperature_state_to_c(outdoor_state)
        previous_data = self.data or {}

        if not number(current_temp, -10, 50):
            current_temp = None
        if not number(target_temp, 0, 40):
            target_temp = None
        if not fresh(getattr(outdoor_state, "last_reported", None), now, 60) or not number(outdoor_temp, -60, 65):
            outdoor_temp = None

        rate = self.learned_rate
        lead = None
        source = "fallback"
        if current_temp is not None and target_temp is not None:
            lead, source = self.estimate_minutes(
                target_temp, current_temp=current_temp, outdoor_temp=outdoor_temp
            )
        return {
            "current_temperature": current_temp,
            "target_temperature": target_temp,
            "learned_rate": rate,
            "minutes_to_target": lead,
            "rate_source": source,
            "outdoor_temperature": outdoor_temp,
            "auxiliary_heating_active": auxiliary_heating_active,
            "auxiliary_learning_blocked": auxiliary_learning_blocked,
            "training_samples": self.model.sample_count,
            "historical_rate_samples": self.historical_rate_sample_count,
            "calendar_entity": self.calendar_entity,
            "calendar_next_target_temperature": previous_data.get(
                "calendar_next_target_temperature"
            ),
            "calendar_next_target_start": previous_data.get(
                "calendar_next_target_start"
            ),
            "calendar_last_sync": previous_data.get("calendar_last_sync"),
            "calendar_sync_state": previous_data.get(
                "calendar_sync_state",
                "waiting" if self.calendar_entity else "not_configured",
            ),
            "calendar_sync_message": previous_data.get("calendar_sync_message"),
            "calendar_fetch_status": previous_data.get("calendar_fetch_status"),
            "calendar_event_count": previous_data.get("calendar_event_count", 0),
            "calendar_invalid_event_count": previous_data.get(
                "calendar_invalid_event_count", 0
            ),
            "calendar_last_fetch_attempt": previous_data.get(
                "calendar_last_fetch_attempt"
            ),
            "calendar_last_fetch_success": previous_data.get(
                "calendar_last_fetch_success"
            ),
            "calendar_last_fetch_error": previous_data.get("calendar_last_fetch_error"),
            **self._history_progress,
        }

    def publish_training_diagnostics(self):
        if self.data is not None:
            self.async_set_updated_data({
                **self.data,
                "training_samples": self.model.sample_count,
                "historical_rate_samples": self.historical_rate_sample_count,
                "learned_rate": self.learned_rate,
            })

    def set_history_progress(
        self,
        status: str,
        progress: int,
        *,
        processed: int = 0,
        total: int = 0,
        new_samples: int = 0,
        new_rate_samples: int = 0,
        message: str = "",
    ) -> None:
        """Publish historical import progress to diagnostic entities."""
        self._history_progress = {
            "history_training_status": status,
            "history_training_progress": progress,
            "history_events_processed": processed,
            "history_events_total": total,
            "history_new_samples": new_samples,
            "history_new_rate_samples": new_rate_samples,
            "history_message": message,
        }
        if self.data is not None:
            self.async_set_updated_data(
                {
                    **self.data,
                    **self._history_progress,
                    "training_samples": self.model.sample_count,
                    "historical_rate_samples": self.historical_rate_sample_count,
                    "learned_rate": self.learned_rate,
                }
            )

    def handle_auxiliary_state_change(self, new_state) -> None:
        """Reset the live measurement window immediately when auxiliary heat changes."""
        self._previous = None
        if is_auxiliary_heating_active(new_state):
            self._auxiliary_off_since = None
        else:
            self._auxiliary_off_since = dt_util.utcnow()

    @staticmethod
    def _heating_requested(climate_state, current_temp: float, target_temp: float | None) -> bool:
        """Whether the room's climate entity is plausibly asking for heat."""
        if climate_state is None:
            return False
        if climate_state.attributes.get("hvac_action") == "heating":
            return True
        hvac_mode = climate_state.state
        return hvac_mode in ("heat", "auto") and target_temp is not None and target_temp > current_temp

    def _learned_rate(self) -> float | None:
        """Return a trimmed mean of recent positive warming measurements."""
        if len(self._rates) < 3:
            return None
        values = sorted(rate for _, rate in self._rates)
        # Trimming one value at each end avoids a single faulty temperature update.
        core = values[1:-1] if len(values) >= 5 else values
        return sum(core) / len(core)

    def set_training_dataset(self, dataset: dict) -> None:
        """Publish the committed data for the current source binding."""
        snapshot = dataset.get("published_model", {})
        if "published_model" not in dataset:
            snapshot = {field: dataset.get(field, []) for field in ("samples", "rates")}
            self.model = WarmupRegression(
                snapshot["samples"], self.fallback_minutes_per_degree, snapshot["rates"]
            )
            self.set_training_rates(snapshot["rates"])
        self.set_comfort_cycles(dataset.get("comfort_cycles", []))

    def set_comfort_cycles(self, cycles):
        self._comfort_cycles = [cycle for cycle in cycles if stamp(cycle.get("ended_at")) is not None]

    def set_training_rates(self, rates):
        self._rates.clear()
        for sample in [row for row in rates if row["source"] == "live"][-60:]:
            self._rates.append((stamp(sample["ended_at"]), sample["rate_c_per_minute"]))
        self.set_historical_rates([row for row in rates if row["source"] == "recorder"])

    def comfort_preview(self, current, target):
        return comfort_hint(self._comfort_cycles, current, target)

    def set_historical_rates(self, samples: list[dict]) -> None:
        """Replace the historical clean heating-rate observations."""
        self._historical_rates.clear()
        for sample in samples:
            try:
                rate = float(sample["rate_c_per_minute"])
                outdoor = sample.get("outdoor_c")
                if not (MIN_RATE - RATE_EPSILON <= rate <= MAX_RATE + RATE_EPSILON):
                    continue
                self._historical_rates.append(
                    {
                        "rate_c_per_minute": rate,
                        "outdoor_c": None if outdoor is None else float(outdoor),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue

    @property
    def historical_rate(self) -> float | None:
        """Return a robust median from historical Tado-only warming intervals."""
        if len(self._historical_rates) < 3:
            return None
        return median(float(sample["rate_c_per_minute"]) for sample in self._historical_rates)

    @property
    def historical_rate_sample_count(self) -> int:
        """Number of valid historical temperature-rise intervals."""
        return len(self._historical_rates)

    @property
    def training_samples(self) -> list[dict[str, float | None]]:
        """Return serializable training observations."""
        return list(self.model.samples)

    @property
    def learned_rate(self) -> float | None:
        """Expose the recent measured heat rate for estimating missed schedules."""
        return self._learned_rate() or self.historical_rate

    def add_training_sample(
        self, gap_c: float, outdoor_c: float | None, minutes: float
    ) -> bool:
        """Add a completed warm-up to the room's regression history."""
        return self.model.add_sample(gap_c, outdoor_c, minutes)

    def estimate_minutes(
        self,
        target: float,
        *,
        current_temp: float | None = None,
        outdoor_temp: float | None = None,
        apply_max_lead: bool = True,
    ) -> tuple[int, str]:
        """Estimate minutes to target and identify which estimator supplied it.

        Scheduled actions use the configured maximum lead time. The diagnostic
        heating-time sensor can request the uncapped physical estimate instead.
        """
        if current_temp is None:
            state = self.hass.states.get(self.temperature_sensor)
            try:
                current_temp = (
                    TemperatureConverter.convert(
                        float(state.state),
                        state.attributes.get("unit_of_measurement", UnitOfTemperature.CELSIUS),
                        UnitOfTemperature.CELSIUS,
                    )
                    if state is not None
                    else None
                )
            except (TypeError, ValueError):
                current_temp = None
        if not number(current_temp, -10, 50) or not number(target, 0, 40) or current_temp >= target:
            return 0, "already_at_temperature"
        if self.comfort_trial_enabled:
            preview = self.comfort_preview(current_temp, target)
            comfort_minutes = preview["comfort_shadow_minutes"]
            if comfort_minutes is not None:
                if apply_max_lead:
                    comfort_minutes = min(self.max_lead_minutes, comfort_minutes)
                source = preview.get("comfort_estimator", "comfort_history") if comfort_minutes else "already_at_temperature"
                return comfort_minutes, source
        if outdoor_temp is None and self.outdoor_temperature_sensor:
            outdoor = self.hass.states.get(self.outdoor_temperature_sensor)
            if fresh(getattr(outdoor, "last_reported", None), dt_util.utcnow(), 60):
                outdoor_temp = temperature_state_to_c(outdoor)
            if not number(outdoor_temp, -60, 65):
                outdoor_temp = None
        gap = target - current_temp
        model_minutes = self.model.predict(gap, outdoor_temp, self.max_lead_minutes)
        if model_minutes is not None:
            source = "weather_regression" if self.model.has_weather_model(outdoor_temp) else "regression"
            if apply_max_lead:
                model_minutes = min(self.max_lead_minutes, model_minutes)
            return max(0, round(model_minutes)), source
        rate = self._learned_rate()
        if rate is not None:
            minutes = gap / rate
            source = "observed_heating_rate"
        elif self.historical_rate is not None:
            minutes = gap / self.historical_rate
            source = "historical_heating_rate"
        else:
            minutes = gap * self.fallback_minutes_per_degree
            source = "fallback"
        if apply_max_lead:
            minutes = min(self.max_lead_minutes, minutes)
        return max(0, round(minutes)), source

    def minutes_to_target(self, target: float, *, current_temp: float | None = None) -> int:
        """Compatibility helper returning just the estimated number of minutes."""
        return self.estimate_minutes(target, current_temp=current_temp)[0]
