"""Config flow for tado Early Start."""

from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er, selector

from .hijack_adapter import HijackRoom
from .const import (
    CONF_CLIMATE_ENTITY,
    CONF_CALENDAR_ENTITY,
    CONF_CALENDAR_REFRESH_BUTTON,
    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
    CONF_AUXILIARY_HEATING_ENTITY,
    CONF_DRY_RUN,
    CONF_FALLBACK_MINUTES_PER_DEGREE,
    CONF_HISTORY_DAYS,
    CONF_HISTORY_TRAINING_ENABLED,
    CONF_MAX_LEAD_MINUTES,
    CONF_OUTDOOR_TEMPERATURE_SENSOR,
    CONF_TEMPERATURE_SENSOR,
    DEFAULT_FALLBACK_MINUTES_PER_DEGREE,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MAX_LEAD_MINUTES,
    DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
    DOMAIN,
)


class TadoEarlyStartConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Add one room to early-start management."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        """Select the tado climate and a room temperature sensor."""
        errors = {}
        if user_input is not None:
            if self.hass.states.get(user_input[CONF_CLIMATE_ENTITY]) is None:
                errors["base"] = "climate_not_found"
            elif self.hass.states.get(user_input[CONF_TEMPERATURE_SENSOR]) is None:
                errors["base"] = "sensor_not_found"
            elif (
                user_input.get(CONF_CALENDAR_ENTITY)
                and self.hass.states.get(user_input[CONF_CALENDAR_ENTITY]) is None
            ):
                errors["base"] = "calendar_not_found"
            elif (
                user_input.get(CONF_CALENDAR_REFRESH_BUTTON)
                and self.hass.states.get(user_input[CONF_CALENDAR_REFRESH_BUTTON]) is None
            ):
                errors["base"] = "button_not_found"
            elif (
                user_input.get(CONF_AUXILIARY_HEATING_ENTITY)
                and self.hass.states.get(user_input[CONF_AUXILIARY_HEATING_ENTITY]) is None
            ):
                errors["base"] = "auxiliary_heater_not_found"
            else:
                await self.async_set_unique_id(user_input[CONF_CLIMATE_ENTITY])
                self._abort_if_unique_id_configured()
                self._async_abort_entries_match(
                    {CONF_CLIMATE_ENTITY: user_input[CONF_CLIMATE_ENTITY]}
                )
                return self.async_create_entry(
                    title=user_input[CONF_CLIMATE_ENTITY].replace("climate.", ""),
                    data=user_input,
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_CLIMATE_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="climate")
                ),
                vol.Required(CONF_TEMPERATURE_SENSOR): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
                ),
                vol.Optional(CONF_CALENDAR_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="calendar")
                ),
                vol.Optional(CONF_CALENDAR_REFRESH_BUTTON): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="button")
                ),
                vol.Optional(
                    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                    default=DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
                ): vol.All(vol.Coerce(int), vol.Range(min=5, max=360)),
                vol.Optional(CONF_AUXILIARY_HEATING_ENTITY): vol.Any(
                    None,
                    selector.EntitySelector(
                        selector.EntitySelectorConfig(domain=["climate", "switch", "input_boolean"])
                    ),
                ),
                vol.Optional(CONF_DRY_RUN, default=False): selector.BooleanSelector(),
                vol.Optional(CONF_OUTDOOR_TEMPERATURE_SENSOR): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor", "weather"])
                ),
                vol.Required(CONF_HISTORY_TRAINING_ENABLED, default=True): selector.BooleanSelector(),
                vol.Required(CONF_HISTORY_DAYS, default=DEFAULT_HISTORY_DAYS): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=90)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return TadoEarlyStartOptionsFlow()


class TadoEarlyStartOptionsFlow(config_entries.OptionsFlow):
    """Tune the estimate fallback and outdoor sensor."""

    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input.get("active_control"):
                registry = er.async_get(self.hass)
                binding = self.config_entry.options.get("confirmed_climate_id")
                existing = registry.async_get(binding) if binding else None
                climate = existing.entity_id if existing else self.config_entry.data[CONF_CLIMATE_ENTITY]
                hijack = HijackRoom(self.hass, climate)
                entry = hijack.registry_entry
                gates = [self.hass.states.get(user_input.get(key, "")) for key in ("home_permission_entity", "operator_gate_entity")]
                if not entry or not self.hass.services.has_service("tado_hijack", "set_mode"):
                    errors["base"] = "missing_hijack"
                elif len({gate.entity_id for gate in gates if gate}) != 2 or any(
                    gate is None or gate.state not in ("on", "off") for gate in gates
                ):
                    errors["base"] = "missing_gates"
                else:
                    user_input["confirmed_climate_id"] = entry.id
            if not errors:
                return self.async_create_entry(title="", data=user_input)
        schema = vol.Schema(
            {
                vol.Optional("enable_plan_refresh", default=self.config_entry.options.get("enable_plan_refresh", False)):
                    selector.BooleanSelector(),
                vol.Optional("active_control", default=self.config_entry.options.get("active_control", False)):
                    selector.BooleanSelector(),
                vol.Optional("home_permission_entity"):
                    selector.EntitySelector(selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean", "switch"])),
                vol.Optional("operator_gate_entity"):
                    selector.EntitySelector(selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean", "switch"])),
                vol.Required(
                    CONF_FALLBACK_MINUTES_PER_DEGREE,
                    default=self.config_entry.options.get(
                        CONF_FALLBACK_MINUTES_PER_DEGREE,
                        DEFAULT_FALLBACK_MINUTES_PER_DEGREE,
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=60)),
                vol.Required(
                    CONF_MAX_LEAD_MINUTES,
                    default=self.config_entry.options.get(
                        CONF_MAX_LEAD_MINUTES, DEFAULT_MAX_LEAD_MINUTES
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=15, max=360)),
                vol.Optional(
                    CONF_CALENDAR_ENTITY,
                    default=self.config_entry.options.get(
                        CONF_CALENDAR_ENTITY,
                        self.config_entry.data.get(CONF_CALENDAR_ENTITY),
                    ),
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="calendar")),
                vol.Optional(
                    CONF_CALENDAR_REFRESH_BUTTON,
                    default=self.config_entry.options.get(
                        CONF_CALENDAR_REFRESH_BUTTON,
                        self.config_entry.data.get(CONF_CALENDAR_REFRESH_BUTTON),
                    ),
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="button")),
                vol.Required(
                    CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                    default=self.config_entry.options.get(
                        CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                        self.config_entry.data.get(
                            CONF_CALENDAR_REFRESH_INTERVAL_MINUTES,
                            DEFAULT_CALENDAR_REFRESH_INTERVAL_MINUTES,
                        ),
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=5, max=360)),
                vol.Optional(
                    CONF_AUXILIARY_HEATING_ENTITY,
                    default=self.config_entry.options.get(
                        CONF_AUXILIARY_HEATING_ENTITY,
                        self.config_entry.data.get(CONF_AUXILIARY_HEATING_ENTITY),
                    ),
                ): vol.Any(
                    None,
                    selector.EntitySelector(
                        selector.EntitySelectorConfig(domain=["climate", "switch", "input_boolean"])
                    ),
                ),
                vol.Required(
                    CONF_DRY_RUN,
                    default=self.config_entry.options.get(
                        CONF_DRY_RUN, self.config_entry.data.get(CONF_DRY_RUN, False)
                    ),
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_OUTDOOR_TEMPERATURE_SENSOR,
                    default=self.config_entry.options.get(
                        CONF_OUTDOOR_TEMPERATURE_SENSOR,
                        self.config_entry.data.get(CONF_OUTDOOR_TEMPERATURE_SENSOR),
                    ),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor", "weather"])
                ),
                vol.Required(
                    CONF_HISTORY_TRAINING_ENABLED,
                    default=self.config_entry.options.get(
                        CONF_HISTORY_TRAINING_ENABLED,
                        self.config_entry.data.get(CONF_HISTORY_TRAINING_ENABLED, True),
                    ),
                ): selector.BooleanSelector(),
                vol.Required(
                    CONF_HISTORY_DAYS,
                    default=self.config_entry.options.get(
                        CONF_HISTORY_DAYS,
                        self.config_entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS),
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=90)),
            }
        )
        suggested = {**self.config_entry.options, **(user_input or {})}
        return self.async_show_form(
            step_id="init", data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )
