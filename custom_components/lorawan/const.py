"""Constants for the LoRaWAN integration."""

from __future__ import annotations

DOMAIN = "lorawan"
EVENT_ENTITIES_UPDATED = f"{DOMAIN}_entities_updated"


def device_identifier(entry_id: str, dev_eui: str) -> str:
    """Return an identifier unique to one device and config entry."""
    return f"{entry_id}_{dev_eui}"

PLATFORMS = [
    "sensor",
    "binary_sensor",
    "number",
    "select",
    "switch",
    "button",
    "text",
    "climate",
    "cover",
    "light",
    "humidifier",
    "lock",
    "lawn_mower",
    "vacuum",
]

CONF_CREATE_RAW_SENSORS = "create_raw_sensors"
CONF_CREATE_REMAINING_SENSORS = "create_remaining_sensors"
CONF_DEVICE_OFFLINE_AFTER_HOURS = "device_offline_after_hours"
CONF_DEVICE_CREATE_RAW_SENSORS = "device_create_raw_sensors"
CONF_DEVICE_CREATE_REMAINING_SENSORS = "device_create_remaining_sensors"
CONF_DEVICE_TILE_VALUES = "device_tile_values"
CONF_DEVICE_CLIMATE_ENTITIES = "device_climate_entities"
CONF_DEVICE_COVER_ENTITIES = "device_cover_entities"
CONF_DEVICE_LIGHT_ENTITIES = "device_light_entities"
CONF_DEVICE_HUMIDIFIER_ENTITIES = "device_humidifier_entities"
CONF_DEVICE_LOCK_ENTITIES = "device_lock_entities"
CONF_DEVICE_LAWN_MOWER_ENTITIES = "device_lawn_mower_entities"
CONF_DEVICE_VACUUM_ENTITIES = "device_vacuum_entities"
CONF_DOWNLINK_PROFILES = "downlink_profiles"
CONF_RESTORE_DEFAULT_PROFILES_ON_START = "restore_default_profiles_on_start"
CONF_KNOWN_DEFAULT_PROFILE_TYPES = "known_default_profile_types"
CONF_OFFLINE_AFTER_HOURS = "offline_after_hours"
CONF_SSL = "ssl"
CONF_CONNECTION_COLOR = "connection_color"

DEFAULT_NAME = "LoRaWAN"
DEFAULT_MQTT_PORT = 1883
DEFAULT_OFFLINE_AFTER_HOURS = 25
DEFAULT_CONNECTION_COLOR = [3, 169, 244]

DEFAULT_TOPIC_FILTERS = [
    "v3/+/devices/+/+",
    "v3/+/devices/+/down/+",
    "application/+/device/+/event/+",
    "application/+/device/+/command/down",
]

SIGNAL_ADD_SENSOR = f"{DOMAIN}_add_sensor"
SIGNAL_ADD_BINARY_SENSOR = f"{DOMAIN}_add_binary_sensor"
SIGNAL_ADD_DOWNLINK_CONTROL = f"{DOMAIN}_add_downlink_control"
SIGNAL_REMOVE_DOWNLINK_CONTROL = f"{DOMAIN}_remove_downlink_control"
SIGNAL_DEVICE_ADDED = f"{DOMAIN}_device_added"
SIGNAL_UPDATE_ENTITY = f"{DOMAIN}_update_entity"
SIGNAL_UPDATE_DOWNLINK_CONTROLS = f"{DOMAIN}_update_downlink_controls"
SIGNAL_UPDATE_COMPOSITE_ENTITIES = f"{DOMAIN}_update_composite_entities"


def signal_for_entry(signal: str, entry_id: str) -> str:
    """Return a dispatcher signal private to one config entry."""
    return f"{signal}_{entry_id}"
