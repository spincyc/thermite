"""Standalone unit tests for the liebherr_cloud integration module, its GraalJS
rule, and the oh_metrics.appliances observability module.

Uses strictly fictional room/device names and RFC 5737 documentation addresses.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import http.server
import json
import re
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
import oh_inventory  # noqa: E402
import oh_ports  # noqa: E402
import oh_render  # noqa: E402
import oh_semantic  # noqa: E402
import oh_units  # noqa: E402
from oh_conf import House, YamlFile  # noqa: E402
from oh_integrations import _hooks, _io, liebherr_cloud  # noqa: E402
from oh_metrics import appliances, builders  # noqa: E402


@contextlib.contextmanager
def _with_liebherr_registered():
    """Temporarily register liebherr_cloud in oh_integrations.REGISTRY if the
    coordinator has not wired it yet, so helper_services/defining/problem work."""
    if liebherr_cloud in integrations.REGISTRY:
        yield
        return
    saved_getattr = vars(liebherr_cloud).get("__getattr__")
    liebherr_cloud.__getattr__ = _hooks.absent  # type: ignore[method-assign]
    try:
        with mock.patch.object(integrations, "REGISTRY", (*integrations.REGISTRY, liebherr_cloud)):
            yield
    finally:
        if saved_getattr is None:
            vars(liebherr_cloud).pop("__getattr__", None)
        else:
            liebherr_cloud.__getattr__ = saved_getattr  # type: ignore[method-assign]


def _fictional_house_data(*, control_fridge: bool = True) -> dict:
    fridge_controls: dict[str, list[str]] = {"observe": ["liebherr_cloud"]}
    if control_fridge:
        fridge_controls["control"] = ["liebherr_cloud"]

    return {
        "version": 2,
        "rooms": {
            "kitchen": {"label": "Kitchen", "tag": "Kitchen"},
            "pantry": {"label": "Pantry", "tag": "Room"},
            "cellar": {"label": "Cellar", "tag": "Cellar"},
        },
        "devices": [
            {
                "id": "kitchen_fridge",
                "room": "kitchen",
                "kind": "refrigerator",
                "make": "Liebherr",
                "model": "MRB 3600",
                "name": "Kitchen Refrigerator",
                "controls": copy.deepcopy(fridge_controls),
                "config": {
                    "liebherr_cloud": {
                        "scale": "F",
                        "nickname": "Kitchen Fridge",
                        "poll_interval_s": 120,
                    },
                },
            },
            {
                "id": "pantry_freezer",
                "room": "pantry",
                "kind": "freezer",
                "make": "Liebherr",
                "model": "MF 2451",
                "name": "Pantry Freezer",
                "controls": {"observe": ["liebherr_cloud"]},
                "config": {
                    "liebherr_cloud": {
                        "scale": "F",
                        "nickname": "Pantry Freezer",
                        "poll_interval_s": 300,
                    },
                },
            },
            {
                "id": "cellar_wine",
                "room": "cellar",
                "kind": "wine_cooler",
                "make": "Liebherr",
                "model": "WSbli 5231",
                "name": "Cellar Wine Cooler",
                "controls": {"observe": ["liebherr_cloud"], "control": ["liebherr_cloud"]},
                "config": {
                    "liebherr_cloud": {
                        "scale": "C",
                    },
                },
            },
            {
                "id": "kitchen_tv",
                "room": "kitchen",
                "kind": "tv",
                "make": "Sony",
                "model": "XR-TEST",
                "ip": "192.0.2.50",
                "controls": {"observe": ["network_ping"]},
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


class LiebherrCloudHooksAndValidation(unittest.TestCase):
    def test_module_constants_and_contract(self):
        self.assertEqual(liebherr_cloud.NAME, "liebherr_cloud")
        self.assertEqual(liebherr_cloud.PHASE, "observe")
        self.assertTrue(liebherr_cloud.CONTROL)
        self.assertFalse(liebherr_cloud.NEEDS_IP)
        self.assertEqual(liebherr_cloud.FILE, "yaml/appliances.yaml")
        self.assertEqual(liebherr_cloud.HELPER_SERVICE, oh_units.APPLIANCES)
        self.assertTrue(liebherr_cloud.HEADER)
        self.assertEqual(len(liebherr_cloud.ADDONS), 1)
        self.assertEqual(liebherr_cloud.ADDONS[0][:2], ("automation", "jsscripting"))
        self.assertEqual(liebherr_cloud.ASSETS, {})
        self.assertFalse(liebherr_cloud.PROBED)
        self.assertTrue(liebherr_cloud.READS)
        self.assertTrue(liebherr_cloud.ROUTE_OPTIONAL)
        self.assertTrue(liebherr_cloud.MONITORED)
        self.assertEqual(liebherr_cloud.POLL_S, 60)
        self.assertEqual(liebherr_cloud.READ_BACK, 0)
        self.assertEqual(liebherr_cloud.HELPER, f"http://127.0.0.1:{oh_ports.APPLIANCES_PORT}")
        self.assertEqual(liebherr_cloud.RULE, "automation/js/liebherr_cloud.js")
        self.assertTrue(liebherr_cloud.SOURCE.is_file())
        self.assertEqual(set(liebherr_cloud.DEVICE_KEYS), {"scale", "nickname", "poll_interval_s"})

        # DEVICE_KEYS matches oh_inventory.LiebherrCloudConfig verbatim
        from tests import test_house_types

        self.assertEqual(
            test_house_types.keys_differ(oh_inventory.LiebherrCloudConfig, liebherr_cloud.DEVICE_KEYS),
            [],
        )

        # Every required hook is defined, every defined hook matches its kind and companions
        for hook in _hooks.HOOKS.values():
            if hook.required:
                self.assertIn(hook.name, vars(liebherr_cloud), hook.name)
            if hook.name in vars(liebherr_cloud):
                self.assertTrue(_hooks.KINDS[hook.kind](vars(liebherr_cloud)[hook.name]), hook.name)
                for needed in hook.needs:
                    self.assertIn(needed, vars(liebherr_cloud), (hook.name, needed))

        # No unused public symbols (test_hooks.py invariant)
        source = Path(liebherr_cloud.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, str(liebherr_cloud.__file__))
        loads = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        from tests import test_hooks

        for public in test_hooks.defined(tree.body):
            if public.startswith("_") or public in _hooks.HOOKS:
                continue
            self.assertIn(public, loads, f"public symbol {public!r} is neither a hook nor referenced internally")

    def test_valid_devices_and_house_pass_validation(self):
        data = _fictional_house_data()
        for device in data["devices"]:
            self.assertEqual(liebherr_cloud.validate(device), [], device["id"])
        self.assertEqual(liebherr_cloud.validate_house(data), [])

    def test_device_validation_rejects_bad_config_and_kinds(self):
        base = _fictional_house_data()["devices"][0]

        # Config without liebherr_cloud in controls
        orphan = copy.deepcopy(base)
        orphan["controls"] = {}
        self.assertTrue(any("does not list liebherr_cloud" in p for p in liebherr_cloud.validate(orphan)))

        # Unsupported kind
        for bad_kind in ("tv", "thermostat", "climate_gateway"):
            with self.subTest(kind=bad_kind):
                candidate = copy.deepcopy(base)
                candidate["kind"] = bad_kind
                problems = liebherr_cloud.validate(candidate)
                self.assertTrue(any("refrigerator, freezer, or wine_cooler" in p for p in problems), problems)

        # Unknown key
        bad_key = copy.deepcopy(base)
        bad_key["config"]["liebherr_cloud"]["bogus"] = 1
        self.assertTrue(any("unknown key 'bogus'" in p for p in liebherr_cloud.validate(bad_key)))

        # Invalid scale, nickname, and poll_interval_s values
        cases = [
            ("scale", "K", "scale"),
            ("scale", 1, "scale"),
            ("nickname", "", "nickname"),
            ("nickname", "   ", "nickname"),
            ("nickname", "x" * 81, "nickname"),
            ("nickname", "bad\nname", "nickname"),
            ("nickname", "bad\x00name", "nickname"),
            ("nickname", "bidi\u202ename", "nickname"),
            ("nickname", 42, "nickname"),
            ("poll_interval_s", 59, "poll_interval_s"),
            ("poll_interval_s", 901, "poll_interval_s"),
            ("poll_interval_s", 0, "poll_interval_s"),
            ("poll_interval_s", -60, "poll_interval_s"),
            ("poll_interval_s", True, "poll_interval_s"),
            ("poll_interval_s", False, "poll_interval_s"),
            ("poll_interval_s", "120", "poll_interval_s"),
            ("poll_interval_s", float("nan"), "poll_interval_s"),
            ("poll_interval_s", float("inf"), "poll_interval_s"),
        ]
        for key, value, needle in cases:
            with self.subTest(key=key, value=value):
                candidate = copy.deepcopy(base)
                candidate["config"]["liebherr_cloud"][key] = value
                problems = liebherr_cloud.validate(candidate)
                self.assertTrue(any(needle in p for p in problems), problems)

        # Boundary poll_interval_s and 80-char nickname are accepted
        for valid_poll in (60, 60.5, 900):
            candidate = copy.deepcopy(base)
            candidate["config"]["liebherr_cloud"]["poll_interval_s"] = valid_poll
            candidate["config"]["liebherr_cloud"]["nickname"] = "A" * 80
            self.assertEqual(liebherr_cloud.validate(candidate), [], valid_poll)

    def test_house_validation_rejects_duplicate_nicknames(self):
        # Exact duplicate nickname
        dup_exact = _fictional_house_data()
        dup_exact["devices"][1]["config"]["liebherr_cloud"]["nickname"] = "Kitchen Fridge"
        problems = liebherr_cloud.validate_house(dup_exact)
        self.assertTrue(any("already used" in p for p in problems), problems)

        # Case-insensitive and whitespace-trimmed duplicate nickname
        dup_folded = _fictional_house_data()
        dup_folded["devices"][1]["config"]["liebherr_cloud"]["nickname"] = "  kitchen fridge  "
        problems_folded = liebherr_cloud.validate_house(dup_folded)
        self.assertTrue(any("already used" in p for p in problems_folded), problems_folded)

        # Multiple appliances without nicknames are allowed
        no_nicks = _fictional_house_data()
        no_nicks["devices"][0]["config"]["liebherr_cloud"].pop("nickname")
        no_nicks["devices"][1]["config"]["liebherr_cloud"].pop("nickname")
        self.assertEqual(liebherr_cloud.validate_house(no_nicks), [])


class LiebherrCloudRenderingAndDescriptors(unittest.TestCase):
    def test_render_items_readonly_semantics_and_finite_string_options(self):
        data = _fictional_house_data(control_fridge=True)
        house = House.unchecked(data)
        out = YamlFile(liebherr_cloud.HEADER)

        with _with_liebherr_registered():
            for device in house.devices:
                liebherr_cloud.render(dict(device), house, out)

        expected_suffixes = (
            "primary_temp", "primary_target", "secondary_temp", "secondary_target",
            "supercool", "superfrost", "partymode", "nightmode",
            "door_alarm", "temp_alarm",
            "online", "has_error", "stale",
            "write_state", "appliance_status",
            "problem", "liebherr_cloud_commands",
        )
        for ident in ("kitchen_fridge", "pantry_freezer", "cellar_wine"):
            for suffix in expected_suffixes:
                name = f"{ident}_{suffix}"
                self.assertIn(name, out.items, name)
                if suffix != "problem":
                    self.assertIs(out.items[name]["autoupdate"], False, name)

        # Non-liebherr device rendered nothing
        self.assertFalse(any(name.startswith("kitchen_tv_") for name in out.items))

        # Valid semantic tags and finite String options everywhere (except internal tally)
        for name, item in out.items.items():
            for tag in item.get("tags") or ():
                self.assertIn(tag, oh_semantic.POINT_TAGS | oh_semantic.PROPERTY_TAGS, (name, tag))
            if item["type"] == "String" and not name.endswith("_liebherr_cloud_commands"):
                opts_text = ((item.get("metadata") or {}).get("stateDescription") or {}).get("config", {}).get("options")
                self.assertIsInstance(opts_text, str, name)
                parsed = oh_conf.parse_options(opts_text)
                self.assertTrue(parsed, name)

        # Controlled kitchen_fridge has writable targets & Control mode switches
        self.assertNotIn("metadata", out.items["kitchen_fridge_primary_target"])
        self.assertNotIn("metadata", out.items["kitchen_fridge_secondary_target"])
        for suffix in ("supercool", "superfrost", "partymode", "nightmode"):
            item = out.items[f"kitchen_fridge_{suffix}"]
            self.assertEqual(item["tags"], ["Control"], suffix)
            self.assertNotIn("metadata", item, suffix)

        # Observe-only pantry_freezer has readOnly targets & Status mode switches
        self.assertIs(out.items["pantry_freezer_primary_target"]["metadata"]["stateDescription"]["config"]["readOnly"], True)
        self.assertIs(out.items["pantry_freezer_secondary_target"]["metadata"]["stateDescription"]["config"]["readOnly"], True)
        for suffix in ("supercool", "superfrost", "partymode", "nightmode"):
            item = out.items[f"pantry_freezer_{suffix}"]
            self.assertEqual(item["tags"], ["Status"], suffix)
            self.assertIs(item["metadata"]["stateDescription"]["config"]["readOnly"], True, suffix)

        # Read-only sensors, alarms, and health items are always readOnly even on controlled devices
        for suffix in (
            "primary_temp", "secondary_temp", "door_alarm", "temp_alarm",
            "online", "has_error", "stale", "write_state", "appliance_status",
        ):
            self.assertIs(
                out.items[f"kitchen_fridge_{suffix}"]["metadata"]["stateDescription"]["config"]["readOnly"],
                True,
                suffix,
            )

        # Verify exact option vocabularies
        ws_vals = [v for v, _ in oh_conf.parse_options(
            out.items["kitchen_fridge_write_state"]["metadata"]["stateDescription"]["config"]["options"]
        )]
        self.assertEqual(ws_vals, ["idle", "acknowledged", "confirmed", "different", "indeterminate"])
        st_vals = [v for v, _ in oh_conf.parse_options(
            out.items["kitchen_fridge_appliance_status"]["metadata"]["stateDescription"]["config"]["options"]
        )]
        self.assertEqual(st_vals, ["ok", "uncommissioned", "offline", "stale", "error", "unavailable"])

    def test_descriptors_fields_manual_items_and_problem(self):
        data = _fictional_house_data()
        fridge, freezer, wine, tv = data["devices"]

        self.assertIsNone(liebherr_cloud.appliance(tv))
        desc = liebherr_cloud.appliance(fridge)
        assert desc is not None
        self.assertEqual(
            set(desc),
            {"device", "provider", "kind", "label", "control", "scale", "nickname", "poll_interval_s", "items"},
        )
        self.assertEqual(desc["device"], "kitchen_fridge")
        self.assertEqual(desc["provider"], "liebherr_cloud")
        self.assertEqual(desc["kind"], "refrigerator")
        self.assertEqual(desc["label"], "Kitchen Refrigerator")
        self.assertTrue(desc["control"])
        self.assertEqual(desc["scale"], "F")
        self.assertEqual(desc["nickname"], "Kitchen Fridge")
        self.assertEqual(desc["poll_interval_s"], 120)
        self.assertEqual(
            set(desc["items"]),
            {
                "primary_temp", "primary_target", "secondary_temp", "secondary_target",
                "supercool", "superfrost", "partymode", "nightmode",
                "door_alarm", "temp_alarm",
                "online", "error", "stale", "write_state", "status", "problem",
            },
        )

        obs_desc = liebherr_cloud.appliance(freezer)
        assert obs_desc is not None
        self.assertFalse(obs_desc["control"])
        self.assertEqual(obs_desc["kind"], "freezer")
        self.assertEqual(obs_desc["poll_interval_s"], 300)

        wine_desc = liebherr_cloud.appliance(wine)
        assert wine_desc is not None
        self.assertIsNone(wine_desc["nickname"])
        self.assertIsNone(wine_desc["poll_interval_s"])
        self.assertEqual(wine_desc["scale"], "C")

        # fields(), manual_items(), problem()
        ctl_fields = liebherr_cloud.fields(fridge)
        self.assertEqual(
            set(ctl_fields),
            {
                "kitchen_fridge_supercool",
                "kitchen_fridge_superfrost",
                "kitchen_fridge_partymode",
                "kitchen_fridge_nightmode",
            },
        )
        for decl in ctl_fields.values():
            self.assertEqual(decl["kind"], "liebherr_cloud")
            self.assertEqual(decl["values"], ["ON", "OFF"])
            self.assertEqual(decl["feedback"], {"kind": "poll", "interval_s": 60})

        self.assertEqual(liebherr_cloud.fields(freezer), {})
        self.assertEqual(liebherr_cloud.fields(tv), {})
        self.assertEqual(liebherr_cloud.manual_items(fridge), 6)
        self.assertEqual(liebherr_cloud.problem(fridge), "kitchen_fridge_problem")
        self.assertEqual(liebherr_cloud.problem(freezer), "pantry_freezer_problem")
        self.assertIsNone(liebherr_cloud.problem(tv))

    def test_files_rule_path_aim_and_read_only_flip(self):
        data = _fictional_house_data()
        house = House.unchecked(data)
        devices = [dict(d) for d in house.devices]
        fridge, freezer, wine, _tv = devices

        # One script per appliance (3 Liebherr devices; TV excluded)
        rendered = liebherr_cloud.files(devices, house)
        self.assertEqual(
            sorted(rendered),
            [
                "automation/js/liebherr_cloud_cellar_wine.js",
                "automation/js/liebherr_cloud_kitchen_fridge.js",
                "automation/js/liebherr_cloud_pantry_freezer.js",
            ],
        )
        self.assertEqual(liebherr_cloud.rule_path(fridge), "automation/js/liebherr_cloud_kitchen_fridge.js")
        self.assertEqual(liebherr_cloud.rule_path(freezer), "automation/js/liebherr_cloud_pantry_freezer.js")
        self.assertEqual(liebherr_cloud.rule_path(wine), "automation/js/liebherr_cloud_cellar_wine.js")

        # table() and rule() work standalone too
        tbl = liebherr_cloud.table(devices, house)
        self.assertEqual([e["id"] for e in tbl], ["kitchen_fridge", "pantry_freezer", "cellar_wine"])
        combined = liebherr_cloud.rule([fridge, freezer])
        self.assertEqual(combined.count("const SEND = true;"), 1)
        self.assertIn("kitchen_fridge", combined)
        self.assertIn("pantry_freezer", combined)

        # aim() updates only the targeted appliance
        aimed = liebherr_cloud.aim(rendered, fridge, "127.0.0.1:19991")
        self.assertIn("http://127.0.0.1:19991", aimed[liebherr_cloud.rule_path(fridge)])
        self.assertNotIn("19991", aimed[liebherr_cloud.rule_path(freezer)])
        with self.assertRaises(ValueError):
            liebherr_cloud.aim(rendered, {"id": "unknown_fridge", "kind": "refrigerator"}, "127.0.0.1:19999")

        # oh_render.read_only() flips const SEND = true; -> const SEND = false;
        ro_files = oh_render.read_only(rendered)
        for path, text in ro_files.items():
            assert isinstance(text, str)
            self.assertNotIn("const SEND = true;", text, path)
            self.assertIn("const SEND = false;", text, path)


@unittest.skipUnless(shutil.which("node"), "node is required for JS rule verification")
class LiebherrCloudLiveRuleExecution(unittest.TestCase):
    def test_js_syntax_check_passes(self):
        node = shutil.which("node")
        assert node is not None
        check = subprocess.run(
            [node, "--check", str(liebherr_cloud.SOURCE)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(check.returncode, 0, check.stderr or check.stdout)

    def test_poll_undef_commands_read_only_and_indeterminate_write(self):
        # Mirrors exact oh_appliances.daemon.device_payload / command_liebherr_device shapes!
        state: dict = {
            "gets": [],
            "posts": [],
            "device_status": 200,
            "next_cmd_status": 200,
            "devices": {
                "kitchen_fridge": {
                    "id": "kitchen_fridge",
                    "provider": "liebherr_cloud",
                    "commissioned": True,
                    "ok": True,
                    "error": None,
                    "online": True,
                    "stale": False,
                    "primary_zone_id": 0,
                    "primary_temp": 38.0,
                    "primary_target": 37.0,
                    "secondary_zone_id": None,
                    "secondary_temp": None,
                    "secondary_target": None,
                    "supercool": False,
                    "superfrost": False,
                    "partymode": False,
                    "nightmode": True,
                    "door_alarm": False,
                    "temp_alarm": False,
                    "alarms": {"door": False, "temp": False},
                    "last_write_state": "idle",
                },
                "pantry_freezer": {
                    "id": "pantry_freezer",
                    "provider": "liebherr_cloud",
                    "commissioned": True,
                    "ok": True,
                    "error": None,
                    "online": True,
                    "stale": True,
                    "primary_zone_id": 0,
                    "primary_temp": -1.0,
                    "primary_target": 0.0,
                    "secondary_zone_id": None,
                    "secondary_temp": None,
                    "secondary_target": None,
                    "superfrost": True,
                    "door_alarm": True,
                    "temp_alarm": False,
                    "alarms": {"door": True, "temp": False},
                    "last_write_state": "idle",
                },
                "cellar_wine": {
                    "id": "cellar_wine",
                    "provider": "liebherr_cloud",
                    "commissioned": True,
                    "ok": True,
                    "error": None,
                    "online": True,
                    "stale": False,
                    "primary_zone_id": 1,
                    "primary_temp": 12.0,
                    "primary_target": 12.0,
                    "secondary_zone_id": 2,
                    "secondary_temp": 16.0,
                    "secondary_target": 16.0,
                    "supercool": None,
                    "superfrost": None,
                    "partymode": False,
                    "nightmode": False,
                    "door_alarm": False,
                    "temp_alarm": False,
                    "alarms": {"door": False, "temp": False},
                    "last_write_state": "idle",
                },
            },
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
                state["gets"].append(self.path)
                for ident, payload in state["devices"].items():
                    if self.path == f"/liebherr/devices/{ident}":
                        code = 404 if payload.get("commissioned") is False else state["device_status"]
                        self._send(code, payload)
                        return
                self._send(404, {"error": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                state["posts"].append((self.path, payload))
                code = state["next_cmd_status"]
                # Enforce oh_appliances.daemon.command_liebherr_device allowed_fields!
                allowed = {"action", "zone_id", "target", "value", "mode"}
                if not set(payload) <= allowed:
                    self._send(400, {"ok": False, "error": f"unknown fields: {sorted(set(payload) - allowed)}"})
                    return
                for ident, dev in state["devices"].items():
                    if self.path == f"/liebherr/devices/{ident}/command":
                        if code == 200:
                            action = payload.get("action")
                            if action in ("supercool", "superfrost", "partymode", "nightmode"):
                                dev[action] = payload["value"]
                            elif action == "temperature":
                                if payload.get("zone_id") == dev.get("secondary_zone_id"):
                                    dev["secondary_target"] = payload["target"]
                                else:
                                    dev["primary_target"] = payload["target"]
                            dev["last_write_state"] = "acknowledged"
                            self._send(200, dev)
                        else:
                            dev["last_write_state"] = "indeterminate"
                            self._send(code, {**dev, "ok": False, "error": "transport_timeout", "indeterminate": True})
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
        fridge, freezer, wine = devices[0], devices[1], devices[2]
        files = liebherr_cloud.files(devices, house)
        java_io = _io.SOURCE.read_text(encoding="utf-8")

        fridge_path = liebherr_cloud.rule_path(fridge)
        freezer_path = liebherr_cloud.rule_path(freezer)
        wine_path = liebherr_cloud.rule_path(wine)
        aimed_fridge = liebherr_cloud.aim(files, fridge, f"127.0.0.1:{port}")[fridge_path]
        aimed_freezer = liebherr_cloud.aim(files, freezer, f"127.0.0.1:{port}")[freezer_path]
        aimed_wine = liebherr_cloud.aim(files, wine, f"127.0.0.1:{port}")[wine_path]
        self.assertIn(java_io, aimed_fridge)
        fridge_node = aimed_fridge.replace(java_io, "", 1)
        freezer_node = aimed_freezer.replace(java_io, "", 1)
        wine_node = aimed_wine.replace(java_io, "", 1)
        readonly_fridge_node = oh_render.silenced(fridge_path, fridge_node)

        js_harness_prefix = r"""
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
"""

        main_script = js_harness_prefix + r"""
// 1. Fresh controlled single-zone fridge: populated fields set, null secondary posts UNDEF,
//    omitted has_error defaults to OFF on healthy daemon payload (never UNDEF).
const fridge = runRule(process.argv[2]);
fridge.rules.liebherr_cloud_kitchen_fridge_poll.execute();
assert.equal(fridge.states.kitchen_fridge_primary_temp, "38");
assert.equal(fridge.states.kitchen_fridge_primary_target, "37");
assert.equal(fridge.states.kitchen_fridge_secondary_temp, "UNDEF");
assert.equal(fridge.states.kitchen_fridge_secondary_target, "UNDEF");
assert.equal(fridge.states.kitchen_fridge_supercool, "OFF");
assert.equal(fridge.states.kitchen_fridge_superfrost, "OFF");
assert.equal(fridge.states.kitchen_fridge_partymode, "OFF");
assert.equal(fridge.states.kitchen_fridge_nightmode, "ON");
assert.equal(fridge.states.kitchen_fridge_door_alarm, "OFF");
assert.equal(fridge.states.kitchen_fridge_temp_alarm, "OFF");
assert.equal(fridge.states.kitchen_fridge_online, "ON");
assert.equal(fridge.states.kitchen_fridge_has_error, "OFF");
assert.equal(fridge.states.kitchen_fridge_stale, "OFF");
assert.equal(fridge.states.kitchen_fridge_write_state, "idle");
assert.equal(fridge.states.kitchen_fridge_appliance_status, "ok");

// 2. Commands on controlled fridge using daemon action/zone_id/target/value contract
fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_supercool", receivedCommand: "ON" });
assert.equal(fridge.states.kitchen_fridge_supercool, "ON");
assert.equal(fridge.states.kitchen_fridge_write_state, "acknowledged");

fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_partymode", receivedCommand: "ON" });
assert.equal(fridge.states.kitchen_fridge_partymode, "ON");

fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_primary_target", receivedCommand: "36" });
assert.equal(fridge.states.kitchen_fridge_primary_target, "36");

// Secondary target on single-zone fridge refuses unsent/not_ready (never clobbers primary!)
fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_secondary_target", receivedCommand: "-2" });

// Invalid commands dropped locally without POST
fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_supercool", receivedCommand: "MAYBE" });
fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_primary_target", receivedCommand: "cold" });
const fridgeTally = JSON.parse(fridge.states.kitchen_fridge_liebherr_cloud_commands);
assert.equal(fridgeTally.outcomes.applied.count, 3);
assert.equal(fridgeTally.outcomes.unsent.count, 1);
assert.equal(fridgeTally.outcomes.dropped.count, 2);

// 3. Dual-zone wine cooler routes secondary_target to zone_id 2!
const wine = runRule(process.argv[5]);
wine.rules.liebherr_cloud_cellar_wine_poll.execute();
assert.equal(wine.states.cellar_wine_primary_temp, "12");
assert.equal(wine.states.cellar_wine_secondary_temp, "16");
assert.equal(wine.states.cellar_wine_supercool, "UNDEF");
wine.rules.liebherr_cloud_cellar_wine_command.execute({ itemName: "cellar_wine_secondary_target", receivedCommand: "15" });
assert.equal(wine.states.cellar_wine_secondary_target, "15");

// 4. Stale observe-only freezer: telemetry posts UNDEF, stale=ON, status=stale, commands withheld
const freezer = runRule(process.argv[3]);
freezer.rules.liebherr_cloud_pantry_freezer_poll.execute();
assert.equal(freezer.states.pantry_freezer_primary_temp, "UNDEF");
assert.equal(freezer.states.pantry_freezer_primary_target, "UNDEF");
assert.equal(freezer.states.pantry_freezer_superfrost, "UNDEF");
assert.equal(freezer.states.pantry_freezer_door_alarm, "UNDEF");
assert.equal(freezer.states.pantry_freezer_stale, "ON");
assert.equal(freezer.states.pantry_freezer_appliance_status, "stale");

freezer.rules.liebherr_cloud_pantry_freezer_command.execute({ itemName: "pantry_freezer_superfrost", receivedCommand: "ON" });
const freezerTally = JSON.parse(freezer.states.pantry_freezer_liebherr_cloud_commands);
assert.equal(freezerTally.outcomes.dropped.count, 1);

// 5. Read-only rule (SEND = false) polls cleanly and withholds writes
const ro = runRule(process.argv[4]);
ro.rules.liebherr_cloud_kitchen_fridge_poll.execute();
assert.equal(ro.states.kitchen_fridge_primary_target, "36");
ro.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_nightmode", receivedCommand: "OFF" });
assert.equal(JSON.parse(ro.states.kitchen_fridge_liebherr_cloud_commands).outcomes.dropped.count, 1);

process.stdout.write(JSON.stringify({ ok: true }));
"""

        node = shutil.which("node")
        assert node is not None
        run = subprocess.run(
            [node, "-e", main_script, sys.executable, fridge_node, freezer_node, readonly_fridge_node, wine_node],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout)
        self.assertEqual(json.loads(run.stdout), {"ok": True})
        self.assertEqual(
            state["gets"],
            [
                "/liebherr/devices/kitchen_fridge",
                "/liebherr/devices/cellar_wine",
                "/liebherr/devices/pantry_freezer",
                "/liebherr/devices/kitchen_fridge",
            ],
        )
        self.assertEqual(
            state["posts"],
            [
                ("/liebherr/devices/kitchen_fridge/command", {"action": "supercool", "value": True}),
                ("/liebherr/devices/kitchen_fridge/command", {"action": "partymode", "value": True}),
                ("/liebherr/devices/kitchen_fridge/command", {"action": "temperature", "target": 36, "zone_id": 0}),
                ("/liebherr/devices/cellar_wine/command", {"action": "temperature", "target": 15, "zone_id": 2}),
            ],
        )

        # 6. Indeterminate write (HTTP 502): never retried, write_state=indeterminate, outcome=unknown
        state["posts"].clear()
        state["next_cmd_status"] = 502
        indet_script = js_harness_prefix + r"""
const fridge = runRule(process.argv[2]);
fridge.rules.liebherr_cloud_kitchen_fridge_poll.execute();
fridge.rules.liebherr_cloud_kitchen_fridge_command.execute({ itemName: "kitchen_fridge_superfrost", receivedCommand: "ON" });
assert.equal(fridge.states.kitchen_fridge_write_state, "indeterminate");
const tally = JSON.parse(fridge.states.kitchen_fridge_liebherr_cloud_commands);
assert.equal(tally.outcomes.unknown.count, 1);
assert.ok(fridge.logs.some((l) => l.includes("outcome=unknown code=no_answer")));
process.stdout.write(JSON.stringify({ ok: true }));
"""
        run2 = subprocess.run([node, "-e", indet_script, sys.executable, fridge_node], capture_output=True, text=True, timeout=30)
        self.assertEqual(run2.returncode, 0, run2.stderr or run2.stdout)
        self.assertEqual(len(state["posts"]), 1)

        # 7. Uncommissioned device (daemon returns 404 + commissioned: false) -> status=uncommissioned, problem=auth
        state["devices"]["kitchen_fridge"]["commissioned"] = False
        state["devices"]["kitchen_fridge"]["ok"] = False
        state["devices"]["kitchen_fridge"]["error"] = "not_commissioned"
        state["devices"]["kitchen_fridge"]["stale"] = True
        uncomm_script = js_harness_prefix + r"""
const fridge = runRule(process.argv[2]);
fridge.rules.liebherr_cloud_kitchen_fridge_poll.execute();
assert.equal(fridge.states.kitchen_fridge_primary_temp, "UNDEF");
assert.equal(fridge.states.kitchen_fridge_appliance_status, "uncommissioned");
assert.equal(fridge.states.kitchen_fridge_problem, "auth");
process.stdout.write(JSON.stringify({ ok: true }));
"""
        run3 = subprocess.run([node, "-e", uncomm_script, sys.executable, fridge_node], capture_output=True, text=True, timeout=30)
        self.assertEqual(run3.returncode, 0, run3.stderr or run3.stdout)

        # 8. Helper failure (HTTP 500) clears all telemetry & health items to UNDEF and sets status=unavailable
        state["devices"]["kitchen_fridge"]["commissioned"] = True
        state["device_status"] = 500
        err_script = js_harness_prefix + r"""
const fridge = runRule(process.argv[2]);
fridge.rules.liebherr_cloud_kitchen_fridge_poll.execute();
assert.equal(fridge.states.kitchen_fridge_primary_temp, "UNDEF");
assert.equal(fridge.states.kitchen_fridge_online, "UNDEF");
assert.equal(fridge.states.kitchen_fridge_appliance_status, "unavailable");
assert.equal(fridge.states.kitchen_fridge_problem, "protocol");
process.stdout.write(JSON.stringify({ ok: true }));
"""
        run4 = subprocess.run([node, "-e", err_script, sys.executable, fridge_node], capture_output=True, text=True, timeout=30)
        self.assertEqual(run4.returncode, 0, run4.stderr or run4.stdout)


class AppliancesMetricsModule(unittest.TestCase):
    def test_constants_has_appliances_and_scrape_job(self):
        self.assertEqual(appliances.JOB, "thermite_appliances")
        self.assertEqual(appliances.METRICS_PATH, "/metrics")
        self.assertEqual(appliances.SCRAPE_INTERVAL, "30s")
        self.assertEqual(appliances.LOOPBACK, "127.0.0.1")
        self.assertEqual(appliances.DASHBOARD_UID, "thermite-appliances")
        self.assertEqual(appliances.DASHBOARD_TITLE, "Appliances")
        self.assertEqual(appliances.RECORDING_GROUP, "thermite-appliances-recording")
        self.assertEqual(appliances.RULE_GROUP, "thermite-appliances")

        self.assertFalse(appliances.has_appliances(None))
        self.assertFalse(appliances.has_appliances({"version": 2, "rooms": {}, "devices": []}))
        self.assertIsNone(appliances.scrape_job({"version": 2, "rooms": {}, "devices": []}))

        # Exporter map with thermite-appliances.service
        self.assertTrue(appliances.has_appliances({"helpers": [oh_units.APPLIANCES]}))
        expected_job = {
            "job_name": "thermite_appliances",
            "metrics_path": "/metrics",
            "scrape_interval": "30s",
            "static_configs": [{"targets": [f"127.0.0.1:{oh_ports.APPLIANCES_PORT}"]}],
        }
        self.assertEqual(appliances.scrape_job({"helpers": [oh_units.APPLIANCES]}), expected_job)

        # House & raw house dict using liebherr_cloud via generic helper_services / appliance hook
        data = _fictional_house_data()
        house = House.unchecked(data)
        with _with_liebherr_registered():
            self.assertTrue(appliances.has_appliances(house))
            self.assertTrue(appliances.has_appliances(data))
            self.assertEqual(appliances.scrape_job(house), expected_job)

    def test_recording_rules_alert_rules_and_catalog_invariants(self):
        rec = appliances.recording_rules()
        self.assertEqual(
            [r["record"] for r in rec],
            [
                "thermite:appliances_online_ratio",
                "thermite:appliances_temp_deviation_degrees",
                "thermite:appliances_zone_temp_min_24h",
                "thermite:appliances_zone_temp_max_24h",
                "thermite:appliances_warm_excursion_ratio_24h",
                "thermite:appliances_door_alarm_ratio_24h",
                "thermite:appliances_temp_alarm_ratio_24h",
            ],
        )
        for rule in rec:
            self.assertIn('job="thermite_appliances"', rule["expr"])

        group = appliances.alert_rules()
        self.assertEqual(group["name"], "thermite-appliances")
        expected_alerts = {
            "ThermiteApplianceTempAlarm": ("critical", "2m", 'thermite_appliances_alarm_active{job="thermite_appliances",alarm="temp"}'),
            "ThermiteApplianceDoorAlarm": ("critical", "2m", 'thermite_appliances_alarm_active{job="thermite_appliances",alarm="door"}'),
            "ThermiteApplianceUnsafeTemp": ("critical", "30m", "thermite_appliances_zone_temp_degrees"),
            "ThermiteApplianceAuthFailed": ("critical", "2m", "thermite_appliances_auth_circuit_open"),
            "ThermiteApplianceWarmExcursion": ("warning", "45m", "thermite_appliances_zone_temp_degrees"),
            "ThermiteApplianceOffline": ("warning", "5m", "thermite_appliances_device_online"),
            "ThermiteApplianceStale": ("warning", "15m", "thermite_appliances_device_stale"),
            "ThermiteApplianceIndeterminateWrite": ("warning", "0m", "thermite_appliances_write_outcomes_total"),
        }
        self.assertEqual([r["alert"] for r in group["rules"]], list(expected_alerts))
        self.assertEqual(set(appliances.ALERT_CATALOG), set(expected_alerts))
        self.assertEqual(set(appliances.ALERT_ABOUT), set(expected_alerts))
        self.assertEqual(
            appliances.ALERT_CRITICAL,
            frozenset({
                "ThermiteApplianceTempAlarm",
                "ThermiteApplianceDoorAlarm",
                "ThermiteApplianceUnsafeTemp",
                "ThermiteApplianceAuthFailed",
            }),
        )

        for rule in group["rules"]:
            name = rule["alert"]
            sev, dur, metric = expected_alerts[name]
            with self.subTest(alert=name):
                self.assertEqual(rule["labels"]["severity"], sev)
                self.assertEqual(rule["for"], dur)
                self.assertIn(metric, rule["expr"])
                self.assertIn('job="thermite_appliances"', rule["expr"])
                title, detail = appliances.ALERT_CATALOG[name]
                self.assertEqual(rule["annotations"]["summary"], title)
                self.assertEqual(rule["annotations"]["description"], detail)
                self.assertLessEqual(len(detail), 500)
                self.assertTrue(all(32 <= ord(ch) < 127 for ch in title + detail))
                label, allowed, fallback = appliances.ALERT_ABOUT[name]
                self.assertIsInstance(label, str)
                self.assertTrue(allowed is None or isinstance(allowed, frozenset))
                self.assertTrue(fallback is None or isinstance(fallback, str))

        groups = appliances.rule_groups()
        self.assertEqual([g["name"] for g in groups], [appliances.RECORDING_GROUP, appliances.RULE_GROUP])

    def test_dashboard_schema_variables_and_builder_invariants(self):
        # Default house=None call succeeds
        empty_board = appliances.dashboard()
        self.assertEqual(empty_board["uid"], "thermite-appliances")
        self.assertEqual(empty_board["title"], "Appliances")

        # Exporter-map shape works too
        exporter_board = appliances.dashboard({
            "devices": {
                "kitchen_fridge": {"room": "kitchen", "kind": "refrigerator", "label": "Kitchen Refrigerator"},
                "kitchen_tv": {"room": "kitchen", "kind": "tv", "label": "Kitchen TV"},
            },
        })
        exp_vars = {v["name"]: v for v in exporter_board["templating"]["list"]}
        self.assertEqual({opt["value"] for opt in exp_vars["device"]["options"]}, {"$__all", "kitchen_fridge"})

        # Full House shape via generic `appliance` hook
        house = House.unchecked(_fictional_house_data())
        with _with_liebherr_registered():
            board = appliances.dashboard(house)

        self.assertEqual(board["uid"], "thermite-appliances")
        self.assertEqual(board["title"], "Appliances")
        self.assertEqual(board["schemaVersion"], builders.SCHEMA_VERSION)
        self.assertEqual(board["tags"], [builders.TAG])

        variables = {v["name"]: v for v in board["templating"]["list"]}
        self.assertEqual(set(variables), {"device"})
        device_vals = {opt["value"] for opt in variables["device"]["options"]}
        self.assertEqual(device_vals, {"$__all", "kitchen_fridge", "pantry_freezer", "cellar_wine"})

        rows = [p for p in _panels(board) if p["type"] == "row"]
        self.assertEqual(len(rows), 4)

        valid_kinds = {"text", "stat", "table", "state-timeline", "timeseries", "piechart", "bargauge", "heatmap"}
        allowed_colours = set(builders.SEMANTIC) | {"transparent"}
        drawn = [p for p in _panels(board) if p["type"] != "row"]
        self.assertGreaterEqual(len(drawn), 10)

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

        all_exprs = "\n".join(t["expr"] for p in drawn for t in p.get("targets", []))
        for expected_metric in (
            "thermite_appliances_helper_up",
            "thermite_appliances_device_online",
            "thermite_appliances_device_last_update_timestamp_seconds",
            "thermite_appliances_zone_temp_degrees",
            "thermite_appliances_zone_target_degrees",
            "thermite_appliances_mode_active",
            "thermite_appliances_mode_state",
            "thermite_appliances_alarm_active",
            "thermite_appliances_auth_circuit_open",
            "thermite_appliances_rate_limit_backoff_seconds",
            "thermite_appliances_write_outcomes_total",
            "thermite_appliances_cloud_requests_total",
            "thermite_appliances_cloud_request_duration_seconds_sum",
            "thermite_appliances_cloud_request_duration_seconds_count",
            "thermite:appliances_temp_deviation_degrees",
            "thermite:appliances_zone_temp_min_24h",
            "thermite:appliances_zone_temp_max_24h",
            "thermite:appliances_warm_excursion_ratio_24h",
            "thermite:appliances_door_alarm_ratio_24h",
            "thermite:appliances_temp_alarm_ratio_24h",
            "$device",
        ):
            self.assertIn(expected_metric, all_exprs, expected_metric)

        # House health board includes an Appliances quick-link tile only when enabled.
        from oh_metrics import dashboards as oh_dashboards
        house_off = oh_dashboards.house({"rooms": {}, "devices": {}, "items": {}}, [])
        house_on = oh_dashboards.house({"rooms": {}, "devices": {}, "items": {}}, [], appliances_enabled=True, appliances_count=2)
        self.assertNotIn("thermite-appliances", json.dumps(house_off))
        self.assertIn("thermite-appliances", json.dumps(house_on))
        self.assertIn("of 2", json.dumps(house_on))

        # Every thermite_appliances_* metric queried across recording rules, alerts, and dashboard
        # must be an actual exported metric family in oh_appliances.daemon.METRIC_FAMILIES.
        try:
            from oh_appliances import daemon as appliances_daemon
        except ImportError:
            appliances_daemon = None
        if appliances_daemon is not None and hasattr(appliances_daemon, "METRIC_FAMILIES"):
            all_queries = (
                [r["expr"] for r in appliances.recording_rules()]
                + [r["expr"] for r in appliances.alert_rules()["rules"]]
                + [t["expr"] for p in drawn for t in p.get("targets", [])]
            )
            referenced = set(re.findall(r"\bthermite_appliances_[a-z0-9_]+\b", "\n".join(all_queries)))
            self.assertTrue(referenced)
            self.assertLessEqual(referenced, set(appliances_daemon.METRIC_FAMILIES))
            self.assertEqual(set(appliances._WRITE_OUTCOME_NAMES), set(appliances_daemon.WRITE_OUTCOMES))

    def test_appliances_metrics_obeys_hook_and_builder_ast_rules(self):
        source = Path(appliances.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, str(appliances.__file__))
        known_integrations = {m.__name__.rpartition(".")[2] for m in integrations.REGISTRY} | {"liebherr_cloud"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                callee = node.func
                if (isinstance(callee, ast.Name) and callee.id == "Panel") or (
                    isinstance(callee, ast.Attribute) and callee.attr == "Panel"
                ):
                    self.fail("oh_metrics.appliances must never construct Panel directly")
                if isinstance(callee, ast.Name) and callee.id in ("hasattr", "getattr") and len(node.args) >= 2:
                    arg = node.args[1]
                    if isinstance(arg, ast.Constant) and arg.value in _hooks.HOOKS:
                        self.fail(f"oh_metrics.appliances must not call {callee.id}(..., {arg.value!r})")
            if isinstance(node, ast.Attribute) and node.attr == "_json":
                self.fail("oh_metrics.appliances must never access Panel._json")
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "oh_integrations":
                parts = (node.module or "").split(".")
                names = parts[1:2] if len(parts) > 1 else [alias.name for alias in node.names]
                self.assertEqual(set(names) & known_integrations, set())
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("oh_integrations."):
                        self.assertNotIn(alias.name.split(".")[1], known_integrations)


if __name__ == "__main__":
    unittest.main()
