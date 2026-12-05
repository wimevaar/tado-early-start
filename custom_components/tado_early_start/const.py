"""Constants for tado Early Start."""

DOMAIN = "tado_early_start"
CONF_CLIMATE_ENTITY = "climate_entity"
CONF_TEMPERATURE_SENSOR = "temperature_sensor"
CONF_OUTDOOR_TEMPERATURE_SENSOR = "outdoor_temperature_sensor"
CONF_HISTORY_TRAINING_ENABLED = "history_training_enabled"
CONF_HISTORY_DAYS = "history_days"
CONF_FALLBACK_MINUTES_PER_DEGREE = "fallback_minutes_per_degree"
CONF_MAX_LEAD_MINUTES = "max_lead_minutes"

DEFAULT_FALLBACK_MINUTES_PER_DEGREE = 12.0
DEFAULT_MAX_LEAD_MINUTES = 180
DEFAULT_HISTORY_DAYS = 30
UPDATE_INTERVAL_SECONDS = 60

SERVICE_SCHEDULE = "schedule"
SERVICE_CANCEL = "cancel"
ATTR_READY_AT = "ready_at"
ATTR_TARGET_TEMPERATURE = "target_temperature"
