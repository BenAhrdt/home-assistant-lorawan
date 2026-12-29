"""Regression tests for LoRaWAN performance boundaries."""

from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import sys
import threading
from time import perf_counter
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "lorawan"


def _load_normalizer():
    package_name = "_lorawan_performance_tests"
    package = types.ModuleType(package_name)
    package.__path__ = [str(INTEGRATION)]
    sys.modules[package_name] = package
    for name in ("models", "normalizer"):
        spec = importlib.util.spec_from_file_location(
            f"{package_name}.{name}", INTEGRATION / f"{name}.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{package_name}.normalizer"]


class NormalizerPerformanceTests(unittest.TestCase):
    """Disabled diagnostics must not be flattened into entity values."""

    def test_disabled_diagnostics_skip_payload_copies_and_entity_values(self):
        normalizer = _load_normalizer()
        payload = {
            "end_device_ids": {
                "device_id": "leak",
                "dev_eui": "AABB",
                "application_ids": {"application_id": "app"},
            },
            "uplink_message": {
                "decoded_payload": {"water": True},
                "frm_payload": "AQI=",
                "f_cnt": 7,
            },
        }

        message = normalizer.normalize_message(
            "v3/app/devices/leak/up",
            payload,
            include_raw=False,
            include_remaining=False,
        )

        self.assertIsNotNone(message)
        self.assertEqual([(value.key, value.value) for value in message.decoded], [("water", True)])
        self.assertEqual(message.raw, [])
        self.assertEqual(message.remaining, [])
        self.assertIsNone(message.remaining_payload)


class ConfigurationPerformanceTests(unittest.TestCase):
    """Exercise the no-op and default-override canonicalization helpers."""

    @staticmethod
    def _helpers():
        tree = ast.parse((INTEGRATION / "__init__.py").read_text(encoding="utf-8"))
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in {"_set_device_override", "_set_device_list_override"}
        ]
        namespace = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[])), "helpers", "exec"), namespace)
        return namespace

    def test_default_device_values_do_not_create_overrides(self):
        helpers = self._helpers()
        data = {}
        helpers["_set_device_override"](data, "raw", "AABB", True, True)
        helpers["_set_device_override"](data, "remaining", "AABB", False, False)
        helpers["_set_device_override"](data, "hours", "AABB", 25, 25)
        helpers["_set_device_list_override"](data, "climate", "AABB", [])
        self.assertEqual(data, {})

    def test_existing_non_default_override_can_be_removed(self):
        helpers = self._helpers()
        data = {"hours": {"AABB": 12}, "climate": {"AABB": [{"id": "x"}]}}
        helpers["_set_device_override"](data, "hours", "AABB", 25, 25)
        helpers["_set_device_list_override"](data, "climate", "AABB", [])
        self.assertEqual(data, {})

    def test_existing_redundant_values_are_not_rewritten_on_noop_save(self):
        helpers = self._helpers()
        data = {
            "hours": {"AABB": 25},
            "climate": {"AABB": []},
        }
        original = {key: value.copy() for key, value in data.items()}
        helpers["_set_device_override"](data, "hours", "AABB", 25, 25)
        helpers["_set_device_list_override"](data, "climate", "AABB", [])
        self.assertEqual(data, original)


class SourcePerformanceContractTests(unittest.TestCase):
    """Keep the implementation's performance invariants reviewable."""

    def test_runtime_uses_debounced_executor_serialization(self):
        source = (INTEGRATION / "runtime.py").read_text(encoding="utf-8")
        self.assertIn("CACHE_SAVE_DELAY", source)
        self.assertIn("self._cache_save_task", source)
        self.assertIn("serialize_in_event_loop=False", source)
        self.assertNotIn("self._background_tasks", source)

    def test_entry_scoped_dispatch_and_dynamic_composites_are_present(self):
        runtime = (INTEGRATION / "runtime.py").read_text(encoding="utf-8")
        composite = (INTEGRATION / "composite.py").read_text(encoding="utf-8")
        self.assertIn("signal_for_entry(SIGNAL_UPDATE_ENTITY", runtime)
        self.assertIn("setup_dynamic_composed_entities", composite)
        self.assertIn("SIGNAL_UPDATE_COMPOSITE_ENTITIES", composite)
        for module in (
            "climate",
            "cover",
            "light",
            "humidifier",
            "lock",
            "lawn_mower",
            "vacuum",
        ):
            self.assertIn(
                "setup_dynamic_composed_entities",
                (INTEGRATION / f"{module}.py").read_text(encoding="utf-8"),
            )
        self.assertIn(
            "signal_for_entry(SIGNAL_DEVICE_ADDED, self.entry.entry_id)",
            runtime,
        )

    def test_frontend_does_not_use_long_reload_polling(self):
        source = (INTEGRATION / "frontend" / "panel.js").read_text(encoding="utf-8")
        self.assertIn("attempt < 8", source)
        self.assertNotIn("attempt < 40", source)

    def test_profile_parameter_addition_opens_and_preserves_draft(self):
        source = (INTEGRATION / "frontend" / "panel.js").read_text(encoding="utf-8")
        self.assertIn("this._syncProfileEditorForm();", source)
        self.assertIn("this._openParameterEditorIndex = index;", source)
        self.assertIn('input[name="p${index}name"]', source)
        self.assertIn("_syncProfileEditorForm()", source)


try:
    from homeassistant.core import HomeAssistant  # noqa: F401

    HA_AVAILABLE = True
except ImportError:
    HA_AVAILABLE = False


@unittest.skipUnless(HA_AVAILABLE, "Home Assistant test dependencies are not installed")
class RuntimePerformanceTests(unittest.IsolatedAsyncioTestCase):
    """Behavioral checks using a lightweight Home Assistant-compatible runtime."""

    async def test_duplicate_value_does_not_dispatch_state_update(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import LoRaWANDevice, LoRaWANValue

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send") as dispatch,
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            device = LoRaWANDevice(
                "app", "app", "AABB", "leak", "leak", network="ttn"
            )
            value = LoRaWANValue("temperature", "Temperature", 20, "temperature")
            runtime._store_value(device, value)
            runtime._store_value(device, LoRaWANValue("temperature", "Temperature", 20, "temperature"))
            self.assertEqual(dispatch.call_count, 1)
            runtime._store_value(device, LoRaWANValue("temperature", "Temperature", 21, "temperature"))
            self.assertEqual(dispatch.call_count, 2)

    async def test_alarm_availability_and_transport_metadata_semantics(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import LoRaWANDevice, LoRaWANValue

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send") as dispatch,
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            device = LoRaWANDevice(
                "app", "app", "AABB", "leak", "leak", network="ttn"
            )

            alarm = LoRaWANValue(
                "alarm", "Alarm", True, "alarm", attributes={"f_cnt": 7}
            )
            runtime._store_value(device, alarm)
            runtime._store_value(
                device,
                LoRaWANValue(
                    "alarm", "Alarm", True, "alarm", attributes={"f_cnt": 7}
                ),
            )
            self.assertEqual(dispatch.call_count, 1)
            runtime._store_value(
                device,
                LoRaWANValue(
                    "alarm", "Alarm", False, "alarm", attributes={"f_cnt": 8}
                ),
            )
            self.assertEqual(dispatch.call_count, 2)

            online = LoRaWANValue(
                "device_online",
                "Online",
                True,
                "device.online",
                attributes={"last_seen_at": "2026-12-24T00:00:00+00:00"},
            )
            runtime._store_value(device, online)
            runtime._store_value(
                device,
                LoRaWANValue(
                    "device_online",
                    "Online",
                    True,
                    "device.online",
                    attributes={"last_seen_at": "2026-12-24T00:00:00+00:00"},
                ),
            )
            self.assertEqual(dispatch.call_count, 3)
            runtime._store_value(
                device,
                LoRaWANValue(
                    "device_online",
                    "Online",
                    False,
                    "device.online",
                    attributes={"last_seen_at": "2026-12-24T00:00:00+00:00"},
                ),
            )
            self.assertEqual(dispatch.call_count, 4)

            transport_value = LoRaWANValue(
                "temperature",
                "Temperature",
                20,
                "temperature",
                attributes={"f_cnt": 1},
            )
            runtime._store_value(device, transport_value)
            runtime._store_value(
                device,
                LoRaWANValue(
                    "temperature",
                    "Temperature",
                    20,
                    "temperature",
                    attributes={"f_cnt": 1},
                ),
            )
            self.assertEqual(dispatch.call_count, 5)
            runtime._store_value(
                device,
                LoRaWANValue(
                    "temperature",
                    "Temperature",
                    20,
                    "temperature",
                    attributes={"f_cnt": 2},
                ),
            )
            self.assertEqual(dispatch.call_count, 6)

    async def test_live_configuration_and_cache_schedule_are_bounded(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(
            entry_id="entry",
            data={"offline_after_hours": 25, "create_raw_sensors": True},
            options={},
        )
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            self.assertTrue(
                runtime.apply_entry_data(
                    {
                        **entry.data,
                        "device_offline_after_hours": {"AABB": 12},
                    },
                    {},
                )
            )
            self.assertFalse(
                runtime.apply_entry_data({**entry.data, "host": "changed"}, {})
            )
            for _ in range(100):
                runtime._schedule_cache_save()
            self.assertIsNotNone(runtime._cache_save_handle)
            self.assertIsNone(runtime._cache_save_task)
            runtime._cache_save_handle.cancel()

    async def test_unload_cancels_debounce_and_performs_one_final_cache_save(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            runtime._schedule_cache_save()
            runtime.async_save_cache = AsyncMock()
            await runtime.async_stop()
            runtime.async_save_cache.assert_awaited_once()
            self.assertTrue(runtime.stopped)
            self.assertIsNone(runtime._cache_save_handle)

    async def test_per_device_offline_change_refreshes_only_that_device(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import LoRaWANDevice

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(
            entry_id="entry",
            data={"offline_after_hours": 25},
            options={},
        )
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            runtime.devices = {
                "AABB": LoRaWANDevice("app", "app", "AABB", "a", "a"),
                "CCDD": LoRaWANDevice("app", "app", "CCDD", "b", "b"),
            }
            runtime.device_offline_after_hours = {"AABB": 25, "CCDD": 25}
            with patch.object(runtime, "_store_value") as store_value:
                runtime.apply_entry_data(
                    {
                        "offline_after_hours": 25,
                        "device_offline_after_hours": {"AABB": 12, "CCDD": 25},
                    },
                    {},
                )
            updated_devices = {call.args[0].dev_eui for call in store_value.call_args_list}
            self.assertEqual(updated_devices, {"AABB"})

    async def test_downlink_controls_rebuild_only_for_changed_device(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import LoRaWANDevice

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send") as dispatch,
            patch.object(runtime_module.er, "async_get", return_value=SimpleNamespace()),
            patch.object(
                runtime_module.er,
                "async_entries_for_config_entry",
                return_value=[],
            ),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            build = Mock(wraps=runtime._controls_for_device)
            runtime._controls_for_device = build
            runtime.devices["AABB"] = LoRaWANDevice(
                "app", "app", "AABB", "a", "a", network="ttn"
            )
            runtime._refresh_downlink_controls("AABB")
            runtime.devices["CCDD"] = LoRaWANDevice(
                "app", "app", "CCDD", "b", "b", network="ttn"
            )
            runtime._refresh_downlink_controls("CCDD")
            runtime.devices["AABB"] = LoRaWANDevice(
                "app", "app", "AABB", "a", "a", network="ttn"
            )
            runtime._refresh_downlink_controls("AABB")

            self.assertEqual(build.call_count, 2)
            self.assertNotIn(
                runtime_module.SIGNAL_UPDATE_DOWNLINK_CONTROLS,
                [call.args[1] for call in dispatch.call_args_list],
            )

    async def test_downlink_parameter_add_edit_delete_only_refreshes_affected_controls(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import LoRaWANDevice

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        profile = {
            "deviceType": "Test",
            "downlinkParameter": [
                {"name": "Existing", "type": "number", "unit": "x"},
            ],
        }
        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(
            entry_id="entry",
            data={"downlink_profiles": [profile]},
            options={},
        )
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send") as dispatch,
            patch.object(runtime_module.er, "async_get", return_value=SimpleNamespace()),
            patch.object(
                runtime_module.er,
                "async_entries_for_config_entry",
                return_value=[],
            ),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            runtime.devices["AABB"] = LoRaWANDevice(
                "app", "app", "AABB", "device", "device", "Test", "ttn"
            )
            runtime._refresh_downlink_controls("AABB")

            changed_profile = {
                **profile,
                "downlinkParameter": [
                    *profile["downlinkParameter"],
                    {"name": "Added", "type": "number", "unit": "y"},
                ],
            }
            dispatch.reset_mock()
            self.assertTrue(
                runtime.apply_entry_data(
                    {"downlink_profiles": [changed_profile]}, {}
                )
            )
            signals = [call.args[1] for call in dispatch.call_args_list]
            self.assertIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_ADD_DOWNLINK_CONTROL, "entry"
                ),
                signals,
            )
            self.assertNotIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_UPDATE_DOWNLINK_CONTROLS, "entry"
                ),
                signals,
            )

            deleted_profile = {
                **profile,
                "downlinkParameter": [profile["downlinkParameter"][0]],
            }
            dispatch.reset_mock()
            self.assertTrue(
                runtime.apply_entry_data(
                    {"downlink_profiles": [deleted_profile]}, {}
                )
            )
            signals = [call.args[1] for call in dispatch.call_args_list]
            self.assertIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_REMOVE_DOWNLINK_CONTROL, "entry"
                ),
                signals,
            )
            self.assertNotIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_UPDATE_DOWNLINK_CONTROLS, "entry"
                ),
                signals,
            )

            edited_profile = {
                **profile,
                "downlinkParameter": [
                    {"name": "Existing", "type": "number", "unit": "changed"},
                ],
            }
            dispatch.reset_mock()
            self.assertTrue(
                runtime.apply_entry_data(
                    {"downlink_profiles": [edited_profile]}, {}
                )
            )
            signals = [call.args[1] for call in dispatch.call_args_list]
            self.assertIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_UPDATE_DOWNLINK_CONTROLS, "entry"
                ),
                signals,
            )
            self.assertNotIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_ADD_DOWNLINK_CONTROL, "entry"
                ),
                signals,
            )
            self.assertNotIn(
                runtime_module.signal_for_entry(
                    runtime_module.SIGNAL_REMOVE_DOWNLINK_CONTROL, "entry"
                ),
                signals,
            )

    async def test_safe_entry_update_does_not_reload_runtime(self):
        import custom_components.lorawan as integration

        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        runtime = SimpleNamespace(apply_entry_data=lambda _data, _options: True)
        reload_entry = AsyncMock()
        hass = SimpleNamespace(
            data={integration.DOMAIN: {"entry": runtime}},
            config_entries=SimpleNamespace(async_reload=reload_entry),
        )
        with (
            patch.object(integration, "_sync_diagnostic_entity_status"),
            patch.object(integration, "_sync_entry_title"),
        ):
            await integration.async_update_entry(hass, entry)
        reload_entry.assert_not_awaited()

    async def test_unchanged_device_save_does_not_update_config_entry(self):
        import custom_components.lorawan as integration

        entry = SimpleNamespace(
            entry_id="entry",
            data={
                "offline_after_hours": 25,
                "create_raw_sensors": True,
                "create_remaining_sensors": False,
            },
            options={},
        )
        update_entry = Mock()
        hass = SimpleNamespace(
            data={},
            config_entries=SimpleNamespace(
                async_entries=lambda _domain: [entry],
                async_update_entry=update_entry,
            ),
        )
        call = SimpleNamespace(
            data={
                "dev_eui": "aa:bb",
                "entry_id": "entry",
                "offline_after_hours": 25,
                "create_raw_sensors": True,
                "create_remaining_sensors": False,
                "device_tile_values": [],
                "device_climate_entities": [],
                "device_cover_entities": [],
                "device_light_entities": [],
                "device_humidifier_entities": [],
                "device_lock_entities": [],
                "device_lawn_mower_entities": [],
                "device_vacuum_entities": [],
            }
        )
        await integration._async_configure_device(hass, call)
        update_entry.assert_not_called()
        self.assertEqual(hass.data[integration.PANEL_SETTINGS_DATA], {})

    async def test_panel_tile_settings_persist_empty_selection_across_restart(self):
        import custom_components.lorawan as integration

        class PanelStore:
            def __init__(self):
                self.saved = []

            async def async_save(self, data):
                self.saved.append(deepcopy(data))

        entry = SimpleNamespace(
            entry_id="entry",
            data={
                "offline_after_hours": 25,
                "create_raw_sensors": True,
                "create_remaining_sensors": False,
                "device_tile_values": {"AABB": ["sensor.legacy"]},
            },
            options={},
        )
        panel_store = PanelStore()
        hass = SimpleNamespace(
            data={
                integration.PANEL_SETTINGS_DATA: {},
                integration.PANEL_SETTINGS_STORE: panel_store,
            },
            config_entries=SimpleNamespace(
                async_entries=lambda _domain: [entry],
                async_update_entry=Mock(),
            ),
        )
        call = SimpleNamespace(
            data={
                "dev_eui": "aa:bb",
                "entry_id": "entry",
                "offline_after_hours": 25,
                "create_raw_sensors": True,
                "create_remaining_sensors": False,
                "device_tile_values": [],
            }
        )

        await integration._async_configure_device(hass, call)

        self.assertEqual(
            panel_store.saved,
            [{"entries": {"entry": {"AABB": []}}}],
        )
        self.assertEqual(entry.data["device_tile_values"]["AABB"], ["sensor.legacy"])
        restarted_data = deepcopy(panel_store.saved[-1]["entries"])
        self.assertEqual(restarted_data["entry"]["AABB"], [])
        self.assertEqual(hass.config_entries.async_update_entry.call_count, 0)

    async def test_many_devices_and_uplinks_keep_one_cache_work_item(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import (
            LoRaWANDevice,
            LoRaWANMessage,
            LoRaWANValue,
        )

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send"),
            patch.object(runtime_module.er, "async_get", return_value=SimpleNamespace()),
            patch.object(runtime_module.er, "async_entries_for_config_entry", return_value=[]),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            for device_index in range(100):
                dev_eui = f"{device_index:016X}"
                device = LoRaWANDevice(
                    "app",
                    "app",
                    dev_eui,
                    f"device-{device_index}",
                    f"device-{device_index}",
                    network="ttn",
                )
                message = LoRaWANMessage(
                    topic="v3/app/devices/device/up",
                    message_type="up",
                    device=device,
                    decoded=[
                        LoRaWANValue(
                            f"value_{value_index}",
                            f"Value {value_index}",
                            value_index,
                            f"value.{value_index}",
                        )
                        for value_index in range(20)
                    ],
                    raw=[],
                    remaining=[],
                    attributes={"network": "ttn", "f_cnt": device_index},
                )
                runtime.last_message_at = f"2026-12-24T00:00:{device_index % 60:02d}+00:00"
                runtime._store_message(message)

            self.assertEqual(len(runtime.devices), 100)
            self.assertEqual(len(runtime.values), 2300)
            self.assertIsNotNone(runtime._cache_save_handle)
            self.assertIsNone(runtime._cache_save_task)
            runtime._cache_save_handle.cancel()

    async def test_mqtt_callback_config_change_and_cache_share_loop_safely(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        class FakeClient:
            pass

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        payload = {
            "end_device_ids": {
                "device_id": "leak",
                "dev_eui": "AABB",
                "application_ids": {"application_id": "app"},
            },
            "uplink_message": {
                "decoded_payload": {"water": True},
                "frm_payload": "AQI=",
                "f_cnt": 1,
            },
        }
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send"),
            patch.object(runtime_module.er, "async_get", return_value=SimpleNamespace()),
            patch.object(
                runtime_module.er,
                "async_entries_for_config_entry",
                return_value=[],
            ),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            client = FakeClient()
            runtime._mqtt_client = client
            message = SimpleNamespace(
                topic="v3/app/devices/leak/up",
                payload=json.dumps(payload).encode(),
            )

            callback_thread = threading.Thread(
                target=runtime._on_mqtt_message,
                args=(client, None, message),
            )
            callback_thread.start()
            callback_thread.join(timeout=2)
            self.assertFalse(callback_thread.is_alive())
            await asyncio.sleep(0)
            self.assertTrue(
                runtime.apply_entry_data(
                    {"device_offline_after_hours": {"AABB": 12}}, {}
                )
            )
            runtime._schedule_cache_save()
            await asyncio.sleep(0)
            self.assertEqual(runtime.message_count, 1)
            self.assertEqual(runtime.offline_after_hours_for_device("AABB"), 12)
            self.assertLessEqual(
                int(runtime._cache_save_handle is not None)
                + int(runtime._cache_save_task is not None),
                1,
            )
            if runtime._cache_save_handle is not None:
                runtime._cache_save_handle.cancel()

    async def test_performance_diagnostics_are_bounded_and_opt_in(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module
        from custom_components.lorawan.models import LoRaWANDevice, LoRaWANValue

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send"),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            entity = SimpleNamespace(async_write_ha_state=Mock())
            runtime.write_entity_state(entity)
            self.assertFalse(runtime._performance_enabled)
            self.assertEqual(runtime.performance_status()["metrics"]["timings"]["entity_state_write"]["count"], 0)

            runtime.enable_performance_diagnostics(60)
            runtime.write_entity_state(entity)
            runtime._dispatcher_listener_counts["signal"] = 3
            runtime._send_dispatcher("signal", "value")
            runtime._event_loop_lag_probe(hass.loop.time() - 0.01)

            device = LoRaWANDevice("app", "app", "AABB", "device", "device", network="ttn")
            runtime._store_value(
                device,
                LoRaWANValue("temperature", "Temperature", 20, "temperature", {"f_cnt": 1}),
            )
            runtime._store_value(
                device,
                LoRaWANValue("temperature", "Temperature", 20, "temperature", {"f_cnt": 2}),
            )
            runtime.async_save_cache = AsyncMock()
            status = runtime.performance_status()
            metrics = status["metrics"]
            self.assertTrue(status["enabled"])
            self.assertEqual(metrics["entity_state_writes"], 1)
            self.assertEqual(metrics["changed_values"], 2)
            self.assertEqual(metrics["attribute_only_updates"], 1)
            self.assertEqual(metrics["max_dispatcher_listener_count"], 3)
            self.assertGreater(metrics["timings"]["dispatcher"]["count"], 0)
            self.assertGreater(metrics["timings"]["event_loop_lag"]["count"], 0)
            self.assertIsNotNone(status["remaining_seconds"])

            runtime.disable_performance_diagnostics()
            self.assertFalse(runtime._performance_enabled)
            self.assertIsNone(runtime._performance_stop_handle)
            self.assertIsNone(runtime._performance_lag_handle)

    async def test_mqtt_diagnostic_phases_count_without_payload_contents(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        payload = {
            "end_device_ids": {
                "device_id": "meter",
                "dev_eui": "AABB",
                "application_ids": {"application_id": "app"},
            },
            "uplink_message": {
                "decoded_payload": {"temperature": 20.5, "alarm": False},
                "frm_payload": "AQI=",
                "f_cnt": 7,
            },
        }
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send"),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            runtime.enable_performance_diagnostics(60)
            runtime._async_message_received(
                "v3/app/devices/meter/up",
                json.dumps(payload),
                len(json.dumps(payload).encode()),
                perf_counter() - 0.01,
            )
            self.assertIsNotNone(runtime._cache_save_handle)
            runtime._cache_save_handle.cancel()
            metrics = runtime.performance_status()["metrics"]
            self.assertEqual(metrics["messages"], 1)
            self.assertGreater(metrics["payload_bytes"], 0)
            self.assertGreater(metrics["normalized_values"], 0)
            self.assertEqual(metrics["timings"]["json"]["count"], 1)
            self.assertEqual(metrics["timings"]["normalization"]["count"], 1)
            self.assertEqual(metrics["timings"]["mqtt_queue_wait"]["count"], 1)
            serialized = json.dumps(runtime.performance_status())
            self.assertNotIn("temperature", serialized)
            self.assertNotIn("AQI=", serialized)

    async def test_unload_cancels_performance_timers(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            runtime.enable_performance_diagnostics(60)
            await runtime.async_stop()
            self.assertFalse(runtime._performance_enabled)
            self.assertIsNone(runtime._performance_stop_handle)
            self.assertIsNone(runtime._performance_lag_handle)

    async def test_burst_uplinks_are_processed_on_one_event_loop_turn(self):
        from custom_components.lorawan import runtime as runtime_module
        from custom_components.lorawan import uplink_scheduler as scheduler_module

        class FakeStore:
            def __init__(self, *_args, **_kwargs):
                pass

            async def async_load(self):
                return None

            async def async_save(self, _data):
                return None

        hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=asyncio.create_task,
            data={},
        )
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        with (
            patch.object(runtime_module, "Store", FakeStore),
            patch.object(scheduler_module, "Store", FakeStore),
            patch.object(runtime_module, "async_dispatcher_send"),
            patch.object(runtime_module.er, "async_get", return_value=SimpleNamespace()),
            patch.object(
                runtime_module.er,
                "async_entries_for_config_entry",
                return_value=[],
            ),
        ):
            runtime = runtime_module.LoRaWANRuntime(hass, entry)
            for device_index in range(100):
                dev_eui = f"{device_index:016X}"
                payload = {
                    "end_device_ids": {
                        "device_id": f"device-{device_index}",
                        "dev_eui": dev_eui,
                        "application_ids": {"application_id": "app"},
                    },
                    "uplink_message": {
                        "decoded_payload": {
                            f"value_{value_index}": value_index
                            for value_index in range(20)
                        },
                        "frm_payload": "AQI=",
                        "f_cnt": device_index,
                    },
                }
                hass.loop.call_soon(
                    runtime._async_message_received,
                    "v3/app/devices/device/up",
                    json.dumps(payload),
                )

            await asyncio.sleep(0)
            self.assertEqual(runtime.message_count, 100)
            self.assertEqual(len(runtime.devices), 100)
            self.assertIsNotNone(runtime._cache_save_handle)
            self.assertIsNone(runtime._cache_save_task)
            runtime._cache_save_handle.cancel()


if __name__ == "__main__":
    unittest.main()
