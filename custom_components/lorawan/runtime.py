"""Runtime MQTT handling for LoRaWAN."""

from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
import json
import logging
import re
from time import perf_counter
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from paho.mqtt import client as mqtt_client

from .assigner import assign_value
from .const import (
    CONF_CONNECTION_COLOR,
    CONF_CREATE_RAW_SENSORS,
    CONF_CREATE_REMAINING_SENSORS,
    CONF_DEVICE_CLIMATE_ENTITIES,
    CONF_DEVICE_COVER_ENTITIES,
    CONF_DEVICE_CREATE_RAW_SENSORS,
    CONF_DEVICE_CREATE_REMAINING_SENSORS,
    CONF_DEVICE_HUMIDIFIER_ENTITIES,
    CONF_DEVICE_LAWN_MOWER_ENTITIES,
    CONF_DEVICE_LIGHT_ENTITIES,
    CONF_DEVICE_LOCK_ENTITIES,
    CONF_DEVICE_OFFLINE_AFTER_HOURS,
    CONF_DEVICE_TILE_VALUES,
    CONF_DEVICE_VACUUM_ENTITIES,
    CONF_DOWNLINK_PROFILES,
    CONF_OFFLINE_AFTER_HOURS,
    CONF_RESTORE_DEFAULT_PROFILES_ON_START,
    CONF_SSL,
    DEFAULT_MQTT_PORT,
    DEFAULT_OFFLINE_AFTER_HOURS,
    DEFAULT_TOPIC_FILTERS,
    DOMAIN,
    EVENT_ENTITIES_UPDATED,
    SIGNAL_ADD_BINARY_SENSOR,
    SIGNAL_ADD_DOWNLINK_CONTROL,
    SIGNAL_ADD_SENSOR,
    SIGNAL_DEVICE_ADDED,
    SIGNAL_REMOVE_DOWNLINK_CONTROL,
    SIGNAL_UPDATE_DOWNLINK_CONTROLS,
    SIGNAL_UPDATE_ENTITY,
    SIGNAL_UPDATE_COMPOSITE_ENTITIES,
    signal_for_entry,
)
from .downlinks import (
    INTERNAL_BASE_PROFILE,
    custom_send_request,
    downlink_message,
    merged_profiles,
    parameter_payload,
    profile_for_device,
    state_options,
)
from .models import LoRaWANDevice, LoRaWANMessage, LoRaWANValue
from .normalizer import normalize_message
from .uplink_scheduler import UplinkScheduler
from .uplinks import UPLINK_HISTORY_LIMIT, remember_uplink

_LOGGER = logging.getLogger(__name__)

UnsubscribeCallback = Callable[[], None]
STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = "lorawan_runtime"
MQTT_RECONNECT_MIN_DELAY = 1
MQTT_RECONNECT_MAX_DELAY = 60
MQTT_CONNECT_TIMEOUT = 10
MQTT_SHUTDOWN_TIMEOUT = 10
CACHE_SAVE_DELAY = 1.0
PERFORMANCE_DIAGNOSTIC_DEFAULT_SECONDS = 300
PERFORMANCE_DIAGNOSTIC_MAX_SECONDS = 3600
PERFORMANCE_EVENT_LOOP_LAG_INTERVAL = 1.0

COMPOSITE_CONFIG_KEYS = {
    "climate": "device_climate_entities",
    "cover": "device_cover_entities",
    "light": "device_light_entities",
    "humidifier": "device_humidifier_entities",
    "lock": "device_lock_entities",
    "lawn_mower": "device_lawn_mower_entities",
    "vacuum": "device_vacuum_entities",
}


def _new_timing_stats() -> dict[str, Any]:
    """Return one bounded aggregate timing structure."""
    return {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "last_ms": None}


def _new_performance_stats() -> dict[str, Any]:
    """Return bounded performance counters without payload contents."""
    return {
        "messages": 0,
        "duplicate_values": 0,
        "state_update_signals": 0,
        "entity_updates": 0,
        "entity_state_writes": 0,
        "cache_saves": 0,
        "max_pending_cache": 0,
        "max_pending_tasks": 0,
        "payload_bytes": 0,
        "max_payload_bytes": 0,
        "last_payload_bytes": None,
        "normalized_values": 0,
        "changed_values": 0,
        "attribute_only_updates": 0,
        "dispatcher_listener_count": 0,
        "max_dispatcher_listener_count": 0,
        "last_message_ms": None,
        "last_entity_update_ms": None,
        "max_entity_update_ms": None,
        "last_cache_save_ms": None,
        "timings": {
            name: _new_timing_stats()
            for name in (
                "event_loop_lag",
                "mqtt_queue_wait",
                "json",
                "normalization",
                "dispatcher",
                "entity_state_write",
                "cache_snapshot",
                "message",
                "entity_update",
                "cache_save",
            )
        },
    }


class LoRaWANRuntime:
    """Manage MQTT subscriptions and entity state."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.uplink_scheduler = UplinkScheduler(self)
        config = dict(entry.data)
        config.update(entry.options)
        self.host: str = config.get(CONF_HOST, "")
        self.port: int = config.get(CONF_PORT, DEFAULT_MQTT_PORT)
        self.use_ssl: bool = config.get(CONF_SSL, False)
        self.username: str = config.get(CONF_USERNAME, "")
        self.password: str = config.get(CONF_PASSWORD, "")
        self.topic_filters: list[str] = list(DEFAULT_TOPIC_FILTERS)
        self.create_raw_sensors: bool = config.get(CONF_CREATE_RAW_SENSORS, True)
        self.create_remaining_sensors: bool = config.get(
            CONF_CREATE_REMAINING_SENSORS,
            False,
        )
        self.offline_after_hours: int = config.get(
            CONF_OFFLINE_AFTER_HOURS,
            DEFAULT_OFFLINE_AFTER_HOURS,
        )
        self.device_offline_after_hours: dict[str, int] = {
            _clean_dev_eui(dev_eui): int(hours)
            for dev_eui, hours in (
                config.get(CONF_DEVICE_OFFLINE_AFTER_HOURS) or {}
            ).items()
        }
        self.device_create_raw_sensors: dict[str, bool] = {
            _clean_dev_eui(dev_eui): bool(enabled)
            for dev_eui, enabled in (
                config.get(CONF_DEVICE_CREATE_RAW_SENSORS) or {}
            ).items()
        }
        self.device_create_remaining_sensors: dict[str, bool] = {
            _clean_dev_eui(dev_eui): bool(enabled)
            for dev_eui, enabled in (
                config.get(CONF_DEVICE_CREATE_REMAINING_SENSORS) or {}
            ).items()
        }
        self.downlink_profiles: list[dict[str, Any]] = list(config.get(CONF_DOWNLINK_PROFILES) or [])
        self._downlink_profiles_source = self.downlink_profiles
        self._merged_downlink_profiles = merged_profiles(self.downlink_profiles)
        self.downlink_controls: dict[str, dict[str, Any]] = {}
        self.devices: dict[str, LoRaWANDevice] = {}
        self.values: dict[str, LoRaWANValue] = {}
        self.value_devices: dict[str, LoRaWANDevice] = {}
        self.entity_platforms: dict[str, str] = {}
        self._pending_entity_updates: set[str] = set()
        self._entity_update_flush_scheduled = False
        self._entity_update_handle: asyncio.Handle | None = None
        self._mqtt_client: mqtt_client.Client | None = None
        self._unsub_offline_timer: UnsubscribeCallback | None = None
        self._cache_save_handle: asyncio.TimerHandle | None = None
        self._cache_save_task: asyncio.Task[Any] | None = None
        self._cache_save_pending = False
        self._stop_task: asyncio.Task[None] | None = None
        self._started = False
        self._stopping = False
        self._stopped = False
        self.connected = False
        self.last_error: str | None = None
        self.last_connected_at: str | None = None
        self.last_disconnected_at: str | None = None
        self.last_message_at: str | None = None
        self.last_topic: str | None = None
        self.recent_messages: deque[dict[str, str]] = deque(maxlen=10)
        self.message_count = 0
        self.unsupported_message_count = 0
        self.lns_counts = {"ttn": 0, "chirpstack": 0}
        self.downlink_event_count = 0
        self.downlink_event_counts: dict[str, int] = {}
        self.last_downlink_event_at: str | None = None
        self.last_downlink_topic: str | None = None
        self.last_seen_by_device: dict[str, str] = {}
        self.uplinks_by_device: dict[str, list[dict[str, Any]]] = {}
        self.remaining_payload_by_device: dict[str, dict[str, Any]] = {}
        self.last_downlink_by_device: dict[str, dict[str, Any]] = {}
        self.next_downlink_by_device: dict[str, dict[str, Any]] = {}
        self.device_online_states: dict[str, bool] = {}
        self.offline_since_by_device: dict[str, str] = {}
        self.protocol_events: deque[dict[str, Any]] = deque(maxlen=250)
        self._downlink_device_contexts: dict[str, tuple[Any, ...]] = {}
        self._config_snapshot = deepcopy(config)
        self._dispatcher_listener_counts: dict[str, int] = {}
        self._performance_enabled = False
        self._performance_started_at: str | None = None
        self._performance_duration_seconds = 0
        self._performance_until: float | None = None
        self._performance_stop_handle: asyncio.TimerHandle | None = None
        self._performance_lag_handle: asyncio.TimerHandle | None = None
        self._performance = _new_performance_stats()
        self._store = Store(
            hass,
            STORAGE_VERSION,
            f"{STORAGE_KEY_PREFIX}_{entry.entry_id}",
            serialize_in_event_loop=False,
        )

    @property
    def stopped(self) -> bool:
        """Return whether this runtime has completed its shutdown."""
        return self._stopped

    @callback
    def enable_performance_diagnostics(
        self, duration_seconds: int = PERFORMANCE_DIAGNOSTIC_DEFAULT_SECONDS
    ) -> dict[str, Any]:
        """Enable bounded performance measurements for a limited time."""
        duration = min(
            PERFORMANCE_DIAGNOSTIC_MAX_SECONDS,
            max(1, int(duration_seconds)),
        )
        self.disable_performance_diagnostics(log=False)
        self._performance = _new_performance_stats()
        self._performance_enabled = True
        self._performance_started_at = _utc_now()
        self._performance_duration_seconds = duration
        self._performance_until = self.hass.loop.time() + duration
        self._performance_stop_handle = self.hass.loop.call_later(
            duration, self._disable_performance_diagnostics
        )
        self._schedule_event_loop_lag_probe()
        _LOGGER.info(
            "LoRaWAN performance diagnostics enabled for %s seconds (entry=%s)",
            duration,
            self.entry.entry_id,
        )
        return self.performance_status()

    @callback
    def disable_performance_diagnostics(self, *, log: bool = True) -> dict[str, Any]:
        """Disable performance measurements and cancel their timers."""
        was_enabled = self._performance_enabled
        self._performance_enabled = False
        self._performance_until = None
        if self._performance_stop_handle is not None:
            self._performance_stop_handle.cancel()
            self._performance_stop_handle = None
        if self._performance_lag_handle is not None:
            self._performance_lag_handle.cancel()
            self._performance_lag_handle = None
        if was_enabled and log:
            _LOGGER.info(
                "LoRaWAN performance diagnostics disabled (entry=%s)",
                self.entry.entry_id,
            )
        return self.performance_status()

    @callback
    def _disable_performance_diagnostics(self) -> None:
        """Stop diagnostics after the requested collection window."""
        self._performance_stop_handle = None
        self.disable_performance_diagnostics()

    @callback
    def _schedule_event_loop_lag_probe(self) -> None:
        """Schedule one low-frequency event-loop lag measurement."""
        if not self._performance_enabled or self._stopping or self._stopped:
            return
        expected = self.hass.loop.time() + PERFORMANCE_EVENT_LOOP_LAG_INTERVAL
        self._performance_lag_handle = self.hass.loop.call_at(
            expected, self._event_loop_lag_probe, expected
        )

    @callback
    def _event_loop_lag_probe(self, expected: float) -> None:
        """Record callback lateness without retaining individual samples."""
        self._performance_lag_handle = None
        if not self._performance_enabled or self._stopping or self._stopped:
            return
        lag_ms = max(0.0, (self.hass.loop.time() - expected) * 1000)
        self._record_timing_ms("event_loop_lag", lag_ms)
        self._schedule_event_loop_lag_probe()

    def add_dispatcher_listener(
        self, signal: str, listener: Callable[..., Any]
    ) -> UnsubscribeCallback:
        """Connect a runtime dispatcher listener and track its bounded count."""
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        self._dispatcher_listener_counts[signal] = (
            self._dispatcher_listener_counts.get(signal, 0) + 1
        )
        try:
            unsubscribe = async_dispatcher_connect(self.hass, signal, listener)
        except Exception:
            self._dispatcher_listener_counts[signal] -= 1
            raise
        removed = False

        def _unsubscribe() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            current = self._dispatcher_listener_counts.get(signal, 0)
            if current <= 1:
                self._dispatcher_listener_counts.pop(signal, None)
            else:
                self._dispatcher_listener_counts[signal] = current - 1
            unsubscribe()

        return _unsubscribe

    def write_entity_state(self, entity: Any) -> None:
        """Write one integration entity state and optionally measure its duration."""
        if not self._performance_enabled:
            entity.async_write_ha_state()
            return
        started = perf_counter()
        try:
            entity.async_write_ha_state()
        finally:
            self._performance["entity_state_writes"] += 1
            self._record_timing("entity_state_write", started)

    def _send_dispatcher(self, signal: str, *args: Any) -> None:
        """Send one dispatcher signal and measure its synchronous fan-out."""
        started = perf_counter() if self._performance_enabled else None
        if self._performance_enabled:
            listener_count = self._dispatcher_listener_counts.get(signal, 0)
            self._performance["dispatcher_listener_count"] = listener_count
            self._performance["max_dispatcher_listener_count"] = max(
                self._performance["max_dispatcher_listener_count"], listener_count
            )
        try:
            async_dispatcher_send(self.hass, signal, *args)
        finally:
            self._record_timing("dispatcher", started)

    def send_dispatcher(self, signal: str, *args: Any) -> None:
        """Send an integration dispatcher signal through the diagnostics wrapper."""
        self._send_dispatcher(signal, *args)

    def performance_status(self) -> dict[str, Any]:
        """Return bounded performance data without payload contents."""
        remaining = 0
        if self._performance_enabled and self._performance_until is not None:
            remaining = max(0, round(self._performance_until - self.hass.loop.time()))
        metrics = deepcopy(self._performance)
        for timing in metrics["timings"].values():
            count = timing["count"]
            timing["average_ms"] = (
                round(timing["total_ms"] / count, 3) if count else None
            )
        return {
            "enabled": self._performance_enabled,
            "started_at": self._performance_started_at,
            "duration_seconds": self._performance_duration_seconds,
            "remaining_seconds": remaining,
            "cache_save_pending": self._cache_save_pending,
            "cache_save_running": self._cache_save_task is not None,
            "pending_tasks": self._pending_work_count(),
            **metrics,
            "metrics": metrics,
        }

    @callback
    def schedule_entity_update(self, entity_id: str) -> None:
        """Batch entity updates from one MQTT message into one HA event."""
        if self._stopping or self._stopped:
            return
        self._pending_entity_updates.add(entity_id)
        if self._entity_update_flush_scheduled:
            return
        self._entity_update_flush_scheduled = True
        self._entity_update_handle = self.hass.loop.call_soon(
            self._flush_entity_updates
        )

    @callback
    def _flush_entity_updates(self) -> None:
        """Publish the entity IDs updated during the current event-loop turn."""
        self._entity_update_handle = None
        self._entity_update_flush_scheduled = False
        if self._stopping or self._stopped:
            self._pending_entity_updates.clear()
            return
        entity_ids = sorted(self._pending_entity_updates)
        self._pending_entity_updates.clear()
        if not entity_ids:
            return
        self.hass.bus.async_fire(
            EVENT_ENTITIES_UPDATED,
            {
                "source": DOMAIN,
                "config_entry_id": self.entry.entry_id,
                "entity_ids": entity_ids,
            },
        )

    async def async_start(self) -> None:
        """Start the runtime and log every setup exception with its traceback."""
        try:
            await self._async_start()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self.last_error = str(err)
            _LOGGER.exception(
                "LoRaWAN runtime setup failed for config entry %s",
                self.entry.entry_id,
            )
            raise

    async def _async_start(self) -> None:
        """Connect to the configured MQTT broker and subscribe to uplinks."""
        if self._started and not self._stopped:
            return
        if self._stopping or self._stopped:
            raise RuntimeError("LoRaWAN runtime cannot be started after stopping")
        self._started = True
        await self.async_load_cache()
        self._refresh_device_online_states()
        self._unsub_offline_timer = async_track_time_interval(
            self.hass,
            self._async_check_device_online_states,
            timedelta(hours=1),
        )

        if not self.host:
            self.last_error = "MQTT broker host is not configured"
            _LOGGER.warning("LoRaWAN %s", self.last_error)
            self._record_protocol_event(
                "error",
                "connection",
                "MQTT nicht konfiguriert",
                "Es ist kein MQTT-Broker eingetragen.",
            )
            return

        client = _new_mqtt_client(
            f"home-assistant-lorawan-{self.entry.entry_id}"
        )
        client.on_connect = self._on_mqtt_connect
        client.on_disconnect = self._on_mqtt_disconnect
        client.on_message = self._on_mqtt_message

        if self.username:
            client.username_pw_set(self.username, self.password or None)
        if self.use_ssl:
            # paho's tls_set() loads the system CA store synchronously.  Some
            # systems make that call noticeably slow, so keep it off HA's loop.
            await self.hass.async_add_executor_job(client.tls_set)

        # paho's threaded loop handles reconnects.  Bound its exponential
        # backoff so broker outages cannot result in a hot reconnect loop.
        client.reconnect_delay_set(
            min_delay=MQTT_RECONNECT_MIN_DELAY,
            max_delay=MQTT_RECONNECT_MAX_DELAY,
        )
        client.connect_timeout = MQTT_CONNECT_TIMEOUT

        self._mqtt_client = client
        try:
            connect_result = client.connect_async(
                self.host, self.port, keepalive=60
            )
            _raise_on_mqtt_error("connect_async", connect_result)
            loop_result = client.loop_start()
            _raise_on_mqtt_error("loop_start", loop_result)
        except Exception:
            self._mqtt_client = None
            raise
        _LOGGER.debug("Started LoRaWAN MQTT client for %s:%s", self.host, self.port)

    async def async_stop(self) -> None:
        """Stop the MQTT client."""
        if self._stopped:
            return
        if self._stop_task is not None:
            await asyncio.shield(self._stop_task)
            return

        self._stop_task = asyncio.current_task()
        try:
            self._stopping = True
            self.disable_performance_diagnostics(log=False)
            self.connected = False
            self.uplink_scheduler.stop()
            if self._unsub_offline_timer is not None:
                self._unsub_offline_timer()
                self._unsub_offline_timer = None
            if self._entity_update_handle is not None:
                self._entity_update_handle.cancel()
                self._entity_update_handle = None
            self._entity_update_flush_scheduled = False
            self._pending_entity_updates.clear()
            if self._cache_save_handle is not None:
                self._cache_save_handle.cancel()
                self._cache_save_handle = None

            client = self._mqtt_client
            self._mqtt_client = None
            if client is not None:
                # Prevent callbacks racing with unload from scheduling new work.
                client.on_connect = None
                client.on_disconnect = None
                client.on_message = None
                try:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(_stop_mqtt_client, client),
                        timeout=MQTT_SHUTDOWN_TIMEOUT,
                    )
                except TimeoutError:
                    _LOGGER.error(
                        "Timed out while stopping LoRaWAN MQTT client for %s",
                        self.entry.entry_id,
                    )
                except Exception:
                    _LOGGER.exception("Failed to stop LoRaWAN MQTT client")

            if self._cache_save_task is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(self._cache_save_task),
                        timeout=MQTT_SHUTDOWN_TIMEOUT,
                    )
                except TimeoutError:
                    self._cache_save_task.cancel()
                    await asyncio.gather(self._cache_save_task, return_exceptions=True)
                self._cache_save_task = None
            try:
                await asyncio.wait_for(
                    self.async_save_cache(), timeout=MQTT_SHUTDOWN_TIMEOUT
                )
            except TimeoutError:
                _LOGGER.error("Timed out while saving LoRaWAN runtime cache")
            except Exception:
                _LOGGER.exception("Failed to save LoRaWAN runtime cache during unload")
            self._stopped = True
        finally:
            self._stop_task = None

    def _schedule_cache_save(self) -> None:
        """Debounce cache writes so bursts of uplinks use one latest snapshot."""
        if self._stopping or self._stopped:
            return
        self._cache_save_pending = True
        pending = int(self._cache_save_task is not None) + int(
            self._cache_save_handle is not None
        )
        if self._performance_enabled:
            self._performance["max_pending_cache"] = max(
                self._performance["max_pending_cache"], pending
            )
            self._performance["max_pending_tasks"] = max(
                self._performance["max_pending_tasks"], self._pending_work_count()
            )
        if self._cache_save_task is not None or self._cache_save_handle is not None:
            return

        self._cache_save_handle = self.hass.loop.call_later(
            CACHE_SAVE_DELAY, self._start_cache_save
        )

    @callback
    def _start_cache_save(self) -> None:
        """Start at most one cache write for the current burst."""
        self._cache_save_handle = None
        if self._stopping or self._stopped or self._cache_save_task is not None:
            return
        self._cache_save_pending = False
        try:
            self._cache_save_task = self.hass.async_create_task(
                self.async_save_cache()
            )
        except Exception:
            _LOGGER.debug("Could not schedule LoRaWAN cache save", exc_info=True)
            self._cache_save_task = None
            self._cache_save_pending = True
            return
        self._cache_save_task.add_done_callback(self._cache_save_done)

    def _cache_save_done(self, task: asyncio.Task[Any]) -> None:
        """Finish one write and schedule one follow-up for newer data."""
        if self._cache_save_task is task:
            self._cache_save_task = None
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            _LOGGER.exception("LoRaWAN background cache task failed")
        if self._cache_save_pending and not self._stopping and not self._stopped:
            self._cache_save_handle = self.hass.loop.call_later(
                CACHE_SAVE_DELAY, self._start_cache_save
            )

    def apply_entry_data(self, data: dict[str, Any], options: dict[str, Any]) -> bool:
        """Apply live configuration changes without stopping MQTT.

        Connection credentials remain reload-required. Device thresholds,
        diagnostics, profiles, and composed-entity definitions are all safe to
        apply on the running event loop.
        """
        merged = dict(data)
        merged.update(options or {})
        previous = self._config_snapshot
        changed = {
            key
            for key in set(previous) | set(merged)
            if previous.get(key) != merged.get(key)
        }
        # Legacy tile data is intentionally ignored by the runtime. New tile
        # settings are stored outside ConfigEntry data altogether.
        changed.discard(CONF_DEVICE_TILE_VALUES)
        if not changed:
            self._config_snapshot = deepcopy(merged)
            return True

        live_keys = {
            "name",
            CONF_CONNECTION_COLOR,
            CONF_OFFLINE_AFTER_HOURS,
            CONF_CREATE_RAW_SENSORS,
            CONF_CREATE_REMAINING_SENSORS,
            CONF_DEVICE_OFFLINE_AFTER_HOURS,
            CONF_DEVICE_CREATE_RAW_SENSORS,
            CONF_DEVICE_CREATE_REMAINING_SENSORS,
            CONF_DOWNLINK_PROFILES,
            CONF_RESTORE_DEFAULT_PROFILES_ON_START,
            "known_default_profile_types",
            *COMPOSITE_CONFIG_KEYS.values(),
        }
        if changed - live_keys:
            return False

        self._config_snapshot = deepcopy(merged)
        previous_device_offline_after_hours = self.device_offline_after_hours
        new_offline_after_hours = int(
            merged.get(CONF_OFFLINE_AFTER_HOURS, DEFAULT_OFFLINE_AFTER_HOURS)
        )
        new_device_offline_after_hours = {
            _clean_dev_eui(dev_eui): int(hours)
            for dev_eui, hours in (
                merged.get(CONF_DEVICE_OFFLINE_AFTER_HOURS) or {}
            ).items()
        }
        self.offline_after_hours = new_offline_after_hours
        self.create_raw_sensors = bool(merged.get(CONF_CREATE_RAW_SENSORS, True))
        self.create_remaining_sensors = bool(
            merged.get(CONF_CREATE_REMAINING_SENSORS, False)
        )
        self.device_offline_after_hours = new_device_offline_after_hours
        self.device_create_raw_sensors = {
            _clean_dev_eui(dev_eui): bool(enabled)
            for dev_eui, enabled in (
                merged.get(CONF_DEVICE_CREATE_RAW_SENSORS) or {}
            ).items()
        }
        self.device_create_remaining_sensors = {
            _clean_dev_eui(dev_eui): bool(enabled)
            for dev_eui, enabled in (
                merged.get(CONF_DEVICE_CREATE_REMAINING_SENSORS) or {}
            ).items()
        }

        if CONF_OFFLINE_AFTER_HOURS in changed:
            self._refresh_device_online_states()
        elif CONF_DEVICE_OFFLINE_AFTER_HOURS in changed:
            affected_devices = {
                dev_eui
                for dev_eui in set(previous_device_offline_after_hours)
                | set(new_device_offline_after_hours)
                if previous_device_offline_after_hours.get(dev_eui)
                != new_device_offline_after_hours.get(dev_eui)
            }
            self._refresh_device_online_states(affected_devices)

        if CONF_DOWNLINK_PROFILES in changed:
            self.downlink_profiles = list(merged.get(CONF_DOWNLINK_PROFILES) or [])
            self._refresh_downlink_controls()

        for domain, config_key in COMPOSITE_CONFIG_KEYS.items():
            if config_key in changed:
                self._send_dispatcher(
                    signal_for_entry(
                        SIGNAL_UPDATE_COMPOSITE_ENTITIES, self.entry.entry_id
                    ),
                    domain,
                    merged.get(config_key) or {},
                )
        return True

    def send_downlink(self, network: str, device: LoRaWANDevice, profile: dict[str, Any], payload_hex: str) -> None:
        """Publish one encoded downlink through the active MQTT connection."""
        if self._mqtt_client is None or not self.connected:
            self._record_protocol_event(
                "error",
                "downlink",
                "Downlink nicht gesendet",
                f"{device.device_name} ({device.dev_eui}): MQTT ist nicht verbunden.",
                device,
            )
            raise RuntimeError("MQTT ist nicht verbunden")
        topic, payload = downlink_message(network, device, profile, payload_hex)
        result = self._mqtt_client.publish(topic, json.dumps(payload), qos=0)
        if result.rc != mqtt_client.MQTT_ERR_SUCCESS:
            self._record_protocol_event(
                "error",
                "downlink",
                "Downlink nicht gesendet",
                f"{device.device_name} ({device.dev_eui}), MQTT-Code {result.rc}",
                device,
            )
            raise RuntimeError(f"Downlink konnte nicht veröffentlicht werden (MQTT-Code {result.rc})")
        self._store_downlink_diagnostics(device, payload_hex, payload)
        self._record_protocol_event(
            "info",
            "downlink",
            "Downlink gesendet",
            f"{device.device_name} ({device.dev_eui}), Payload {payload_hex or '-'}",
            device,
        )
        _LOGGER.info("Published LoRaWAN downlink for %s on %s", device.dev_eui, topic)

    def _on_mqtt_connect(
        self,
        client: mqtt_client.Client,
        userdata: Any,
        flags: dict[str, Any],
        result_code: int,
        *args: Any,
    ) -> None:
        """Subscribe after MQTT has connected."""
        if self._stopping or self._stopped or client is not self._mqtt_client:
            return
        if result_code != 0:
            _LOGGER.warning("LoRaWAN MQTT connection failed with code %s", result_code)
            self._call_soon_threadsafe(
                self._async_mqtt_connection_failed,
                result_code,
            )
            return

        self._call_soon_threadsafe(
            self._async_mqtt_connected,
        )
        for topic_filter in self.topic_filters:
            if self._stopping or self._stopped:
                return
            try:
                subscribe_result = client.subscribe(topic_filter)
                _raise_on_mqtt_error("subscribe", subscribe_result)
            except Exception as err:  # noqa: BLE001 - Paho callback must not escape
                _LOGGER.warning(
                    "Could not subscribe to LoRaWAN MQTT topic filter %s: %s",
                    topic_filter,
                    err,
                )
                self._call_soon_threadsafe(
                    self._async_mqtt_subscribe_failed,
                    topic_filter,
                    str(err),
                )
                continue
            _LOGGER.debug("Subscribed to LoRaWAN MQTT topic filter %s", topic_filter)

    def _on_mqtt_disconnect(
        self,
        client: mqtt_client.Client,
        userdata: Any,
        *args: Any,
    ) -> None:
        """Log MQTT disconnects."""
        if self._stopping or self._stopped or client is not self._mqtt_client:
            return
        # Paho callback API v1 passes only rc; v2 passes disconnect flags,
        # reason code, and properties.
        result_code = args[0] if len(args) == 1 else args[1] if len(args) >= 2 else 0
        if result_code:
            _LOGGER.warning("LoRaWAN MQTT disconnected with code %s", result_code)
        self._call_soon_threadsafe(
            self._async_mqtt_disconnected,
            result_code,
        )

    def _on_mqtt_message(
        self,
        client: mqtt_client.Client,
        userdata: Any,
        msg: mqtt_client.MQTTMessage,
    ) -> None:
        """Forward one MQTT message from the Paho thread to Home Assistant."""
        if self._stopping or self._stopped or client is not self._mqtt_client:
            return
        queued_at = perf_counter() if self._performance_enabled else None
        payload_size = len(msg.payload)
        try:
            payload = msg.payload.decode("utf-8")
        except UnicodeDecodeError as err:
            _LOGGER.warning("Ignoring non-UTF-8 LoRaWAN MQTT payload on %s: %s", msg.topic, err)
            self._call_soon_threadsafe(
                self._async_set_last_error,
                f"Non-UTF-8 payload on {msg.topic}",
            )
            return

        self._call_soon_threadsafe(
            self._async_message_received,
            msg.topic,
            payload,
            payload_size,
            queued_at,
        )

    @callback
    def _async_message_received(
        self,
        topic: str,
        raw_payload: str,
        payload_size: int | None = None,
        queued_at: float | None = None,
    ) -> None:
        """Handle one MQTT message."""
        started = perf_counter() if self._performance_enabled else None
        if self._stopping or self._stopped:
            return
        if queued_at is not None:
            self._record_timing("mqtt_queue_wait", queued_at)
        if payload_size is not None and self._performance_enabled:
            self._performance["payload_bytes"] += payload_size
            self._performance["max_payload_bytes"] = max(
                self._performance["max_payload_bytes"], payload_size
            )
            self._performance["last_payload_bytes"] = payload_size
        json_started = perf_counter() if self._performance_enabled else None
        try:
            payload = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError) as err:
            self.last_error = f"Invalid JSON on {topic}"
            _LOGGER.warning("Ignoring invalid LoRaWAN JSON on %s: %s", topic, err)
            return
        finally:
            self._record_timing("json", json_started)

        downlink_event = _downlink_event(topic)
        if downlink_event is not None:
            self._store_downlink_event(topic, raw_payload, downlink_event)
            return

        dev_eui = _payload_dev_eui(topic, payload)
        normalization_started = perf_counter() if self._performance_enabled else None
        try:
            normalized = normalize_message(
                topic,
                payload,
                include_raw=(
                    self.create_raw_sensors_for_device(dev_eui)
                    if dev_eui
                    else True
                ),
                include_remaining=(
                    self.create_remaining_sensors_for_device(dev_eui)
                    if dev_eui
                    else True
                ),
            )
        finally:
            self._record_timing("normalization", normalization_started)
        if normalized is None:
            self.unsupported_message_count += 1
            self.last_error = f"Unsupported LoRaWAN message on {topic}"
            _LOGGER.debug("Ignoring unsupported LoRaWAN message on %s", topic)
            return

        self.message_count += 1
        if self._performance_enabled:
            self._performance["messages"] += 1
            self._performance["normalized_values"] += sum(
                len(values)
                for values in (normalized.decoded, normalized.raw, normalized.remaining)
            )
        self.last_message_at = _utc_now()
        self.last_topic = topic
        network = normalized.attributes.get("network")
        if network in self.lns_counts:
            self.lns_counts[network] += 1
        self.last_error = None
        self.recent_messages.appendleft(
            {
                "topic": topic,
                "payload": raw_payload,
                "received_at": self.last_message_at,
            }
        )
        self._store_message(normalized)
        self._record_performance("message", started)

    @callback
    def _async_mqtt_connected(self) -> None:
        """Update MQTT connection state on Home Assistant's event loop."""
        if self._stopping or self._stopped:
            return
        self.connected = True
        self.last_error = None
        self.last_connected_at = _utc_now()
        disconnected_at = _parse_utc(self.last_disconnected_at)
        duration = (
            _format_duration((datetime.now(UTC) - disconnected_at).total_seconds())
            if disconnected_at
            else None
        )
        self._record_protocol_event(
            "info",
            "connection",
            "MQTT verbunden",
            f"Broker {self.host}:{self.port}"
            + (f", Unterbrechung {duration}" if duration else ""),
        )

    @callback
    def _async_mqtt_connection_failed(self, result_code: int) -> None:
        """Record a failed MQTT connection on the HA event loop."""
        if self._stopping or self._stopped:
            return
        self.connected = False
        self.last_error = f"MQTT connection failed with code {result_code}"
        self._record_protocol_event(
            "error",
            "connection",
            "MQTT-Verbindung fehlgeschlagen",
            f"Broker {self.host}:{self.port}, Fehlercode {result_code}",
        )

    @callback
    def _async_mqtt_subscribe_failed(self, topic_filter: str, error: str) -> None:
        """Record a subscription failure on the HA event loop."""
        if self._stopping or self._stopped:
            return
        self.last_error = f"MQTT subscribe failed: {error}"
        self._record_protocol_event(
            "error",
            "connection",
            "MQTT-Abonnement fehlgeschlagen",
            f"Topic {topic_filter}: {error}",
        )

    @callback
    def _async_mqtt_disconnected(self, result_code: int) -> None:
        """Record an MQTT disconnect on the HA event loop."""
        if self._stopping or self._stopped:
            return
        self.connected = False
        self.last_disconnected_at = _utc_now()
        if result_code:
            self.last_error = f"MQTT disconnected with code {result_code}"
        self._record_protocol_event(
            "warning" if result_code else "info",
            "connection",
            "MQTT-Verbindung getrennt",
            f"Broker {self.host}:{self.port}"
            + (f", Fehlercode {result_code}" if result_code else ""),
        )

    @callback
    def _async_set_last_error(self, message: str) -> None:
        """Set the last error on the HA event loop."""
        if not self._stopping and not self._stopped:
            self.last_error = message

    @callback
    def _store_downlink_event(
        self,
        topic: str,
        raw_payload: str,
        event: str,
    ) -> None:
        """Store a downlink event without treating it as an uplink."""
        if self._stopping or self._stopped:
            return
        received_at = _utc_now()
        self.downlink_event_count += 1
        self.downlink_event_counts[event] = self.downlink_event_counts.get(event, 0) + 1
        self.last_downlink_event_at = received_at
        self.last_downlink_topic = topic
        self.last_error = None
        self.recent_messages.appendleft(
            {
                "topic": topic,
                "payload": raw_payload,
                "received_at": received_at,
                "direction": "downlink",
                "event": event,
            }
        )
        self._schedule_cache_save()

    @callback
    def _store_message(self, message: LoRaWANMessage) -> None:
        if self._stopping or self._stopped:
            return
        device = message.device
        remember_uplink(self.uplinks_by_device, message, self.last_message_at or _utc_now())
        is_new_device = device.dev_eui not in self.devices
        joined = message.message_type.casefold() in {
            "join",
            "joined",
            "join_request",
            "join-request",
        }
        was_online = self.device_online_states.get(device.dev_eui)
        if was_online is None and not is_new_device:
            was_online = self._is_device_online(device.dev_eui)
        existing_device = self.devices.get(device.dev_eui)
        if existing_device is not None and existing_device.device_type:
            # A type already learned from an earlier uplink or entered manually
            # is authoritative. Uplinks only initialize an empty device type.
            device.device_type = existing_device.device_type
        self.devices[device.dev_eui] = device
        self._refresh_downlink_controls(device.dev_eui)
        if message.remaining_payload is not None:
            self.remaining_payload_by_device[device.dev_eui] = message.remaining_payload
        self.last_seen_by_device[device.dev_eui] = self.last_message_at or _utc_now()
        self.device_online_states[device.dev_eui] = True
        if is_new_device:
            self._send_dispatcher(
                signal_for_entry(SIGNAL_DEVICE_ADDED, self.entry.entry_id),
                device.dev_eui,
            )
        if joined:
            self._record_protocol_event(
                "info",
                "device",
                "Gerät beigetreten",
                f"{device.device_name} ({device.dev_eui}) in Applikation "
                f"{device.application_name} über {device.network.upper()}; "
                f"Topic {message.topic}",
                device,
            )
        elif is_new_device:
            self._record_protocol_event(
                "info",
                "device",
                "Gerät erstmals erkannt",
                f"{device.device_name} ({device.dev_eui}) in Applikation "
                f"{device.application_name} über {device.network.upper()}",
                device,
            )
        if not is_new_device and was_online is False:
            offline_since = _parse_utc(self.offline_since_by_device.pop(device.dev_eui, None))
            duration = _format_duration(
                (datetime.now(UTC) - offline_since).total_seconds()
            ) if offline_since else "unbekannt"
            self._record_protocol_event(
                "info",
                "device",
                "Gerät wieder online",
                f"{device.device_name} ({device.dev_eui}) war {duration} offline.",
                device,
            )
        values = [self._device_online_value(device, True)]
        values.extend(self._downlink_diagnostic_values(device))
        values.extend(message.decoded)
        values.extend(message.raw)
        values.extend(message.remaining)

        for value in values:
            if not value.key.startswith("device_"):
                # All values of one uplink share the same immutable transport
                # metadata.  Avoid copying gateway/frame metadata once per
                # entity while keeping the existing attribute contract.
                if value.attributes:
                    value.attributes = {**message.attributes, **value.attributes}
                else:
                    value.attributes = message.attributes
            self._store_value(device, value)
        if message.message_type.casefold() in {"up", "uplink"}:
            self.uplink_scheduler.observe(device.dev_eui)
        self._send_queued_downlink(device)
        self._schedule_cache_save()

    @callback
    def _store_value(self, device: LoRaWANDevice, value: LoRaWANValue) -> None:
        """Store one value and notify Home Assistant if needed."""
        started = perf_counter() if self._performance_enabled else None
        entity_id = self.entity_key(device, value)
        previous_value = self.values.get(entity_id)
        previous_device = self.value_devices.get(entity_id)
        is_new = entity_id not in self.values
        changed = is_new or previous_value != value or previous_device != device
        attribute_only = (
            not is_new
            and previous_value is not None
            and previous_device == device
            and previous_value.key == value.key
            and previous_value.name == value.name
            and previous_value.value == value.value
            and previous_value.raw_key == value.raw_key
            and previous_value.attributes != value.attributes
        )
        if self._performance_enabled:
            if changed:
                self._performance["changed_values"] += 1
            if attribute_only:
                self._performance["attribute_only_updates"] += 1
        self.values[entity_id] = value
        self.value_devices[entity_id] = device

        platform = self.platform_for_value(value)
        previous_platform = self.entity_platforms.get(entity_id)
        if is_new:
            self.entity_platforms[entity_id] = platform
            signal = SIGNAL_ADD_BINARY_SENSOR if platform == "binary_sensor" else SIGNAL_ADD_SENSOR
            self._send_dispatcher(
                signal_for_entry(signal, self.entry.entry_id),
                entity_id,
            )
            self._record_performance("entity_update", started)
        elif previous_platform == platform and changed:
            if self._performance_enabled:
                self._performance["state_update_signals"] += 1
            self._send_dispatcher(
                signal_for_entry(SIGNAL_UPDATE_ENTITY, self.entry.entry_id),
                entity_id,
            )
            self._record_performance("entity_update", started)
        elif not changed:
            if self._performance_enabled:
                self._performance["duplicate_values"] += 1

    @callback
    def _async_check_device_online_states(self, now: datetime) -> None:
        """Refresh device online sensors periodically."""
        if self._stopping or self._stopped:
            return
        self._refresh_device_online_states()
        self._schedule_cache_save()

    @callback
    def _refresh_device_online_states(
        self, dev_euis: set[str] | None = None
    ) -> None:
        """Update online sensors from last seen timestamps."""
        for device in self.devices.values():
            if dev_euis is not None and device.dev_eui not in dev_euis:
                continue
            online = self._is_device_online(device.dev_eui)
            previous = self.device_online_states.get(device.dev_eui)
            if previous is None:
                self.device_online_states[device.dev_eui] = online
                if not online and device.dev_eui not in self.offline_since_by_device:
                    self.offline_since_by_device[device.dev_eui] = (
                        self._offline_since(device.dev_eui) or _utc_now()
                    )
            elif previous and not online:
                offline_since = self._offline_since(device.dev_eui) or _utc_now()
                self.device_online_states[device.dev_eui] = False
                self.offline_since_by_device[device.dev_eui] = offline_since
                self._record_protocol_event(
                    "warning",
                    "device",
                    "Gerät offline",
                    f"{device.device_name} ({device.dev_eui}) hat die Offline-Frist "
                    f"von {self.offline_after_hours_for_device(device.dev_eui)} Stunden überschritten.",
                    device,
                )
            self._store_value(
                device,
                self._device_online_value(
                    device,
                    online,
                ),
            )
            for value in self._downlink_diagnostic_values(device):
                self._store_value(device, value)

    def _is_device_online(self, dev_eui: str) -> bool:
        """Return true if a device has reported within the configured window."""
        last_seen = _parse_utc(self.last_seen_by_device.get(dev_eui))
        if last_seen is None:
            return False
        return datetime.now(UTC) - last_seen <= timedelta(
            hours=self.offline_after_hours_for_device(dev_eui)
        )

    def _offline_since(self, dev_eui: str) -> str | None:
        """Return when the device crossed its configured offline threshold."""
        last_seen = _parse_utc(self.last_seen_by_device.get(dev_eui))
        if last_seen is None:
            return None
        return (
            last_seen + timedelta(hours=self.offline_after_hours_for_device(dev_eui))
        ).isoformat()

    @callback
    def _record_protocol_event(
        self,
        level: str,
        category: str,
        title: str,
        message: str,
        device: LoRaWANDevice | None = None,
    ) -> None:
        """Append one persistent human-readable protocol event."""
        if self._stopping or self._stopped:
            return
        event: dict[str, Any] = {
            "timestamp": _utc_now(),
            "level": level,
            "category": category,
            "title": title,
            "message": message,
        }
        if device is not None:
            event.update(
                {
                    "dev_eui": device.dev_eui,
                    "device_name": device.device_name,
                    "application_name": device.application_name,
                    "network": device.network,
                }
            )
        self.protocol_events.appendleft(event)
        self._schedule_cache_save()

    def is_device_online(self, dev_eui: str) -> bool:
        """Return the current online state for a device."""
        return self._is_device_online(dev_eui)

    def offline_after_hours_for_device(self, dev_eui: str) -> int:
        """Return the offline threshold for one device."""
        return self.device_offline_after_hours.get(
            _clean_dev_eui(dev_eui),
            self.offline_after_hours,
        )

    def create_raw_sensors_for_device(self, dev_eui: str) -> bool:
        """Return whether raw sensors are enabled for one device."""
        return self.device_create_raw_sensors.get(
            _clean_dev_eui(dev_eui), self.create_raw_sensors
        )

    def create_remaining_sensors_for_device(self, dev_eui: str) -> bool:
        """Return whether remaining-payload sensors are enabled for one device."""
        return self.device_create_remaining_sensors.get(
            _clean_dev_eui(dev_eui), self.create_remaining_sensors
        )

    def _device_online_value(self, device: LoRaWANDevice, online: bool) -> LoRaWANValue:
        """Return the synthetic per-device online value."""
        last_seen = self.last_seen_by_device.get(device.dev_eui)
        return LoRaWANValue(
            key="device_online",
            name="Online",
            value=online,
            raw_key="device.online",
            attributes={
                "last_seen_at": last_seen,
                "offline_after_hours": self.offline_after_hours_for_device(device.dev_eui),
            },
        )

    def _downlink_diagnostic_values(self, device: LoRaWANDevice) -> list[LoRaWANValue]:
        """Return the queued and most recently sent downlink diagnostics."""
        last = self.last_downlink_by_device.get(device.dev_eui, {})
        values = [
            LoRaWANValue(
                key="downlink_next_send",
                name="Next Send Hex",
                value=self.next_downlink_by_device.get(device.dev_eui, {}).get("hex", "0"),
                raw_key="downlink.nextSend.hex",
            ),
            LoRaWANValue(
                key="downlink_last_send_hex",
                name="Last Send Hex",
                value=last.get("hex", "0"),
                raw_key="downlink.lastSend.hex",
            ),
        ]
        payload_hex = str(last.get("hex", ""))
        payload_json = last.get("json")
        if payload_hex or payload_json:
            try:
                raw_bytes = bytes.fromhex(payload_hex)
            except ValueError:
                raw_bytes = b""
            values.extend(
                [
                    LoRaWANValue(
                        key="downlink_raw_json",
                        name="Downlink Raw JSON",
                        value=payload_json or {},
                        raw_key="downlink.raw.json",
                    ),
                    LoRaWANValue(
                        key="downlink_raw_base64",
                        name="Downlink Raw Base64",
                        value=base64.b64encode(raw_bytes).decode(),
                        raw_key="downlink.raw.base64",
                    ),
                    LoRaWANValue(
                        key="downlink_raw_hex",
                        name="Downlink Raw Hex",
                        value=payload_hex,
                        raw_key="downlink.raw.hex",
                    ),
                    LoRaWANValue(
                        key="downlink_raw_string",
                        name="Downlink Raw String",
                        value=raw_bytes.decode(errors="replace"),
                        raw_key="downlink.raw.string",
                    ),
                ]
            )
        return values

    def _store_downlink_diagnostics(
        self,
        device: LoRaWANDevice,
        payload_hex: str,
        payload_json: dict[str, Any],
    ) -> None:
        """Store and publish diagnostics after a successful downlink."""
        self.last_downlink_by_device[device.dev_eui] = {
            "hex": payload_hex,
            "json": payload_json,
        }
        for value in self._downlink_diagnostic_values(device):
            self._store_value(device, value)
        self._schedule_cache_save()

    def _queue_downlink(
        self,
        device: LoRaWANDevice,
        profile: dict[str, Any],
        payload_hex: str,
    ) -> None:
        """Queue a downlink until the next uplink, optionally collecting payloads."""
        if profile.get("sendWithUplink") == "enabled & collect":
            payload_hex = (
                self.next_downlink_by_device.get(device.dev_eui, {}).get("hex", "")
                + payload_hex
            )
        self.next_downlink_by_device[device.dev_eui] = {
            "hex": payload_hex,
            "profile": profile,
        }
        self._record_protocol_event(
            "info",
            "downlink",
            "Downlink vorgemerkt",
            f"{device.device_name} ({device.dev_eui}), Next Send {payload_hex}",
            device,
        )
        for value in self._downlink_diagnostic_values(device):
            self._store_value(device, value)
        self._schedule_cache_save()

    def _send_queued_downlink(self, device: LoRaWANDevice) -> None:
        """Send a device's queued payload after receiving an uplink."""
        queued = self.next_downlink_by_device.pop(device.dev_eui, None)
        if queued is None:
            return
        network = device.network or (
            "ttn" if "@" in device.application_name else "chirpstack"
        )
        try:
            self.send_downlink(network, device, queued["profile"], queued["hex"])
        except Exception as err:  # noqa: BLE001 - preserve queued payload on any publish failure
            self.next_downlink_by_device[device.dev_eui] = queued
            _LOGGER.warning("Queued downlink for %s could not be sent: %s", device.dev_eui, err)
        for value in self._downlink_diagnostic_values(device):
            self._store_value(device, value)

    def push_queued_downlink(self, dev_eui: str) -> None:
        """Immediately send the payload waiting for a device's next uplink."""
        device = self.devices.get(_clean_dev_eui(dev_eui))
        if device is None:
            raise ValueError("Unbekanntes LoRaWAN-Gerät")
        if device.dev_eui not in self.next_downlink_by_device:
            raise ValueError("Kein Downlink wartet auf den Versand")
        self._send_queued_downlink(device)

    def entity_key(self, device: LoRaWANDevice, value: LoRaWANValue) -> str:
        """Return the stable internal key for a value."""
        return f"{self.entry.entry_id}_{device.dev_eui}_{value.key}"

    def platform_for_value(self, value: LoRaWANValue) -> str:
        """Choose the Home Assistant platform for a value."""
        if isinstance(value.value, bool):
            return "binary_sensor"
        assignment = assign_value("binary_sensor", None, value)
        if assignment.device_class is not None:
            return "binary_sensor"
        return "sensor"

    def entities_for_platform(self, platform: str) -> list[str]:
        """Return entity keys currently belonging to a platform."""
        return [
            entity_key
            for entity_key, entity_platform in self.entity_platforms.items()
            if entity_platform == platform
        ]

    def get_value(self, entity_key: str) -> LoRaWANValue | None:
        """Return the current value for an entity key."""
        return self.values.get(entity_key)

    def get_device(self, entity_key: str) -> LoRaWANDevice | None:
        """Return the device for an entity key."""
        return self.value_devices.get(entity_key)

    def diagnostics_for_device(self, dev_eui: str) -> dict[str, Any]:
        """Return the most recent raw and remaining MQTT data for one device."""
        device = self.devices.get(_clean_dev_eui(dev_eui))
        if device is None:
            return {"raw": None, "remaining": None}

        return {
            "raw": _cached_value_for(self, device.dev_eui, "raw_json"),
            "remaining": self.remaining_payload_by_device.get(device.dev_eui)
            or _cached_value_for(self, device.dev_eui, "remaining_json"),
        }

    def _refresh_downlink_controls(self, changed_dev_eui: str | None = None) -> None:
        """Create only controls affected by a device or profile change."""
        profiles_changed = self._downlink_profiles_source is not self.downlink_profiles
        if profiles_changed:
            self._downlink_profiles_source = self.downlink_profiles
            self._merged_downlink_profiles = merged_profiles(self.downlink_profiles)
        profiles = self._merged_downlink_profiles
        device_contexts = {
            device.dev_eui: (
                device.dev_eui,
                device.application_id,
                device.application_name,
                device.device_id,
                device.device_name,
                device.device_type,
                device.network,
            )
            for device in self.devices.values()
        }
        previous_controls = self.downlink_controls
        previous_contexts = self._downlink_device_contexts
        if (
            not profiles_changed
            and changed_dev_eui is not None
            and previous_contexts
            and previous_contexts.get(changed_dev_eui)
            == device_contexts.get(changed_dev_eui)
        ):
            return
        if (
            not profiles_changed
            and changed_dev_eui is None
            and previous_contexts == device_contexts
        ):
            return

        if (
            not profiles_changed
            and changed_dev_eui is not None
            and previous_contexts
        ):
            controls = {
                key: control
                for key, control in previous_controls.items()
                if control["device"].dev_eui != changed_dev_eui
            }
            device = self.devices.get(changed_dev_eui)
            if device is not None:
                controls.update(self._controls_for_device(device, profiles))
        else:
            controls = {
                key: control
                for device in self.devices.values()
                for key, control in self._controls_for_device(device, profiles).items()
            }
        self._downlink_device_contexts = device_contexts
        previous_controls = self.downlink_controls
        self.downlink_controls = controls
        removed_keys = previous_controls.keys() - controls.keys()
        added_keys = controls.keys() - previous_controls.keys()
        changed_keys = {
            key
            for key in previous_controls.keys() & controls.keys()
            if _downlink_control_state_changed(
                previous_controls[key], controls[key]
            )
        }
        for key in removed_keys:
            self._send_dispatcher(
                signal_for_entry(SIGNAL_REMOVE_DOWNLINK_CONTROL, self.entry.entry_id),
                key,
            )
        if removed_keys:
            registry = er.async_get(self.hass)
            prefix = f"{self.entry.entry_id}_"
            for entity in list(
                er.async_entries_for_config_entry(registry, self.entry.entry_id)
            ):
                if (
                    entity.config_entry_id == self.entry.entry_id
                    and entity.unique_id.startswith(prefix)
                    and "_downlink_" in entity.unique_id
                    and "_downlink_next_send" not in entity.unique_id
                    and "_downlink_last_send_" not in entity.unique_id
                    and entity.unique_id not in controls
                ):
                    registry.async_remove(entity.entity_id)
        if changed_keys:
            self._send_dispatcher(
                signal_for_entry(
                    SIGNAL_UPDATE_DOWNLINK_CONTROLS, self.entry.entry_id
                ),
            )
        for key in added_keys:
            self._send_dispatcher(
                signal_for_entry(SIGNAL_ADD_DOWNLINK_CONTROL, self.entry.entry_id),
                key,
            )

    def _controls_for_device(
        self, device: LoRaWANDevice, profiles: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Build downlink controls for one device only."""
        profile = profile_for_device(profiles, device.device_type)
        base_profile = next(
            (
                item
                for item in profiles
                if item.get("deviceType") == INTERNAL_BASE_PROFILE["deviceType"]
            ),
            INTERNAL_BASE_PROFILE,
        )
        parameters: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        base_parameter_names = {
            str(parameter.get("name", ""))
            for parameter in base_profile.get("downlinkParameter", [])
        }
        for parameter in base_profile.get("downlinkParameter", []):
            networks = parameter.get("networks")
            if not _parameter_matches_network(networks, device.network):
                continue
            parameters[str(parameter.get("name", ""))] = (base_profile, parameter)
        if profile is not None and profile.get("deviceType") != INTERNAL_BASE_PROFILE["deviceType"]:
            for parameter in profile.get("downlinkParameter", []):
                networks = parameter.get("networks")
                if not _parameter_matches_network(networks, device.network):
                    continue
                parameters[str(parameter.get("name", ""))] = (profile, parameter)
        controls = {}
        for index, (parameter_profile, parameter) in enumerate(parameters.values()):
            options = state_options(parameter)
            platform = {
                "number": "number",
                "boolean": "switch",
                "button": "button",
                "ascii": "text",
                "string": "text",
                "json": "text",
            }.get(parameter.get("type"))
            if parameter.get("type") == "number" and options:
                platform = "select"
            if platform is None:
                continue
            slug = re.sub(
                r"[^a-z0-9_]+",
                "_",
                str(parameter.get("name", "parameter")).casefold(),
            ).strip("_")
            scope = "base_" if str(parameter.get("name", "")) in base_parameter_names else ""
            key = (
                f"{self.entry.entry_id}_{device.dev_eui}_downlink_{platform}_"
                f"{scope}{slug or index}"
            )
            controls[key] = {
                "device": device,
                "profile": parameter_profile,
                "parameter": parameter,
                "platform": platform,
                "state_options": options,
            }
        return controls

    def downlink_controls_for_platform(self, platform: str) -> list[str]:
        """Return current control keys for one Home Assistant entity platform."""
        self._refresh_downlink_controls()
        return [key for key, control in self.downlink_controls.items() if control["platform"] == platform]

    def get_downlink_control(self, entity_key: str) -> dict[str, Any] | None:
        """Return one downlink control descriptor."""
        return self.downlink_controls.get(entity_key)

    def set_device_type(self, dev_eui: str, device_type: str) -> None:
        """Set a device type and rebuild its downlink controls."""
        device = self.devices.get(_clean_dev_eui(dev_eui))
        if device is None:
            raise ValueError("Unbekanntes LoRaWAN-Gerät")
        device.device_type = device_type.strip() or None
        self._refresh_downlink_controls(device.dev_eui)
        self._schedule_cache_save()

    def send_downlink_control(self, entity_key: str, value: Any) -> None:
        """Encode and publish a Home Assistant control value as a downlink."""
        control = self.downlink_controls.get(entity_key)
        if control is None:
            raise RuntimeError("Downlink-Steuerung ist nicht verfügbar")
        device = control["device"]
        parameter = control["parameter"]
        profile = control["profile"]
        if parameter.get("type") == "json":
            try:
                payload = json.loads(str(value))
            except json.JSONDecodeError as err:
                raise ValueError("Downlink muss gültiges JSON sein") from err
            if not isinstance(payload, dict):
                raise ValueError("Downlink-JSON muss ein Objekt sein")
            network = device.network or (
                "ttn" if "@" in device.application_name else "chirpstack"
            )
            if network == "ttn":
                application, _, tenant = device.application_name.partition("@")
                app = application or device.application_id
                mode = "replace" if parameter.get("name") == "replace" else "push"
                topic = f"v3/{app}{'@' + tenant if tenant else ''}/devices/{device.device_id}/down/{mode}"
            elif network == "chirpstack":
                topic = f"application/{device.application_id}/device/{device.dev_eui}/command/down"
            else:
                raise ValueError("Unbekannter LoRaWAN-Netzwerkserver")
            if self._mqtt_client is None or not self.connected:
                raise RuntimeError("MQTT ist nicht verbunden")
            self._mqtt_client.publish(topic, json.dumps(payload))
            payload_hex = ""
            downlinks = payload.get("downlinks")
            encoded = (
                downlinks[0].get("frm_payload")
                if isinstance(downlinks, list) and downlinks
                else payload.get("data")
            )
            if isinstance(encoded, str):
                try:
                    payload_hex = base64.b64decode(encoded).hex().upper()
                except Exception:  # noqa: BLE001 - malformed broker payload is non-fatal
                    payload_hex = ""
            self._store_downlink_diagnostics(device, payload_hex, payload)
            return
        network = device.network or ("ttn" if "@" in device.application_name else "chirpstack")
        if str(parameter.get("name", "")).casefold() == "customsend":
            device_profile = profile_for_device(
                merged_profiles(self.downlink_profiles),
                device.device_type,
            ) or INTERNAL_BASE_PROFILE
            payload, custom_profile, push = custom_send_request(value, device_profile)
            if not push and custom_profile.get("sendWithUplink", "disabled") != "disabled":
                self._queue_downlink(device, custom_profile, payload)
                return
            self.send_downlink(network, device, custom_profile, payload)
            return
        payload = parameter_payload(parameter, value)
        if profile.get("sendWithUplink", "disabled") != "disabled":
            self._queue_downlink(device, {**profile, **parameter}, payload)
            return
        self.send_downlink(network, device, {**profile, **parameter}, payload)

    async def async_load_cache(self) -> None:
        """Load cached devices and values from Home Assistant storage."""
        data = await self._store.async_load()
        if not data:
            return

        self.devices = {
            dev_eui: _device_from_json(device)
            for dev_eui, device in (data.get("devices") or {}).items()
        }
        self.last_seen_by_device = dict(data.get("last_seen_by_device") or {})
        self.uplinks_by_device = {
            dev_eui: records[:UPLINK_HISTORY_LIMIT]
            for dev_eui, records in (data.get("uplinks_by_device") or {}).items()
            if isinstance(records, list)
        }
        self.remaining_payload_by_device = {
            dev_eui: payload
            for dev_eui, payload in (
                data.get("remaining_payload_by_device") or {}
            ).items()
            if isinstance(payload, dict)
        }
        cached_value_devices = data.get("value_devices") or {}
        self.values = {}
        for entity_key, value_data in (data.get("values") or {}).items():
            value = _value_from_json(value_data)
            dev_eui = cached_value_devices.get(entity_key, "")
            self.values[entity_key] = value
        self.entity_platforms = {
            entity_key: platform
            for entity_key, platform in (data.get("entity_platforms") or {}).items()
            if entity_key in self.values
        }
        self.value_devices = {}
        for entity_key, dev_eui in cached_value_devices.items():
            device = self.devices.get(dev_eui)
            if device is not None and entity_key in self.values:
                self.value_devices[entity_key] = device
        self.last_message_at = data.get("last_message_at")
        self.last_topic = data.get("last_topic")
        self.recent_messages = deque(data.get("recent_messages") or [], maxlen=10)
        self.last_downlink_by_device = dict(data.get("last_downlink_by_device") or {})
        self.next_downlink_by_device = dict(data.get("next_downlink_by_device") or {})
        self.offline_since_by_device = dict(data.get("offline_since_by_device") or {})
        self.protocol_events = deque(data.get("protocol_events") or [], maxlen=250)

    async def async_save_cache(self) -> None:
        """Persist the latest devices and values for restart recovery."""
        started = perf_counter() if self._performance_enabled else None
        snapshot_started = perf_counter() if self._performance_enabled else None
        # Snapshot while the event loop owns the runtime; Store serializes this
        # independent copy in its executor.
        snapshot = {
            "devices": {
                dev_eui: _device_to_json(device)
                for dev_eui, device in self.devices.items()
            },
            "values": {
                entity_key: _value_to_json(value)
                for entity_key, value in self.values.items()
            },
            "value_devices": {
                entity_key: device.dev_eui
                for entity_key, device in self.value_devices.items()
            },
            "entity_platforms": dict(self.entity_platforms),
            "last_seen_by_device": dict(self.last_seen_by_device),
            "uplinks_by_device": deepcopy(self.uplinks_by_device),
            "remaining_payload_by_device": deepcopy(self.remaining_payload_by_device),
            "last_message_at": self.last_message_at,
            "last_topic": self.last_topic,
            "recent_messages": deepcopy(list(self.recent_messages)),
            "last_downlink_by_device": deepcopy(self.last_downlink_by_device),
            "next_downlink_by_device": deepcopy(self.next_downlink_by_device),
            "offline_since_by_device": dict(self.offline_since_by_device),
            "protocol_events": deepcopy(list(self.protocol_events)),
        }
        if snapshot_started is not None:
            self._record_timing("cache_snapshot", snapshot_started)
        await self._store.async_save(
            snapshot
        )
        self._record_performance("cache_save", started)

    def status(self) -> dict[str, Any]:
        """Return MQTT and LoRaWAN receive status for the frontend panel."""
        status = {
            "configured": bool(self.host),
            "connected": self.connected,
            "host": self.host,
            "port": self.port,
            "ssl": self.use_ssl,
            "username": self.username,
            "has_password": bool(self.password),
            "topics": self.topic_filters,
            "last_error": self.last_error,
            "last_connected_at": self.last_connected_at,
            "last_disconnected_at": self.last_disconnected_at,
            "last_message_at": self.last_message_at,
            "last_topic": self.last_topic,
            "message_count": self.message_count,
            "unsupported_message_count": self.unsupported_message_count,
            "lns_counts": dict(self.lns_counts),
            "downlink_event_count": self.downlink_event_count,
            "downlink_event_counts": dict(self.downlink_event_counts),
            "last_downlink_event_at": self.last_downlink_event_at,
            "last_downlink_topic": self.last_downlink_topic,
            "device_count": len(self.devices),
            "entity_count": len(self.values),
            "offline_after_hours": self.offline_after_hours,
            "recent_messages": list(self.recent_messages),
            "protocol_events": list(self.protocol_events),
            "performance": self.performance_status(),
        }
        return status

    def _pending_work_count(self) -> int:
        """Count integration-owned scheduled or running work items."""
        return sum(
            item is not None
            for item in (
                self._cache_save_handle,
                self._cache_save_task,
                self._entity_update_handle,
                self._stop_task,
            )
        )

    def _record_performance(self, operation: str, started: float | None) -> None:
        """Record one legacy-compatible operation timing."""
        if started is None:
            return
        elapsed_ms = round((perf_counter() - started) * 1000, 3)
        self._record_timing_ms(operation, elapsed_ms)
        if operation == "message":
            self._performance["last_message_ms"] = elapsed_ms
        elif operation == "entity_update":
            self._performance["entity_updates"] += 1
            self._performance["last_entity_update_ms"] = elapsed_ms
            previous_max = self._performance["max_entity_update_ms"]
            self._performance["max_entity_update_ms"] = (
                elapsed_ms
                if previous_max is None
                else max(previous_max, elapsed_ms)
            )
        elif operation == "cache_save":
            self._performance["last_cache_save_ms"] = elapsed_ms
            self._performance["cache_saves"] += 1

    def _record_timing(self, operation: str, started: float | None) -> None:
        """Record a monotonic timing only when the operation was sampled."""
        if started is None or not self._performance_enabled:
            return
        self._record_timing_ms(operation, (perf_counter() - started) * 1000)

    def _record_timing_ms(self, operation: str, elapsed_ms: float) -> None:
        """Update one bounded timing aggregate."""
        timing = self._performance["timings"].get(operation)
        if timing is None:
            return
        elapsed = round(max(0.0, elapsed_ms), 3)
        timing["count"] += 1
        timing["total_ms"] += elapsed
        timing["max_ms"] = max(timing["max_ms"], elapsed)
        timing["last_ms"] = elapsed

    def _call_soon_threadsafe(self, callback: Callable[..., Any], *args: Any) -> None:
        """Schedule a paho callback without failing during HA shutdown."""
        if self._stopping or self._stopped:
            return
        try:
            self.hass.loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            # The HA loop may already be closing while paho leaves its thread.
            return


def add_runtime_listener(
    hass: HomeAssistant,
    signal: str,
    entry_id: str,
    add_entity: Callable[[str], None],
    *,
    runtime: LoRaWANRuntime | None = None,
) -> UnsubscribeCallback:
    """Register a dispatcher listener for this config entry."""
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    def _connect(listener: Callable[..., Any]) -> UnsubscribeCallback:
        signal_name = signal_for_entry(signal, entry_id)
        if runtime is not None:
            return runtime.add_dispatcher_listener(signal_name, listener)
        return async_dispatcher_connect(hass, signal_name, listener)

    if signal == SIGNAL_DEVICE_ADDED:
        @callback
        def _handle_device_add(entity_key: str) -> None:
            add_entity(entity_key)

        return _connect(_handle_device_add)

    @callback
    def _handle_add(entity_key: str) -> None:
        add_entity(entity_key)

    return _connect(_handle_add)


def _stop_mqtt_client(client: mqtt_client.Client) -> None:
    """Stop a paho client; called in HA's executor because loop_stop can wait."""
    try:
        client.disconnect()
    finally:
        client.loop_stop()


def _new_mqtt_client(client_id: str) -> mqtt_client.Client:
    """Create a Paho client with the current callback API when available."""
    kwargs: dict[str, Any] = {"client_id": client_id}
    callback_api_version = getattr(mqtt_client, "CallbackAPIVersion", None)
    if callback_api_version is not None:
        kwargs["callback_api_version"] = callback_api_version.VERSION2
    try:
        return mqtt_client.Client(**kwargs)
    except TypeError as err:
        if "callback_api_version" not in str(err):
            raise
        return mqtt_client.Client(client_id=client_id)


def _raise_on_mqtt_error(operation: str, result: Any) -> None:
    """Turn an immediate Paho error code into a setup/reconnect exception."""
    if isinstance(result, tuple):
        result = result[0] if result else None
    if result is not None and result != mqtt_client.MQTT_ERR_SUCCESS:
        raise ConnectionError(f"MQTT {operation} failed with code {result}")


def _utc_now() -> str:
    """Return the current UTC time in ISO format."""
    return datetime.now(UTC).isoformat()


def _format_duration(seconds: float) -> str:
    """Return a compact German duration for protocol messages."""
    total_minutes = max(0, int(seconds // 60))
    days, remainder = divmod(total_minutes, 1440)
    hours, minutes = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days} Tag" if days == 1 else f"{days} Tage")
    if hours:
        parts.append(f"{hours} Std.")
    if minutes or not parts:
        parts.append(f"{minutes} Min.")
    return " ".join(parts)


def _downlink_event(topic: str) -> str | None:
    """Return the downlink lifecycle event represented by an MQTT topic."""
    parts = topic.split("/")
    if topic.startswith("v3/") and len(parts) >= 6 and parts[-2] == "down":
        return parts[-1].casefold()
    if topic.startswith("application/") and topic.endswith("/command/down"):
        return "command"
    if topic.startswith("application/") and "/event/" in topic:
        event = parts[-1].casefold()
        if event in {"ack", "txack", "nack", "failed"}:
            return event
    return None


def _parse_utc(value: str | None) -> datetime | None:
    """Parse an ISO timestamp as UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _device_to_json(device: LoRaWANDevice) -> dict[str, Any]:
    """Serialize a LoRaWAN device."""
    return {
        "application_id": device.application_id,
        "application_name": device.application_name,
        "dev_eui": device.dev_eui,
        "device_id": device.device_id,
        "device_name": device.device_name,
        "device_type": device.device_type,
        "network": device.network,
    }


def _device_from_json(data: dict[str, Any]) -> LoRaWANDevice:
    """Deserialize a LoRaWAN device."""
    return LoRaWANDevice(
        application_id=data["application_id"],
        application_name=data["application_name"],
        dev_eui=data["dev_eui"],
        device_id=data["device_id"],
        device_name=data["device_name"],
        device_type=data.get("device_type"),
        network=data.get("network", ""),
    )


def _value_to_json(value: LoRaWANValue) -> dict[str, Any]:
    """Serialize one LoRaWAN value."""
    return {
        "key": value.key,
        "name": value.name,
        "value": deepcopy(value.value),
        "raw_key": value.raw_key,
        "attributes": deepcopy(value.attributes),
    }


def _value_from_json(data: dict[str, Any]) -> LoRaWANValue:
    """Deserialize one LoRaWAN value."""
    return LoRaWANValue(
        key=data["key"],
        name=data["name"],
        value=data.get("value"),
        raw_key=data["raw_key"],
        attributes=data.get("attributes") or {},
    )


def _is_diagnostic_value(value: LoRaWANValue) -> bool:
    """Return true for raw/remaining diagnostic values."""
    return value.key.startswith("raw_") or value.key.startswith("remaining_")


def _clean_dev_eui(value: str) -> str:
    """Normalize a DevEUI for config lookups."""
    return str(value or "").replace(":", "").replace("-", "").upper()


def _parameter_matches_network(networks: Any, network: str) -> bool:
    """Return whether a parameter is usable for the current network."""
    if not networks:
        return True
    if isinstance(networks, str):
        return network == networks
    if not isinstance(networks, (list, tuple, set, frozenset)):
        return False
    return network in networks


def _downlink_control_state_changed(
    previous: dict[str, Any], current: dict[str, Any]
) -> bool:
    """Return whether an existing downlink entity needs a state refresh.

    The profile descriptor also contains transport settings and the complete
    profile parameter list. Those fields are needed when the entity sends a
    value, but changing one profile parameter must not make every other entity
    look changed. Only fields exposed by the entity or used to select its HA
    platform are relevant for a state refresh.
    """
    return any(
        previous.get(field) != current.get(field)
        for field in ("device", "parameter", "platform", "state_options")
    )


def _payload_dev_eui(topic: str, payload: dict[str, Any]) -> str | None:
    """Extract a DevEUI before normalization so diagnostics can be skipped."""
    if topic.startswith("v3/") or "end_device_ids" in payload:
        ids = payload.get("end_device_ids") or {}
        value = ids.get("dev_eui") or ids.get("device_id")
    elif topic.startswith("application/") or "deviceInfo" in payload:
        info = payload.get("deviceInfo") or {}
        value = info.get("devEui") or _topic_device_part(topic)
    else:
        return None
    return _clean_dev_eui(value) if value else None


def _topic_device_part(topic: str) -> str | None:
    """Return the device segment from a ChirpStack topic."""
    parts = topic.split("/")
    try:
        return parts[parts.index("device") + 1]
    except (ValueError, IndexError):
        return None


def _cached_value_for(runtime: LoRaWANRuntime, dev_eui: str, key: str) -> Any:
    """Read a legacy diagnostic value from the value cache."""
    value = runtime.values.get(f"{runtime.entry.entry_id}_{dev_eui}_{key}")
    return value.value if value is not None else None
