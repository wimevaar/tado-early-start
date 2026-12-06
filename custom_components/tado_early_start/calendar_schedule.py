"""Read Tado Hijack calendar plans and keep early starts in sync."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_CALENDAR_ENTITY,
    CONF_CALENDAR_REFRESH_BUTTON,
    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
    CONF_DRY_RUN,
    DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
    DOMAIN,
    MIN_CALENDAR_REFRESH_INTERVAL_MINUTES,
)
from .coordinator import EarlyStartCoordinator
from .calendar_logic import (
    CalendarEvent,
    find_rising_transitions,
    obsolete_pending_schedule_ids,
    parse_event,
)

_LOGGER = logging.getLogger(__name__)
_LOOKAHEAD_DAYS = 7


def configured_calendar(entry: ConfigEntry) -> str | None:
    """Return the calendar selected in options, falling back to entry data."""
    return entry.options.get(CONF_CALENDAR_ENTITY, entry.data.get(CONF_CALENDAR_ENTITY))


async def async_update_calendar(
    hass: HomeAssistant, entry: ConfigEntry, entry_data: dict[str, Any]
) -> None:
    """Refresh a selected Tado plan when due, then reconcile calendar schedules."""
    # Config-entry option changes reload this entry. Using the setup snapshot
    # prevents one poll from seeing a half-updated option while a state listener
    # still uses the calendar selected during setup.
    calendar_entity = entry_data.get("calendar_entity", configured_calendar(entry))
    entry_data["dry_run"] = bool(
        entry.options.get(CONF_DRY_RUN, entry.data.get(CONF_DRY_RUN, False))
    )
    if calendar_entity:
        # Dry run must not invoke even the Tado Hijack fetch button. It can still
        # read the already available HA calendar events to calculate proposals.
        if not entry_data["dry_run"]:
            await async_refresh_plan_if_due(hass, entry, entry_data)
    await async_sync_calendar_schedules(
        hass, calendar_entity, entry_data["coordinator"], entry_data
    )


async def async_refresh_plan_if_due(
    hass: HomeAssistant, entry: ConfigEntry, entry_data: dict[str, Any]
) -> None:
    """Press the selected room's Tado Hijack fetch button when due."""
    button_entity = entry.options.get(
        CONF_CALENDAR_REFRESH_BUTTON, entry.data.get(CONF_CALENDAR_REFRESH_BUTTON)
    )
    if not button_entity:
        return

    store: Store = entry_data["calendar_store"]
    saved = await store.async_load() or {}
    entry_data["calendar_last_fetch_attempt"] = saved.get("last_attempt")
    entry_data["calendar_last_fetch_success"] = saved.get("last_refresh")
    entry_data["calendar_last_fetch_error"] = saved.get("last_error")
    _publish_fetch_status(entry_data)
    if hass.states.get(button_entity) is None:
        entry_data["calendar_last_fetch_error"] = (
            "Selected Fetch Weekly Plan button is unavailable"
        )
        _publish_fetch_status(entry_data)
        return
    last_attempt = dt_util.parse_datetime(saved.get("last_attempt", ""))
    now = dt_util.utcnow()
    calendar_entity = entry_data.get("calendar_entity", configured_calendar(entry))
    refresh_interval = max(
        MIN_CALENDAR_REFRESH_INTERVAL_MINUTES,
        int(
            entry.options.get(
                CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                entry.data.get(
                    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                    DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
                ),
            )
        ),
    )
    if (
        last_attempt is not None
        and saved.get("button_entity") == button_entity
        and saved.get("calendar_entity") == calendar_entity
        and now - last_attempt < timedelta(minutes=refresh_interval)
    ):
        return

    # Avoid duplicate calls when multiple rooms accidentally select one button.
    recent_attempts = hass.data.setdefault(DOMAIN, {}).setdefault(
        "button_refresh_attempts", {}
    )
    shared_attempt = recent_attempts.get(button_entity)
    if shared_attempt is not None and now - shared_attempt < timedelta(
        minutes=refresh_interval
    ):
        await store.async_save(
            {
                **saved,
                "last_attempt": shared_attempt.isoformat(),
                "button_entity": button_entity,
                "calendar_entity": calendar_entity,
            }
        )
        _publish_fetch_status(entry_data)
        return

    recent_attempts[button_entity] = now
    attempt_data = {
        **saved,
        "last_attempt": now.isoformat(),
        "button_entity": button_entity,
        "calendar_entity": calendar_entity,
    }
    await store.async_save(attempt_data)
    entry_data["calendar_last_fetch_attempt"] = now.isoformat()
    _publish_fetch_status(entry_data)

    try:
        await hass.services.async_call(
            "button", "press", {"entity_id": button_entity}, blocking=True
        )
    except Exception:  # noqa: BLE001 - a plan refresh must not stop room control
        _LOGGER.exception("Could not refresh the Tado weekly plan using %s", button_entity)
        entry_data["calendar_last_fetch_error"] = "Fetch Weekly Plan button call failed"
        await store.async_save(
            {**attempt_data, "last_error": entry_data["calendar_last_fetch_error"]}
        )
        _set_calendar_status(
            entry_data["coordinator"],
            "Fetch Weekly Plan failed; retry is limited by the configured interval.",
        )
        _publish_fetch_status(entry_data)
        return

    entry_data["calendar_last_fetch_error"] = None
    entry_data["calendar_last_fetch_success"] = now.isoformat()
    await store.async_save({**attempt_data, "last_refresh": now.isoformat(), "last_error": None})
    _publish_fetch_status(entry_data)
    _LOGGER.debug("Refreshed the Tado weekly plan using %s", button_entity)


async def async_sync_calendar_schedules(
    hass: HomeAssistant,
    calendar_entity: str | None,
    coordinator: EarlyStartCoordinator,
    entry_data: dict[str, Any],
) -> None:
    """Create, update, and remove pending schedules from rising setpoint events."""
    if not calendar_entity:
        await _remove_pending_calendar_schedules(entry_data, None)
        _set_calendar_status(
            coordinator, "No calendar selected.", state="not_configured"
        )
        return
    await _remove_pending_calendar_schedules(entry_data, calendar_entity)
    calendar_state = hass.states.get(calendar_entity)
    if calendar_state is None:
        await _remove_pending_calendar_schedules(entry_data, None)
        _set_calendar_status(
            coordinator,
            f"Calendar entity {calendar_entity} was not found.",
            state="unavailable",
        )
        return
    if calendar_state.state in ("unavailable", "unknown"):
        _set_calendar_status(
            coordinator,
            f"Calendar entity {calendar_entity} is {calendar_state.state}.",
            state="unavailable",
        )
        return

    now = dt_util.utcnow()
    start = now - timedelta(days=1)
    end = now + timedelta(days=_LOOKAHEAD_DAYS)
    try:
        response = await hass.services.async_call(
            "calendar",
            "get_events",
            {
                "entity_id": calendar_entity,
                "start_date_time": dt_util.as_local(start).isoformat(),
                "end_date_time": dt_util.as_local(end).isoformat(),
            },
            blocking=True,
            return_response=True,
        )
    except Exception:  # noqa: BLE001 - retain pending schedules through calendar outages
        _LOGGER.exception("Could not read Tado calendar events from %s", calendar_entity)
        _set_calendar_status(
            coordinator,
            "Could not read calendar events; pending schedules were kept.",
            state="error",
        )
        return

    calendar_result = response.get(calendar_entity) if isinstance(response, dict) else None
    if calendar_result is None and isinstance(response, dict) and "events" in response:
        calendar_result = response
    if not isinstance(calendar_result, dict) or not isinstance(calendar_result.get("events"), list):
        _LOGGER.warning("Calendar %s returned an unexpected event response", calendar_entity)
        _set_calendar_status(
            coordinator,
            "Calendar returned an unexpected event response; pending schedules were kept.",
            state="error",
        )
        return

    events: list[CalendarEvent | None] = []
    for raw_event in calendar_result["events"]:
        parsed = parse_event(raw_event, dt_util.get_time_zone(hass.config.time_zone))
        if parsed is None:
            _LOGGER.debug("Skipping an invalid or temperature-free event from %s", calendar_entity)
            events.append(None)
            continue
        events.append(parsed)
    valid_events = sorted(
        (event for event in events if event is not None),
        key=lambda event: event.start,
    )
    if len(valid_events) != len(events):
        invalid_event_count = len(events) - len(valid_events)
        # Do not infer a temperature transition across an event we could not parse.
        # Keep a marker at the relevant point by refusing to reconcile on partial data.
        _LOGGER.warning(
            "Calendar %s contained invalid events; keeping existing schedules",
            calendar_entity,
        )
        _set_calendar_status(
            coordinator,
            f"Calendar returned {invalid_event_count} invalid or unrecognized event(s); pending schedules were kept.",
            state="invalid_events",
            event_count=len(events),
            invalid_event_count=invalid_event_count,
        )
        return
    events = valid_events

    calendar_store: Store = entry_data["calendar_store"]
    saved_calendar = await calendar_store.async_load() or {}
    previous_snapshot = (
        saved_calendar.get("events_snapshot", {})
        if saved_calendar.get("calendar_entity") == calendar_entity
        else {}
    )
    snapshot = {event.key: event.temperature for event in events}
    climate_state = hass.states.get(coordinator.climate_entity)
    try:
        hysteresis_c = max(
            0.1,
            float(
                climate_state.attributes.get("target_temp_step", 0.5)
                if climate_state is not None
                else 0.5
            ),
        )
    except (TypeError, ValueError):
        hysteresis_c = 0.5

    targets: dict[str, tuple[datetime, float, bool]] = {}
    immediate_targets: dict[str, tuple[CalendarEvent, float]] = {}
    present_schedule_ids: set[str] = set()
    current_event_keys: set[str] = set()
    for event in events:
        current_event_keys.add(event.key)

    for transition in find_rising_transitions(events, now, hysteresis_c, previous_snapshot):
        event = transition.event
        if transition.active_now:
            immediate_id = f"calendar-change:{calendar_entity}:{event.key}:{event.temperature:.2f}"
            immediate_targets[immediate_id] = (event, event.temperature)
        else:
            schedule_id = f"calendar:{calendar_entity}:{event.start.isoformat()}"
            present_schedule_ids.add(schedule_id)
            targets[schedule_id] = (event.start, event.temperature, False)

    schedules = entry_data["schedules"]
    climate_entity = coordinator.climate_entity
    configured_temperature_unit = hass.config.units.temperature_unit
    changed = False
    for schedule_id, (ready_at, target_temperature, start_immediately) in targets.items():
        native_target = TemperatureConverter.convert(
            target_temperature, UnitOfTemperature.CELSIUS, configured_temperature_unit
        )
        existing = schedules.get(schedule_id)
        if existing is not None and existing.get("status") not in {
            "waiting",
            "dry_run",
            "dry_run_complete",
        }:
            if (
                existing.get("status") != "error"
                or existing.get("target_temperature") == target_temperature
            ):
                continue
        if (
            existing is not None
            and existing.get("status") in {"waiting", "dry_run", "dry_run_complete"}
            and existing.get("ready_at") == ready_at
            and existing.get("target_temperature") == target_temperature
            and existing.get("climate_entity") == climate_entity
        ):
            # Keep the proposed timestamp and dry-run status while the source
            # event is unchanged; otherwise a poll would restart the proposal.
            continue
        schedule = {
            "id": schedule_id,
            "ready_at": ready_at,
            "target_temperature": target_temperature,
            "native_target_temperature": native_target,
            "status": "waiting",
            "climate_entity": climate_entity,
            "schedule_source": "calendar",
            "calendar_entity": calendar_entity,
            "start_immediately": start_immediately,
        }
        if existing is not None:
            schedule["dry_run"] = bool(
                entry_data.get("dry_run", False)
            )
        if existing != schedule:
            schedules[schedule_id] = schedule
            changed = True

    for schedule_id, (event, target_temperature) in immediate_targets.items():
        native_target = TemperatureConverter.convert(
            target_temperature, UnitOfTemperature.CELSIUS, configured_temperature_unit
        )
        existing = schedules.get(schedule_id)
        if existing is not None:
            continue
        schedules[schedule_id] = {
            "id": schedule_id,
            "ready_at": now,
            "target_temperature": target_temperature,
            "native_target_temperature": native_target,
            "status": "waiting",
            "climate_entity": climate_entity,
            "schedule_source": "calendar_change",
            "calendar_entity": calendar_entity,
            "calendar_event_key": event.key,
            "start_immediately": True,
        }
        changed = True

    obsolete_ids = obsolete_pending_schedule_ids(
        schedules,
        calendar_entity=calendar_entity,
        now=now,
        target_schedule_ids=set(targets),
        present_schedule_ids=pres…5731 tokens truncated…minutes)
            except (KeyError, TypeError, ValueError):
                continue

    @property
    def sample_count(self) -> int:
        return len(self.samples)

    def add_sample(self, gap_c: float, outdoor_c: float | None, minutes: float) -> bool:
        """Add a completed or estimated warm-up observation."""
        if not (0.3 <= gap_c <= 20 and 1 <= minutes <= 360):
            return False
        self._append(float(gap_c), outdoor_c, float(minutes))
        return True

    def _append(self, gap_c: float, outdoor_c: float | None, minutes: float) -> None:
        self.samples.append({"gap_c": gap_c, "outdoor_c": outdoor_c, "minutes": minutes})
        self.samples = self.samples[-MAX_SAMPLES:]

    def predict(self, gap_c: float, outdoor_c: float | None, max_minutes: int) -> float | None:
        """Predict a conservative positive duration, or None until trained."""
        use_weather = self.has_weather_model(outdoor_c)
        model = self._fit_model(use_weather, max_minutes)
        if model is None:
            return None
        if use_weather:
            features = [1.0, gap_c, self._weather_load(gap_c, float(outdoor_c))]
        else:
            features = [1.0, gap_c]
        estimate = sum(
            coefficient * feature
            for coefficient, feature in zip(model["coefficients"], features)
        ) + model["residual_correction"]
        return min(float(max_minutes), max(0.0, estimate))

    def describe_model(
        self, outdoor_c: float | None, max_minutes: int, language: str = "en"
    ) -> dict[str, Any]:
        """Describe the currently applicable equation and its in-sample fit."""
        is_dutch = language.lower().startswith("nl")
        use_weather = self.has_weather_model(outdoor_c)
        model = self._fit_model(use_weather, max_minutes)
        result: dict[str, Any] = {
            "status": "ready" if model is not None else "insufficient_data",
            "model_type": "weather_interaction" if use_weather else "indoor_gap",
            "sample_count": self.sample_count,
            "minimum_samples": MIN_SAMPLES,
            "weather_model_available": self._supports_weather_model(),
            "maximum_preheat_minutes": max_minutes,
            "outdoor_temperature_c": outdoor_c,
            "equation_variables": (
                {
                    "y": "voorspelde opwarmtijd in minuten",
                    "ΔT": "doeltemperatuur min kamertemperatuur, in °C",
                    "T_out": "buitentemperatuur in °C",
                }
                if is_dutch
                else {
                    "y": "predicted warm-up time in minutes",
                    "ΔT": "target temperature minus room temperature, in °C",
                    "T_out": "outdoor temperature in °C",
                }
            ),
            "equation_explanation": (
                "De regressie heeft minimaal 8 volledige warm-upvoorbeelden nodig. "
                "Tot die tijd gebruikt de schatter een historische stijgsnelheid, "
                "een actuele meting of de ingestelde terugvaltijd."
                if is_dutch
                else "Regression needs at least 8 completed warm-up examples. "
                "Until then, the estimator uses a historical heating rate, a recent "
                "measurement, or the configured fallback."
            ),
        }
        if model is None:
            if self.sample_count < MIN_SAMPLES:
                result["equation"] = (
                    (
                        f"Nog {MIN_SAMPLES} voorbeelden nodig "
                        f"({self.sample_count}/{MIN_SAMPLES})"
                        if is_dutch
                        else f"Need {MIN_SAMPLES} samples ({self.sample_count}/{MIN_SAMPLES})"
                    )
                )
            else:
                result["status"] = "fit_unavailable"
                result["equation"] = (
                    "Model niet beschikbaar; terugvalschatting actief"
                    if is_dutch
                    else "Model fit unavailable; using fallback estimator"
                )
            return result

        coefficients = model["coefficients"]
        correction = model["residual_correction"]
        terms = [f"{coefficients[0]:.3f}"]
        terms.append(f"{coefficients[1]:.3f} × ΔT")
        if use_weather:
            terms.append(
                f"{coefficients[2]:.3f} × ΔT × max(0, 18 − T_out)/10"
            )
        if correction > 0:
            terms.append(f"{correction:.3f}")
        training_gaps = [float(sample["gap_c"]) for sample in model["training"]]
        training_durations = [float(sample["minutes"]) for sample in model["training"]]
        outdoor_samples = [
            float(sample["outdoor_c"])
            for sample in self.samples
            if sample["outdoor_c"] is not None
        ]
        result.update(
            {
                "equation": f"y = clamp(0, {max_minutes}, " + " + ".join(terms) + ")",
                "equation_explanation": (
                    (
                        f"y is de voorspelde opwarmtijd in minuten. Begin met "
                        f"{coefficients[0]:.1f} minuten en tel {coefficients[1]:.1f} "
                        "minuten op voor elke °C tussen doel- en kamertemperatuur. "
                    )
                    if is_dutch
                    else (
                        f"y is the predicted warm-up time in minutes. Start with "
                        f"{coefficients[0]:.1f} minutes and add {coefficients[1]:.1f} "
                        "minutes for each °C between target and room temperature. "
                    )
                )
                + (
                    (
                        f"Tel de koude-term op: {coefficients[2]:.1f} × ΔT × "
                        "max(0, 18 − T_out)/10. "
                    )
                    if is_dutch and use_weather
                    else (
                        f"Add the cold-weather term: {coefficients[2]:.1f} × ΔT × "
                        "max(0, 18 − T_out)/10. "
                    )
                    if use_weather
                    else ""
                )
                + (
                    (
                        f"Tel {correction:.1f} minuten op voor de typische "
                        "onderschatting van het model. "
                    )
                    if is_dutch and correction > 0
                    else (
                        f"Add {correction:.1f} minutes for the model's typical "
                        "underestimate. "
                    )
                    if correction > 0
                    else ""
                )
                + (
                    f"Begrens de uitkomst daarna op 0–{max_minutes} minuten."
                    if is_dutch
                    else f"Finally, limit the result to 0–{max_minutes} minutes."
                ),
                "intercept_minutes": coefficients[0],
                "gap_coefficient_minutes_per_c": coefficients[1],
                "weather_interaction_coefficient": coefficients[2] if use_weather else None,
                "positive_residual_correction_minutes": correction,
                "training_sample_count": len(model["training"]),
                "training_gap_range_c": [min(training_gaps), max(training_gaps)],
                "training_duration_range_minutes": [
                    min(training_durations), max(training_durations)
                ],
                "weather_sample_count": len(outdoor_samples),
                "outdoor_temperature_range_c": (
                    [min(outdoor_samples), max(outdoor_samples)]
                    if outdoor_samples
                    else None
                ),
                "training_mae_minutes": model["mae"],
                "training_rmse_minutes": model["rmse"],
                "fit_scope": "in_sample",
                "fit_scope_explanation": (
                    "De MAE en RMSE zijn berekend op dezelfde voorbeelden waarmee "
                    "het model is getraind; dit is geen onafhankelijke nauwkeurigheidstest."
                    if is_dutch
                    else "MAE and RMSE are measured on the same examples used to fit "
                    "the model; they are not an independent accuracy test."
                ),
                "intercept_explanation": (
                    f"Beginwaarde: {coefficients[0]:.1f} minuten, vóór de temperatuurkloof wordt toegepast."
                    if is_dutch
                    else f"Starting value: {coefficients[0]:.1f} minutes before applying the temperature gap."
                ),
                "gap_coefficient_explanation": (
                    f"Elke 1 °C grotere kloof telt {coefficients[1]:.1f} minuten op vóór de limiet."
                    if is_dutch
                    else f"Each additional 1 °C of gap adds {coefficients[1]:.1f} minutes before the cap."
                ),
                "residual_correction_explanation": (
                    f"Er wordt {correction:.1f} minuut toegevoegd om de typische onderschatting van het model te corrigeren."
                    if is_dutch
                    else f"Adds {correction:.1f} minutes to correct the model's typical underestimation."
                ),
                "weather_interaction_explanation": (
                    (
                        f"Bij buitentemperaturen onder 18 °C voegt de koude-term "
                        f"{coefficients[2]:.1f} minuten toe per 1 °C kloof en per "
                        "10 °C dat het buiten kouder is dan 18 °C."
                    )
                    if is_dutch and use_weather
                    else (
                        f"Below 18 °C outdoors, the cold-weather term adds "
                        f"{coefficients[2]:.1f} minutes per 1 °C gap and per "
                        "10 °C that it is colder than 18 °C."
                    )
                    if use_weather
                    else None
                ),
                "clamp_explanation": (
                    f"De uiteindelijke waarde wordt begrensd tussen 0 en {max_minutes} minuten."
                    if is_dutch
                    else f"The final value is limited to between 0 and {max_minutes} minutes."
                ),
            }
        )
        return result

    def _fit_model(
        self, use_weather: bool, max_minutes: int
    ) -> dict[str, Any] | None:
        """Fit the same constrained model used by predictions."""
        valid = [sample for sample in self.samples if sample["gap_c"] is not None]
        if len(valid) < MIN_SAMPLES:
            return None
        weather_samples = [sample for sample in valid if sample["outdoor_c"] is not None]
        if use_weather and not self._supports_weather_model():
            return None
        training = weather_samples if use_weather else valid
        if len(training) < MIN_SAMPLES:
            return None

        if use_weather:
            rows = [
                [
                    1.0,
                    float(sample["gap_c"]),
                    self._weather_load(float(sample["gap_c"]), float(sample["outdoor_c"])),
                ]
                for sample in training
            ]
        else:
            rows = [[1.0, float(sample["gap_c"])] for sample in training]
        coefficients = _ridge_fit(
            rows, [float(sample["minutes"]) for sample in training]
        )
        if coefficients is None:
            return None
        # More temperature gap or colder weather must never lower the lead time.
        for index in range(1, len(coefficients)):
            coefficients[index] = max(0.0, coefficients[index])

        residuals = [
            float(sample["minutes"])
            - sum(coefficient * feature for coefficient, feature in zip(coefficients, row))
            for sample, row in zip(training, rows)
        ]
        correction = max(0.0, median(residuals))
        errors = [
            min(
                float(max_minutes),
                max(
                    0.0,
                    sum(coefficient * feature for coefficient, feature in zip(coefficients, row))
                    + correction,
                ),
            )
            - float(sample["minutes"])
            for sample, row in zip(training, rows)
        ]
        mae = sum(abs(error) for error in errors) / len(errors)
        rmse = (sum(error * error for error in errors) / len(errors)) ** 0.5
        return {
            "training": training,
            "coefficients": coefficients,
            "residual_correction": correction,
            "mae": mae,
            "rmse": rmse,
        }

    def has_weather_model(self, outdoor_c: float | None) -> bool:
        """Whether the available training set supports an outdoor-temperature fit."""
        return outdoor_c is not None and self._supports_weather_model()

    def _supports_weather_model(self) -> bool:
        """Whether enough outdoor samples span the range needed for weather fitting."""
        samples = [sample for sample in self.samples if sample["outdoor_c"] is not None]
        return (
            len(samples) >= MIN_SAMPLES
            and max(float(sample["outdoor_c"]) for sample in samples)
            - min(float(sample["outdoor_c"]) for sample in samples)
            >= 3.0
        )

    @staticmethod
    def _weather_load(gap_c: float, outdoor_c: float) -> float:
        """Scale cold outdoor conditions into a modest interaction feature."""
        return gap_c * max(0.0, 18.0 - outdoor_c) / 10.0


def _ridge_fit(rows: list[list[float]], targets: list[float]) -> list[float] | None:
    """Solve a tiny ridge-regression system with Gaussian elimination."""
    width = len(rows[0])
    matrix = [[0.0 for _ in range(width + 1)] for _ in range(width)]
    for row, target in zip(rows, targets):
        for i in range(width):
            for j in range(width):
                matrix[i][j] += row[i] * row[j]
            matrix[i][width] += row[i] * target
    for index in range(1, width):
        matrix[index][index] += 1e-3

    for pivot in range(width):
        best = max(range(pivot, width), key=lambda row: abs(matrix[row][pivot]))
        if abs(matrix[best][pivot]) < 1e-10:
            return None
        matrix[pivot], matrix[best] = matrix[best], matrix[pivot]
        scale = matrix[pivot][pivot]
        matrix[pivot] = [value / scale for value in matrix[pivot]]
        for row in range(width):
            if row == pivot:
                continue
            factor = matrix[row][pivot]
            matrix[row] = [
                value - factor * pivot_value
                for value, pivot_value in zip(matrix[row], matrix[pivot])
            ]
    return [matrix[index][width] for index in range(width)]
