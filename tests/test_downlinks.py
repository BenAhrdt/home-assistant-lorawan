"""Regression coverage for downlink profile and CustomSend serialization."""

import ast
import importlib.util
from pathlib import Path
from typing import Any
import unittest


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "lorawan"
SPEC = importlib.util.spec_from_file_location("_lorawan_downlinks", ROOT / "downlinks.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class CustomSendTests(unittest.TestCase):
    PROFILE = {
        "deviceType": "Vicki",
        "sendWithUplink": "enabled & collect",
        "port": 1,
        "confirmed": False,
        "priority": "NORMAL",
    }

    def test_payload_uses_profile_defaults_and_collect_mode(self):
        payload, profile, push = MODULE.custom_send_request("40", self.PROFILE)

        self.assertEqual(payload, "40")
        self.assertFalse(push)
        self.assertEqual(profile["port"], 1)
        self.assertFalse(profile["confirmed"])
        self.assertEqual(profile["priority"], "NORMAL")
        self.assertEqual(profile["sendWithUplink"], "enabled & collect")

    def test_overrides_and_push_are_parsed_in_any_order(self):
        payload, profile, push = MODULE.custom_send_request(
            "HIGH, 40, 10, true, push",
            self.PROFILE,
        )

        self.assertEqual(payload, "40")
        self.assertTrue(push)
        self.assertEqual(profile["port"], 10)
        self.assertTrue(profile["confirmed"])
        self.assertEqual(profile["priority"], "HIGH")

    def test_push_is_case_insensitive_and_does_not_change_profile_mode(self):
        payload, profile, push = MODULE.custom_send_request("40,PuSh", self.PROFILE)

        self.assertEqual(payload, "40")
        self.assertTrue(push)
        self.assertEqual(profile["sendWithUplink"], "enabled & collect")

    def test_missing_or_invalid_payload_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Hex-Payload"):
            MODULE.custom_send_request("push", self.PROFILE)
        with self.assertRaises(ValueError):
            MODULE.custom_send_request("4", self.PROFILE)
        with self.assertRaises(ValueError):
            MODULE.custom_send_request("40,AB", self.PROFILE)


class ProfileSafetyTests(unittest.TestCase):
    def test_vicki_includes_control_range_parameter(self):
        profile = next(
            item for item in MODULE.BUILTIN_PROFILES if item["deviceType"] == "Vicki"
        )
        parameter = next(
            item for item in profile["downlinkParameter"] if item["name"] == "ControlRange"
        )

        self.assertEqual(parameter["type"], "number")
        self.assertEqual(parameter["front"], "4F00")
        self.assertEqual(parameter["end"], "50")
        self.assertEqual(parameter["unit"], "%")
        self.assertEqual(parameter["limitMinValue"], 30)
        self.assertEqual(parameter["limitMaxValue"], 100)

    def test_malformed_nested_parameters_do_not_break_runtime_profiles(self):
        profiles = MODULE.merged_profiles(
            [
                {
                    "deviceType": "Test",
                    "downlinkParameter": [
                        None,
                        {"name": "", "type": "number"},
                        {"name": "Valid", "type": "number"},
                    ],
                },
                {"deviceType": ["not", "a", "type"], "downlinkParameter": []},
                "not a profile",
            ]
        )

        profile = next(item for item in profiles if item["deviceType"] == "Test")
        self.assertEqual(profile["downlinkParameter"], [{"name": "Valid", "type": "number"}])

    def test_malformed_parameter_list_is_kept_safe_without_mutating_input(self):
        original = {"deviceType": "Test", "downlinkParameter": {"name": "wrong"}}

        profile = MODULE._runtime_profile(original)

        self.assertEqual(profile["downlinkParameter"], [])
        self.assertEqual(original["downlinkParameter"], {"name": "wrong"})

    def test_profile_transport_changes_do_not_refresh_unaffected_controls(self):
        runtime_source = (ROOT / "runtime.py").read_text(encoding="utf-8")
        tree = ast.parse(runtime_source)
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_downlink_control_state_changed"
        )
        namespace = {"Any": Any}
        exec(
            compile(
                ast.fix_missing_locations(
                    ast.Module(body=[function], type_ignores=[])
                ),
                "runtime-control-test",
                "exec",
            ),
            namespace,
        )
        changed = namespace["_downlink_control_state_changed"]
        parameter = {"name": "Existing", "type": "number", "unit": "x"}
        previous = {
            "device": "device",
            "parameter": parameter,
            "platform": "number",
            "state_options": {},
            "profile": {"deviceType": "Test", "downlinkParameter": [parameter]},
        }
        profile_with_new_parameter = {
            "deviceType": "Test",
            "downlinkParameter": [parameter, {"name": "Added", "type": "number"}],
        }

        self.assertFalse(
            changed(
                previous,
                {**previous, "profile": profile_with_new_parameter},
            )
        )
        self.assertTrue(
            changed(
                previous,
                {
                    **previous,
                    "parameter": {**parameter, "unit": "changed"},
                },
            )
        )


if __name__ == "__main__":
    unittest.main()
