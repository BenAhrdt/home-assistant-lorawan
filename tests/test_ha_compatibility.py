"""Regression tests for the Home Assistant lifecycle/API compatibility fixes."""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime
import ssl
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "lorawan"

try:
    from homeassistant.components.climate import ClimateEntity
    from homeassistant.config_entries import ConfigEntry, SOURCE_USER

    try:
        from pytest_homeassistant_custom_component.common import MockConfigEntry
    except ImportError:
        class MockConfigEntry(ConfigEntry):
            """Minimal current-Core replacement for the outdated test plugin."""

            def __init__(
                self,
                *,
                domain,
                data,
                entry_id=None,
                options=None,
                title=None,
                **kwargs,
            ):
                super().__init__(
                    domain=domain,
                    data=data,
                    options=options or {},
                    title=title or domain,
                    source=SOURCE_USER,
                    version=1,
                    minor_version=1,
                    discovery_keys=MappingProxyType({}),
                    subentries_data=None,
                    unique_id=None,
                    created_at=datetime.now(UTC),
                    modified_at=datetime.now(UTC),
                )

    HA_AVAILABLE = True
except ImportError:
    ClimateEntity = None
    MockConfigEntry = None
    HA_AVAILABLE = False


def _attributes_named(tree: ast.AST, name: str) -> list[ast.Attribute]:
    """Return attribute references with the requested final name."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == name
    ]


def _has_ancestor(node: ast.AST, parents: dict[ast.AST, ast.AST], predicate) -> bool:
    """Return whether an AST node is wrapped by a matching ancestor."""
    parent = parents.get(node)
    while parent is not None:
        if predicate(parent):
            return True
        parent = parents.get(parent)
    return False


class SourceContractTests(unittest.TestCase):
    """Tests that do not require a Home Assistant installation."""

    def test_tls_configuration_is_offloaded(self):
        runtime_tree = ast.parse(
            (INTEGRATION / "runtime.py").read_text(encoding="utf-8")
        )
        config_flow_tree = ast.parse(
            (INTEGRATION / "config_flow.py").read_text(encoding="utf-8")
        )

        for tree, wrapper in (
            (runtime_tree, "async_add_executor_job"),
            (config_flow_tree, "to_thread"),
        ):
            parents = {
                child: parent
                for parent in ast.walk(tree)
                for child in ast.iter_child_nodes(parent)
            }
            tls_references = _attributes_named(tree, "tls_set")
            self.assertEqual(len(tls_references), 1)
            self.assertTrue(
                _has_ancestor(
                    tls_references[0],
                    parents,
                    lambda node, wrapper=wrapper: isinstance(node, ast.Call)
                    and getattr(node.func, "attr", None) == wrapper,
                ),
            )

    def test_registry_and_climate_source_uses_current_contract(self):
        init_source = (INTEGRATION / "__init__.py").read_text(encoding="utf-8")
        scheduler_source = (INTEGRATION / "uplink_scheduler.py").read_text(
            encoding="utf-8"
        )
        climate_source = (INTEGRATION / "climate.py").read_text(encoding="utf-8")

        self.assertNotIn("device_registry.devices.get_devices_for_config_entry_id", init_source)
        self.assertNotIn("async_get_device(", init_source)
        self.assertIn("async_entries_for_config_entry", init_source)
        self.assertIn(
            "async_entries_for_config_entry",
            (INTEGRATION / "entity_migrations.py").read_text(encoding="utf-8"),
        )
        self.assertIn("async_get_device_by_identifier", init_source)
        self.assertIn("async_get_device_by_identifier", scheduler_source)
        self.assertNotIn("_attr_temperature_unit", climate_source)
        self.assertNotIn("def current_temperature(", climate_source)
        self.assertNotIn("def target_temperature(", climate_source)
        self.assertIn("_attr_native_temperature_unit", climate_source)
        self.assertIn("def native_current_temperature", climate_source)
        self.assertIn("def native_target_temperature", climate_source)


@unittest.skipUnless(HA_AVAILABLE, "Home Assistant test dependencies are not installed")
class HomeAssistantCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    """Exercise lifecycle behavior with the installed Home Assistant core."""

    def test_current_core_exposes_the_required_2026_registry_and_climate_api(self):
        from homeassistant.helpers import device_registry as dr

        self.assertTrue(hasattr(dr, "async_entries_for_config_entry"))
        if not hasattr(dr.DeviceRegistry, "async_get_device_by_identifier"):
            self.skipTest("local HA is older than the requested 2026.12 API")
        self.assertTrue(hasattr(dr.DeviceRegistry, "async_get_devices"))
        self.assertTrue(hasattr(ClimateEntity, "native_temperature_unit"))
        self.assertTrue(hasattr(ClimateEntity, "native_current_temperature"))
        self.assertTrue(hasattr(ClimateEntity, "native_target_temperature"))

    async def test_setup_unload_and_repeated_setup_are_idempotent(self):
        import custom_components.lorawan as integration
        from custom_components.lorawan import DOMAIN

        class Scheduler:
            async def async_load(self):
                self.loads = getattr(self, "loads", 0) + 1

        class Runtime:
            instances: ClassVar[list] = []

            def __init__(self, hass, entry):
                self.stopped = False
                self.uplink_scheduler = Scheduler()
                self.start_count = 0
                self.stop_count = 0
                Runtime.instances.append(self)

            async def async_start(self):
                self.start_count += 1

            async def async_stop(self):
                self.stop_count += 1
                self.stopped = True

        class ConfigEntries:
            def __init__(self, entry):
                self.entry = entry
                self.forward_count = 0
                self.unload_count = 0

            def async_entries(self, domain):
                return [self.entry]

            async def async_forward_entry_setups(self, entry, platforms):
                self.forward_count += 1

            async def async_unload_platforms(self, entry, platforms):
                self.unload_count += 1
                return True

        entry = MockConfigEntry(domain=DOMAIN, entry_id="entry", data={})
        entry.async_on_unload = lambda callback: None
        entry.add_update_listener = lambda callback: lambda: None
        config_entries = ConfigEntries(entry)
        hass = SimpleNamespace(
            data={},
            is_running=True,
            config_entries=config_entries,
        )

        no_op = patch.multiple(
            integration,
            LoRaWANRuntime=Runtime,
            _sync_entry_title=lambda hass, entry: None,
            _remove_obsolete_remaining_entities=lambda hass, entry: None,
            _remove_stale_downlink_entities=lambda hass, entry, runtime: None,
            _remove_stale_climate_entities=lambda hass, entry: None,
            _remove_stale_cover_entities=lambda hass, entry: None,
            _remove_stale_composed_entities=lambda *args: None,
            _detach_legacy_shared_devices=lambda hass, entry: None,
        )
        with no_op:
            self.assertTrue(await integration.async_setup_entry(hass, entry))
            self.assertTrue(await integration.async_setup_entry(hass, entry))
            self.assertEqual(len(Runtime.instances), 1)
            self.assertEqual(Runtime.instances[0].start_count, 1)
            self.assertEqual(config_entries.forward_count, 1)

            self.assertTrue(await integration.async_unload_entry(hass, entry))
            self.assertEqual(Runtime.instances[0].stop_count, 1)
            self.assertEqual(config_entries.unload_count, 1)
            self.assertNotIn(entry.entry_id, hass.data[DOMAIN])

            # A second unload is a harmless no-op and does not recreate state.
            self.assertTrue(await integration.async_unload_entry(hass, entry))

    async def test_global_setup_is_idempotent(self):
        import custom_components.lorawan as integration

        class HTTP:
            def __init__(self):
                self.calls = 0

            async def async_register_static_paths(self, paths):
                self.calls += 1

        class Services:
            def __init__(self):
                self.calls = []

            def async_register(self, domain, service, handler, schema=None):
                self.calls.append((domain, service))

        hass = SimpleNamespace(data={}, http=HTTP(), services=Services())
        with (
            patch.object(integration.frontend, "async_register_built_in_panel"),
            patch.object(integration.websocket_api, "async_register_command") as ws,
        ):
            self.assertTrue(await integration.async_setup(hass, {}))
            self.assertTrue(await integration.async_setup(hass, {}))

        self.assertEqual(hass.http.calls, 1)
        self.assertEqual(len(hass.services.calls), 3)
        self.assertEqual(ws.call_count, 8)

    async def test_setup_failures_are_converted_and_cleaned(self):
        from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

        import custom_components.lorawan as integration
        from custom_components.lorawan import DOMAIN

        class Scheduler:
            async def async_load(self):
                return None

        class Runtime:
            failure: ClassVar[Exception] = OSError("broker unavailable")
            instances: ClassVar[list] = []

            def __init__(self, hass, entry):
                self.stopped = False
                self.uplink_scheduler = Scheduler()
                self.stop_count = 0
                Runtime.instances.append(self)

            async def async_start(self):
                raise self.failure

            async def async_stop(self):
                self.stop_count += 1
                self.stopped = True

        class ConfigEntries:
            async def async_forward_entry_setups(self, entry, platforms):
                raise AssertionError("platform forwarding must not run")

        no_op = patch.multiple(
            integration,
            LoRaWANRuntime=Runtime,
            _sync_entry_title=lambda hass, entry: None,
            _remove_obsolete_remaining_entities=lambda hass, entry: None,
            _remove_stale_downlink_entities=lambda hass, entry, runtime: None,
            _remove_stale_climate_entities=lambda hass, entry: None,
            _remove_stale_cover_entities=lambda hass, entry: None,
            _remove_stale_composed_entities=lambda *args: None,
            _detach_legacy_shared_devices=lambda hass, entry: None,
        )

        for failure, expected in (
            (OSError("broker unavailable"), ConfigEntryNotReady),
            (ssl.SSLError("invalid CA store"), ConfigEntryError),
        ):
            with self.subTest(failure=type(failure).__name__), no_op:
                Runtime.failure = failure
                entry = MockConfigEntry(
                    domain=DOMAIN,
                    entry_id=f"entry-{len(Runtime.instances)}",
                    data={},
                )
                entry.async_on_unload = lambda callback: None
                entry.add_update_listener = lambda callback: lambda: None
                hass = SimpleNamespace(
                    data={},
                    is_running=True,
                    config_entries=ConfigEntries(),
                )
                with self.assertRaises(expected):
                    await integration.async_setup_entry(hass, entry)
                runtime = Runtime.instances[-1]
                self.assertEqual(runtime.stop_count, 1)
                self.assertNotIn(entry.entry_id, hass.data[DOMAIN])

    async def test_real_runtime_activation_path_setup_unload_and_retry(self):
        """Exercise the actual runtime through the config-entry lifecycle."""
        from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

        import custom_components.lorawan as integration
        from custom_components.lorawan import DOMAIN
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan.runtime import LoRaWANRuntime

        loop = asyncio.get_running_loop()
        clients = []
        runtimes = []

        class Client:
            mode = "ok"

            def __init__(self, client_id, callback_api_version=None):
                self.client_id = client_id
                self.callback_api_version = callback_api_version
                self.tls_thread = None
                self.disconnect_thread = None
                self.loop_stop_thread = None
                self.on_connect = None
                self.on_disconnect = None
                self.on_message = None
                clients.append(self)

            def tls_set(self):
                self.tls_thread = threading.current_thread()
                if self.mode == "tls_error":
                    raise ssl.SSLError("invalid CA store")

            def reconnect_delay_set(self, min_delay, max_delay):
                self.reconnect_delay = (min_delay, max_delay)

            def connect_async(self, host, port, keepalive):
                self.connect_args = (host, port, keepalive)
                if self.mode == "connect_error":
                    return runtime_module.mqtt_client.MQTT_ERR_CONN_REFUSED
                return None

            def loop_start(self):
                self.loop_started = True
                return runtime_module.mqtt_client.MQTT_ERR_SUCCESS

            def disconnect(self):
                self.disconnect_thread = threading.current_thread()

            def loop_stop(self):
                self.loop_stop_thread = threading.current_thread()

        class ConfigEntries:
            async def async_forward_entry_setups(self, entry, platforms):
                return None

            async def async_unload_platforms(self, entry, platforms):
                return True

        async def async_add_executor_job(target, *args):
            return target(*args)

        def make_runtime(hass, entry):
            runtime = LoRaWANRuntime(hass, entry)
            runtime.uplink_scheduler.async_load = AsyncMock()
            runtime.async_load_cache = AsyncMock()
            runtime.async_save_cache = AsyncMock()
            runtimes.append(runtime)
            return runtime

        def new_entry(entry_id):
            entry = MockConfigEntry(
                domain=DOMAIN,
                entry_id=entry_id,
                data={"host": "broker", "port": 1883, "ssl": True},
            )
            entry.async_on_unload = lambda callback: None
            entry.add_update_listener = lambda callback: lambda: None
            return entry

        hass = SimpleNamespace(
            loop=loop,
            data={},
            is_running=True,
            config=SimpleNamespace(
                config_dir="/tmp/lorawan-ha-activation",
                path=lambda *parts: str(
                    Path("/tmp/lorawan-ha-activation", *parts)
                ),
            ),
            config_entries=ConfigEntries(),
            async_add_executor_job=async_add_executor_job,
            async_create_task=asyncio.create_task,
        )
        no_op = patch.multiple(
            integration,
            LoRaWANRuntime=make_runtime,
            _sync_entry_title=lambda hass, entry: None,
            _remove_obsolete_remaining_entities=lambda hass, entry: None,
            _remove_stale_downlink_entities=lambda hass, entry, runtime: None,
            _remove_stale_climate_entities=lambda hass, entry: None,
            _remove_stale_cover_entities=lambda hass, entry: None,
            _remove_stale_composed_entities=lambda *args: None,
            _detach_legacy_shared_devices=lambda hass, entry: None,
        )
        try:
            with (
                no_op,
                patch.object(runtime_module.mqtt_client, "Client", Client),
                patch.object(
                    runtime_module,
                    "async_track_time_interval",
                    return_value=lambda: None,
                ),
            ):
                entry = new_entry("activation-success")
                self.assertTrue(await integration.async_setup_entry(hass, entry))
                self.assertTrue(hass.data[DOMAIN][entry.entry_id] is runtimes[0])
                self.assertIsNotNone(clients[0].tls_thread)
                self.assertIsNotNone(clients[0].loop_started)

                self.assertTrue(await integration.async_unload_entry(hass, entry))
                self.assertIsNotNone(clients[0].disconnect_thread)
                self.assertIsNotNone(clients[0].loop_stop_thread)
                self.assertNotIn(entry.entry_id, hass.data[DOMAIN])

                self.assertTrue(await integration.async_setup_entry(hass, entry))
                self.assertEqual(len(runtimes), 2)
                self.assertTrue(await integration.async_unload_entry(hass, entry))

                for mode, expected in (
                    ("tls_error", ConfigEntryError),
                    ("connect_error", ConfigEntryNotReady),
                ):
                    with self.subTest(mode=mode):
                        Client.mode = mode
                        failed_entry = new_entry(f"activation-{mode}")
                        with self.assertRaises(expected):
                            await integration.async_setup_entry(hass, failed_entry)
                        self.assertNotIn(
                            failed_entry.entry_id,
                            hass.data[DOMAIN],
                        )
        finally:
            Client.mode = "ok"

    async def test_multiple_config_entries_get_independent_runtimes(self):
        import custom_components.lorawan as integration
        from custom_components.lorawan import DOMAIN

        class Scheduler:
            async def async_load(self):
                return None

        class Runtime:
            instances: ClassVar[list] = []

            def __init__(self, hass, entry):
                self.stopped = False
                self.uplink_scheduler = Scheduler()
                self.entry_id = entry.entry_id
                Runtime.instances.append(self)

            async def async_start(self):
                return None

            async def async_stop(self):
                self.stopped = True

        class ConfigEntries:
            async def async_forward_entry_setups(self, entry, platforms):
                return None

            async def async_unload_platforms(self, entry, platforms):
                return True

        entries = [
            MockConfigEntry(domain=DOMAIN, entry_id="entry-a", data={}),
            MockConfigEntry(domain=DOMAIN, entry_id="entry-b", data={}),
        ]
        for entry in entries:
            entry.async_on_unload = lambda callback: None
            entry.add_update_listener = lambda callback: lambda: None
        hass = SimpleNamespace(
            data={},
            is_running=True,
            config_entries=ConfigEntries(),
        )
        no_op = patch.multiple(
            integration,
            LoRaWANRuntime=Runtime,
            _sync_entry_title=lambda hass, entry: None,
            _remove_obsolete_remaining_entities=lambda hass, entry: None,
            _remove_stale_downlink_entities=lambda hass, entry, runtime: None,
            _remove_stale_climate_entities=lambda hass, entry: None,
            _remove_stale_cover_entities=lambda hass, entry: None,
            _remove_stale_composed_entities=lambda *args: None,
            _detach_legacy_shared_devices=lambda hass, entry: None,
        )
        with no_op:
            for entry in entries:
                self.assertTrue(await integration.async_setup_entry(hass, entry))
            self.assertEqual(
                {runtime.entry_id for runtime in Runtime.instances},
                {entry.entry_id for entry in entries},
            )
            for entry in entries:
                self.assertTrue(await integration.async_unload_entry(hass, entry))
        self.assertFalse(hass.data[DOMAIN])

    async def test_unload_removes_runtime_when_stop_reports_an_error(self):
        import custom_components.lorawan as integration
        from custom_components.lorawan import DOMAIN

        class Runtime:
            stopped = False

            async def async_stop(self):
                raise RuntimeError("stop failed")

        class ConfigEntries:
            async def async_unload_platforms(self, entry, platforms):
                return True

        entry = MockConfigEntry(domain=DOMAIN, entry_id="entry", data={})
        hass = SimpleNamespace(
            data={DOMAIN: {entry.entry_id: Runtime()}},
            config_entries=ConfigEntries(),
        )
        self.assertTrue(await integration.async_unload_entry(hass, entry))
        self.assertNotIn(entry.entry_id, hass.data[DOMAIN])

    async def test_tls_reconnect_and_executor_shutdown(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan.runtime import LoRaWANRuntime

        main_thread = threading.current_thread()
        unsubscribe_calls = []

        class Client:
            instances: ClassVar[list] = []

            def __init__(self, client_id, callback_api_version=None):
                self.client_id = client_id
                self.callback_api_version = callback_api_version
                self.tls_thread = None
                self.disconnect_thread = None
                self.loop_stop_thread = None
                self.reconnect_delay = None
                self.connect_timeout = None
                self.subscriptions = []
                self.on_connect = None
                self.on_disconnect = None
                self.on_message = None
                Client.instances.append(self)

            def username_pw_set(self, username, password):
                self.credentials = (username, password)

            def tls_set(self):
                self.tls_thread = threading.current_thread()

            def reconnect_delay_set(self, min_delay, max_delay):
                self.reconnect_delay = (min_delay, max_delay)

            def connect_async(self, host, port, keepalive):
                self.connect_args = (host, port, keepalive)

            def loop_start(self):
                self.loop_started = True

            def subscribe(self, topic):
                self.subscriptions.append(topic)
                return (
                    runtime_module.mqtt_client.MQTT_ERR_SUCCESS,
                    len(self.subscriptions),
                )

            def disconnect(self):
                self.disconnect_thread = threading.current_thread()

            def loop_stop(self):
                self.loop_stop_thread = threading.current_thread()

        async def save_cache():
            return None

        def unsubscribe():
            unsubscribe_calls.append(True)

        executor = ThreadPoolExecutor(max_workers=2)
        loop = asyncio.get_running_loop()

        async def async_add_executor_job(target, *args):
            return await loop.run_in_executor(executor, target, *args)

        hass = SimpleNamespace(
            loop=loop,
            data={},
            config=SimpleNamespace(
                config_dir="/tmp/lorawan-ha-compat",
                path=lambda *parts: str(Path("/tmp/lorawan-ha-compat", *parts)),
            ),
            async_add_executor_job=async_add_executor_job,
            async_create_task=asyncio.create_task,
        )
        entry = MockConfigEntry(
            domain="lorawan",
            entry_id="entry",
            data={"host": "broker", "port": 1883, "ssl": True},
        )
        runtime = LoRaWANRuntime(hass, entry)
        runtime.async_load_cache = AsyncMock()
        runtime.async_save_cache = save_cache

        with (
            patch.object(runtime_module.mqtt_client, "Client", Client),
            patch.object(
                runtime_module,
                "async_track_time_interval",
                return_value=unsubscribe,
            ),
        ):
            await runtime.async_start()
            client = Client.instances[0]
            self.assertIsNot(client.tls_thread, main_thread)
            callback_api_version = getattr(
                runtime_module.mqtt_client, "CallbackAPIVersion", None
            )
            if callback_api_version is not None:
                self.assertEqual(
                    client.callback_api_version,
                    callback_api_version.VERSION2,
                )
            self.assertEqual(client.reconnect_delay, (1, 60))
            self.assertEqual(client.connect_timeout, 10)

            client.on_connect(client, None, {}, 0)
            await asyncio.sleep(0)
            self.assertTrue(runtime.connected)
            self.assertIsNone(runtime.last_error)
            client.on_disconnect(client, None, {}, 1, None)
            await asyncio.sleep(0)
            self.assertFalse(runtime.connected)
            client.on_connect(client, None, {}, 0)
            await asyncio.sleep(0)
            self.assertTrue(runtime.connected)

            await runtime.async_stop()
            await runtime.async_stop()

        self.assertTrue(runtime.stopped)
        self.assertEqual(len(unsubscribe_calls), 1)
        self.assertIsNot(client.disconnect_thread, main_thread)
        self.assertIsNot(client.loop_stop_thread, main_thread)
        self.assertIsNone(client.on_message)
        executor.shutdown(wait=True)

    async def test_climate_uses_native_temperature_attributes(self):
        from custom_components.lorawan.climate import LoRaWANClimate

        states = {
            "sensor.current": SimpleNamespace(state="20.5"),
            "number.target": SimpleNamespace(state="21.0"),
        }
        runtime = SimpleNamespace(
            entry=SimpleNamespace(entry_id="entry"),
            hass=SimpleNamespace(
                states=SimpleNamespace(get=lambda entity_id: states.get(entity_id))
            ),
            is_device_online=lambda dev_eui: False,
        )
        entity = LoRaWANClimate(
            runtime,
            "AABB",
            {
                "id": "thermostat",
                "current_temperature_entity_id": "sensor.current",
                "target_temperature_state_entity_id": "number.target",
            },
        )
        entity.hass = runtime.hass
        self.assertTrue(entity.available)
        self.assertEqual(entity.native_current_temperature, 20.5)
        self.assertEqual(entity.native_target_temperature, 21.0)
        self.assertEqual(entity._attr_native_temperature_unit, "°C")
        self.assertNotIn("current_temperature", LoRaWANClimate.__dict__)
        self.assertNotIn("target_temperature", LoRaWANClimate.__dict__)

    async def test_event_driven_entities_disable_core_polling(self):
        from custom_components.lorawan.binary_sensor import LoRaWANBinarySensor
        from custom_components.lorawan.button import LoRaWANNextSendPushButton
        from custom_components.lorawan.climate import LoRaWANClimate
        from custom_components.lorawan.cover import LoRaWANCover
        from custom_components.lorawan.downlink_entity import LoRaWANDownlinkEntity
        from custom_components.lorawan.entity import LoRaWANEntity
        from custom_components.lorawan.sensor import LoRaWANSensor
        from custom_components.lorawan.text import LoRaWANDeviceTypeText

        classes = (
            LoRaWANEntity,
            LoRaWANSensor,
            LoRaWANBinarySensor,
            LoRaWANDownlinkEntity,
            LoRaWANClimate,
            LoRaWANCover,
            LoRaWANDeviceTypeText,
            LoRaWANNextSendPushButton,
        )
        for entity_class in classes:
            with self.subTest(entity_class=entity_class.__name__):
                entity = entity_class.__new__(entity_class)
                self.assertFalse(entity.should_poll)

        from custom_components.lorawan.models import LoRaWANValue

        values = {
            f"device_{device_index}_value_{value_index}": LoRaWANValue(
                f"value_{value_index}", f"Value {value_index}", value_index, f"value.{value_index}"
            )
            for device_index in range(100)
            for value_index in range(20)
        }
        runtime = SimpleNamespace(
            entry=SimpleNamespace(entry_id="entry"),
            get_value=lambda key: values.get(key),
            get_device=lambda _key: None,
        )
        entities = [
            LoRaWANSensor(runtime, entity_key)
            for entity_key in values
        ]
        self.assertEqual(len(entities), 2000)
        legacy_state_calculations = len(entities)
        current_state_calculations = sum(entity.should_poll for entity in entities)
        self.assertEqual(legacy_state_calculations, 2000)
        self.assertEqual(current_state_calculations, 0)

    async def test_config_flow_tls_test_also_offloads_tls_and_stop(self):
        from custom_components.lorawan import config_flow

        main_thread = threading.current_thread()
        clients = []
        executor = ThreadPoolExecutor(max_workers=2)
        loop = asyncio.get_running_loop()

        async def to_thread(target, *args, **kwargs):
            """Use a test-owned executor; the host Python may not reap its default one."""
            return await asyncio.wait_for(
                loop.run_in_executor(
                    executor,
                    partial(target, *args, **kwargs),
                ),
                timeout=5,
            )

        class Client:
            fail_tls = False

            def __init__(self, client_id, callback_api_version=None):
                self.callback_api_version = callback_api_version
                self.tls_thread = None
                self.stop_thread = None
                self.connect_timeout = None
                self.on_connect = None
                clients.append(self)

            def tls_set(self):
                self.tls_thread = threading.current_thread()
                if self.fail_tls:
                    raise ssl.SSLError("invalid CA store")

            def connect_async(self, host, port, keepalive):
                self.connect_args = (host, port, keepalive)

            def loop_start(self):
                self.on_connect(self, None, {}, 0)

            def disconnect(self):
                self.disconnect_thread = threading.current_thread()

            def loop_stop(self):
                self.stop_thread = threading.current_thread()

        try:
            with (
                patch.object(config_flow.mqtt_client, "Client", Client),
                patch.object(config_flow.asyncio, "to_thread", to_thread),
            ):
                result = await config_flow._async_test_mqtt_connection(
                    {"host": "broker", "port": 1883, "ssl": True}
                )
                Client.fail_tls = True
                failed_result = await config_flow._async_test_mqtt_connection(
                    {"host": "broker", "port": 1883, "ssl": True}
                )
        finally:
            executor.shutdown(wait=True)

        self.assertTrue(result)
        self.assertFalse(failed_result)
        client = clients[0]
        self.assertIsNot(client.tls_thread, main_thread)
        callback_api_version = getattr(
            config_flow.mqtt_client, "CallbackAPIVersion", None
        )
        if callback_api_version is not None:
            self.assertEqual(
                client.callback_api_version,
                callback_api_version.VERSION2,
            )
        self.assertEqual(client.connect_timeout, 10)
        self.assertIsNot(client.disconnect_thread, main_thread)
        self.assertIsNot(client.stop_thread, main_thread)
        self.assertEqual(len(clients), 2)
        self.assertIsNot(clients[1].disconnect_thread, main_thread)
        self.assertIsNot(clients[1].stop_thread, main_thread)
