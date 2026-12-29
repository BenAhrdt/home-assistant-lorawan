"""Sensor platform for LoRaWAN."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .assigner import assign_value
from .const import DOMAIN, SIGNAL_ADD_SENSOR
from .entity import LoRaWANEntity, state_value
from .entity_migrations import migrate_last_open_duration_units
from .runtime import LoRaWANRuntime, add_runtime_listener
from .schedule_entity import setup_schedule_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up LoRaWAN sensors."""
    runtime: LoRaWANRuntime = hass.data[DOMAIN][entry.entry_id]
    migrate_last_open_duration_units(er.async_get(hass), entry.entry_id)
    setup_schedule_entities(runtime, entry, async_add_entities, "sensor")
    added: set[str] = set()

    @callback
    def add_entity(entity_key: str) -> None:
        if entity_key in added:
            return
        if runtime.get_value(entity_key) is None:
            return
        added.add(entity_key)
        async_add_entities([LoRaWANSensor(runtime, entity_key)])

    for entity_key in runtime.entities_for_platform("sensor"):
        add_entity(entity_key)

    entry.async_on_unload(
        add_runtime_listener(
            hass, SIGNAL_ADD_SENSOR, entry.entry_id, add_entity, runtime=runtime
        )
    )


class LoRaWANSensor(LoRaWANEntity, SensorEntity):
    """A LoRaWAN sensor entity."""

    @property
    def suggested_display_precision(self) -> int | None:
        """Show numeric decoder values with suitable precision by default."""
        value = self.value
        if value is None or isinstance(value.value, bool):
            return None
        if not isinstance(value.value, (int, float)):
            return None
        return 0 if self.native_unit_of_measurement in {"%", "min", "s"} else 2

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        value = self.value
        if value is None:
            return None
        return state_value(value.value)

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the assigned unit for this value."""
        return assign_value("sensor", self.device, self.value).unit

    @property
    def device_class(self) -> str | None:
        """Return the assigned sensor device class."""
        return assign_value("sensor", self.device, self.value).device_class

    @property
    def state_class(self) -> str | None:
        """Return the assigned state class."""
        return assign_value("sensor", self.device, self.value).state_class

    @property
    def entity_category(self) -> EntityCategory | None:
        """Mark raw payload sensors as diagnostic."""
        value = self.value
        if value and (
            value.key.startswith("raw_")
            or value.key.startswith("downlink_raw_")
            or value.key.startswith("remaining_")
            or value.key.startswith("downlink_")
        ):
            return EntityCategory.DIAGNOSTIC
        return None
