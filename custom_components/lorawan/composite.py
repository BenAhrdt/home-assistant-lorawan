"""Shared helpers for user-composed LoRaWAN entities."""

from __future__ import annotations

from typing import Any

from homeassistant.const import STATE_ON
from homeassistant.core import Event, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    DOMAIN,
    SIGNAL_UPDATE_COMPOSITE_ENTITIES,
    SIGNAL_UPDATE_ENTITY,
    device_identifier,
    signal_for_entry,
)


class LoRaWANCompositeEntity:
    """Mixin that connects a composed entity to source entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def _init_composite(self, runtime, dev_eui: str, definition: dict, domain: str) -> None:
        self.runtime = runtime
        self.dev_eui = dev_eui
        self.definition = definition
        self._attr_unique_id = (
            f"{runtime.entry.entry_id}_{dev_eui}_{domain}_{definition['id']}"
        )

    @property
    def device_info(self) -> DeviceInfo:
        return {
            "identifiers": {
                (DOMAIN, device_identifier(self.runtime.entry.entry_id, self.dev_eui))
            }
        }

    @property
    def available(self) -> bool:
        return self.runtime.is_device_online(self.dev_eui)

    async def async_added_to_hass(self) -> None:
        entity_ids = {
            value
            for key, value in self.definition.items()
            if key.endswith("_entity_id") and isinstance(value, str) and value
        }
        if entity_ids:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, entity_ids, self._async_composite_source_changed
                )
            )
        self.async_on_remove(
            self.runtime.add_dispatcher_listener(
                signal_for_entry(SIGNAL_UPDATE_ENTITY, self.runtime.entry.entry_id),
                self._async_runtime_state_changed,
            )
        )

    @callback
    def _async_runtime_state_changed(self, entity_key: str) -> None:
        """Refresh availability when the synthetic device-online value changes."""
        if entity_key == f"{self.runtime.entry.entry_id}_{self.dev_eui}_device_online":
            self.runtime.write_entity_state(self)

    @callback
    def _async_composite_source_changed(self, _event: Event) -> None:
        self.runtime.write_entity_state(self)

    def _state(self, key: str) -> str | None:
        entity_id = self.definition.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in {"unknown", "unavailable"}:
            return None
        return state.state

    def _number(self, key: str) -> float | None:
        value = self._state(key)
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _boolean(self, key: str, invert_key: str | None = None) -> bool | None:
        value = self._state(key)
        if value is None:
            return None
        active = value == STATE_ON
        return not active if invert_key and self.definition.get(invert_key) else active

    def _options(self, key: str) -> list[str]:
        entity_id = self.definition.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        return list(state.attributes.get("options", [])) if state else []

    async def _async_command(self, key: str, action: str = "on") -> None:
        entity_id = self.definition.get(key)
        if not entity_id:
            return
        domain = entity_id.partition(".")[0]
        if domain == "button":
            service = "press"
        else:
            service = "turn_off" if action == "off" else "turn_on"
        await self.hass.services.async_call(
            domain, service, {"entity_id": entity_id}, blocking=True
        )

    async def _async_set_number(self, key: str, value: float) -> None:
        entity_id = self.definition.get(key)
        if entity_id:
            await self.hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": entity_id, "value": value},
                blocking=True,
            )

    async def _async_select(self, key: str, option: str) -> None:
        entity_id = self.definition.get(key)
        if entity_id:
            await self.hass.services.async_call(
                "select",
                "select_option",
                {"entity_id": entity_id, "option": option},
                blocking=True,
            )


def configured_entities(runtime, config: dict[str, Any], config_key: str, cls):
    """Create composed entities from all per-device definitions."""
    entities = []
    for configured_dev_eui, definitions in (config.get(config_key) or {}).items():
        dev_eui = str(configured_dev_eui).replace(":", "").replace("-", "").upper()
        if isinstance(definitions, list):
            entities.extend(
                cls(runtime, dev_eui, definition)
                for definition in definitions
                if isinstance(definition, dict) and definition.get("id")
            )
    return entities


def setup_dynamic_composed_entities(
    hass,
    entry,
    runtime,
    async_add_entities,
    config_key: str,
    domain: str,
    cls,
) -> None:
    """Set up and reconcile one composed-entity platform without a reload."""
    config = dict(entry.data)
    config.update(entry.options)
    entities: dict[str, Any] = {}
    desired = _configured_entity_map(config.get(config_key) or {})
    reconcile_task = None

    def create(key: str, item: tuple[str, dict[str, Any]]):
        dev_eui, definition = item
        return cls(runtime, dev_eui, definition)

    def add_initial() -> None:
        initial = []
        for key, item in desired.items():
            entity = create(key, item)
            entities[key] = entity
            initial.append(entity)
        if initial:
            async_add_entities(initial)

    add_initial()

    async def reconcile() -> None:
        nonlocal reconcile_task
        try:
            while True:
                current_desired = dict(desired)
                removals = [
                    key
                    for key, entity in entities.items()
                    if key not in current_desired
                    or _entity_definition(entity) != current_desired[key][1]
                    or getattr(entity, "dev_eui", None) != current_desired[key][0]
                ]
                changed_keys = set(removals)
                for key in removals:
                    entity = entities.pop(key)
                    await entity.async_remove()
                    if key not in current_desired:
                        from homeassistant.helpers import entity_registry as er

                        registry = er.async_get(hass)
                        registry_entry = registry.async_get(entity.entity_id)
                        if registry_entry is not None:
                            registry.async_remove(entity.entity_id)

                additions = []
                for key, item in current_desired.items():
                    if key in changed_keys or key not in entities:
                        entity = create(key, item)
                        entities[key] = entity
                        additions.append(entity)
                if additions:
                    async_add_entities(additions)
                if current_desired == desired:
                    return
        finally:
            reconcile_task = None

    @callback
    def updated(received_domain: str, definitions: dict[str, Any]) -> None:
        nonlocal reconcile_task
        if received_domain != domain:
            return
        desired.clear()
        desired.update(_configured_entity_map(definitions))
        if reconcile_task is None:
            reconcile_task = hass.async_create_task(reconcile())

    @callback
    def cancel_reconcile_task() -> None:
        if reconcile_task is not None and not reconcile_task.done():
            reconcile_task.cancel()

    entry.async_on_unload(cancel_reconcile_task)
    entry.async_on_unload(
        runtime.add_dispatcher_listener(
            signal_for_entry(SIGNAL_UPDATE_COMPOSITE_ENTITIES, entry.entry_id),
            updated,
        )
    )


def _configured_entity_map(config: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return normalized composed definitions keyed by their stable ID."""
    result = {}
    for configured_dev_eui, definitions in config.items():
        dev_eui = str(configured_dev_eui).replace(":", "").replace("-", "").upper()
        if not isinstance(definitions, list):
            continue
        for definition in definitions:
            if isinstance(definition, dict) and definition.get("id"):
                result[f"{dev_eui}_{definition['id']}"] = (dev_eui, dict(definition))
    return result


def _entity_definition(entity) -> dict[str, Any]:
    """Return the definition used to create a composed entity."""
    return dict(getattr(entity, "definition", {}))
