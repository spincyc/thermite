"""Standalone unit tests for the tekmar_cloud integration module, its GraalJS
rule, and the oh_metrics.climate observability module.

Uses strictly fictional room/device names and RFC 5737 documentation addresses.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import http.server
import json
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

import oh_conf  # noqa: E402
import oh_integrations as integrations  # noqa: E402
import oh_ports  # noqa: E402
import oh_render  # noqa: E402
import oh_semantic  # noqa: E402
import oh_units  # noqa: E402
from oh_conf import House, YamlFile  # noqa: E402
from oh_integrations import _hooks, _io, tekmar_cloud  # noqa: E402
from oh_metrics import builders, climate  # noqa: E402


@contextlib.contextmanager
def _with_tekmar_registered():
    """Temporarily register tekmar_cloud in oh_integrations.REGISTRY if the
    coordinator has not wired it yet, so helper_services/defining/problem work."""
    if tekmar_cloud in integrations.REGISTRY:
        yield
        return
    saved_getattr = vars(tekmar_cloud).get("__getattr__")
    tekmar_cloud.__getattr__ = _hooks.absent  # type: ignore[method-assign]
    try:
        with mock.patch.object(integrations, "REGISTRY", (*integrations.REGISTRY, tekmar_cloud)):
            yield
    finally:
        if saved_getattr is None:
            vars(tekmar_cloud).pop("__getattr__", None)
        else:
            tekmar_cloud.__getattr__ = saved_getattr  # type: ignore[method-assign]


def _fictional_house_data(*, control_gateway: bool = True, control_stats: bool = True) -> dict:
    gw_controls: dict[str, list[str]] = {"observe": ["tekmar_cloud"]}
    if control_gateway:
        gw_controls["control"] = ["tekmar_cloud"]
    stat_controls: dict[str, list[str]] = {"observe": ["tekmar_cloud"]}
    if control_stats:
        stat_controls["control"] = ["tekmar_cloud"]

    return {
        "version": 2,
        "rooms": {
            "main_house": {"label": "Main House", "tag": "Building"},
            "mech_room": {"label": "Mechanical Room", "tag": "BoilerRoom", "in": "main_house"},
            "great_room": {"label": "Great Room", "tag": "LivingRoom", "in": "main_house"},
            "study": {"label": "Study", "tag": "Office", "in": "main_house"},
            "guest_house": {"label": "Guest House", "tag": "Building"},
            "guest_mech": {"label": "Guest Mechanical", "tag": "BoilerRoom", "in": "guest_house"},
            "guest_suite": {"label": "Guest Suite", "tag": "GuestRoom", "in": "guest_house"},
        },
        "devices": [
            {
                "id": "main_house_gw",
                "room": "mech_room",
                "kind": "climate_gateway",
                "make": "tekmar",
                "model": "486",
                "name": "Main House Gateway",
                "ip": "192.0.2.40",
                "controls": copy.deepcopy(gw_controls),
                "config": {"tekmar_cloud": {"scale": "F"}},
            },
            {
                "id": "great_room_stat",
                "room": "great_room",
                "kind": "thermostat",
                "make": "tekmar",
                "model": "562",
                "name": "Great Room Thermostat",
                "via": "main_house_gw",
                "controls": copy.deepcopy(stat_controls),
                "config": {
                    "tekmar_cloud": {
                        "address": "b01",
                        "scale": "F",
                        "step": 1,
                        "emitter": "heavy_slab",
                        "flooring": "hardwood",
                        "schedule_owner": "thermite",
                        "hard_min": 55,
                        "hard_max": 76,
                        "hard_floor_max": 80,
                    },
                },
            },
            {
                "id": "study_stat",
                "room": "study",
                "kind": "thermostat",
                "make": "tekmar",
                "model": "561",
                "name": "Study Thermostat",
                "via": "main_house_gw",
                "controls": {"observe": ["tekmar_cloud"]},
                "config": {
                    "tekmar_cloud": {
                        "address": "b02",
                        "scale": "F",
                        "step": 0.5,
                        "emitter": "light_radiant",
                        "flooring": "tile",
                        "schedule_owner": "observe_only",
                        "hard_min": 50,
                        "hard_max": 78,
                        "hard_floor_max": 85,
                    },
                },
            },
            {
                "id": "guest_house_gw",
                "room": "guest_mech",
                "kind": "climate_gateway",
                "make": "tekmar",
                "model": "486",
                "name": "Guest House Gateway",
                "controls": {"observe": ["tekmar_cloud"]},
                "config": {"tekmar_cloud": {"scale": "F"}},
            },
            {
                "id": "guest_suite_stat",
                "room": "guest_suite",
                "kind": "thermostat",
                "make": "tekmar",
                "model": "562",
                "name": "Guest Suite Thermostat",
                "via": "guest_house_gw",
                "controls": {"observe": ["tekmar_cloud"]},
                "config": {
                    "tekmar_cloud": {
                        "address": "b01",
                        "scale": "F",
                        "emitter": "baseboard",
                        "flooring": "none",
                        "schedule_owner": "native",
                    },
                },
            },
        ],
    }


def _panels(board: dict):
    for panel in board["panels"]:
        yield panel
        yield from panel.get("panels", [])


def _colours(value, key=""):
    if isinstance(value, dict):
        for name, inner in value.items():
            yield from _colours(inner, name)
    elif isinstance(value, list):
        for inner in value:
            yield from _colours(inner, key)
    elif key in ("color", "fixedColor") and isinstance(value, str):
        yield value


def _configs(panel: dict):
    config = panel.get("fieldConfig", {})
    yield config.get("defaults", {})
    for override in config.get("overrides", []):
        yield {prop["id"]: prop["value"] for prop in override["properties"]}


class TekmarCloudHooksAndValidation(unittest.TestCase):
    def test_module_constants_and_contract(self):
        self.assertEqual(tekmar_cloud.NAME, "tekmar_cloud")
        self.assertEqual(tekmar_cloud.PHASE, "observe")
        self.assertTrue(tekmar_cloud.CONTROL)
        self.assertFalse(tekmar_cloud.NEEDS_IP)
        self.assertEqual(tekmar_cloud.FILE, "yaml/climate.yaml")
        self.assertEqual(tekmar_cloud.HELPER_SERVICE, oh_units.CLIMATE)
        self.assertFalse(tekmar_cloud.PROBED)
        self.assertTrue(tekmar_cloud.READS)
        self.assertTrue(tekmar_cloud.ROUTE_OPTIONAL)
        self.assertTrue(tekmar_cloud.MONITORED)
        self.assertEqual(tekmar_cloud.POLL_S, 60)
        self.assertEqual(tekmar_cloud.READ_BACK, 0)
        self.assertEqual(tekmar_cloud.HELPER, f"http://127.0.0.1:{oh_ports.CLIMATE_PORT}")
        self.assertEqual(tekmar_cloud.RULE, "automation/js/tekmar_cloud.js")
        self.assertTrue(tekmar_cloud.SOURCE.is_file())
        self.assertEqual(tekmar_cloud.MODES, ("Off", "Heat", "Cool", "Auto", "Vent"))
        self.assertEqual(tekmar_cloud.DEMANDS, ("Off", "Heating", "Cooling"))
        self.assertEqual(tekmar_cloud.SCENES, ("Normal", "Away", "Perm UnOcc", "Temp Occ"))
        self.assertEqual(
            set(tekmar_cloud.DEVICE_KEYS),
            {"address", "scale", "step", "emitter", "flooring", "schedule_owner",
             "hard_min", "hard_max", "hard_floor_max", "building"},
        )

    def test_valid_devices_and_house_pass_validation(self):
        data = _fictional_house_data()
        for device in data["devices"]:
            self.assertEqual(tekmar_cloud.validate(device), [], device["id"])
        self.assertEqual(tekmar_cloud.validate_house(data), [])

    def test_device_validation_rejects_bad_config_and_bounds(self):
        base = _fictional_house_data()["devices"][1]

        # Config without tekmar_cloud in controls
        orphan = copy.deepcopy(base)
        orphan["controls"] = {}
        self.assertTrue(any("does not list tekmar_cloud" in p for p in tekmar_cloud.validate(orphan)))

        # Unsupported kind
        bad_kind = copy.deepcopy(base)
        bad_kind["kind"] = "tv"
        self.assertTrue(any("climate_gateway or thermostat" in p for p in tekmar_cloud.validate(bad_kind)))

        # Unknown key
        bad_key = copy.deepcopy(base)
        bad_key["config"]["tekmar_cloud"]["bogus"] = 1
        self.assertTrue(any("unknown key 'bogus'" in p for p in tekmar_cloud.validate(bad_key)))

        # Bad choices and scalars
        cases = [
            ("scale", "K", "scale"),
            ("step", 0, "step"),
            ("step", -1, "step"),
            ("step", 0.25, "step"),
            ("step", 2, "step"),
            ("step", True, "step"),
            ("emitter", "steam", "emitter"),
            ("flooring", "bamboo", "flooring"),
            ("schedule_owner", "cloud", "schedule_owner"),
            ("address", "bad address!", "address"),
            ("building", "Main-House", "building"),
            ("hard_min", True, "hard_min"),
            ("hard_max", "75", "hard_max"),
            ("hard_floor_max", float("nan"), "hard_floor_max"),
        ]
        for key, value, needle in cases:
            with self.subTest(key=key, value=value):
                candidate = copy.deepcopy(base)
                candidate["config"]["tekmar_cloud"][key] = value
                problems = tekmar_cloud.validate(candidate)
                self.assertTrue(any(needle in p for p in problems), problems)

        # hard_min >= hard_max (both > and ==)
        for lo, hi in ((76, 76), (78, 70)):
            with self.subTest(hard_min=lo, hard_max=hi):
                candidate = copy.deepcopy(base)
                candidate["config"]["tekmar_cloud"]["hard_min"] = lo
                candidate["config"]["tekmar_cloud"]["hard_max"] = hi
                problems = tekmar_cloud.validate(candidate)
                self.assertTrue(any("hard_min" in p and "hard_max" in p for p in problems), problems)

        # hard_floor_max bounds for F (50..110) and C (10..45)
        for scale, good_vals, bad_vals in (
            ("F", (50, 80, 110), (49.5, 111)),
            ("C", (10, 27, 45), (9.5, 46)),
        ):
            for val in good_vals:
                candidate = copy.deepcopy(base)
                candidate["config"]["tekmar_cloud"]["scale"] = scale
                candidate["config"]["tekmar_cloud"]["hard_floor_max"] = val
                self.assertEqual(tekmar_cloud.validate(candidate), [], (scale, val))
            for val in bad_vals:
                candidate = copy.deepcopy(base)
                candidate["config"]["tekmar_cloud"]["scale"] = scale
                candidate["config"]["tekmar_cloud"]["hard_floor_max"] = val
                problems = tekmar_cloud.validate(candidate)
                self.assertTrue(any("hard_floor_max" in p for p in problems), (scale, val, problems))

    def test_house_validation_checks_via_and_addresses(self):
        # Missing via (and no standalone building override)
        no_via = _fictional_house_data()
        no_via["devices"][1].pop("via")
        self.assertTrue(any("via" in p for p in tekmar_cloud.validate_house(no_via)))

        # via pointing at a non-gateway device
        bad_via_kind = _fictional_house_data()
        bad_via_kind["devices"][1]["via"] = "study_stat"
        self.assertTrue(any("climate_gateway" in p for p in tekmar_cloud.validate_house(bad_via_kind)))

        # via pointing at a gateway that does not use tekmar_cloud
        bad_via_ctrl = _fictional_house_data()
        bad_via_ctrl["devices"][0]["controls"] = {}
        self.assertTrue(any("climate_gateway" in p for p in tekmar_cloud.validate_house(bad_via_ctrl)))

        # Duplicate tekmarNet address on the same gateway
        dup_addr = _fictional_house_data()
        dup_addr["devices"][2]["config"]["tekmar_cloud"]["address"] = "b01"
        self.assertTrue(any("already used" in p for p in tekmar_cloud.validate_house(dup_addr)))

        # Standalone thermostat with building override and no conflicting gateway is allowed
        standalone = {
            "version": 2,
            "rooms": {"cabin": {"label": "Cabin", "tag": "Building"}},
            "devices": [{
                "id": "cabin_stat",
                "room": "cabin",
                "kind": "thermostat",
                "controls": {"observe": ["tekmar_cloud"]},
                "config": {"tekmar_cloud": {"building": "cabin", "address": "b01", "scale": "F"}},
            }],
        }
        self.assertEqual(tekmar_cloud.validate_house(standalone), [])


class TekmarCloudRenderingAndDescriptors(unittest.TestCase):
    def test_render_gateway_and_thermostat_items_and_finite_string_options(self):
        data = _fictional_house_data(control_gateway=True, control_stats=True)
        house = House.unchecked(data)
        out = YamlFile(tekmar_cloud.HEADER)

        with _with_tekmar_registered():
            for device in house.devices:
                tekmar_cloud.render(dict(device), house, out)

        expected_gw_suffixes = (
            "outdoor_temp",
            "boiler_supply", "boiler_return", "boiler_target", "boiler_output", "boiler_runtime", "boiler_pump",
            "mix_supply", "mix_target", "mix_output", "mix_pump",
            "dhw_temp", "dhw_target", "dhw_active", "dhw_pump",
            "scene", "online", "has_error", "stale", "climate_status",
            "problem", "tekmar_cloud_commands",
        )
        for suffix in expected_gw_suffixes:
            name = f"main_house_gw_{suffix}"
            self.assertIn(name, out.items, name)
            if suffix != "problem":
                self.assertIs(out.items[name]["autoupdate"], False, name)

        expected_stat_suffixes = (
            "temperature", "floor_temperature", "humidity",
            "climate_setpoint", "cool_setpoint", "floor_setpoint",
            "climate_mode", "climate_demand", "heating_call", "cooling_call",
            "hold_until", "online", "has_error", "stale",
            "write_state", "climate_status", "problem", "tekmar_cloud_commands",
        )
        for suffix in expected_stat_suffixes:
            name = f"great_room_stat_{suffix}"
            self.assertIn(name, out.items, name)
            if suffix != "problem":
                self.assertIs(out.items[name]["autoupdate"], False, name)

        # Every String Item (except internal ungrouped _commands tally) must have finite stateDescription.options.
        for name, item in out.items.items():
            for tag in item.get("tags") or ():
                self.assertIn(tag, oh_semantic.POINT_TAGS | oh_semantic.PROPERTY_TAGS, (name, tag))
            if item["type"] == "String" and not name.endswith("_tekmar_cloud_commands"):
                opts_text = ((item.get("metadata") or {}).get("stateDescription") or {}).get("config", {}).get("options")
                self.assertIsInstance(opts_text, str, name)
                parsed = oh_conf.parse_options(opts_text)
                self.assertTrue(parsed, name)

        # Controlled gateway _scene is writable; observe-only guest_house_gw _scene is readOnly.
        self.assertIn("commandDescription", out.items["main_house_gw_scene"]["metadata"])
        self.assertNotIn("commandDescription", out.items["guest_house_gw_scene"]["metadata"])
        self.assertIs(out.items["guest_house_gw_scene"]["metadata"]["stateDescription"]["config"]["readOnly"], True)
        scene_values = [val for val, _ in oh_conf.parse_options(
            out.items["main_house_gw_scene"]["metadata"]["stateDescription"]["config"]["options"]
        )]
        self.assertEqual(scene_values, ["Normal", "Away", "Perm UnOcc", "Temp Occ"])

        # Controlled thermostat is writable; observe-only study_stat is readOnly.
        self.assertIn("commandDescription", out.items["great_room_stat_climate_mode"]["metadata"])
        self.assertNotIn("metadata", out.items["great_room_stat_climate_setpoint"])
        self.assertNotIn("commandDescription", out.items["study_stat_climate_mode"]["metadata"])
        self.assertIs(out.items["study_stat_climate_mode"]["metadata"]["stateDescription"]["config"]["readOnly"], True)
        self.assertIs(out.items["study_stat_climate_setpoint"]["metadata"]["stateDescription"]["config"]["readOnly"], True)
        self.assertIs(out.items["study_stat_cool_setpoint"]["metadata"]["stateDescription"]["config"]["readOnly"], True)
        self.assertIs(out.items["study_stat_floor_setpoint"]["metadata"]["stateDescription"]["config"]["readOnly"], True)

    def test_descriptors_fields_manual_items_and_problem(self):
        data = _fictional_house_data()
        gw = data["devices"][0]
        stat = data["devices"][1]
        obs_stat = data["devices"][2]

        # climate() descriptor for thermostat (nuheat_http-compatible + tekmar extensions)
        self.assertIsNone(tekmar_cloud.climate(gw))
        desc = tekmar_cloud.climate(stat)
        assert desc is not None
        self.assertEqual(desc["device"], "great_room_stat")
        self.assertEqual(desc["provider"], "tekmar_cloud")
        self.assertEqual(desc["gateway"], "main_house_gw")
        self.assertTrue(desc["control"])
        self.assertEqual(desc["scale"], "F")
        self.assertEqual(desc["step"], 1)
        self.assertEqual(desc["emitter"], "heavy_slab")
        self.assertEqual(desc["flooring"], "hardwood")
        self.assertEqual(desc["schedule_owner"], "thermite")
        self.assertEqual(desc["hard_min"], 55)
        self.assertEqual(desc["hard_max"], 76)
        self.assertEqual(desc["hard_floor_max"], 80)
        self.assertEqual(desc["modes"], ["Off", "Heat", "Cool", "Auto", "Vent"])
        self.assertEqual(
            set(desc["items"]),
            {
                "temperature", "floor_temperature", "humidity",
                "setpoint", "cool_setpoint", "floor_setpoint",
                "mode", "demand", "heating", "cooling", "hold_until",
                "online", "error", "stale", "write_state", "status", "problem",
            },
        )

        # climate_gateway() helper descriptor
        self.assertIsNone(tekmar_cloud.climate_gateway(stat))
        gw_desc = tekmar_cloud.climate_gateway(gw)
        assert gw_desc is not None
        self.assertEqual(gw_desc["device"], "main_house_gw")
        self.assertEqual(gw_desc["provider"], "tekmar_cloud")
        self.assertEqual(gw_desc["scenes"], ["Normal", "Away", "Perm UnOcc", "Temp Occ"])
        self.assertIn("boiler_supply", gw_desc["items"])
        self.assertIn("mix_supply", gw_desc["items"])
        self.assertIn("dhw_temp", gw_desc["items"])
        self.assertIn("scene", gw_desc["items"])

        # fields(), manual_items(), problem()
        self.assertIn("main_house_gw_scene", tekmar_cloud.fields(gw))
        self.assertIn("great_room_stat_climate_mode", tekmar_cloud.fields(stat))
        self.assertEqual(tekmar_cloud.fields(obs_stat), {})
        self.assertEqual(tekmar_cloud.manual_items(gw), 1)
        self.assertEqual(tekmar_cloud.manual_items(stat), 4)
        self.assertEqual(tekmar_cloud.problem(gw), "main_house_gw_problem")
        self.assertEqual(tekmar_cloud.problem(stat), "great_room_stat_problem")

    def test_files_rule_path_aim_and_read_only_flip(self):
        data = _fictional_house_data()
        house = House.unchecked(data)
        devices = [dict(d) for d in house.devices]

        # One script per gateway (2 gateways + 3 thermostats -> exactly 2 files!)
        rendered = tekmar_cloud.files(devices, house)
        self.assertEqual(
            sorted(rendered),
            [
                "automation/js/tekmar_cloud_guest_house_gw.js",
                "automation/js/tekmar_cloud_main_house_gw.js",
            ],
        )

        # rule_path() resolves child thermostat to its gateway's script
        gw = devices[0]
        stat = devices[1]
        self.assertEqual(tekmar_cloud.rule_path(gw), "automation/js/tekmar_cloud_main_house_gw.js")
        self.assertEqual(tekmar_cloud.rule_path(stat), "automation/js/tekmar_cloud_main_house_gw.js")

        # rule() works standalone too
        combined = tekmar_cloud.rule([gw, stat])
        self.assertIn("const SEND = true;", combined)
        self.assertIn("main_house_gw", combined)
        self.assertIn("great_room_stat", combined)

        # aim() works for both gateway and child thermostat
        aimed_by_gw = tekmar_cloud.aim(rendered, gw, "127.0.0.1:19991")
        self.assertIn("http://127.0.0.1:19991", aimed_by_gw[tekmar_cloud.rule_path(gw)])
        self.assertNotIn("19991", aimed_by_gw["automation/js/tekmar_cloud_guest_house_gw.js"])

        aimed_by_stat = tekmar_cloud.aim(rendered, stat, "127.0.0.1:19992")
        self.assertIn("http://127.0.0.1:19992", aimed_by_stat[tekmar_cloud.rule_path(stat)])

        with self.assertRaises(ValueError):
            tekmar_cloud.aim(rendered, {"id": "unknown_stat", "kind": "thermostat"}, "127.0.0.1:19999")

        # oh_render.read_only() cleanly flips const SEND = true; -> const SEND = false;
        ro_files = oh_render.read_only(rendered)
        for path, text in ro_files.items():
            assert isinstance(text, str)
            self.assertNotIn("const SEND = true;", text, path)
            self.assertIn("const SEND = false;", text, path)


@unittest.skipUnless(shutil.which("node"), "node is required for JS rule harness")
class TekmarCloudLiveRuleExecution(unittest.TestCase):
    def test_gateway_single_poll_commands_stale_undef_and_read_only(self):
        state: dict = {
            "get_count": 0,
            "posts": [],
            "building_status": 200,
            "building": {
                "id": "main_house",
                "commissioned": True,
                "ok": True,
                "error": None,
                "online": True,
                "has_error": False,
                "stale": False,
                "scene": "Normal",
                "system": {
                    "product": "486",
                    "outdoor": 34.5,
                    "outdoor_sensor_error": False,
                    "scene": "Normal",
                    "loops": [
                        {
                            "name": "Boiler Loop",
                            "supply": 142.0,
                            "return": 124.0,
                            "target": 145.0,
                            "output_pct": 65.0,
                            "pump": True,
                        },
                        {
                            "name": "Radiant Mix",
                            "supply": 108.0,
                            "target": 110.0,
                            "output_pct": 52.0,
                            "pump": True,
                        },
                    ],
                    "boilers": [
                        {
                            "name": "Boiler 1",
                            "outlet": 142.0,
                            "inlet": 124.0,
                            "output_pct": 65.0,
                            "runtime_hours": 1240,
                            "pump": True,
                        },
                    ],
                    "tanks": [
                        {
                            "name": "DHW Tank",
                            "temp": 128.0,
                            "target": 130.0,
                            "demand": False,
                            "pump": False,
                        },
                    ],
                },
                "errors": [],
                "zones": {
                    "great_room_stat": {
                        "id": "great_room_stat",
                        "commissioned": True,
                        "ok": True,
                        "online": True,
                        "has_error": False,
                        "stale": False,
                        "temp": 69.5,
                        "temperature_display": 69.5,
                        "floor_temp": 74.0,
                        "humidity": 42.0,
                        "heat_setpoint": 70.0,
                        "cool_setpoint": None,
                        "floor_setpoint": 75.0,
                        "mode": "Heat",
                        "demand": "Heating",
                        "heating_call": True,
                        "cooling_call": False,
                        "hold_until": None,
                        "last_write_state": "idle",
                    },
                    "study_stat": {
                        "id": "study_stat",
                        "commissioned": True,
                        "ok": True,
                        "online": True,
                        "has_error": False,
                        "stale": True,
                        "temp": 68.0,
                        "heat_setpoint": 68.0,
                        "mode": "Heat",
                        "demand": "Off",
                        "heating_call": False,
                        "last_write_state": "idle",
                    },
                },
            },
            "next_cmd_status": 200,
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def _send(self, code: int, body: dict):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/tekmar/buildings/main_house":
                    state["get_count"] += 1
                    self._send(state["building_status"], state["building"])
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                state["posts"].append((self.path, payload))
                code = state["next_cmd_status"]
                if self.path == "/tekmar/buildings/main_house/scene":
                    if code == 200:
                        state["building"]["scene"] = payload["scene"]
                        state["building"]["system"]["scene"] = payload["scene"]
                        self._send(200, state["building"])
                    else:
                        self._send(code, {"error": "scene_failed"})
                    return
                if self.path == "/tekmar/devices/great_room_stat/command":
                    stat = state["building"]["zones"]["great_room_stat"]
                    if code == 200:
                        if "mode" in payload:
                            stat["mode"] = payload["mode"]
                        if "heat_setpoint" in payload:
                            stat["heat_setpoint"] = payload["heat_setpoint"]
                        if "floor_setpoint" in payload:
                            stat["floor_setpoint"] = payload["floor_setpoint"]
                        stat["last_write_state"] = "acknowledged"
                        self._send(200, stat)
                    else:
                        stat["last_write_state"] = "indeterminate"
                        self._send(code, {**stat, "ok": False, "error": "transport_timeout"})
                    return
                self._send(404, {"error": "not_found"})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))

        data = _fictional_house_data()
        house = House.unchecked(data)
        devices = [dict(d) for d in house.devices]
        files = tekmar_cloud.files(devices, house)
        gw = devices[0]
        path = tekmar_cloud.rule_path(gw)
        aimed = tekmar_cloud.aim(files, gw, f"127.0.0.1:{port}")[path]
        java_io = _io.SOURCE.read_text(encoding="utf-8")
        self.assertIn(java_io, aimed)
        aimed_node = aimed.replace(java_io, "", 1)
        readonly_node = oh_render.silenced(path, aimed_node)

        js_driver = r"""
"use strict";
const assert = require("assert/strict");
const { execFileSync } = require("child_process");
const vm = require("vm");

function runRule(source) {
  const states = Object.create(null);
  const rules = [];
  const logs = [];
  const fakeOpenhab = {
    items: {
      getItem(name) {
        return {
          get state() { return states[name] ?? "NULL"; },
          postUpdate(v) { states[name] = String(v); },
          sendCommand(v) { states[name] = String(v); },
        };
      },
    },
    triggers: {
      GenericCronTrigger: (expr) => ({ kind: "cron", expr }),
      ItemCommandTrigger: (item) => ({ kind: "command", item }),
    },
    rules: {
      JSRule(def) { rules.push(def); return def; },
    },
  };
  const thermiteIO = {
    http(url, method, body) {
      const py = `
import sys, json, urllib.request, urllib.error
url, method, body = sys.argv[1], sys.argv[2], sys.argv[3]
data = body.encode('utf-8') if body != '__NONE__' else None
hdrs = {'Accept': 'application/json'}
if data is not None: hdrs['Content-Type'] = 'application/json'
req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
try:
    with urllib.request.urlopen(req, timeout=5) as r:
        print(json.dumps({'status': r.status, 'body': r.read().decode('utf-8')}))
except urllib.error.HTTPError as e:
    print(json.dumps({'status': e.code, 'body': e.read().decode('utf-8')}))
`;
      const out = execFileSync(process.argv[1], ["-c", py, url, method, body === null ? "__NONE__" : body], { encoding: "utf8" });
      const parsed = JSON.parse(out);
      return { getStatus: () => parsed.status, getContentAsString: () => parsed.body };
    },
    unreached: () => false,
  };
  const ctx = vm.createContext({
    require: (name) => { if (name === "openhab") return fakeOpenhab; throw new Error("unexpected require " + name); },
    console: { info: (m) => logs.push(m), warn: (m) => logs.push(m), error: (m) => logs.push(m), debug() {} },
    Date, JSON, Number, String, Array, Object, Boolean, Math, Error, RegExp, Set, Map,
    thermiteIO,
  });
  vm.runInContext(source, ctx);
  const byId = Object.fromEntries(rules.map((r) => [r.id, r]));
  return { states, rules: byId, logs };
}

const live = runRule(process.argv[2]);
live.rules.tekmar_cloud_main_house_gw_poll.execute();

// Plant items updated atomically
assert.equal(live.states.main_house_gw_outdoor_temp, "34.5");
assert.equal(live.states.main_house_gw_boiler_supply, "142");
assert.equal(live.states.main_house_gw_boiler_return, "124");
assert.equal(live.states.main_house_gw_boiler_target, "145");
assert.equal(live.states.main_house_gw_boiler_output, "65");
assert.equal(live.states.main_house_gw_boiler_runtime, "1240");
assert.equal(live.states.main_house_gw_boiler_pump, "ON");
assert.equal(live.states.main_house_gw_mix_supply, "108");
assert.equal(live.states.main_house_gw_mix_target, "110");
assert.equal(live.states.main_house_gw_mix_output, "52");
assert.equal(live.states.main_house_gw_mix_pump, "ON");
assert.equal(live.states.main_house_gw_dhw_temp, "128");
assert.equal(live.states.main_house_gw_dhw_target, "130");
assert.equal(live.states.main_house_gw_dhw_active, "OFF");
assert.equal(live.states.main_house_gw_dhw_pump, "OFF");
assert.equal(live.states.main_house_gw_scene, "Normal");
assert.equal(live.states.main_house_gw_online, "ON");
assert.equal(live.states.main_house_gw_has_error, "OFF");
assert.equal(live.states.main_house_gw_stale, "OFF");
assert.equal(live.states.main_house_gw_climate_status, "ok");

// Fresh thermostat: populated fields set, null fields post UNDEF (never 0 or OFF)
assert.equal(live.states.great_room_stat_temperature, "69.5");
assert.equal(live.states.great_room_stat_floor_temperature, "74");
assert.equal(live.states.great_room_stat_humidity, "42");
assert.equal(live.states.great_room_stat_climate_setpoint, "70");
assert.equal(live.states.great_room_stat_cool_setpoint, "UNDEF");
assert.equal(live.states.great_room_stat_floor_setpoint, "75");
assert.equal(live.states.great_room_stat_climate_mode, "Heat");
assert.equal(live.states.great_room_stat_climate_demand, "Heating");
assert.equal(live.states.great_room_stat_heating_call, "ON");
assert.equal(live.states.great_room_stat_cooling_call, "OFF");
assert.equal(live.states.great_room_stat_hold_until, "UNDEF");
assert.equal(live.states.great_room_stat_climate_status, "ok");

// Stale thermostat: telemetry posts UNDEF, stale=ON, climate_status=stale
assert.equal(live.states.study_stat_temperature, "UNDEF");
assert.equal(live.states.study_stat_climate_setpoint, "UNDEF");
assert.equal(live.states.study_stat_heating_call, "UNDEF");
assert.equal(live.states.study_stat_stale, "ON");
assert.equal(live.states.study_stat_climate_status, "stale");

// Controlled thermostat commands: heat setpoint, floor setpoint (up to hard_floor_max 80 > hard_max 76!), mode
live.rules.tekmar_cloud_great_room_stat_command.execute({ itemName: "great_room_stat_climate_setpoint", receivedCommand: "71" });
assert.equal(live.states.great_room_stat_climate_setpoint, "71");
assert.equal(live.states.great_room_stat_write_state, "acknowledged");

live.rules.tekmar_cloud_great_room_stat_command.execute({ itemName: "great_room_stat_floor_setpoint", receivedCommand: "79" });
assert.equal(live.states.great_room_stat_floor_setpoint, "79");

// Out-of-bounds setpoint dropped locally (above hard_max 76, above hard_floor_max 80)
live.rules.tekmar_cloud_great_room_stat_command.execute({ itemName: "great_room_stat_climate_setpoint", receivedCommand: "85" });
live.rules.tekmar_cloud_great_room_stat_command.execute({ itemName: "great_room_stat_floor_setpoint", receivedCommand: "82" });

// Observe-only study_stat drops commands with read_only even when SEND=true
live.rules.tekmar_cloud_study_stat_command.execute({ itemName: "study_stat_climate_mode", receivedCommand: "Off" });
const studyTally = JSON.parse(live.states.study_stat_tekmar_cloud_commands);
assert.equal(studyTally.outcomes.dropped.count, 1);

// Controlled gateway scene command
live.rules.tekmar_cloud_main_house_gw_scene_command.execute({ itemName: "main_house_gw_scene", receivedCommand: "Away" });
assert.equal(live.states.main_house_gw_scene, "Away");

// Read-only rule (SEND = false) polls cleanly and withholds writes
const ro = runRule(process.argv[3]);
ro.rules.tekmar_cloud_main_house_gw_poll.execute();
assert.equal(ro.states.main_house_gw_scene, "Away");
ro.rules.tekmar_cloud_main_house_gw_scene_command.execute({ itemName: "main_house_gw_scene", receivedCommand: "Normal" });
ro.rules.tekmar_cloud_great_room_stat_command.execute({ itemName: "great_room_stat_climate_mode", receivedCommand: "Off" });
assert.equal(JSON.parse(ro.states.main_house_gw_tekmar_cloud_commands).outcomes.dropped.count, 1);
assert.equal(JSON.parse(ro.states.great_room_stat_tekmar_cloud_commands).outcomes.dropped.count, 1);

process.stdout.write(JSON.stringify({ ok: true }));
"""
        node = shutil.which("node")
        assert node is not None
        run = subprocess.run(
            [node, "-e", js_driver, sys.executable, aimed_node, readonly_node],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout)
        self.assertEqual(json.loads(run.stdout), {"ok": True})
        # 2 polls total (1 live + 1 read-only): ONE poll per gateway, not per thermostat!
        self.assertEqual(state["get_count"], 2)
        self.assertEqual(
            state["posts"],
            [
                ("/tekmar/devices/great_room_stat/command", {"heat_setpoint": 71}),
                ("/tekmar/devices/great_room_stat/command", {"floor_setpoint": 79}),
                ("/tekmar/buildings/main_house/scene", {"scene": "Away"}),
            ],
        )

        # Indeterminate write (HTTP 502): never retried, write_state=indeterminate, outcome=unknown.
        state["posts"].clear()
        state["next_cmd_status"] = 502
        indet_js = js_driver.split("const live = runRule")[0] + r"""
const live = runRule(process.argv[2]);
live.rules.tekmar_cloud_main_house_gw_poll.execute();
live.rules.tekmar_cloud_great_room_stat_command.execute({ itemName: "great_room_stat_climate_mode", receivedCommand: "Auto" });
assert.equal(live.states.great_room_stat_write_state, "indeterminate");
const tally = JSON.parse(live.states.great_room_stat_tekmar_cloud_commands);
assert.equal(tally.outcomes.unknown.count, 1);
assert.ok(live.logs.some((l) => l.includes("outcome=unknown code=no_answer")));
process.stdout.write(JSON.stringify({ ok: true }));
"""
        run2 = subprocess.run([node, "-e", indet_js, sys.executable, aimed_node], capture_output=True, text=True, timeout=30)
        self.assertEqual(run2.returncode, 0, run2.stderr or run2.stdout)
        self.assertEqual(len(state["posts"]), 1)


class ClimateMetricsModule(unittest.TestCase):
    def test_has_climate_and_scrape_job(self):
        self.assertFalse(climate.has_climate(None))
        self.assertFalse(climate.has_climate({"version": 2, "rooms": {}, "devices": []}))
        self.assertIsNone(climate.scrape_job({"version": 2, "rooms": {}, "devices": []}))

        # Exporter map with thermite-climate.service
        self.assertTrue(climate.has_climate({"helpers": [oh_units.CLIMATE]}))
        job = climate.scrape_job({"helpers": [oh_units.CLIMATE]})
        self.assertEqual(
            job,
            {
                "job_name": "thermite_climate",
                "metrics_path": "/metrics",
                "scrape_interval": "30s",
                "static_configs": [{"targets": [f"127.0.0.1:{oh_ports.CLIMATE_PORT}"]}],
            },
        )

        # House using tekmar_cloud (via generic helper_services / climate hook)
        house = House.unchecked(_fictional_house_data())
        with _with_tekmar_registered():
            self.assertTrue(climate.has_climate(house))
            self.assertEqual(climate.scrape_job(house), job)

    def test_recording_rules_and_alert_rules_and_catalog(self):
        rec = climate.recording_rules()
        self.assertEqual(
            [rule["record"] for rule in rec],
            [
                "thermite:climate_hdd_24h",
                "thermite:climate_zone_duty_24h",
                "thermite:climate_boiler_runtime_per_hdd_24h",
            ],
        )
        for rule in rec:
            self.assertIn("expr", rule)
            self.assertTrue(rule["expr"].strip())

        group = climate.alert_rules()
        self.assertEqual(group["name"], "thermite-climate")
        expected_alerts = {
            "ThermiteClimateFreezeRisk": ("critical", "10m", "thermite_climate_air_temp_degrees"),
            "ThermiteClimateOverheat": ("critical", "10m", "thermite_climate_air_temp_degrees"),
            "ThermiteClimateGatewayDown": ("critical", "5m", "thermite_climate_building_up"),
            "ThermiteClimateAuthFailed": ("critical", "2m", "thermite_climate_auth_circuit_open"),
            "ThermiteClimateZoneStale": ("warning", "15m", "thermite_climate_zone_stale"),
            "ThermiteClimateZoneFault": ("critical", "5m", "thermite_climate_zone_fault"),
            "ThermiteClimateRunawayCall": ("warning", "3h", "thermite_climate_tracking_error_degrees"),
            "ThermiteClimateLeakingValve": ("warning", "2h", "thermite_climate_tracking_error_degrees"),
            "ThermiteClimateIndeterminateWrite": ("warning", "0m", "thermite_climate_write_outcomes_total"),
        }
        self.assertEqual([r["alert"] for r in group["rules"]], list(expected_alerts))
        self.assertEqual(set(climate.ALERT_CATALOG), set(expected_alerts))
        self.assertEqual(set(climate.ALERT_ABOUT), set(expected_alerts))

        for rule in group["rules"]:
            name = rule["alert"]
            sev, dur, metric = expected_alerts[name]
            with self.subTest(alert=name):
                self.assertEqual(rule["labels"]["severity"], sev)
                self.assertEqual(rule["for"], dur)
                self.assertIn(metric, rule["expr"])
                self.assertIn('job="thermite_climate"', rule["expr"])
                title, detail = climate.ALERT_CATALOG[name]
                self.assertEqual(rule["annotations"]["summary"], title)
                self.assertEqual(rule["annotations"]["description"], detail)
                self.assertLessEqual(len(detail), 500)
                self.assertTrue(all(32 <= ord(ch) < 127 for ch in title + detail))
                # Verify oh_identity.alerts.ABOUT 3-tuple contract: (label, frozenset|None, fallback|None)
                label, allowed, fallback = climate.ALERT_ABOUT[name]
                self.assertIsInstance(label, str)
                self.assertTrue(allowed is None or isinstance(allowed, frozenset))
                self.assertTrue(fallback is None or isinstance(fallback, str))

        groups = climate.rule_groups()
        self.assertEqual([g["name"] for g in groups], [climate.RECORDING_GROUP, climate.RULE_GROUP])

    def test_dashboard_schema_variables_rows_and_builder_invariants(self):
        house = House.unchecked(_fictional_house_data())
        with _with_tekmar_registered():
            board = climate.dashboard(house)

        self.assertEqual(board["uid"], "thermite-climate")
        self.assertEqual(board["title"], "Climate & Hydronics")
        self.assertEqual(board["schemaVersion"], builders.SCHEMA_VERSION)
        self.assertEqual(board["tags"], [builders.TAG])

        # $building & $zone template variables populated from house
        variables = {v["name"]: v for v in board["templating"]["list"]}
        self.assertEqual(set(variables), {"building", "zone"})
        building_vals = {opt["value"] for opt in variables["building"]["options"]}
        zone_vals = {opt["value"] for opt in variables["zone"]["options"]}
        self.assertEqual(building_vals, {"$__all", "main_house", "guest_house"})
        self.assertEqual(zone_vals, {"$__all", "great_room_stat", "study_stat", "guest_suite_stat"})

        # Exactly 5 rows
        rows = [p for p in _panels(board) if p["type"] == "row"]
        self.assertEqual(len(rows), 5)

        # Builder invariants: valid panel kinds, semantic palette only, valid event bars & bar_gauge scale
        valid_kinds = {"text", "stat", "table", "state-timeline", "timeseries", "piechart", "bargauge", "heatmap"}
        allowed_colours = set(builders.SEMANTIC) | {"transparent"}
        drawn = [p for p in _panels(board) if p["type"] != "row"]
        self.assertGreaterEqual(len(drawn), 15)

        for panel in drawn:
            title = panel["title"]
            self.assertIn(panel["type"], valid_kinds, title)
            self.assertEqual(panel["datasource"], builders.DATASOURCE, title)
            self.assertNotIn("palette", json.dumps(panel), title)
            self.assertLessEqual(set(_colours(panel)), allowed_colours, title)
            self.assertGreaterEqual(panel["gridPos"]["x"], 0, title)
            self.assertLessEqual(panel["gridPos"]["x"] + panel["gridPos"]["w"], 24, title)
            if panel["type"] == "timeseries":
                claimed = {
                    ov["matcher"]["options"]
                    for ov in panel["fieldConfig"]["overrides"]
                    if ov["matcher"]["id"] == "byFrameRefID"
                    and any(prop["id"] == "color" for prop in ov["properties"])
                }
                self.assertEqual(claimed, {t["refId"] for t in panel["targets"]}, title)
                if panel["fieldConfig"]["defaults"]["custom"]["drawStyle"] == "bars":
                    for target in panel["targets"]:
                        self.assertEqual(target["interval"], builders.EVENT_BUCKET, title)
            if panel["type"] == "bargauge":
                scaled = [t for t in panel.get("transformations", []) if t["id"] == "configFromData"]
                self.assertEqual(len(scaled), 1, title)
                self.assertEqual(panel["fieldConfig"]["defaults"]["min"], 0, title)

        # Ensure every key metric group is queried and matches oh_climate.daemon.METRIC_FAMILIES
        all_exprs = "\n".join(t["expr"] for p in drawn for t in p.get("targets", []))
        for expected_metric in (
            "thermite_climate_helper_up",
            "thermite_climate_outdoor_temp_degrees",
            "thermite_climate_air_temp_degrees",
            "thermite_climate_floor_temp_degrees",
            "thermite_climate_setpoint_degrees",
            "thermite_climate_zone_demand",
            "thermite_climate_tracking_error_degrees",
            "thermite_climate_plant_water_temp_degrees",
            "thermite_climate_plant_delta_t_degrees",
            "thermite_climate_plant_boiler_output_ratio",
            "thermite_climate_plant_output_ratio",
            "thermite_climate_plant_pump_running",
            "thermite_climate_plant_dhw_active",
            "thermite_climate_building_last_update_timestamp_seconds",
            "thermite:climate_hdd_24h",
            "thermite:climate_zone_duty_24h",
            "thermite:climate_boiler_runtime_per_hdd_24h",
            "thermite_climate_building_up",
            "thermite_climate_auth_circuit_open",
            "thermite_climate_write_outcomes_total",
            "thermite_climate_cloud_requests_total",
            "$building",
            "$zone",
        ):
            self.assertIn(expected_metric, all_exprs, expected_metric)

        # Every thermite_climate_* metric queried by recording rules, alerts, or dashboard
        # must be an actual exported metric family in oh_climate.daemon.METRIC_FAMILIES.
        import re
        from oh_climate import daemon as climate_daemon

        if hasattr(climate_daemon, "METRIC_FAMILIES"):
            all_queries = (
                [r["expr"] for r in climate.recording_rules()]
                + [r["expr"] for r in climate.alert_rules()["rules"]]
                + [t["expr"] for p in drawn for t in p.get("targets", [])]
            )
            referenced = set(re.findall(r"\bthermite_climate_[a-z0-9_]+\b", "\n".join(all_queries)))
            self.assertTrue(referenced)
            self.assertLessEqual(referenced, set(climate_daemon.METRIC_FAMILIES))

    def test_climate_metrics_obeys_hook_and_builder_ast_rules(self):
        source = Path(climate.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, str(climate.__file__))
        known_integrations = {m.__name__.rpartition(".")[2] for m in integrations.REGISTRY} | {"tekmar_cloud"}
        for node in ast.walk(tree):
            # Never construct Panel directly or patch _json / board.panels
            if isinstance(node, ast.Call):
                callee = node.func
                if (isinstance(callee, ast.Name) and callee.id == "Panel") or (
                    isinstance(callee, ast.Attribute) and callee.attr == "Panel"
                ):
                    self.fail("oh_metrics.climate must never construct Panel directly")
                if isinstance(callee, ast.Name) and callee.id in ("hasattr", "getattr") and len(node.args) >= 2:
                    arg = node.args[1]
                    if isinstance(arg, ast.Constant) and arg.value in _hooks.HOOKS:
                        self.fail(f"oh_metrics.climate must not call {callee.id}(..., {arg.value!r})")
            if isinstance(node, ast.Attribute) and node.attr == "_json":
                self.fail("oh_metrics.climate must never access Panel._json")
            # Never import an integration by name
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "oh_integrations":
                parts = (node.module or "").split(".")
                names = parts[1:2] if len(parts) > 1 else [alias.name for alias in node.names]
                self.assertEqual(set(names) & known_integrations, set())
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("oh_integrations."):
                        self.assertNotIn(alias.name.split(".")[1], known_integrations)


class ClimateDeploymentAndInstall(unittest.TestCase):
    def test_deploy_syncs_climate_app_when_climate_directory_exists(self):
        import tempfile
        import oh_deploy as deploy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            layout = deploy.State(root / "runtime")
            var = root / "var"
            for d in (layout.conf, layout.atv_app, layout.climate_app, layout.records, var):
                d.mkdir(parents=True, exist_ok=True)
            files = {
                "conf/yaml/climate.yaml": deploy.Blob(b"version: 1\nitems: {}\n"),
                **{
                    rel: deploy.Blob((AREA / rel).read_bytes(), rel.startswith("bin/"))
                    for rel in (*deploy.ATV_APP, *deploy.CLIMATE_APP)
                },
            }
            result = deploy.install(files, "a" * 40, "test climate deploy", layout, var, force=True)
            self.assertTrue(result.with_climate)
            self.assertEqual(sorted(deploy.read_tree(layout.climate_app)), sorted(deploy.CLIMATE_APP))
            self.assertEqual(sorted(result.record["climate_app"]), sorted(deploy.CLIMATE_APP))
            self.assertIn("climate_app", result.history["changes"])

    def test_switching_includes_climate_directories_and_preserves_secrets(self):
        from types import SimpleNamespace
        from oh_install import changeover, steps

        house_with = House.unchecked(_fictional_house_data())
        house_without = House.unchecked({"version": 2, "rooms": {"den": {"label": "Den", "tag": "Room"}}, "devices": []})
        host = {"timezone": "UTC", "uid": 9001, "gid": 9001, "root": "/srv/thermite"}
        import oh_deploy as deploy

        def fake_context(house: House):
            inst = deploy.installation(host)
            return SimpleNamespace(
                area=AREA,
                program=AREA,
                var=AREA / "var",
                host=host,
                house=house,
                installation=inst,
                layout=inst.state,
                versions={},
                head="a" * 40,
                conf_digest="b" * 64,
                prepared=None,
                application=None,
                restart_runtime=False,
                needs_atv=False,
                needs_climate=deploy.needs_climate(house),
                needs_appliances=deploy.needs_appliances(house),
                needs_power=deploy.needs_power(house),
                native_timeout=900,
                token_file="var/api-token",
                grafana_password_file="var/grafana",
                runtime_credentials_file="var/runtime",
                unit=lambda _name: b"",
            )

        ctx_with = fake_context(house_with)
        types_with = [type(s) for s in changeover.switching(ctx_with, None, "upgrade")]
        self.assertIn(steps.ClimateDirectories, types_with)
        self.assertLess(types_with.index(steps.ClimateDirectories), types_with.index(steps.Units))
        self.assertEqual(
            [item.path for item in steps.ClimateDirectories(ctx_with).desired(None)],
            [ctx_with.layout.climate_secrets],
        )
        self.assertIn(ctx_with.layout.climate_app, [item.path for item in steps.Deploy(ctx_with).desired(None)])

        ctx_without = fake_context(house_without)
        types_without = [type(s) for s in changeover.switching(ctx_without, None, "upgrade")]
        self.assertNotIn(steps.ClimateDirectories, types_without)
        self.assertNotIn(ctx_without.layout.climate_app, [item.path for item in steps.Deploy(ctx_without).desired(None)])


if __name__ == "__main__":
    unittest.main()
