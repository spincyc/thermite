"""Tests for the yoke_ywp integration and network USB endpoint routing."""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

from oh_conf import House  # noqa: E402
from oh_features import remote_diagnostics, remote_topology, routing  # noqa: E402
from oh_features.routing import hops  # noqa: E402
from oh_integrations import _commands, _io, yoke_ywp  # noqa: E402
import oh_metrics  # noqa: E402
import oh_render  # noqa: E402
from oh_room_policy import plan as policy_plan  # noqa: E402


def _house(*, multi_room: bool = False, with_usb_matrix: bool = False) -> dict:
    """Fictional house with Yoke USB endpoints and HDMI routing."""
    rooms = {
        "rack": {"label": "Rack", "tag": "Room"},
        "lounge": {"label": "Lounge", "tag": "Room"},
    }
    devices: list[dict] = [
        {"id": "hdmi_matrix", "room": "rack", "kind": "hdmi_matrix", "make": "BZBGEAR", "model": "BK-808",
         "ip": "192.0.2.20", "controls": {"control": ["bk808_http"]}},
        {"id": "workstation", "room": "rack", "kind": "computer", "name": "Workstation",
         "ip": "192.0.2.30", "controls": {"observe": ["network_ping"]}},
        {"id": "streamer", "room": "rack", "kind": "streamer", "make": "Apple", "model": "AppleTV14,1",
         "ip": "192.0.2.31", "controls": {"observe": ["network_ping"]}},
        {"id": "workstation_usb", "room": "rack", "kind": "usb_endpoint", "name": "Workstation USB",
         "ip": "192.0.2.40",
         "controls": {"observe": ["yoke_ywp"], "control": ["yoke_ywp"]},
         "config": {"yoke_ywp": {"node_id": "workstation-usb", "role": "consumer"}}},
        {"id": "lounge_usb", "room": "lounge", "kind": "usb_endpoint", "name": "Lounge USB",
         "ip": "192.0.2.41",
         "controls": {"observe": ["yoke_ywp"]},
         "config": {"yoke_ywp": {"node_id": "lounge-usb", "role": "producer"}}},
    ]
    sources: dict[str, dict] = {
        "workstation": {"label": "Workstation", "hdmi_input": 1, "usb_endpoint": "workstation_usb"},
        "streamer": {"label": "Streamer", "hdmi_input": 2},
    }
    routed_rooms: dict[str, dict] = {
        "lounge": {"hdmi_output": 1, "usb_endpoint": "lounge_usb", "sources": ["workstation", "streamer"]},
    }
    if with_usb_matrix:
        devices.append(
            {"id": "usb_matrix", "room": "rack", "kind": "usb_matrix", "model": "UKM-404",
             "ip": "192.0.2.21", "controls": {"control": ["ukm404_http"]}}
        )
        sources["workstation"]["usb_host"] = {"usb_matrix": 1}
        routed_rooms["lounge"]["usb"] = {"usb_matrix": [2]}
    if multi_room:
        rooms["studio"] = {"label": "Studio", "tag": "Room"}
        devices.append(
            {"id": "studio_usb", "room": "studio", "kind": "usb_endpoint", "name": "Studio USB",
             "ip": "192.0.2.42",
             "controls": {"observe": ["yoke_ywp"]},
             "config": {"yoke_ywp": {"node_id": "studio-usb", "role": "producer"}}}
        )
        routed_rooms["studio"] = {
            "hdmi_output": 2, "usb_endpoint": "studio_usb", "sources": ["workstation", "streamer"],
        }
    routing_section: dict = {
        "hdmi_matrix": "hdmi_matrix",
        "hdmi_off_input": 8,
        "sources": sources,
        "rooms": routed_rooms,
    }
    if with_usb_matrix:
        routing_section["usb_off_host"] = 4
    return {
        "version": 2,
        "rooms": rooms,
        "devices": devices,
        "yoke": {"interface": "192.0.2.1"},
        "routing": routing_section,
    }


class Validation(unittest.TestCase):
    def test_valid_house_and_resolved_producers(self):
        data = _house(multi_room=True)
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        consumer = house.by_id["workstation_usb"]
        self.assertEqual(consumer["config"]["yoke_ywp"]["producers"], ["lounge-usb", "studio-usb"])
        self.assertEqual(
            yoke_ywp.fields(consumer)["workstation_usb_producer"]["values"],
            ["none", "lounge-usb", "studio-usb"],
        )

    def test_device_and_house_validation_rejects_bad_yoke_configs(self):
        # Producer listed under controls.control
        bad = _house()
        bad["devices"][4]["controls"]["control"] = ["yoke_ywp"]
        self.assertTrue(any("observe-only" in p for p in oh_render.validate(bad)))

        # Wrong device kind
        bad = _house()
        bad["devices"][3]["kind"] = "tv"
        self.assertTrue(any("usb_endpoint" in p for p in oh_render.validate(bad)))

        # Invalid node_id
        bad = _house()
        bad["devices"][3]["config"]["yoke_ywp"]["node_id"] = "Bad_ID"
        self.assertTrue(any("node_id" in p for p in oh_render.validate(bad)))

        # Duplicate node_id across devices
        bad = _house()
        bad["devices"][4]["config"]["yoke_ywp"]["node_id"] = "workstation-usb"
        self.assertTrue(any("already used" in p for p in oh_render.validate(bad)))

        # House yoke settings validation
        for patch, needle in (
            ({"group": "192.0.2.50"}, "multicast"),
            ({"port": 70000}, "1..65535"),
            ({"interface": "239.121.111.107"}, "non-multicast"),
            ({"psk_file": "../etc/shadow"}, "plain filename"),
            ({"open_mode": True, "psk_file": "yoke-psk"}, "contradictory"),
        ):
            with self.subTest(patch=patch):
                bad = _house()
                bad["yoke"] = patch
                self.assertTrue(any(needle in p for p in oh_render.validate(bad)))

    def test_routing_usb_endpoint_validation(self):
        # Source pointing at producer instead of controlled consumer
        bad = _house()
        bad["routing"]["sources"]["workstation"]["usb_endpoint"] = "lounge_usb"
        self.assertTrue(any("consumer" in p for p in oh_render.validate(bad)))

        # Source pointing at observe-only consumer
        bad = _house()
        bad["devices"][3]["controls"] = {"observe": ["yoke_ywp"]}
        self.assertTrue(any("consumer" in p for p in oh_render.validate(bad)))

        # Room pointing at consumer instead of producer
        bad = _house()
        bad["routing"]["rooms"]["lounge"]["usb_endpoint"] = "workstation_usb"
        self.assertTrue(any("producer" in p for p in oh_render.validate(bad)))

        # Duplicate producer across two rooms
        bad = _house(multi_room=True)
        bad["routing"]["rooms"]["studio"]["usb_endpoint"] = "lounge_usb"
        self.assertTrue(any("already used by lounge" in p for p in oh_render.validate(bad)))

        # Media kind mismatch (hdmi producer vs usb consumer)
        bad = _house()
        bad["devices"][4]["config"]["yoke_ywp"]["kind"] = "hdmi"
        self.assertTrue(any("does not match" in p for p in oh_render.validate(bad)))

        # Explicit consumer producers excludes room's producer
        bad = _house(multi_room=True)
        bad["devices"][3]["config"]["yoke_ywp"]["producers"] = ["studio-usb"]
        self.assertTrue(any("allowed producers" in p for p in oh_render.validate(bad)))

    def test_routing_multi_lane_usb_endpoints_validation(self):
        # Cannot specify both usb_endpoint and usb_endpoints on source or room
        bad = _house()
        bad["routing"]["sources"]["workstation"]["usb_endpoints"] = ["workstation_usb"]
        self.assertTrue(any("cannot specify both" in p for p in oh_render.validate(bad)))

        bad = _house()
        bad["routing"]["rooms"]["lounge"]["usb_endpoints"] = ["lounge_usb"]
        self.assertTrue(any("cannot specify both" in p for p in oh_render.validate(bad)))

        # Empty usb_endpoints list rejected
        bad = _house()
        del bad["routing"]["sources"]["workstation"]["usb_endpoint"]
        bad["routing"]["sources"]["workstation"]["usb_endpoints"] = []
        self.assertTrue(any("must list one or more" in p for p in oh_render.validate(bad)))

        # Duplicate consumer within same source's usb_endpoints rejected
        bad = _house()
        del bad["routing"]["sources"]["workstation"]["usb_endpoint"]
        bad["routing"]["sources"]["workstation"]["usb_endpoints"] = ["workstation_usb", "workstation_usb"]
        self.assertTrue(any("already used by workstation" in p for p in oh_render.validate(bad)))

        # Multi-box room (2 producers) with 1-lane source is rejected (mismatched lane count)
        bad = _house()
        bad["devices"].append({
            "id": "lounge_usb_1", "room": "lounge", "kind": "usb_endpoint", "name": "Lounge USB 1",
            "ip": "192.0.2.45",
            "controls": {"observe": ["yoke_ywp"]},
            "config": {"yoke_ywp": {"node_id": "lounge-usb-1", "role": "producer"}},
        })
        del bad["routing"]["rooms"]["lounge"]["usb_endpoint"]
        bad["routing"]["rooms"]["lounge"]["usb_endpoints"] = ["lounge_usb", "lounge_usb_1"]
        self.assertTrue(any("match endpoint counts" in p for p in oh_render.validate(bad)))


class RenderAndRouting(unittest.TestCase):
    def test_items_scripts_and_routing_executor_wiring(self):
        house = House(_house())
        files = oh_render.render(house)
        yoke_doc = yaml.safe_load(files["yaml/yoke.yaml"])
        items = yoke_doc["items"]
        self.assertIn("workstation_usb_state", items)
        self.assertIn("workstation_usb_detail", items)
        self.assertIn("workstation_usb_ywp_signal", items)
        self.assertIn("workstation_usb_producer", items)
        self.assertIn("workstation_usb_problem", items)
        self.assertIn("workstation_usb_yoke_ywp_commands", items)
        # Producer is observe-only: no _producer control Item
        self.assertIn("lounge_usb_state", items)
        self.assertNotIn("lounge_usb_producer", items)

        consumer_js = files["automation/js/yoke_ywp_workstation_usb.js"]
        producer_js = files["automation/js/yoke_ywp_lounge_usb.js"]
        self.assertIn("const ROUTING_EXECUTOR = {", consumer_js)
        self.assertNotIn("const ROUTING_EXECUTOR = {", producer_js)
        self.assertNotIn("const thermiteIO = ", consumer_js)
        self.assertIn("const thermiteDevice = ", consumer_js)

        # Read-only copy silences SEND on both scripts
        ro = oh_render.read_only(files)
        self.assertIn("const SEND = false;", ro["automation/js/yoke_ywp_workstation_usb.js"])
        self.assertIn("const SEND = false;", ro["automation/js/yoke_ywp_lounge_usb.js"])

    def test_hops_lifecycle_policy_and_multi_room_non_conflict(self):
        house = House(_house(multi_room=True, with_usb_matrix=True))
        lounge_ws = hops.compile_room_path(house, "lounge", "workstation")
        lounge_st = hops.compile_room_path(house, "lounge", "streamer")
        lounge_off = hops.compile_room_path(house, "lounge", hops.OFF)
        studio_ws = hops.compile_room_path(house, "studio", "workstation")
        studio_off = hops.compile_room_path(house, "studio", hops.OFF)

        self.assertIn(["workstation_usb_producer", "lounge-usb"], lounge_ws.command_steps())
        self.assertIn(["workstation_usb_producer", "studio-usb"], studio_ws.command_steps())
        self.assertIn(["usb_matrix_device2_host", 1], lounge_ws.command_steps())
        self.assertEqual(lounge_ws.active_requirements()["workstation_usb_producer"], "lounge-usb")
        self.assertIn(("workstation_usb_producer", "lounge-usb", "workstation_usb"), lounge_ws.policy_verified_steps())

        # Inactive choices do NOT command unpair directly (lifecycle handles conditional release)
        self.assertNotIn("workstation_usb_producer", [item for item, _ in lounge_st.command_steps()])
        self.assertNotIn("workstation_usb_producer", [item for item, _ in lounge_off.command_steps()])
        self.assertNotIn("workstation_usb_producer", studio_off.active_requirements())
        self.assertEqual(hops.device_rooms(house.data, "workstation_usb"), ["lounge", "studio"])
        self.assertEqual(hops.device_rooms(house.data, "lounge_usb"), ["lounge"])

        # Lifecycle descriptor marks consumer exclusive with release="none" and source use
        contract = routing.table(house)
        lc = contract["lifecycle"]
        res = lc["resources"]["workstation_usb_producer"]
        self.assertTrue(res["exclusive"])
        self.assertEqual(res["release"], "none")
        self.assertEqual(res["uses"], {"lounge-usb": ["workstation"], "studio-usb": ["workstation"]})
        self.assertEqual(
            lc["endpoints"]["lounge"]["choices"]["workstation"]["requirements"]["workstation_usb_producer"],
            "lounge-usb",
        )
        self.assertEqual(
            lc["endpoints"]["studio"]["choices"]["workstation"]["requirements"]["workstation_usb_producer"],
            "studio-usb",
        )

        # Room policy: locking lounge on workstation conflicts with studio choosing workstation,
        # but NEVER falsely conflicts with studio turning off or choosing streamer!
        plan_lounge_ws = policy_plan.expected_plan(house, "lounge", "workstation", table=contract)
        plan_studio_ws = policy_plan.expected_plan(house, "studio", "workstation", table=contract)
        plan_studio_off = policy_plan.expected_plan(house, "studio", "off", table=contract)
        plan_studio_st = policy_plan.expected_plan(house, "studio", "streamer", table=contract)
        self.assertEqual(policy_plan.conflicts(plan_studio_ws, [plan_lounge_ws]), ["lounge"])
        self.assertEqual(policy_plan.conflicts(plan_studio_ws, [plan_lounge_ws], boundary=True), ["lounge"])
        self.assertEqual(policy_plan.conflicts(plan_studio_off, [plan_lounge_ws], boundary=True), [])
        self.assertEqual(policy_plan.conflicts(plan_studio_st, [plan_lounge_ws], boundary=True), [])

        # Diagnostics & topology carry usbEndpoints without disturbing usb matrix entries
        conf = oh_render.build(house)
        diag = remote_diagnostics.manifest(house, conf)
        topo = remote_topology.manifest(house, conf)
        ws_diag = diag["rooms"]["lounge"]["sources"]["workstation"]
        self.assertEqual(ws_diag["usbEndpoints"], [{
            "consumer": "workstation_usb",
            "consumerLabel": "Workstation USB",
            "producer": "lounge_usb",
            "producerLabel": "Lounge USB",
            "target": "lounge-usb",
        }])
        self.assertEqual(ws_diag["usb"][0]["device"], "usb_matrix")
        self.assertNotIn("usbEndpoints", diag["rooms"]["lounge"]["sources"]["streamer"])
        self.assertEqual(topo["routes"]["lounge"]["workstation"]["usbEndpoints"], ws_diag["usbEndpoints"])
        self.assertIn("workstation_usb", diag["devices"])
        self.assertIn("lounge_usb", diag["devices"])

        # Metrics: both endpoints are observed with monitored reads
        self.assertEqual(oh_metrics.unobserved(house, conf), [])

    @unittest.skipUnless(shutil.which("node"), "node is required for lifecycle planner verification")
    def test_lifecycle_js_pairs_releases_and_blocks_exclusive_conflict(self):
        house = House(_house(multi_room=True))
        descriptor = copy.deepcopy(routing.table(house)["lifecycle"])
        script = r"""
const assert = require('assert');
const fs = require('fs');
const { createCoordinator } = require(process.argv[1]);
const descriptor = JSON.parse(fs.readFileSync(0, 'utf8'));
let t = 1000, saved = null;
const pending = [];
const state = {
  hdmi_matrix_output1_input: '8',
  hdmi_matrix_output2_input: '8',
  workstation_usb_producer: 'none',
};
const planner = createCoordinator(descriptor, {
  instanceId: 'test',
  now: () => t,
  store: { load: () => saved, save: (v) => { saved = JSON.parse(JSON.stringify(v)); } },
  log: { warn() {}, error() {} },
  setTimer: () => 1,
  clearTimer: () => {},
  changed: () => {},
  onStatus: () => {},
  dispatch: (op, report) => pending.push({ op, report }),
  probe: (op, report) => pending.push({ op, report }),
});
function drain() {
  for (let i = 0; i < 200 && pending.length; i += 1) {
    const { op, report } = pending.shift();
    if (!op.isCurrent()) { report({ type: 'terminal', token: op.token, admitted: false }); continue; }
    report({ type: 'admitted', token: op.token });
    if (op.kind === 'probe') {
      report({ type: 'sample', token: op.token, value: state[op.resource], fresh: true, retired: true });
    } else {
      state[op.resource] = op.value;
      report({ type: 'terminal', token: op.token });
    }
  }
  assert.equal(pending.length, 0, 'planner failed to quiesce');
}

// 1. Lounge selects workstation -> pairs workstation_usb_producer to lounge-usb
planner.request('lounge', 'workstation');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'lounge-usb');

// 2. Studio turning off while lounge owns workstation does NOT unpair it
planner.request('studio', 'off');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'lounge-usb');

// 3. Studio trying to claim workstation while lounge holds it is rejected (exclusive conflict)
assert.throws(() => planner.request('studio', 'workstation'), /lifecycle resource conflict: workstation_usb_producer/);

// 4. Lounge switching to streamer automatically releases workstation_usb_producer to 'none'
planner.request('lounge', 'streamer');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'none');

// 5. Now studio can claim workstation -> pairs to studio-usb, and studio off unpairs back to 'none'
planner.request('studio', 'workstation');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'studio-usb');
planner.request('studio', 'off');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'none');
process.stdout.write('ok\n');
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script, str(AREA / "lib/oh_features/routing/lifecycle.js")],
            input=json.dumps(descriptor),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_multi_lane_sharded_room_and_multi_box_routing(self):
        # 2-lane workstation (usb_endpoints) paired to single sharded room producer (lounge_usb)
        # and to a 2-box room (studio_usb_0, studio_usb_1).
        data = _house(multi_room=True)
        data["devices"].extend([
            {
                "id": "workstation_usb_1", "room": "rack", "kind": "usb_endpoint", "name": "Workstation USB Lane 1",
                "ip": "192.0.2.43",
                "controls": {"observe": ["yoke_ywp"], "control": ["yoke_ywp"]},
                "config": {"yoke_ywp": {"node_id": "workstation-usb-1", "role": "consumer"}},
            },
            {
                "id": "studio_usb_1", "room": "studio", "kind": "usb_endpoint", "name": "Studio USB Lane 1",
                "ip": "192.0.2.44",
                "controls": {"observe": ["yoke_ywp"]},
                "config": {"yoke_ywp": {"node_id": "studio-usb-1", "role": "producer"}},
            },
        ])
        del data["routing"]["sources"]["workstation"]["usb_endpoint"]
        data["routing"]["sources"]["workstation"]["usb_endpoints"] = ["workstation_usb", "workstation_usb_1"]
        del data["routing"]["rooms"]["studio"]["usb_endpoint"]
        data["routing"]["rooms"]["studio"]["usb_endpoints"] = ["studio_usb", "studio_usb_1"]

        self.assertEqual(oh_render.validate(data), [])
        house = House(data)

        # Sharded room (lounge): both PC consumer lanes fan into lounge-usb
        lounge_ws = hops.compile_room_path(house, "lounge", "workstation")
        self.assertIn(["workstation_usb_producer", "lounge-usb"], lounge_ws.command_steps())
        self.assertIn(["workstation_usb_1_producer", "lounge-usb"], lounge_ws.command_steps())
        self.assertEqual(lounge_ws.active_requirements()["workstation_usb_producer"], "lounge-usb")
        self.assertEqual(lounge_ws.active_requirements()["workstation_usb_1_producer"], "lounge-usb")

        # Multi-box room (studio): 1:1 lane mapping
        studio_ws = hops.compile_room_path(house, "studio", "workstation")
        self.assertIn(["workstation_usb_producer", "studio-usb"], studio_ws.command_steps())
        self.assertIn(["workstation_usb_1_producer", "studio-usb-1"], studio_ws.command_steps())
        self.assertEqual(studio_ws.active_requirements()["workstation_usb_producer"], "studio-usb")
        self.assertEqual(studio_ws.active_requirements()["workstation_usb_1_producer"], "studio-usb-1")

        self.assertEqual(hops.device_rooms(house.data, "workstation_usb_1"), ["lounge", "studio"])
        self.assertEqual(hops.device_rooms(house.data, "studio_usb_1"), ["studio"])

        # Diagnostics & topology list both lanes
        conf = oh_render.build(house)
        diag = remote_diagnostics.manifest(house, conf)
        lounge_eps = diag["rooms"]["lounge"]["sources"]["workstation"]["usbEndpoints"]
        self.assertEqual([(e["consumer"], e["producer"], e["target"]) for e in lounge_eps], [
            ("workstation_usb", "lounge_usb", "lounge-usb"),
            ("workstation_usb_1", "lounge_usb", "lounge-usb"),
        ])
        studio_eps = diag["rooms"]["studio"]["sources"]["workstation"]["usbEndpoints"]
        self.assertEqual([(e["consumer"], e["producer"], e["target"]) for e in studio_eps], [
            ("workstation_usb", "studio_usb", "studio-usb"),
            ("workstation_usb_1", "studio_usb_1", "studio-usb-1"),
        ])

        # Lifecycle descriptor marks both lane consumers exclusive and releases both
        contract = routing.table(house)
        lc = contract["lifecycle"]
        self.assertTrue(lc["resources"]["workstation_usb_producer"]["exclusive"])
        self.assertTrue(lc["resources"]["workstation_usb_1_producer"]["exclusive"])
        self.assertEqual(lc["resources"]["workstation_usb_1_producer"]["release"], "none")
        self.assertEqual(
            lc["resources"]["workstation_usb_1_producer"]["uses"],
            {"lounge-usb": ["workstation"], "studio-usb-1": ["workstation"]},
        )

        if shutil.which("node"):
            script = r"""
const assert = require('assert');
const fs = require('fs');
const { createCoordinator } = require(process.argv[1]);
const descriptor = JSON.parse(fs.readFileSync(0, 'utf8'));
let t = 1000, saved = null;
const pending = [];
const state = {
  hdmi_matrix_output1_input: '8',
  hdmi_matrix_output2_input: '8',
  workstation_usb_producer: 'none',
  workstation_usb_1_producer: 'none',
};
const planner = createCoordinator(descriptor, {
  instanceId: 'test',
  now: () => t,
  store: { load: () => saved, save: (v) => { saved = JSON.parse(JSON.stringify(v)); } },
  log: { warn() {}, error() {} },
  setTimer: () => 1,
  clearTimer: () => {},
  changed: () => {},
  onStatus: () => {},
  dispatch: (op, report) => pending.push({ op, report }),
  probe: (op, report) => pending.push({ op, report }),
});
function drain() {
  for (let i = 0; i < 200 && pending.length; i += 1) {
    const { op, report } = pending.shift();
    if (!op.isCurrent()) { report({ type: 'terminal', token: op.token, admitted: false }); continue; }
    report({ type: 'admitted', token: op.token });
    if (op.kind === 'probe') {
      report({ type: 'sample', token: op.token, value: state[op.resource], fresh: true, retired: true });
    } else {
      state[op.resource] = op.value;
      report({ type: 'terminal', token: op.token });
    }
  }
  assert.equal(pending.length, 0, 'planner failed to quiesce');
}

planner.request('lounge', 'workstation');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'lounge-usb');
assert.equal(state.workstation_usb_1_producer, 'lounge-usb');

assert.throws(() => planner.request('studio', 'workstation'), /lifecycle resource conflict:/);

planner.request('lounge', 'off');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'none');
assert.equal(state.workstation_usb_1_producer, 'none');

planner.request('studio', 'workstation');
planner.flush();
drain();
assert.equal(state.workstation_usb_producer, 'studio-usb');
assert.equal(state.workstation_usb_1_producer, 'studio-usb-1');
process.stdout.write('ok\n');
"""
            result = subprocess.run(
                [shutil.which("node"), "-e", script, str(AREA / "lib/oh_features/routing/lifecycle.js")],
                input=json.dumps(copy.deepcopy(lc)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip(), "ok")


@unittest.skipUnless(shutil.which("node"), "node is required for the production yoke_ywp script")
class YokeYwpScript(unittest.TestCase):
    def test_wire_codec_polling_intents_and_routing_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / "shared.json"
            vocabulary = {
                "problems": list(_commands.CODES),
                "drops": list(_commands.DROPS),
                "outcomes": list(_commands.OUTCOMES),
                "clear": _commands.CLEAR,
            }
            shared.write_text(
                json.dumps({"yoke_ywp": _io.device("yoke_ywp"), "vocabulary": vocabulary}),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    shutil.which("node"),
                    str(AREA / "tests/yoke_ywp_harness.js"),
                    str(AREA / "lib/oh_integrations/yoke_ywp/yoke_ywp.js"),
                    str(shared),
                ],
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["passed"], 6)


if __name__ == "__main__":
    unittest.main()
