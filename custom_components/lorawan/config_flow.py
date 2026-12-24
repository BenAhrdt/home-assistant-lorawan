"""Config flow for the LoRaWAN integration."""

from __future__ import annotations

import asyncio
import colorsys
import logging
import uuid
from copy import deepcopy

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.helpers.selector import ColorRGBSelector
from paho.mqtt import client as mqtt_client

from .const import (
    CONF_CONNECTION_COLOR,
    CONF_CREATE_RAW_SENSORS,
    CONF_CREATE_REMAINING_SENSORS,
    CONF_DEVICE_CREATE_RAW_SENSORS,
    CONF_DEVICE_CREATE_REMAINING_SENSORS,
    CONF_DEVICE_OFFLINE_AFTER_HOURS,
    CONF_DOWNLINK_PROFILES,
    CONF_KNOWN_DEFAULT_PROFILE_TYPES,
    CONF_OFFLINE_AFTER_HOURS,
    CONF_RESTORE_DEFAULT_PROFILES_ON_START,
    CONF_SSL,
    DEFAULT_CONNECTION_COLOR,
    DEFAULT_MQTT_PORT,
    DEFAULT_NAME,
    DEFAULT_OFFLINE_AFTER_HOURS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class LoRaWANConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for LoRaWAN."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        """Create a LoRaWAN config entry."""
        errors = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if _name_in_use(self.hass, name):
                errors[CONF_NAME] = "name_exists"
            elif await _async_test_mqtt_connection(user_input):
                user_input[CONF_NAME] = name
                entries = self.hass.config_entries.async_entries(DOMAIN)
                shared_downlinks = {
                    key: deepcopy(entries[0].data[key])
                    for key in (
                        CONF_DOWNLINK_PROFILES,
                        CONF_RESTORE_DEFAULT_PROFILES_ON_START,
                        CONF_KNOWN_DEFAULT_PROFILE_TYPES,
                    )
                    if entries and key in entries[0].data
                }
                return self.async_create_entry(
                    title=_entry_title(
                        user_input[CONF_NAME], user_input[CONF_CONNECTION_COLOR]
                    ),
                    data={
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        CONF_SSL: user_input[CONF_SSL],
                        CONF_CONNECTION_COLOR: user_input[CONF_CONNECTION_COLOR],
                        CONF_USERNAME: user_input.get(CONF_USERNAME, ""),
                        CONF_PASSWORD: user_input.get(CONF_PASSWORD, ""),
                        CONF_CREATE_RAW_SENSORS: user_input[CONF_CREATE_RAW_SENSORS],
                        CONF_CREATE_REMAINING_SENSORS: user_input[
                            CONF_CREATE_REMAINING_SENSORS
                        ],
                        CONF_OFFLINE_AFTER_HOURS: user_input[
                            CONF_OFFLINE_AFTER_HOURS
                        ],
                        CONF_DEVICE_OFFLINE_AFTER_HOURS: {},
                        CONF_DEVICE_CREATE_RAW_SENSORS: {},
                        CONF_DEVICE_CREATE_REMAINING_SENSORS: {},
                        CONF_DOWNLINK_PROFILES: [],
                        **shared_downlinks,
                    },
                )
            else:
                errors["base"] = "cannot_connect"

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_HOST): vol.All(str, vol.Length(min=1)),
                vol.Required(CONF_PORT, default=DEFAULT_MQTT_PORT): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=65535),
                ),
                vol.Required(CONF_SSL, default=False): bool,
                vol.Required(
                    CONF_CONNECTION_COLOR,
                    default=DEFAULT_CONNECTION_COLOR,
                ): ColorRGBSelector(),
                vol.Optional(CONF_USERNAME, default=""): str,
                vol.Optional(CONF_PASSWORD, default=""): str,
                vol.Required(CONF_CREATE_RAW_SENSORS, default=True): bool,
                vol.Required(CONF_CREATE_REMAINING_SENSORS, default=False): bool,
                vol.Required(
                    CONF_OFFLINE_AFTER_HOURS,
                    default=DEFAULT_OFFLINE_AFTER_HOURS,
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=8760),
                ),
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        """Return the options flow."""
        return LoRaWANOptionsFlow(config_entry)


class LoRaWANOptionsFlow(config_entries.OptionsFlow):
    """Handle LoRaWAN options."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(self, user_input=None):
        """Manage LoRaWAN options."""
        current = dict(self._config_entry.data)
        current.update(self._config_entry.options)
        errors = {}

        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if _name_in_use(self.hass, name, self._config_entry.entry_id):
                errors[CONF_NAME] = "name_exists"
            elif await _async_test_mqtt_connection(user_input):
                user_input[CONF_NAME] = name
                # Keep every existing LoRaWAN setting, including composed
                # entities and legacy tile data.  Options must never silently
                # erase a device configuration.
                data = deepcopy(current)
                data.update(
                    {
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        CONF_SSL: user_input[CONF_SSL],
                        CONF_CONNECTION_COLOR: user_input[CONF_CONNECTION_COLOR],
                        CONF_USERNAME: user_input.get(CONF_USERNAME, ""),
                        CONF_PASSWORD: user_input.get(CONF_PASSWORD, ""),
                        CONF_CREATE_RAW_SENSORS: user_input[
                            CONF_CREATE_RAW_SENSORS
                        ],
                        CONF_CREATE_REMAINING_SENSORS: user_input[
                            CONF_CREATE_REMAINING_SENSORS
                        ],
                        CONF_OFFLINE_AFTER_HOURS: user_input[
                            CONF_OFFLINE_AFTER_HOURS
                        ],
                        CONF_DEVICE_OFFLINE_AFTER_HOURS: current.get(
                            CONF_DEVICE_OFFLINE_AFTER_HOURS, {}
                        ),
                        CONF_DEVICE_CREATE_RAW_SENSORS: current.get(
                            CONF_DEVICE_CREATE_RAW_SENSORS, {}
                        ),
                        CONF_DEVICE_CREATE_REMAINING_SENSORS: current.get(
                            CONF_DEVICE_CREATE_REMAINING_SENSORS, {}
                        ),
                        CONF_DOWNLINK_PROFILES: current.get(
                            CONF_DOWNLINK_PROFILES, []
                        ),
                    }
                )
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    title=_entry_title(
                        user_input[CONF_NAME], user_input[CONF_CONNECTION_COLOR]
                    ),
                    data=data,
                    options={},
                )
                return self.async_create_entry(title="", data={})
            else:
                errors["base"] = "cannot_connect"

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_NAME,
                    default=current.get(CONF_NAME, self._config_entry.title),
                ): str,
                vol.Required(
                    CONF_HOST,
                    default=current.get(CONF_HOST, ""),
                ): vol.All(str, vol.Length(min=1)),
                vol.Required(
                    CONF_PORT,
                    default=current.get(CONF_PORT, DEFAULT_MQTT_PORT),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=65535),
                ),
                vol.Required(CONF_SSL, default=current.get(CONF_SSL, False)): bool,
                vol.Required(
                    CONF_CONNECTION_COLOR,
                    default=current.get(
                        CONF_CONNECTION_COLOR,
                        DEFAULT_CONNECTION_COLOR,
                    ),
                ): ColorRGBSelector(),
                vol.Optional(
                    CONF_USERNAME,
                    default=current.get(CONF_USERNAME, ""),
                ): str,
                vol.Optional(
                    CONF_PASSWORD,
                    default=current.get(CONF_PASSWORD, ""),
                ): str,
                vol.Required(
                    CONF_CREATE_RAW_SENSORS,
                    default=current.get(CONF_CREATE_RAW_SENSORS, True),
                ): bool,
                vol.Required(
                    CONF_CREATE_REMAINING_SENSORS,
                    default=current.get(
                        CONF_CREATE_REMAINING_SENSORS,
                        False,
                    ),
                ): bool,
                vol.Required(
                    CONF_OFFLINE_AFTER_HOURS,
                    default=current.get(
                        CONF_OFFLINE_AFTER_HOURS,
                        DEFAULT_OFFLINE_AFTER_HOURS,
                    ),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=8760),
                ),
            }
        )

        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
        )


async def _async_test_mqtt_connection(config: dict) -> bool:
    """Test MQTT authentication without subscribing or changing runtime state."""
    loop = asyncio.get_running_loop()
    connected = loop.create_future()
    client: mqtt_client.Client | None = None

    def on_connect(client, userdata, flags, result_code, *args):
        del client, userdata, flags, args
        def resolve() -> None:
            if not connected.done():
                connected.set_result(result_code == 0)

        loop.call_soon_threadsafe(resolve)

    username = config.get(CONF_USERNAME, "")
    try:
        client = _new_mqtt_client(f"home-assistant-lorawan-test-{uuid.uuid4().hex}")
        client.on_connect = on_connect
        if username:
            client.username_pw_set(username, config.get(CONF_PASSWORD) or None)
        if config.get(CONF_SSL, False):
            # Loading the system CA store can block.  Config flows execute on
            # Home Assistant's loop, so keep paho TLS setup in a worker thread.
            await asyncio.to_thread(client.tls_set)
        client.connect_timeout = 10
        connect_result = client.connect_async(
            config[CONF_HOST], config[CONF_PORT], keepalive=15
        )
        if (
            connect_result is not None
            and connect_result != mqtt_client.MQTT_ERR_SUCCESS
        ):
            return False
        loop_result = client.loop_start()
        if loop_result is not None and loop_result != mqtt_client.MQTT_ERR_SUCCESS:
            return False
        return await asyncio.wait_for(connected, timeout=10)
    except (OSError, ValueError, TimeoutError, RuntimeError):
        return False
    finally:
        if client is not None:
            try:
                await asyncio.to_thread(_stop_mqtt_client, client)
            except Exception as err:  # noqa: BLE001 - connection test cleanup is best effort
                _LOGGER.debug("MQTT config-flow client cleanup failed: %s", err)


def _stop_mqtt_client(client: mqtt_client.Client) -> None:
    """Stop a config-flow test client without blocking Home Assistant."""
    try:
        client.disconnect()
    finally:
        client.loop_stop()


def _new_mqtt_client(client_id: str) -> mqtt_client.Client:
    """Create a Paho client with the current callback API when available."""
    kwargs = {"client_id": client_id}
    callback_api_version = getattr(mqtt_client, "CallbackAPIVersion", None)
    if callback_api_version is not None:
        kwargs["callback_api_version"] = callback_api_version.VERSION2
    try:
        return mqtt_client.Client(**kwargs)
    except TypeError as err:
        if "callback_api_version" not in str(err):
            raise
        return mqtt_client.Client(client_id=client_id)


def _normalized_name(name: str) -> str:
    """Normalize a config-entry name for case-insensitive comparison."""
    return name.strip().casefold()


def _name_in_use(hass, name: str, exclude_entry_id: str | None = None) -> bool:
    """Return whether another LoRaWAN config entry already uses this name."""
    normalized = _normalized_name(name)
    return any(
        entry.entry_id != exclude_entry_id
        and _normalized_name(str(entry.data.get(CONF_NAME) or entry.title)) == normalized
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


def _entry_title(name: str, color: list[int]) -> str:
    """Prefix a config-entry title with a stable color-family emoji."""
    red, green, blue = (max(0, min(255, int(channel))) / 255 for channel in color)
    hue, saturation, value = colorsys.rgb_to_hsv(red, green, blue)
    hue *= 360
    if value < 0.2:
        emoji = "⬛"
    elif saturation < 0.12:
        emoji = "⬜" if value > 0.75 else "⬛"
    elif value < 0.55 and (hue < 55 or hue >= 345):
        emoji = "🟫"
    elif hue < 15 or hue >= 345:
        emoji = "🟥"
    elif hue < 50:
        emoji = "🟧"
    elif hue < 75:
        emoji = "🟨"
    elif hue < 170:
        emoji = "🟩"
    elif hue < 260:
        emoji = "🟦"
    else:
        emoji = "🟪"
    return f"{emoji} {name.strip()}"
