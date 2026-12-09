"""Estimated time until a room reaches its current tado target."""

from __future__ import annotations

from datetime import datetime, timedelta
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
            CalendarLastSyncSensor(coordinator, entry),
            ControlStatusSensor(coordinator, entry),
        ]
    )


class ControlStatusSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Expose the current gate or command status in the configured language."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "control_status"
    _attr_options = [
        "observation", "paused", "dry_run", "vacation_blocked", "home_unconfirmed",
        "storage_unavailable", "clock_behind", "unsupported_hijack_route",
        "quota_unavailable", "zone_not_on_schedule", "temperature_unavailable", "waiting",
        "manual_conflict", "preparing_timer", "warming", "timer_request_failed",
        "away", "away_timer_running", "away_resumed", "away_resume_failed",
    ]

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_control_status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
            manufacturer="tado", model="Early Start helper",
        )

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get("control_reason", "observation")

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data or {}
        return {
            key: data.get(key) for key in (
                "temperature_observed_at", "operator_gate_state", "warming_until",
            )
        }


class MinutesToTargetSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Publish the uncapped time to the next calendar target temperature."""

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
        data = self.coordinator.data or {}
        current_temp = data.get("current_temperature")
        target, _target_source, _target_start = self._target(data)
        if current_temp is None or target is None:
            return None
        minutes, _source = self.coordinator.estimate_minutes(
            target,
            current_temp=float(current_temp),
            outdoor_temp=data.get("outdoor_temperature"),
            apply_max_lead=False,
        )
        return minutes

    def _target(
        self, data: dict[str, Any]
    ) -> tuple[float | None, str, str | None]:
        """Use the next valid calendar block, otherwise the live Tado target."""
        if (
            data.get("calendar_entity")
            and data.get("calendar_sync_state") in {"ok", "fetch_error"}
            and data.get("calendar_next_target_temperature") is not None
        ):
            try:
                return (
                    float(data["calendar_next_target_temperature"]),
                    "next_calendar_block",
                    data.get("calendar_next_target_start"),
                )
            except (TypeError, ValueError):
                pass
        try:
            target = data.get("target_temperature")
            return (
                float(target) if target is not None else None,
                "current_tado_target",
                None,
            )
        except (TypeError, ValueError):
            return None, "unavailable", None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        target, target_source, target_start = self._target(data)
        current_temp = data.get("current_temperature")
        if current_temp is not None and target is not None:
            _minutes, estimate_source = self.coordinator.estimate_minutes(
                target,
                current_temp=float(current_temp),
                outdoor_temp=data.get("outdoor_temperature"),
                apply_max_lead=False,
            )
        else:
            estimate_source = "unavailable"
        shadow = self.coordinator.comfort_preview(current_temp, target)
        minutes = shadow["comfort_shadow_minutes"]
        ready = dt_util.parse_datetime(target_start) if isinstance(target_start, str) else None
        return {
            "current_temperature": current_temp,
            "target_temperature": target,
            "target_source": target_source,
            "next_calendar_target_start": target_start,
            "estimate_source": estimate_source,
            "maximum_preheat_minutes": self.coordinator.max_lead_minutes,
            "maximum_preheat_limit_applied": False,
            "learned_heat_rate_c_per_minute": data.get("learned_rate"),
            "outdoor_temperature": data.get("outdoor_temperature"),
            "regression_training_samples": data.get("training_samples", 0),
            "climate_entity": self.coordinator.climate_entity,
            **shadow,
            "comfort_trial_enabled": self.coordinator.comfort_trial_enabled,
            "comfort_shadow_start": (ready - timedelta(minutes=minutes)).isoformat()
            if ready is not None and minutes is not None else None,
            "comfort_shadow_exceeds_maximum": minutes > self.coordinator.max_lead_minutes
            if minutes is not None else None,
        }


class HistoryTrainingSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Show historical Recorder import state and progress."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_translation_key = "history_training"
    _attr_options = [
        "not_started", "disabled", "pending", "querying", "processing", "complete", "unavailable", "error",
    ]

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
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        diagnostics = self.coordinator.training_diagnostics
        cycle = self.coordinator.cycle_diagnostics
        closed = diagnostics.get("last_closed_cycle") or {}
        fit = diagnostics.get("last_training") or {}
        return {
            "progress_percent": int(data.get("history_training_progress", 0)),
            "events_processed": int(data.get("history_events_processed", 0)),
            "events_total": int(data.get("history_events_total", 0)),
            "new_warmup_samples": int(data.get("history_new_samples", 0)),
            "new_heating_rate_samples": int(data.get("history_new_rate_samples", 0)),
            "message": str(data.get("history_message", "")),
            "cycle_state": cycle["state"],
            "cycle_started_at": cycle.get("started_at", closed.get("started_at")),
            "cycle_duration_minutes": cycle.get("duration_minutes", closed.get("duration_minutes")),
            "cycle_delta_c": cycle.get("delta_c", closed.get("delta_c")),
            "last_cycle_ended_at": closed.get("ended_at"),
            "last_cycle_end_reason": closed.get("reason"),
            "archive_counts": diagnostics.get("archive_counts", {}),
            "rejection_counts": diagnostics.get("rejection_counts", {}),
            "training_requests": diagnostics.get("training_requests", 0),
            "last_training_at": fit.get("timestamp"),
            "last_training_result": fit.get("result"),
            "last_training_trigger": fit.get("trigger"),
            "last_training_new_duration_samples": fit.get("new_duration_samples", 0),
            "last_training_new_rate_samples": fit.get("new_rate_samples", 0),
            "published_model_version": diagnostics.get("model_version"),
            "published_model_source": diagnostics.get("model_source", "fallback"),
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
            data.get("outdoor_temperature"),
            self.coordinator.max_lead_minutes,
            getattr(self.hass.config, "language", "en") or "en",
        )
        if details["status"] != "ready" and self.coordinator.historical_rate is not None:
            minutes_per_degree = 1.0 / self.coordinator.historical_rate
            is_dutch = (getattr(self.hass.config, "language", "en") or "en").lower().startswith("nl")
            rate_samples = self.coordinator.historical_rate_sample_count
            details.update(
                {
                    "status": "historical_rate_ready",
                    "model_type": "historical_heating_rate",
                    "equation": (
                        f"y = max(0, {minutes_per_degree:.3f} × ΔT)"
                    ),
                    "equation_variables": (
                        {
                            "y": "voorspelde opwarmtijd in minuten",
                            "ΔT": "doeltemperatuur min kamertemperatuur, in °C",
                        }
                        if is_dutch
                        else {
                            "y": "predicted warm-up time in minutes",
                            "ΔT": "target temperature minus room temperature, in °C",
                        }
                    ),
                    "equation_explanation": (
                        f"De mediaan van {rate_samples} schone historische metingen is "
                        f"{self.coordinator.historical_rate:.4f} °C/min "
                        f"({self.coordinator.historical_rate * 60:.2f} °C/uur). "
                        f"De omgekeerde snelheid is {minutes_per_degree:.1f} minuten per °C. "
                        "Vermenigvuldig dit met de temperatuurkloof. De maximale opwarmtijd "
                        "begrenst alleen hoe vroeg een schema start."
                        if is_dutch
                        else (
                            f"The median of {rate_samples} clean historical measurements is "
                            f"{self.coordinator.historical_rate:.4f} °C/min "
                            f"({self.coordinator.historical_rate * 60:.2f} °C/hour). "
                            f"Its reciprocal is {minutes_per_degree:.1f} minutes per °C. "
                            "Multiply that by the temperature gap. The maximum preheat "
                            "setting only limits how early a schedule starts."
                        )
                    ),
                }
            )
        # Keep the fitted equation available for diagnostics, while making the
        # sensor state show the estimator that currently produced the estimate.
        details["fitted_model_equation"] = details["equation"]
        current_estimate_status = (self.coordinator.data or {}).get(
            "rate_source", "fallback"
        )
        details["learned_heat_rate_c_per_minute"] = (self.coordinator.data or {}).get(
            "learned_rate"
        )
        details["historical_rate_sample_count"] = (
            self.coordinator.historical_rate_sample_count
        )
        details["historical_heat_rate_c_per_minute"] = self.coordinator.historical_rate
        details["current_estimate_status"] = current_estimate_status
        is_dutch = (getattr(self.hass.config, "language", "en") or "en").lower().startswith("nl")
        data = self.coordinator.data or {}
        current_temp = data.get("current_temperature")
        target_temp = data.get("target_temperature")
        gap = (
            max(0.0, float(target_temp) - float(current_temp))
            if current_temp is not None and target_temp is not None
            else None
        )
        details["current_temperature_gap_c"] = gap
        if current_estimate_status in ("comfort_history", "comfort_trajectory"):
            source = current_estimate_status
        elif details["status"] == "ready":
            source = "weather_regression" if details["model_type"] == "weather_interaction" else "regression"
        elif self.coordinator.historical_rate is not None:
            source = "historical_heating_rate"
        elif self.coordinator._learned_rate() is not None:
            source = "observed_heating_rate"
        else:
            source = "fallback"
        details["active_estimator"] = source
        equation = details["fitted_model_equation"]
        explanation = ""
        if source == "comfort_trajectory":
            equation = "ΔT / Δt = a + b × (T_target − T_room)"
            explanation = (
                "Leert de stijgsnelheid uit volledige en gedeeltelijke opwarmtrajecten."
                if is_dutch else "Learns the temperature change from completed and partial warm-ups."
            )
        elif source == "comfort_history":
            equation = "P80"
            explanation = (
                "Het 80e percentiel van waargenomen opwarmtijden tot 0,2 °C onder het setpoint."
                if is_dutch else "The 80th percentile of observed warm-up times to 0.2 °C below setpoint."
            )
        elif source in ("regression", "weather_regression") and details["status"] == "ready":
            if current_estimate_status == "already_at_temperature":
                explanation = (
                    "The fitted equation remains shown above; the current Tado target is already reached."
                    if not is_dutch
                    else "De getoonde formule blijft staan; de huidige Tado-doelwaarde is al bereikt."
                )
            else:
                estimate = data.get("minutes_to_target")
                explanation = (
                    f"The regression model gives {estimate} minutes for the current conditions."
                    if not is_dutch
                    else f"Het regressiemodel schat voor de huidige omstandigheden {estimate} minuten."
                )
        elif source in ("observed_heating_rate", "historical_heating_rate"):
            rate = (
                data.get("learned_rate")
                if source == "observed_heating_rate"
                else self.coordinator.historical_rate
            )
            if rate:
                minutes_per_degree = 1.0 / float(rate)
                equation = (
                    f"y = max(0, {minutes_per_degree:.3f} × ΔT)"
                )
                if gap is not None:
                    uncapped = minutes_per_degree * gap
                    estimate = uncapped
                    explanation = (
                        f"{minutes_per_degree:.1f} minutes per °C × {gap:.2f} °C gap = "
                        f"{estimate:.1f} minutes."
                        if not is_dutch
                        else f"{minutes_per_degree:.1f} minuten per °C × een kloof van "
                        f"{gap:.2f} °C = {estimate:.1f} minuten."
                    )
                if source == "historical_heating_rate":
                    details["equation_explanation"] = (
                        f"The reciprocal of the median of {self.coordinator.historical_rate_sample_count} "
                        f"clean historical temperature rises ({float(rate):.4f} °C/min) gives "
                        f"{minutes_per_degree:.1f} minutes per °C."
                        if not is_dutch
                        else f"Het omgekeerde van de mediaan van "
                        f"{self.coordinator.historical_rate_sample_count} schone historische "
                        f"temperatuurstijgingen ({float(rate):.4f} °C/min) is "
                        f"{minutes_per_degree:.1f} minuten per °C."
                    )
        else:
            rate = self.coordinator.fallback_minutes_per_degree
            equation = f"y = max(0, {rate:.3f} × ΔT)"
            if gap is not None:
                estimate = rate * gap
                explanation = (
                    f"Fallback: {rate:.1f} minutes per °C × {gap:.2f} °C gap; "
                    f"the result is {estimate:.1f} minutes."
                    if not is_dutch
                    else f"Terugval: {rate:.1f} minuten per °C × een kloof van "
                    f"{gap:.2f} °C = {estimate:.1f} minuten."
                )
        details["equation"] = equation
        details["active_estimator_equation"] = equation
        if explanation:
            details["active_estimator_explanation"] = explanation
        return details

    @property
    def native_value(self) -> str:
        details = self._model_details()
        return str(details["active_estimator_equation"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        details = self._model_details()
        is_dutch = (getattr(self.hass.config, "language", "en") or "en").lower().startswith("nl")
        if details["model_type"] == "historical_heating_rate":
            details["sample_count_explanation"] = (
                f"{details['sample_count']} completed warm-up example(s) for regression; "
                f"{self.coordinator.historical_rate_sample_count} separate historical "
                "temperature-rise measurements for the rate model."
                if not is_dutch
                else (
                    f"{details['sample_count']} volledige warm-upvoorbeelden voor regressie; "
                    f"{self.coordinator.historical_rate_sample_count} aparte historische "
                    "temperatuurstijgingen voor het snelheidsmodel."
                )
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
        data = self.coordinator.data or {}
        attributes: dict[str, Any] = {
            "control_reason": data.get("control_reason"),
            "paused": data.get("control_paused", False),
            "operator_gate_state": data.get("operator_gate_state"),
            "temperature_observed_at": data.get("temperature_observed_at"),
            "last_manual_action": data.get("last_manual_action"),
            "last_manual_action_at": data.get("last_manual_action_at"),
            "last_manual_action_schedules_affected": data.get(
                "last_manual_action_schedules_affected", 0
            ),
        }
        if schedule is None:
            return attributes
        ready_at = schedule.get("ready_at")
        attributes.update(
            {
                "target_temperature": schedule.get("target_temperature"),
                "ready_at": ready_at.isoformat()
                if isinstance(ready_at, datetime)
                else None,
                "proposed_start_at": schedule["proposed_start_at"].isoformat(),
                "proposed_lead_minutes": schedule.get("proposed_lead_minutes"),
                "execution_lead_minutes": schedule.get("execution_lead_minutes"),
                "estimate_source": schedule.get("estimate_source"),
                "schedule_control_reason": schedule.get("control_reason"),
                "last_calculated_at": schedule.get("last_calculated_at"),
                "schedule_source": schedule.get("schedule_source", "manual"),
                "schedule_status": schedule.get("status"),
                "dry_run": bool(schedule.get("dry_run", False)),
                "climate_entity": schedule.get("climate_entity"),
            }
        )
        return attributes


class CalendarLastSyncSensor(CoordinatorEntity[EarlyStartCoordinator], SensorEntity):
    """Show when the selected calendar was last synchronized successfully."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-clock"
    _attr_translation_key = "calendar_last_sync"

    def __init__(self, coordinator: EarlyStartCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_calendar_sync"
        self._attr_name = "Calendar last sync"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="tado",
            model="Early Start helper",
        )

    @property
    def native_value(self) -> datetime | None:
        value = (self.coordinator.data or {}).get("calendar_last_sync")
        if isinstance(value, datetime):
            return dt_util.as_utc(value)
        return dt_util.parse_datetime(value) if isinstance(value, str) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "sync_status": data.get("calendar_sync_state", "not_configured"),
            "fetch_status": data.get("calendar_fetch_status", "cache_only"),
            "message": data.get("calendar_sync_message", "Waiting for the first calendar check."),
            "calendar_entity": data.get("calendar_entity"),
            "event_count": data.get("calendar_event_count", 0),
            "invalid_event_count": data.get("calendar_invalid_event_count", 0),
            "last_fetch_attempt": data.get("calendar_last_fetch_attempt"),
            "last_fetch_success": data.get("calendar_last_fetch_success"),
            "last_fetch_error": data.get("calendar_last_fetch_error"),
        }
