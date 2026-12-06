"""Single hop-graph room model (Stage 3a): compiler, schema extensions,
cross-consumer consistency, partial readback, sleep_sources ordering,
per-field lifecycle adoption, per-room holdMs, and 0-HDMI-matrix houses."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

from oh_conf import House  # noqa: E402
import oh_render  # noqa: E402
from oh_features import reboots, remote_diagnostics, remote_model, remote_topology, routing  # noqa: E402
from oh_features.routing import hops, lifecycle, lifecycle_io  # noqa: E402
from oh_room_policy import expected_plan  # noqa: E402
from oh_testing import routing as routing_check  # noqa: E402

CINEMA = "example_cinema"
DUAL = "example_dual"
LOUNGE = "example_lounge"
FAST = "example_fast"
SCALED = "example_scaled"

COMPUTER = "example_computer"
DISC = "example_disc"
LOCAL_UP = "example_up_local"
LOCAL_DOWN = "example_down_local"
LOCAL_DISP = "example_disp_local"
LOCAL_BAR = "example_bar_local"
SLEEPER = "example_sleeper"


def device(ident: str, room: str, kind: str, octet: int, **extra) -> dict:
    return {
        "id": ident,
        "room": room,
        "kind": kind,
        "name": ident.replace("_", " ").title(),
        "ip": f"192.0.2.{octet}",
        **extra,
    }


TV_SPEC = {"make": "Sony", "model": "Example TV", "controls": {"observe": ["sony_rest"], "control": ["sony_ip_control"]}}
BAR_SPEC = {
    "make": "Marantz", "model": "Example Soundbar",
    "config": {"denonmarantz_http": {"inputs": ["BD", "MPLAY"]}},
    "controls": {"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]},
}


def full_house(change=None) -> dict:
    """Synthetic multi-room house exercising every Stage 3a hop type:
    - primary HDMI matrix + split audio + scaler + EDID
    - cascaded HDMI switches (upstream downstream-matrix + downstream switch)
    - receiver + soundbar + single display + dual displays
    - USB matrix + dedicated sleep_sources + on/off actions + zone sync
    """
    data = {
        "version": 2,
        "rooms": {
            CINEMA: {"label": "Example Cinema", "tag": "Room"},
            DUAL: {"label": "Example Dual", "tag": "Room"},
            LOUNGE: {"label": "Example Lounge", "tag": "Room"},
            FAST: {"label": "Example Fast", "tag": "Room"},
            SCALED: {"label": "Example Scaled", "tag": "Room"},
        },
        "devices": [
            device("example_matrix", CINEMA, "hdmi_matrix", 20, make="BZBGEAR", model="BK-808",
                   config={"bk808_http": {"scaler": "bypass"}},
                   controls={"control": ["bk808_http"]}),
            device("example_usb", CINEMA, "usb_matrix", 21, model="UKM-404",
                   controls={"control": ["ukm404_http"]}),
            device("example_avpro", DUAL, "hdmi_matrix", 22, make="AVPro Edge", model="AC-MX-44X",
                   controls={"control": ["avpro_telnet"]}),
            device("example_vrroom", DUAL, "hdmi_switch", 23, make="HDFury", model="VRROOM",
                   controls={"control": ["vrroom_telnet"]}),
            device("example_avr", CINEMA, "avr", 24, make="Marantz", model="CINEMA 30",
                   config={"denonmarantz_http": {"zones": 2}},
                   controls={"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}),
            device("example_bar", CINEMA, "soundbar", 25, **copy.deepcopy(BAR_SPEC)),
            device("example_screen", CINEMA, "tv", 26, **copy.deepcopy(TV_SPEC)),
            device("example_tv_left", DUAL, "tv", 27, **copy.deepcopy(TV_SPEC)),
            device("example_tv_right", DUAL, "tv", 28, **copy.deepcopy(TV_SPEC)),
            device("example_lounge_tv", LOUNGE, "tv", 29, **copy.deepcopy(TV_SPEC)),
            device("example_fast_tv", FAST, "tv", 30, **copy.deepcopy(TV_SPEC)),
            device("example_scaled_tv", SCALED, "tv", 39, **copy.deepcopy(TV_SPEC)),
            device("example_scaled_avr", SCALED, "avr", 44, make="Marantz", model="CINEMA 30",
                   controls={"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}),
            device("example_curtain", CINEMA, "curtain", 31),
            device(COMPUTER, CINEMA, "computer", 32, model="Computer"),
            device(DISC, CINEMA, "disc_player", 33, make="Sony", model="Example Disc"),
            device(LOCAL_UP, DUAL, "streamer", 34, model="Upstream Streamer"),
            device(LOCAL_DOWN, DUAL, "game_console", 35, model="Downstream Console"),
            device(LOCAL_DISP, DUAL, "streamer", 36, model="Display Streamer"),
            device(LOCAL_BAR, CINEMA, "streamer", 37, model="Bar Streamer"),
            device(SLEEPER, CINEMA, "streamer", 38, make="Apple", model="Example Streamer",
                   controls={"control": ["pyatv_http"]}),
        ],
        "routing": {
            "hdmi_matrix": "example_matrix",
            "hdmi_off_input": 8,
            "usb_off_host": 4,
            "edid": {"idle": "4k60-444-hdr-2ch"},
            "sources": {
                COMPUTER: {"label": "Computer", "hdmi_input": 1, "usb_host": 1},
                DISC: {"label": "Disc", "hdmi_input": 2},
                LOCAL_UP: {"label": "Upstream Box"},
                LOCAL_DOWN: {"label": "Downstream Box"},
                LOCAL_DISP: {"label": "Left TV Box"},
                LOCAL_BAR: {"label": "Bar Box"},
                SLEEPER: {"label": "Sleeper", "hdmi_input": 3},
            },
            "rooms": {
                CINEMA: {
                    "hdmi_output": 1,
                    "usb": {"example_usb": [1]},
                    "sources": [COMPUTER, DISC, SLEEPER, LOCAL_BAR],
                    "sleep_sources": [SLEEPER],
                    "receiver": {"device": "example_avr", "input": "BD"},
                    "soundbar": {"device": "example_bar", "input": "BD", "sources": {LOCAL_BAR: "MPLAY"}},
                    "display": {"device": "example_screen", "input": "hdmi1"},
                    "on_actions": {"example_curtain": "close"},
                    "off_actions": {"example_curtain": "open"},
                },
                DUAL: {
                    "hdmi_output": 3,
                    "hdmi_switches": [
                        {"device": "example_avpro", "output": 4, "matrix_input": 1, "inputs": {LOCAL_UP: 2}},
                        {"device": "example_vrroom", "matrix_input": 0, "inputs": {LOCAL_DOWN: 1}},
                    ],
                    "usb": {"example_usb": [2]},
                    "sources": [COMPUTER, LOCAL_UP, LOCAL_DOWN, LOCAL_DISP],
                    "displays": [
                        {"device": "example_tv_left", "input": "hdmi1", "sources": {LOCAL_DISP: "hdmi2"}},
                        {"device": "example_tv_right", "input": "hdmi1"},
                    ],
                },
                LOUNGE: {
                    "hdmi_output": 4,
                    "sources": [COMPUTER, DISC],
                    "receiver": {"device": "example_avr", "zone": 2, "input": "AUX2", "sync_with": CINEMA},
                    "display": {"device": "example_lounge_tv", "input": "hdmi2"},
                },
                FAST: {
                    "hdmi_output": 5,
                    "sources": [COMPUTER],
                    "display": {"device": "example_fast_tv", "input": "hdmi1"},
                },
                SCALED: {
                    "hdmi_output": 6,
                    "hdmi_audio_output": 7,
                    "hdmi_audio_scaler": {DISC: "to-1080p"},
                    "sources": [COMPUTER, DISC],
                    "receiver": {"device": "example_scaled_avr", "input": "BD"},
                    "display": {"device": "example_scaled_tv", "input": "hdmi1"},
                },
            },
        },
    }
    if change is not None:
        change(data)
    return data


def zero_matrix_house() -> dict:
    """Valid house with NO primary hdmi_matrix (only local switch & display sources)."""
    return {
        "version": 2,
        "rooms": {
            FAST: {"label": "Example Fast", "tag": "Room"},
        },
        "devices": [
            device("example_vrroom", FAST, "hdmi_switch", 40, make="HDFury", model="VRROOM",
                   controls={"control": ["vrroom_telnet"]}),
            device("example_fast_tv", FAST, "tv", 41, **copy.deepcopy(TV_SPEC)),
            device(LOCAL_DOWN, FAST, "game_console", 42, model="Console"),
            device(LOCAL_DISP, FAST, "streamer", 43, model="Streamer"),
        ],
        "routing": {
            "sources": {
                LOCAL_DOWN: {"label": "Console"},
                LOCAL_DISP: {"label": "Streamer"},
            },
            "rooms": {
                FAST: {
                    "hdmi_switch": {"device": "example_vrroom", "inputs": {LOCAL_DOWN: 1}},
                    "sources": [LOCAL_DOWN, LOCAL_DISP],
                    "display": {"device": "example_fast_tv", "input": "hdmi1", "sources": {LOCAL_DISP: "hdmi2"}},
                },
            },
        },
    }


def run_routing_js_shown(table: dict, room_id: str, states: dict[str, str]) -> str:
    """Evaluate production routing.js `shown(TABLE.rooms[room_id])` under node."""
    script = r"""
const fs = require('fs'), vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const source = fs.readFileSync(input.sourcePath, 'utf8');
const items = new Map();
for (const [k, v] of Object.entries(input.states)) {
  items.set(k, { state: String(v), sendCommand() {}, postUpdate(nv) { this.state = String(nv); } });
}
const getItem = (name, nullable) => items.get(name) || (nullable ? null : { state: 'NULL', sendCommand() {}, postUpdate() {} });
const modules = {
  openhab: {
    items: { getItem },
    rules: { JSRule() {} },
    triggers: { ItemCommandTrigger: () => ({}), ItemStateChangeTrigger: () => ({}), ItemStateUpdateTrigger: () => ({}) },
  },
  '@runtime': { lifecycleTracker: { addDisposeHook() {} } },
};
const ctx = vm.createContext({
  require: (n) => modules[n] || (() => { throw new Error('unexpected ' + n); })(),
  console: { info() {}, warn() {}, error() {} },
  setTimeout: () => 0, clearTimeout() {}, Date, JSON, Map, Set, Object, String, Number, Error, Math,
});
const tableNoLc = Object.assign({}, input.table, { lifecycle: null });
vm.runInContext(source.replace('const TABLE = null;', 'const TABLE = ' + JSON.stringify(tableNoLc) + ';'), ctx);
process.stdout.write(JSON.stringify({ shown: ctx.shown(tableNoLc.rooms[input.room]) }));
"""
    proc = subprocess.run(
        [shutil.which("node"), "-e", script],
        input=json.dumps({"sourcePath": str(routing.SOURCE), "table": table, "room": room_id, "states": states}),
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(proc.stdout)["shown"]


class TestSingleHopGraphAndConsumers(unittest.TestCase):
    def test_full_house_validates_and_renders_cleanly(self):
        data = full_house()
        self.assertEqual(oh_render.validate(data), [])
        rendered = oh_render.render(House(data))
        self.assertIn(routing.RULE, rendered)
        # Source item stateDescription offers partial=Partially on, while commandDescription does not.
        source_meta = routing.source_item(House(data), CINEMA)["metadata"]
        state_opts = source_meta["stateDescription"]["config"]["options"]
        cmd_opts = source_meta["commandDescription"]["config"]["options"]
        self.assertIn("partial=Partially on", state_opts)
        self.assertNotIn("partial", cmd_opts)

    def test_hop_graph_types_and_relations(self):
        house = House(full_house())
        graph = hops.compile_house(house)
        # Scaled room on DISC: 2 matrix hops (video + split audio w/ scaler).
        scaled_disc = graph.path(SCALED, DISC)
        self.assertEqual(len(scaled_disc.matrix_hops()), 2)
        audio_hop = next(h for h in scaled_disc.matrix_hops() if h.role == "audio")
        self.assertEqual(audio_hop.scaler_item, "example_matrix_output7_scaler")
        self.assertEqual(audio_hop.scaler_value, 2)  # to-1080p

        # Cinema on DISC: 1 matrix hop, 3 stages (receiver, soundbar, display),
        # 1 USB hop, 1 action hop, EDID relation.
        cinema_disc = graph.path(CINEMA, DISC)
        self.assertEqual(len(cinema_disc.matrix_hops()), 1)
        self.assertEqual([s.role for s in cinema_disc.stage_hops()], ["receiver", "soundbar", "display"])
        self.assertTrue(all(s.active for s in cinema_disc.stage_hops()))
        self.assertIsNotNone(cinema_disc.edid)
        self.assertEqual(cinema_disc.action_hops()[0].value, "close")

        # Cinema on LOCAL_BAR: soundbar + display active, receiver bypassed, matrix parked.
        cinema_bar = graph.path(CINEMA, LOCAL_BAR)
        self.assertTrue(cinema_bar.is_local)
        self.assertEqual(cinema_bar.local_origin, "soundbar")
        self.assertFalse(cinema_bar.matrix_hops()[0].active)
        self.assertEqual([(s.role, s.active) for s in cinema_bar.stage_hops()],
                         [("receiver", False), ("soundbar", True), ("display", True)])

        # Dual room on LOCAL_UP: upstream switch active (input 2), downstream switch feeds matrix_input (0), matrix parked.
        dual_up = graph.path(DUAL, LOCAL_UP)
        self.assertTrue(dual_up.is_local)
        self.assertEqual(dual_up.local_origin, "switch:0")
        self.assertFalse(dual_up.matrix_hops()[0].active)
        sw_up, sw_down = dual_up.switch_hops()
        self.assertEqual((sw_up.device, sw_up.active, sw_up.input_value), ("example_avpro", True, 2))
        self.assertEqual((sw_down.device, sw_down.active, sw_down.input_value), ("example_vrroom", True, 0))
        self.assertEqual([(s.role, s.device, s.active) for s in dual_up.stage_hops()],
                         [("display", "example_tv_left", True), ("display", "example_tv_right", True)])

        # Dual room on LOCAL_DOWN: downstream switch active (1), upstream switch parked (1), matrix parked.
        dual_down = graph.path(DUAL, LOCAL_DOWN)
        sw_up, sw_down = dual_down.switch_hops()
        self.assertEqual((sw_up.active, sw_up.input_value), (False, 1))
        self.assertEqual((sw_down.active, sw_down.input_value), (True, 1))

        # Dual room on LOCAL_DISP: only example_tv_left is active; example_tv_right is bypassed.
        dual_disp = graph.path(DUAL, LOCAL_DISP)
        self.assertEqual([(s.device, s.active, s.input_value) for s in dual_disp.stage_hops()],
                         [("example_tv_left", True, "hdmi2"), ("example_tv_right", False, None)])

        # Lounge on COMPUTER: synced relation with Cinema.
        lounge_comp = graph.path(LOUNGE, COMPUTER)
        self.assertIsNotNone(lounge_comp.sync)
        assert lounge_comp.sync is not None
        self.assertEqual((lounge_comp.sync.leader, lounge_comp.sync.leader_hdmi_device, lounge_comp.sync.leader_input_value),
                         (CINEMA, "example_matrix", "BD"))

    def test_all_six_consumers_derive_consistently_from_hops(self):
        data = full_house()
        house = House(data)
        table = routing.table(house)

        # 1. routing.table
        self.assertEqual(table["partial"], "partial")
        self.assertIn("lifecycle", table)
        dual_tbl = table["rooms"][DUAL]
        self.assertEqual([sw["item"] for sw in dual_tbl["switches"]],
                         ["example_vrroom_input", "example_avpro_output4_input"])
        self.assertEqual([st["role"] for st in table["rooms"][CINEMA]["stages"]],
                         ["display", "soundbar", "receiver"])
        self.assertEqual([st["role"] for st in dual_tbl["stages"]], ["display", "display"])

        # 2. lifecycle descriptor
        desc = table["lifecycle"]
        self.assertIn("example_bar_main_power", desc["resources"])
        self.assertIn("example_bar_main_input", desc["resources"])
        self.assertIn("example_tv_left_power", desc["resources"])
        self.assertIn("example_tv_right_power", desc["resources"])
        self.assertIn("example_avpro_output4_input", desc["resources"])
        self.assertIn("example_vrroom_input", desc["resources"])
        # Active requirements for LOCAL_DISP only activate left TV, never right TV.
        self.assertEqual(lifecycle.active_requirements(house, DUAL, LOCAL_DISP),
                         {"example_tv_left_power": "ON", "example_tv_left_input": "hdmi2"})
        left_reqs = desc["endpoints"][DUAL]["choices"][LOCAL_DISP]["requirements"]
        self.assertIn("example_tv_left_power", left_reqs)
        self.assertNotIn("example_tv_right_power", left_reqs)

        # 3. room policy expected_plan
        plan_bar = expected_plan(house, CINEMA, LOCAL_BAR)
        verified_items = {f.item for f in plan_bar.fields}
        self.assertIn("example_bar_main_power", verified_items)
        self.assertIn("example_bar_main_input", verified_items)
        self.assertIn("example_screen_power", verified_items)
        self.assertNotIn("example_avr_main_power", verified_items)
        plan_dual_up = expected_plan(house, DUAL, LOCAL_UP)
        dual_items = {f.item: f.value for f in plan_dual_up.fields}
        self.assertEqual(dual_items["example_avpro_output4_input"], "2")
        self.assertEqual(dual_items["example_vrroom_input"], "0")
        self.assertEqual(dual_items["example_tv_left_power"], "ON")
        self.assertEqual(dual_items["example_tv_right_power"], "ON")

        # 4. remote_diagnostics & remote_topology
        conf = oh_render.build(house)
        diag = remote_diagnostics.manifest(house, conf)
        cinema_diag = diag["rooms"][CINEMA]["sources"][COMPUTER]
        self.assertEqual([n["device"] for n in cinema_diag["nodes"]],
                         ["example_computer", "example_matrix", "example_avr", "example_bar", "example_screen"])
        dual_diag = diag["rooms"][DUAL]["sources"][COMPUTER]
        self.assertEqual([n["device"] for n in dual_diag["nodes"]],
                         ["example_computer", "example_matrix", "example_avpro", "example_vrroom", "example_tv_left"])
        self.assertEqual([[n["device"] for n in branch] for branch in dual_diag["displayBranches"]],
                         [["example_computer", "example_matrix", "example_avpro", "example_vrroom", "example_tv_right"]])
        # Topology emits parallel edges from example_vrroom -> both displays, NEVER left -> right!
        topo = remote_topology.manifest(house, conf)
        route = topo["routes"][DUAL][COMPUTER]
        edge_pairs = {(e["from"], e["to"]) for e in topo["edges"]}
        self.assertIn(("example_vrroom", "example_tv_left"), edge_pairs)
        self.assertIn(("example_vrroom", "example_tv_right"), edge_pairs)
        self.assertNotIn(("example_tv_left", "example_tv_right"), edge_pairs)
        self.assertEqual([n["device"] for n in route["displayBranches"][0]][-1], "example_tv_right")

        # 5. reboots.rooms_off covers primary matrix, BOTH cascaded switches, USB matrix, soundbar, dual displays!
        def off_items(dev_id: str, spec: dict) -> list[str]:
            return [r["item"] for r in reboots.rooms_off(data, {"id": dev_id}, spec)]
        self.assertEqual(off_items("example_avpro", {"rooms": True}), [routing.item_name(DUAL)])
        self.assertEqual(off_items("example_vrroom", {"rooms": True}), [routing.item_name(DUAL)])
        self.assertEqual(off_items("example_matrix", {"rooms": True}),
                         [routing.item_name(r) for r in (CINEMA, DUAL, LOUNGE, FAST, SCALED)])
        self.assertEqual(off_items("example_usb", {}), [routing.item_name(r) for r in (CINEMA, DUAL)])
        self.assertEqual(off_items("example_bar", {"rooms": True}), [routing.item_name(CINEMA)])
        self.assertEqual(off_items("example_tv_right", {"rooms": True}), [routing.item_name(DUAL)])

        # 6. oh_testing.routing.Check derives modules, ports, scalers, inputs from hops (no vrroom_telnet import!).
        self.assertFalse(hasattr(routing_check, "vrroom_telnet"))
        with mock.patch.object(routing_check.sim, "serve", return_value=None):
            check = routing_check.Check(house, log=lambda *_: None)
        self.assertIn("example_avpro", check.switches)
        self.assertIn("example_vrroom", check.switches)
        self.assertEqual(check.ports["example_avpro_output4_input"], ("example_avpro", 4))
        self.assertEqual(check.ports["example_vrroom_input"], ("example_vrroom", 0))
        self.assertIn("example_bar_main_input", check.inputs)
        self.assertIn("example_tv_left_input", check.inputs)
        self.assertIn("example_tv_right_input", check.inputs)
        self.assertEqual(check.scalers, {"example_matrix_output7_scaler": ("example_matrix", 7)})

    def test_remote_model_recognizes_soundbar_for_volume(self):
        # A room with soundbar + display (no AVR) selects the soundbar as its volume target.
        def bar_only(d):
            d["routing"]["rooms"][CINEMA].pop("receiver")
            d["routing"]["rooms"][LOUNGE]["receiver"].pop("sync_with")
        house = House(full_house(bar_only))
        model = remote_model.build(house)
        cinema_row = next(r for r in model["rooms"] if r["id"] == CINEMA)
        self.assertEqual(cinema_row["audio"], "example_bar")


class TestSchemaValidation(unittest.TestCase):
    def test_mutual_exclusion_for_display_and_displays(self):
        def add_both(d):
            d["routing"]["rooms"][DUAL]["display"] = {"device": "example_tv_left", "input": "hdmi1"}
        problems = routing.validate(full_house(add_both))
        self.assertTrue(any("cannot specify both display and displays" in p for p in problems), problems)

    def test_mutual_exclusion_for_hdmi_switch_and_hdmi_switches(self):
        def add_both(d):
            d["routing"]["rooms"][DUAL]["hdmi_switch"] = {"device": "example_vrroom", "matrix_input": 0}
        problems = routing.validate(full_house(add_both))
        self.assertTrue(any("cannot specify both hdmi_switch and hdmi_switches" in p for p in problems), problems)

    def test_empty_displays_and_empty_hdmi_switches_rejected(self):
        def make_empty(d):
            d["routing"]["rooms"][DUAL]["displays"] = []
            d["routing"]["rooms"][DUAL]["hdmi_switches"] = []
        problems = routing.validate(full_house(make_empty))
        self.assertTrue(any("displays: must list one or more displays" in p for p in problems), problems)
        self.assertTrue(any("hdmi_switches: must list one or more HDMI switches" in p for p in problems), problems)

    def test_downstream_cascaded_switch_must_declare_matrix_input(self):
        def drop_link(d):
            d["routing"]["rooms"][DUAL]["hdmi_switches"][1].pop("matrix_input")
        problems = routing.validate(full_house(drop_link))
        self.assertTrue(any("hdmi_switches[1].matrix_input" in p for p in problems), problems)

    def test_duplicate_display_in_displays_rejected(self):
        def dup_disp(d):
            d["routing"]["rooms"][DUAL]["displays"][1] = {"device": "example_tv_left", "input": "hdmi1"}
        problems = routing.validate(full_house(dup_disp))
        self.assertTrue(any("already used" in p for p in problems), problems)

    def test_soundbar_stage_validation(self):
        def bad_bar(d):
            d["routing"]["rooms"][CINEMA]["soundbar"]["input"] = "bogus_input"
        problems = routing.validate(full_house(bad_bar))
        self.assertTrue(any("soundbar.input" in p for p in problems), problems)


class TestZeroHdmiMatrixHouse(unittest.TestCase):
    def test_zero_matrix_house_works_across_all_consumers_and_routing_check(self):
        data = zero_matrix_house()
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        graph = hops.compile_house(house)
        self.assertEqual(graph.path(FAST, LOCAL_DOWN).matrix_hops(), ())
        self.assertEqual(len(graph.path(FAST, LOCAL_DOWN).switch_hops()), 1)
        table = routing.table(house)
        self.assertIsNone(table["edid"])
        self.assertIsNone(table["rooms"][FAST]["hdmi"])
        self.assertIn("lifecycle", table)
        # oh_testing.routing.Check works with zero HDMI matrix!
        with mock.patch.object(routing_check.sim, "serve", return_value=None):
            check = routing_check.Check(house, log=lambda *_: None)
        self.assertIsNone(check.hdmi_matrix)
        check.seed()
        self.assertEqual(check.edid_problems(), {})
        check.sims["example_vrroom"].set(0, 1)
        states = {"example_fast_tv_power": "ON", "example_fast_tv_input": "hdmi1"}
        self.assertEqual(check.readback_choice(FAST, states=states), LOCAL_DOWN)
        self.assertEqual(check.readback_choice(FAST, silent=frozenset({"example_vrroom"}), states=states), "UNDEF")
        self.assertEqual(check.readback_choice(FAST, states={"example_fast_tv_power": "OFF", "example_fast_tv_input": "hdmi1"}), "off")


class TestPerFieldLifecycleAndPerRoomHoldMs(unittest.TestCase):
    def test_per_room_hold_ms_separates_fast_tv_from_slow_avr(self):
        house = House(full_house())
        # Sony TV READ_BACK=10 -> max(15, 10+2)*1000 = 15000 ms
        # Denon/Marantz AVR READ_BACK=18 -> max(15, 18+2)*1000 = 20000 ms
        self.assertEqual(routing.room_hold_ms(house, FAST), 15000)
        self.assertEqual(routing.room_hold_ms(house, DUAL), 15000)
        self.assertEqual(routing.room_hold_ms(house, CINEMA), 20000)
        self.assertEqual(routing.room_hold_ms(house, LOUNGE), 20000)
        self.assertEqual(routing.hold_ms(house), 20000)
        table = routing.table(house)
        self.assertEqual(table["holdMs"], 20000)
        self.assertEqual(table["rooms"][FAST]["holdMs"], 15000)
        self.assertEqual(table["rooms"][CINEMA]["holdMs"], 20000)

    def test_per_field_lifecycle_adoption_without_house_flags(self):
        # Remove usb_unused & idle: standby — lifecycle still compiles for capable fields!
        data = full_house()
        house = House(data)
        self.assertTrue(routing.lifecycle_enabled(house))
        table = routing.table(house)
        self.assertIn("lifecycle", table)
        # Mixed capability: drop control from TV while keeping matrix capable -> lifecycle manages
        # matrix outputs while leaving passive/uncontrolled display outside resources.
        def passive_fast(d):
            for dev in d["devices"]:
                if dev["id"] == "example_fast_tv":
                    dev.pop("controls", None)
            d["routing"]["sources"] = {COMPUTER: d["routing"]["sources"][COMPUTER]}
            d["routing"]["rooms"] = {
                FAST: {
                    "hdmi_output": 5,
                    "sources": [COMPUTER],
                    "display": {"device": "example_fast_tv", "passive": True},
                },
            }
            d["routing"].pop("edid", None)
        mixed_house = House(full_house(passive_fast))
        mixed_table = routing.table(mixed_house)
        self.assertIn("lifecycle", mixed_table)
        self.assertIn("example_matrix_output5_input", mixed_table["lifecycle"]["resources"])
        self.assertNotIn("example_fast_tv_power", mixed_table["lifecycle"]["resources"])
        # Zero capable fields (when capabilities() returns empty) -> no lifecycle descriptor.
        with mock.patch.object(lifecycle_io, "capabilities", return_value={}):
            plain_table = routing.table(mixed_house)
            self.assertNotIn("lifecycle", plain_table)
            self.assertFalse(routing.lifecycle_enabled(mixed_house))


class TestSleepSourcesOrdering(unittest.TestCase):
    def test_sleep_sources_ordered_strictly_before_stage_power_off(self):
        house = House(full_house())
        off_path = hops.compile_room_path(house, CINEMA, routing.OFF)
        after = off_path.after_steps()
        self.assertEqual(off_path.sleep_items(), ["example_sleeper_power"])
        self.assertEqual(routing.after(house, CINEMA, routing.OFF), after)
        items = [step[0] for step in after]
        self.assertEqual(items[0], "example_sleeper_power")
        self.assertLess(items.index("example_sleeper_power"), items.index("example_screen_power"))
        self.assertLess(items.index("example_sleeper_power"), items.index("example_bar_main_power"))
        self.assertLess(items.index("example_sleeper_power"), items.index("example_avr_main_power"))
        self.assertLess(items.index("example_avr_main_power"), items.index("example_curtain_action"))
        table = routing.table(house)
        self.assertEqual(table["rooms"][CINEMA]["sleep"], ["example_sleeper_power"])
        self.assertEqual(table["rooms"][CINEMA]["after"][routing.OFF], after)


class TestPartialReadbackCrossEngineParity(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is required to verify routing.js parity")
    def test_hops_python_and_routing_js_agree_on_every_state(self):
        house = House(full_house())
        table = routing.table(house)
        cases = [
            # Cinema: 3 stages (screen, bar, avr) + matrix output 1
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_bar_main_power": "ON", "example_bar_main_input": "BD",
                "example_avr_main_power": "ON", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "1",
            }, COMPUTER),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_bar_main_power": "OFF", "example_bar_main_input": "BD",
                "example_avr_main_power": "ON", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "1",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "OFF", "example_screen_input": "hdmi1",
                "example_bar_main_power": "OFF", "example_bar_main_input": "BD",
                "example_avr_main_power": "OFF", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "8",
            }, "off"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_bar_main_power": "ON", "example_bar_main_input": "MPLAY",
                "example_avr_main_power": "OFF", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "8",
            }, LOCAL_BAR),
            # Scaled room: split video (output 6) + audio (output 7)
            (SCALED, {
                "example_scaled_tv_power": "ON", "example_scaled_tv_input": "hdmi1",
                "example_scaled_avr_main_power": "ON", "example_scaled_avr_main_input": "BD",
                "example_matrix_output6_input": "2", "example_matrix_output7_input": "2",
            }, DISC),
            (SCALED, {
                "example_scaled_tv_power": "ON", "example_scaled_tv_input": "hdmi1",
                "example_scaled_avr_main_power": "OFF", "example_scaled_avr_main_input": "BD",
                "example_matrix_output6_input": "2", "example_matrix_output7_input": "2",
            }, "partial"),
            # Dual displays + cascaded switches
            (DUAL, {
                "example_tv_left_power": "ON", "example_tv_left_input": "hdmi1",
                "example_tv_right_power": "ON", "example_tv_right_input": "hdmi1",
                "example_vrroom_input": "0", "example_avpro_output4_input": "1",
                "example_matrix_output3_input": "1",
            }, COMPUTER),
            (DUAL, {
                "example_tv_left_power": "ON", "example_tv_left_input": "hdmi1",
                "example_tv_right_power": "OFF", "example_tv_right_input": "hdmi1",
                "example_vrroom_input": "0", "example_avpro_output4_input": "1",
                "example_matrix_output3_input": "1",
            }, "partial"),
            (DUAL, {
                "example_tv_left_power": "ON", "example_tv_left_input": "hdmi1",
                "example_tv_right_power": "ON", "example_tv_right_input": "hdmi1",
                "example_vrroom_input": "0", "example_avpro_output4_input": "2",
                "example_matrix_output3_input": "8",
            }, LOCAL_UP),
            (DUAL, {
                "example_tv_left_power": "ON", "example_tv_left_input": "hdmi1",
                "example_tv_right_power": "ON", "example_tv_right_input": "hdmi1",
                "example_vrroom_input": "1", "example_avpro_output4_input": "1",
                "example_matrix_output3_input": "8",
            }, LOCAL_DOWN),
            (DUAL, {
                "example_tv_left_power": "ON", "example_tv_left_input": "hdmi2",
                "example_tv_right_power": "OFF", "example_tv_right_input": "hdmi1",
                "example_vrroom_input": "0", "example_avpro_output4_input": "1",
                "example_matrix_output3_input": "8",
            }, LOCAL_DISP),
            (DUAL, {
                "example_tv_left_power": "ON", "example_tv_left_input": "hdmi2",
                "example_tv_right_power": "ON", "example_tv_right_input": "hdmi1",
                "example_vrroom_input": "0", "example_avpro_output4_input": "1",
                "example_matrix_output3_input": "8",
            }, "partial"),
            # Fast single-stage room
            (FAST, {
                "example_fast_tv_power": "OFF", "example_fast_tv_input": "hdmi1",
                "example_matrix_output5_input": "8",
            }, "off"),
            (FAST, {
                "example_fast_tv_power": "ON", "example_fast_tv_input": "hdmi1",
                "example_matrix_output5_input": "8",
            }, "partial"),
        ]
        for room_id, states, expected in cases:
            with self.subTest(room=room_id, expected=expected):
                py_val = hops.evaluate_readback(table["rooms"][room_id], lambda item, s=states: s.get(item))
                js_val = run_routing_js_shown(table, room_id, states)
                self.assertEqual(py_val, expected)
                self.assertEqual(js_val, expected)


def post_receiver_house(change=None) -> dict:
    """Two rooms sharing a 2-output matrix-mode VRROOM downstream of a 2-zone AVR:
    - Cinema (TX0): matrix sources on input 2 with HDMI audio return to AVR Main (BD);
      receiver-local sources on input 0; Off parks TX0 on 0.
    - Lounge (TX1): TV speakers only; matrix sources on input 3 bypassing AVR Zone 2;
      receiver-local sources on input 1; Off parks TX1 on 1.
    """
    data = {
        "version": 2,
        "rooms": {
            CINEMA: {"label": "Example Cinema", "tag": "Room"},
            LOUNGE: {"label": "Example Lounge", "tag": "Room"},
        },
        "devices": [
            device("example_matrix", CINEMA, "hdmi_matrix", 20, make="BZBGEAR", model="BK-808",
                   controls={"control": ["bk808_http"]}),
            device("example_vrroom", CINEMA, "hdmi_switch", 23, make="HDFury", model="VRROOM",
                   config={"vrroom_telnet": {"mode": "matrix"}},
                   controls={"observe": ["vrroom_http"], "control": ["vrroom_telnet"]},
                   reboot="nightly_and_when_hung"),
            device("example_avr", CINEMA, "avr", 24, make="Marantz", model="CINEMA 30",
                   config={"denonmarantz_http": {"zones": 2}},
                   controls={"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}),
            device("example_screen", CINEMA, "tv", 26, **copy.deepcopy(TV_SPEC)),
            device("example_lounge_tv", LOUNGE, "tv", 29, **copy.deepcopy(TV_SPEC)),
            device(COMPUTER, CINEMA, "computer", 32, model="Computer"),
            device(DISC, CINEMA, "disc_player", 33, make="Sony", model="Example Disc"),
            device("example_box", CINEMA, "streamer", 34, make="NVIDIA", model="Example Box"),
            device("example_apple", CINEMA, "streamer", 35, make="Apple", model="Example Apple"),
        ],
        "routing": {
            "hdmi_matrix": "example_matrix",
            "hdmi_off_input": 8,
            "sources": {
                COMPUTER: {"label": "Computer", "hdmi_input": 1},
                DISC: {"label": "Disc", "hdmi_input": 2},
                "example_box": {"label": "Box"},
                "example_apple": {"label": "Apple"},
            },
            "rooms": {
                CINEMA: {
                    "hdmi_output": 1,
                    "hdmi_switch": {"device": "example_vrroom", "output": 0, "matrix_input": 2, "receiver_input": 0},
                    "sources": ["example_box", "example_apple", COMPUTER, DISC],
                    "receiver": {"device": "example_avr", "input": "BD",
                                 "sources": {"example_box": "SAT/CBL", "example_apple": "MPLAY"}},
                    "display": {"device": "example_screen", "input": "hdmi1"},
                },
                LOUNGE: {
                    "hdmi_output": 2,
                    "hdmi_switch": {"device": "example_vrroom", "output": 1, "matrix_input": 3, "receiver_input": 1},
                    "sources": [COMPUTER, "example_box", "example_apple", DISC],
                    "receiver": {"device": "example_avr", "zone": 2,
                                 "sources": {"example_box": "SAT/CBL", "example_apple": "MPLAY"}},
                    "display": {"device": "example_lounge_tv", "input": "hdmi2"},
                },
            },
        },
    }
    if change is not None:
        change(data)
    return data


class TestPostReceiverMatrixSwitch(unittest.TestCase):
    def test_validation_accepts_dual_output_post_receiver_setup_and_refuses_invalid_variants(self):
        self.assertEqual(oh_render.validate(post_receiver_house()), [])
        # Matrix VRROOM requires output 0-1.
        missing_out = post_receiver_house(lambda d: d["routing"]["rooms"][CINEMA]["hdmi_switch"].pop("output"))
        self.assertTrue(any("hdmi_switch.output" in p for p in oh_render.validate(missing_out)))
        bad_out = post_receiver_house(lambda d: d["routing"]["rooms"][CINEMA]["hdmi_switch"].update(output=2))
        self.assertTrue(any("hdmi_switch.output" in p for p in oh_render.validate(bad_out)))
        # Splitter VRROOM refuses output.
        splitter_out = post_receiver_house(lambda d: d["devices"][1].pop("config"))
        self.assertTrue(any("has a single output" in p for p in oh_render.validate(splitter_out)))
        # receiver_input requires receiver and must not collide with matrix_input.
        no_rec = post_receiver_house(lambda d: (
            d["routing"]["rooms"][LOUNGE].pop("receiver"),
            d["routing"]["rooms"][LOUNGE].update(sources=[COMPUTER, DISC]),
        ))
        self.assertTrue(any("receiver_input: needs receiver" in p for p in oh_render.validate(no_rec)))
        collide = post_receiver_house(lambda d: d["routing"]["rooms"][CINEMA]["hdmi_switch"].update(receiver_input=2))
        self.assertTrue(any("receiver_input: 2 already used by matrix_input" in p for p in oh_render.validate(collide)))
        # Receiver without input and without sources is refused.
        empty_rec = post_receiver_house(lambda d: (
            d["routing"]["rooms"][LOUNGE]["receiver"].pop("sources"),
            d["routing"]["rooms"][LOUNGE].update(sources=[COMPUTER, DISC]),
        ))
        self.assertTrue(any("needs an input from the HDMI matrix or sources of its own" in p
                            for p in oh_render.validate(empty_rec)))
        # sync_with is refused on a post-receiver switch room.
        synced = post_receiver_house(lambda d: d["routing"]["rooms"][LOUNGE]["receiver"].update(sync_with=CINEMA))
        self.assertTrue(any("post-receiver hdmi_switch" in p for p in oh_render.validate(synced)))

    def test_hops_lifecycle_policy_diagnostics_topology_and_reboots(self):
        data = post_receiver_house()
        house = House(data)
        graph = hops.compile_house(house)

        # Cinema matrix source: BK-808 Out 1 = 1, VRROOM TX0 = 2, AVR Main ON/BD, Screen ON/hdmi1.
        cin_comp = graph.path(CINEMA, COMPUTER)
        self.assertEqual(cin_comp.command_steps(), [["example_matrix_output1_input", 1], ["example_vrroom_tx0_input", 2]])
        self.assertEqual(cin_comp.power_steps(), [["example_screen_power", "ON"], ["example_avr_main_power", "ON"]])
        self.assertEqual(cin_comp.input_steps(), [["example_screen_input", "hdmi1"], ["example_avr_main_input", "BD"]])

        # Cinema receiver-local source: BK-808 Out 1 parked on 8, VRROOM TX0 = 0 (active!), AVR Main ON/SAT/CBL.
        cin_box = graph.path(CINEMA, "example_box")
        self.assertEqual(cin_box.command_steps(), [["example_matrix_output1_input", 8], ["example_vrroom_tx0_input", 0]])
        self.assertTrue(cin_box.switch_hops()[0].active)
        self.assertEqual(cin_box.active_requirements(), {
            "example_screen_power": "ON", "example_avr_main_power": "ON",
            "example_vrroom_tx0_input": "0",
            "example_screen_input": "hdmi1", "example_avr_main_input": "SAT/CBL",
        })

        # Cinema Off parks VRROOM TX0 on 0 (Marantz Main) so Control4 non-matrix routes still work.
        cin_off = graph.path(CINEMA, routing.OFF)
        self.assertEqual(cin_off.command_steps(), [["example_matrix_output1_input", 8], ["example_vrroom_tx0_input", 0]])

        # Lounge matrix source: bypasses AVR Zone 2 completely!
        lng_comp = graph.path(LOUNGE, COMPUTER)
        self.assertEqual(lng_comp.command_steps(), [["example_matrix_output2_input", 1], ["example_vrroom_tx1_input", 3]])
        self.assertEqual(lng_comp.power_steps(), [["example_lounge_tv_power", "ON"]])
        self.assertEqual(lng_comp.input_steps(), [["example_lounge_tv_input", "hdmi2"]])
        self.assertEqual(lng_comp.active_requirements(), {
            "example_lounge_tv_power": "ON", "example_matrix_output2_input": "1",
            "example_vrroom_tx1_input": "3", "example_lounge_tv_input": "hdmi2",
        })

        # Lounge receiver-local source: activates AVR Zone 2 and VRROOM TX1 = 1.
        lng_box = graph.path(LOUNGE, "example_box")
        self.assertEqual(lng_box.command_steps(), [["example_matrix_output2_input", 8], ["example_vrroom_tx1_input", 1]])
        self.assertEqual(lng_box.power_steps(), [["example_lounge_tv_power", "ON"], ["example_avr_zone2_power", "ON"]])
        self.assertEqual(lng_box.input_steps(), [["example_lounge_tv_input", "hdmi2"], ["example_avr_zone2_input", "SAT/CBL"]])

        # Lounge Off parks VRROOM TX1 on 1 (Marantz Zone 2).
        lng_off = graph.path(LOUNGE, routing.OFF)
        self.assertEqual(lng_off.command_steps(), [["example_matrix_output2_input", 8], ["example_vrroom_tx1_input", 1]])

        # Lifecycle: AVR Main BD requires VRROOM TX0 = 2 (no transient HDMI loop) and releases park on 0/1.
        table = routing.table(house)
        desc = table["lifecycle"]
        self.assertEqual(desc["resources"]["example_avr_main_input"]["requires"]["BD"],
                         {"example_avr_main_power": "ON", "example_vrroom_tx0_input": "2"})
        self.assertEqual(desc["resources"]["example_vrroom_tx0_input"]["forbids"],
                         {"0": [{"example_avr_main_power": "ON", "example_avr_main_input": "BD"}]})
        self.assertNotIn("forbids", desc["resources"]["example_vrroom_tx1_input"])
        self.assertEqual(desc["resources"]["example_vrroom_tx0_input"]["release"], "0")
        self.assertEqual(desc["resources"]["example_vrroom_tx1_input"]["release"], "1")
        self.assertEqual(desc["resources"]["example_avr_zone2_power"]["release"], "OFF")
        self.assertTrue(desc["resources"]["example_vrroom_tx0_input"]["independent"])
        self.assertTrue(desc["resources"]["example_vrroom_tx1_input"]["independent"])
        # Simulated lifecycle drops forbids whose dependencies are outside simulated resources.
        projected = routing_check.simulated_lifecycle(table, {"example_vrroom_tx0_input", "example_matrix_output1_input"})
        self.assertNotIn("forbids", projected["lifecycle"]["resources"]["example_vrroom_tx0_input"])
        # Consumer paths for receiver-local sources include the post-receiver switch on receiver_input.
        box_consumers = [c["requirements"] for c in desc["consumers"] if c["source"] == "example_box"]
        self.assertIn({"example_avr_main_power": "ON", "example_avr_main_input": "SAT/CBL",
                       "example_vrroom_tx0_input": "0", "example_screen_power": "ON", "example_screen_input": "hdmi1"},
                      box_consumers)
        self.assertIn({"example_avr_zone2_power": "ON", "example_avr_zone2_input": "SAT/CBL",
                       "example_vrroom_tx1_input": "1", "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2"},
                      box_consumers)
        # No unmanaged_hdmi warning on example_vrroom when both outputs 0 and 1 are used.
        self.assertFalse(any("unmanaged_hdmi:example_vrroom" in u
                             for cov in desc["coverage"].values() for u in cov["unsupported"]))

        # Room policy expected_plan: Lounge matrix skips AVR Zone 2; Off verifies VRROOM parked on 0/1.
        lng_plan = expected_plan(house, LOUNGE, COMPUTER)
        self.assertEqual({f.item: f.value for f in lng_plan.fields}, {
            "example_lounge_tv_power": "ON", "example_matrix_output2_input": "1",
            "example_vrroom_tx1_input": "3", "example_lounge_tv_input": "hdmi2",
        })
        cin_off_plan = expected_plan(house, CINEMA, routing.OFF)
        self.assertEqual({f.item: f.value for f in cin_off_plan.fields}["example_vrroom_tx0_input"], "0")

        # Diagnostics & topology:
        conf = oh_render.build(house)
        diag = remote_diagnostics.manifest(house, conf)["rooms"]
        cin_comp_diag = diag[CINEMA]["sources"][COMPUTER]
        self.assertEqual([n["device"] for n in cin_comp_diag["nodes"]],
                         [COMPUTER, "example_matrix", "example_vrroom", "example_screen"])
        self.assertEqual((cin_comp_diag["nodes"][2]["input"], cin_comp_diag["nodes"][2]["output"]), (2, 0))
        self.assertEqual([n["device"] for n in cin_comp_diag["audioNodes"]],
                         [COMPUTER, "example_matrix", "example_vrroom", "example_avr"])
        self.assertEqual((cin_comp_diag["audioNodes"][2]["output"], cin_comp_diag["audioNodes"][2]["outputTransport"]),
                         ("hdmi_audio", "hdmi"))
        self.assertEqual((cin_comp_diag["audioNodes"][3]["input"], cin_comp_diag["audioNodes"][3]["inputTransport"]),
                         ("BD", "hdmi"))
        cin_box_diag = diag[CINEMA]["sources"]["example_box"]
        self.assertEqual([n["device"] for n in cin_box_diag["nodes"]],
                         ["example_box", "example_avr", "example_vrroom", "example_screen"])
        self.assertNotIn("audioNodes", cin_box_diag)
        lng_comp_diag = diag[LOUNGE]["sources"][COMPUTER]
        self.assertEqual([n["device"] for n in lng_comp_diag["nodes"]],
                         [COMPUTER, "example_matrix", "example_vrroom", "example_lounge_tv"])
        self.assertEqual((lng_comp_diag["nodes"][2]["input"], lng_comp_diag["nodes"][2]["output"]), (3, 1))
        self.assertNotIn("audioNodes", lng_comp_diag)
        topo = remote_topology.manifest(house, conf)
        edge_tuples = {(e["kind"], e["from"], e["to"], e.get("fromPort"), e.get("toPort")) for e in topo["edges"]}
        self.assertIn(("video", "example_avr", "example_vrroom", None, 0), edge_tuples)
        self.assertIn(("video", "example_avr", "example_vrroom", None, 1), edge_tuples)
        self.assertIn(("video", "example_vrroom", "example_screen", 0, "hdmi1"), edge_tuples)
        self.assertIn(("video", "example_vrroom", "example_lounge_tv", 1, "hdmi2"), edge_tuples)
        self.assertIn(("audio", "example_vrroom", "example_avr", "hdmi_audio", "BD"), edge_tuples)

        # Reboots: matrix VRROOM watches both RX0 & RX1 and both rooms in unreadIdle/hung.idle.
        rb_entry = next(e for e in reboots.table(house)["devices"] if e["id"] == "example_vrroom")
        self.assertEqual(rb_entry["answers"], ["example_vrroom_tx0_input", "example_vrroom_tx1_input"])
        self.assertEqual([c["field"] for c in rb_entry["idle"]], ["RX0", "RX1"])
        self.assertEqual([c["item"] for c in rb_entry["unreadIdle"]],
                         ["loc_example_cinema_source", "loc_example_lounge_source"])
        self.assertEqual(rb_entry["hung"]["idle"], rb_entry["unreadIdle"])

        # Switch item labels include receiver name and zone.
        tx0_opts = conf.item("example_vrroom_tx0_input")["metadata"]["stateDescription"]["config"]["options"]
        tx1_opts = conf.item("example_vrroom_tx1_input")["metadata"]["stateDescription"]["config"]["options"]
        self.assertIn("0=Example Avr (Marantz CINEMA 30)", tx0_opts)
        self.assertIn("2=HDMI matrix", tx0_opts)
        self.assertIn("1=Example Avr (Marantz CINEMA 30) zone 2", tx1_opts)
        self.assertIn("3=HDMI matrix", tx1_opts)

    @unittest.skipUnless(shutil.which("node"), "node is required to verify routing.js parity")
    def test_post_receiver_readback_python_and_js_agree_on_every_case(self):
        house = House(post_receiver_house())
        table = routing.table(house)
        cases = [
            # Cinema (audio-return feed=BD):
            (CINEMA, {"example_screen_power": "OFF", "example_avr_main_power": "OFF"}, "off"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "0",
                "example_avr_main_power": "ON", "example_avr_main_input": "SAT/CBL",
                "example_matrix_output1_input": "8",
            }, "example_box"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "0",
                "example_avr_main_power": "OFF", "example_avr_main_input": "SAT/CBL",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "OFF", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "0",
                "example_avr_main_power": "ON", "example_avr_main_input": "SAT/CBL",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "0",
                "example_avr_main_power": "ON", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "1",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "0",
                "example_avr_main_power": "ON", "example_avr_main_input": "TUNER",
            }, "UNDEF"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "2",
                "example_avr_main_power": "ON", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "1",
            }, COMPUTER),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "2",
                "example_avr_main_power": "OFF", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "1",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "2",
                "example_avr_main_power": "ON", "example_avr_main_input": "SAT/CBL",
                "example_matrix_output1_input": "1",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "2",
                "example_avr_main_power": "ON", "example_avr_main_input": "TUNER",
                "example_matrix_output1_input": "1",
            }, "UNDEF"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "2",
                "example_matrix_output1_input": "1",
            }, "UNDEF"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "2",
                "example_avr_main_power": "ON", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "8",
            }, "partial"),
            (CINEMA, {
                "example_screen_power": "ON", "example_screen_input": "hdmi1",
                "example_vrroom_tx0_input": "1",
                "example_avr_main_power": "ON", "example_avr_main_input": "BD",
                "example_matrix_output1_input": "1",
            }, "UNDEF"),
            (CINEMA, {
                "example_screen_power": "OFF",
            }, "UNDEF"),
            # Lounge (receiver bypassed on matrix sources, feed=None):
            (LOUNGE, {"example_lounge_tv_power": "OFF", "example_avr_zone2_power": "OFF"}, "off"),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "3",
                "example_avr_zone2_power": "OFF",
                "example_matrix_output2_input": "1",
            }, COMPUTER),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "3",
                "example_matrix_output2_input": "1",
            }, COMPUTER),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "3",
                "example_avr_zone2_power": "ON", "example_avr_zone2_input": "TUNER",
                "example_matrix_output2_input": "1",
            }, COMPUTER),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "3",
                "example_avr_zone2_power": "OFF",
                "example_matrix_output2_input": "8",
            }, "partial"),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "1",
                "example_avr_zone2_power": "ON", "example_avr_zone2_input": "MPLAY",
                "example_matrix_output2_input": "8",
            }, "example_apple"),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "1",
                "example_avr_zone2_power": "OFF",
            }, "partial"),
            (LOUNGE, {
                "example_lounge_tv_power": "ON", "example_lounge_tv_input": "hdmi2",
                "example_vrroom_tx1_input": "1",
                "example_avr_zone2_power": "ON", "example_avr_zone2_input": "BD",
            }, "UNDEF"),
            (LOUNGE, {
                "example_lounge_tv_power": "OFF",
                "example_avr_zone2_power": "ON", "example_avr_zone2_input": "SAT/CBL",
            }, "partial"),
            (LOUNGE, {
                "example_lounge_tv_power": "OFF",
            }, "UNDEF"),
        ]
        for room_id, states, expected in cases:
            with self.subTest(room=room_id, states=states, expected=expected):
                py_val = hops.evaluate_readback(table["rooms"][room_id], lambda item, s=states: s.get(item))
                js_val = run_routing_js_shown(table, room_id, states)
                self.assertEqual(py_val, expected)
                self.assertEqual(js_val, expected)

    def test_multi_usb_matrix_lifecycle_is_deterministic_across_hash_seeds(self):
        snippet = (
            "import json, sys\n"
            "sys.path.insert(0, 'lib')\n"
            "import oh_render as render\n"
            "from oh_conf import House\n"
            "from tests.test_hops import CINEMA, COMPUTER, post_receiver_house\n"
            "data = post_receiver_house()\n"
            "data['devices'].extend([\n"
            "    {'id': 'usb_a', 'room': CINEMA, 'kind': 'usb_matrix', 'make': 'OREI', 'model': 'UKM-404',\n"
            "     'ip': '192.0.2.91', 'controls': {'control': ['ukm404_http']}},\n"
            "    {'id': 'usb_b', 'room': CINEMA, 'kind': 'usb_matrix', 'make': 'OREI', 'model': 'UKM-404',\n"
            "     'ip': '192.0.2.92', 'controls': {'control': ['ukm404_http']}},\n"
            "])\n"
            "data['routing']['usb_off_host'] = 4\n"
            "data['routing']['sources'][COMPUTER]['usb_host'] = 1\n"
            "data['routing']['rooms'][CINEMA]['usb'] = {'usb_a': [1], 'usb_b': [2]}\n"
            "rendered = render.build(House(data)).render()\n"
            "rjs = rendered['automation/js/routing.js']\n"
            "idx = rjs.index('const TABLE = ') + len('const TABLE = ')\n"
            "table, _ = json.JSONDecoder().raw_decode(rjs, idx)\n"
            "print(json.dumps(table['lifecycle'], sort_keys=True))\n"
        )
        outputs = {
            subprocess.check_output(
                [sys.executable, "-c", snippet],
                cwd=str(Path(__file__).resolve().parents[1]),
                env={**os.environ, "PYTHONHASHSEED": str(seed)},
                text=True,
            )
            for seed in range(1, 9)
        }
        self.assertEqual(len(outputs), 1)

    def test_splitter_mode_post_receiver_vrroom_end_to_end(self):
        """Single-output splitter-mode VRROOM downstream of an AVR (e.g. HDMI 2.1 FRL5 TV)."""
        data = {
            "version": 2,
            "rooms": {CINEMA: {"label": "Example Room", "tag": "LivingRoom"}},
            "devices": [
                device("example_matrix", CINEMA, "hdmi_matrix", 20, make="OREI", model="BK-808",
                       controls={"control": ["bk808_http"]}),
                device("example_vrroom", CINEMA, "hdmi_switch", 23, make="HDFury", model="VRROOM",
                       controls={"observe": ["vrroom_http"], "control": ["vrroom_telnet"]},
                       reboot="nightly_and_when_hung"),
                device("example_avr", CINEMA, "avr", 24, make="Marantz", model="CINEMA 60",
                       controls={"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}),
                device("example_screen", CINEMA, "tv", 26, **copy.deepcopy(TV_SPEC)),
                device(COMPUTER, CINEMA, "computer", 32, model="Computer"),
                device("example_box", CINEMA, "streamer", 34, make="NVIDIA", model="Example Box"),
                device("example_apple", CINEMA, "streamer", 35, make="Apple", model="Example Apple"),
            ],
            "routing": {
                "hdmi_matrix": "example_matrix",
                "hdmi_off_input": 8,
                "sources": {
                    COMPUTER: {"label": "Computer", "hdmi_input": 1},
                    "example_box": {"label": "Box"},
                    "example_apple": {"label": "Apple"},
                },
                "rooms": {
                    CINEMA: {
                        "hdmi_output": 3,
                        "hdmi_switch": {"device": "example_vrroom", "matrix_input": 1, "receiver_input": 0},
                        "sources": ["example_box", "example_apple", COMPUTER],
                        "receiver": {"device": "example_avr", "input": "AUX2",
                                     "sources": {"example_box": "SAT/CBL", "example_apple": "MPLAY"}},
                        "display": {"device": "example_screen", "input": "hdmi4"},
                    },
                },
            },
        }
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        graph = hops.compile_house(house)
        # Matrix source: matrix out 3 = 1, VRROOM = 1, AVR ON/AUX2, TV ON/hdmi4.
        mat = graph.path(CINEMA, COMPUTER)
        self.assertEqual(mat.command_steps(), [["example_matrix_output3_input", 1], ["example_vrroom_input", 1]])
        self.assertEqual(mat.power_steps(), [["example_screen_power", "ON"], ["example_avr_main_power", "ON"]])
        self.assertEqual(mat.input_steps(), [["example_screen_input", "hdmi4"], ["example_avr_main_input", "AUX2"]])
        # Receiver-local source: matrix parked on 8, VRROOM = 0, AVR ON/SAT/CBL, TV ON/hdmi4.
        loc = graph.path(CINEMA, "example_box")
        self.assertEqual(loc.command_steps(), [["example_matrix_output3_input", 8], ["example_vrroom_input", 0]])
        self.assertEqual(loc.active_requirements(), {
            "example_screen_power": "ON", "example_avr_main_power": "ON",
            "example_vrroom_input": "0",
            "example_screen_input": "hdmi4", "example_avr_main_input": "SAT/CBL",
        })
        # Off parks VRROOM on 0 (receiver input) and matrix on 8.
        off = graph.path(CINEMA, routing.OFF)
        self.assertEqual(off.command_steps(), [["example_matrix_output3_input", 8], ["example_vrroom_input", 0]])
        # Bidirectional loop prevention in lifecycle descriptor.
        table = routing.table(house)
        desc = table["lifecycle"]
        self.assertEqual(desc["resources"]["example_avr_main_input"]["requires"]["AUX2"],
                         {"example_avr_main_power": "ON", "example_vrroom_input": "1"})
        self.assertEqual(desc["resources"]["example_vrroom_input"]["forbids"],
                         {"0": [{"example_avr_main_power": "ON", "example_avr_main_input": "AUX2"}]})
        self.assertEqual(desc["resources"]["example_vrroom_input"]["release"], "0")
        # Diagnostics, topology, reboots, and Item labels.
        conf = oh_render.build(house)
        diag = remote_diagnostics.manifest(house, conf)["rooms"][CINEMA]["sources"]
        self.assertEqual([n["device"] for n in diag[COMPUTER]["nodes"]],
                         [COMPUTER, "example_matrix", "example_vrroom", "example_screen"])
        self.assertEqual((diag[COMPUTER]["nodes"][2]["input"], diag[COMPUTER]["nodes"][2]["output"]), (1, 0))
        self.assertEqual([n["device"] for n in diag[COMPUTER]["audioNodes"]],
                         [COMPUTER, "example_matrix", "example_vrroom", "example_avr"])
        self.assertEqual((diag[COMPUTER]["audioNodes"][2]["output"], diag[COMPUTER]["audioNodes"][3]["input"]),
                         ("hdmi_audio", "AUX2"))
        self.assertEqual([n["device"] for n in diag["example_box"]["nodes"]],
                         ["example_box", "example_avr", "example_vrroom", "example_screen"])
        self.assertNotIn("audioNodes", diag["example_box"])
        topo = remote_topology.manifest(house, conf)
        edge_tuples = {(e["kind"], e["from"], e["to"], e.get("fromPort"), e.get("toPort")) for e in topo["edges"]}
        self.assertIn(("video", "example_avr", "example_vrroom", None, 0), edge_tuples)
        self.assertIn(("video", "example_vrroom", "example_screen", 0, "hdmi4"), edge_tuples)
        self.assertIn(("audio", "example_vrroom", "example_avr", "hdmi_audio", "AUX2"), edge_tuples)
        rb_entry = next(e for e in reboots.table(house)["devices"] if e["id"] == "example_vrroom")
        self.assertEqual(rb_entry["answers"], ["example_vrroom_input"])
        self.assertEqual([c["field"] for c in rb_entry["idle"]], ["RX0"])
        self.assertEqual([c["item"] for c in rb_entry["unreadIdle"]], [f"loc_{CINEMA}_source"])
        opts = conf.item("example_vrroom_input")["metadata"]["stateDescription"]["config"]["options"]
        self.assertIn("0=Example Avr (Marantz CINEMA 60)", opts)
        self.assertIn("1=HDMI matrix", opts)
        if shutil.which("node"):
            for states, expected in (
                ({"example_screen_power": "OFF", "example_avr_main_power": "OFF"}, "off"),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "0",
                  "example_avr_main_power": "ON", "example_avr_main_input": "SAT/CBL",
                  "example_matrix_output3_input": "8"}, "example_box"),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "1",
                  "example_avr_main_power": "ON", "example_avr_main_input": "AUX2",
                  "example_matrix_output3_input": "1"}, COMPUTER),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "0",
                  "example_avr_main_power": "ON", "example_avr_main_input": "AUX2",
                  "example_matrix_output3_input": "1"}, "partial"),
            ):
                self.assertEqual(hops.evaluate_readback(table["rooms"][CINEMA], lambda item, s=states: s.get(item)), expected)
                self.assertEqual(run_routing_js_shown(table, CINEMA, states), expected)

    def test_post_receiver_switch_with_local_input_and_off_input_override(self):
        """Post-receiver VRROOM with switch-local streamer (in 0), matrix (in 1), AVR (in 2), and off_input: 0."""
        data = {
            "version": 2,
            "rooms": {CINEMA: {"label": "Example Room", "tag": "LivingRoom"}},
            "devices": [
                device("example_matrix", CINEMA, "hdmi_matrix", 20, make="OREI", model="BK-808",
                       controls={"control": ["bk808_http"]}),
                device("example_vrroom", CINEMA, "hdmi_switch", 23, make="HDFury", model="VRROOM",
                       controls={"observe": ["vrroom_http"], "control": ["vrroom_telnet"]},
                       reboot="nightly_and_when_hung"),
                device("example_avr", CINEMA, "avr", 24, make="Marantz", model="CINEMA 60",
                       controls={"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}),
                device("example_screen", CINEMA, "tv", 26, **copy.deepcopy(TV_SPEC)),
                device(COMPUTER, CINEMA, "computer", 32, model="Computer"),
                device("example_box", CINEMA, "streamer", 34, make="NVIDIA", model="Example Box"),
                device("example_apple", CINEMA, "streamer", 35, make="Apple", model="Example Apple"),
            ],
            "routing": {
                "hdmi_matrix": "example_matrix",
                "hdmi_off_input": 8,
                "sources": {
                    COMPUTER: {"label": "Computer", "hdmi_input": 1},
                    "example_box": {"label": "Box"},
                    "example_apple": {"label": "Apple"},
                },
                "rooms": {
                    CINEMA: {
                        "hdmi_output": 3,
                        "hdmi_switch": {
                            "device": "example_vrroom",
                            "matrix_input": 1,
                            "receiver_input": 2,
                            "off_input": 0,
                            "inputs": {"example_box": 0},
                        },
                        "sources": ["example_box", "example_apple", COMPUTER],
                        "receiver": {"device": "example_avr", "input": "AUX2",
                                     "sources": {"example_apple": "MPLAY"}},
                        "display": {"device": "example_screen", "input": "hdmi4"},
                    },
                },
            },
        }
        self.assertEqual(oh_render.validate(data), [])
        # Validation rejects out-of-range off_input.
        bad_off = copy.deepcopy(data)
        bad_off["routing"]["rooms"][CINEMA]["hdmi_switch"]["off_input"] = 9
        self.assertTrue(any("hdmi_switch.off_input" in p for p in oh_render.validate(bad_off)))

        house = House(data)
        graph = hops.compile_house(house)
        # Switch-local source: matrix parked on 8, VRROOM = 0, AVR ON/AUX2 (audio return), TV ON/hdmi4.
        box = graph.path(CINEMA, "example_box")
        self.assertEqual(box.command_steps(), [["example_matrix_output3_input", 8], ["example_vrroom_input", 0]])
        self.assertEqual(box.power_steps(), [["example_screen_power", "ON"], ["example_avr_main_power", "ON"]])
        self.assertEqual(box.input_steps(), [["example_screen_input", "hdmi4"], ["example_avr_main_input", "AUX2"]])
        # Matrix source: matrix out 3 = 1, VRROOM = 1, AVR ON/AUX2, TV ON/hdmi4.
        mat = graph.path(CINEMA, COMPUTER)
        self.assertEqual(mat.command_steps(), [["example_matrix_output3_input", 1], ["example_vrroom_input", 1]])
        self.assertEqual(mat.input_steps(), [["example_screen_input", "hdmi4"], ["example_avr_main_input", "AUX2"]])
        # Receiver-local source: matrix parked on 8, VRROOM = 2, AVR ON/MPLAY, TV ON/hdmi4.
        apple = graph.path(CINEMA, "example_apple")
        self.assertEqual(apple.command_steps(), [["example_matrix_output3_input", 8], ["example_vrroom_input", 2]])
        self.assertEqual(apple.input_steps(), [["example_screen_input", "hdmi4"], ["example_avr_main_input", "MPLAY"]])
        # Off parks VRROOM on off_input (0) rather than receiver_input (2).
        off = graph.path(CINEMA, routing.OFF)
        self.assertEqual(off.command_steps(), [["example_matrix_output3_input", 8], ["example_vrroom_input", 0]])

        # Lifecycle: multiple non-receiver inputs (0 and 1) share AUX2 -> forward forbids {vrroom: "2"}
        # instead of overwriting requires; reverse forbids {avr_power: ON, avr_input: AUX2} on vrroom = "2".
        table = routing.table(house)
        desc = table["lifecycle"]
        self.assertEqual(desc["resources"]["example_avr_main_input"]["requires"]["AUX2"],
                         {"example_avr_main_power": "ON"})
        self.assertEqual(desc["resources"]["example_avr_main_input"]["forbids"],
                         {"AUX2": [{"example_vrroom_input": "2"}]})
        self.assertEqual(desc["resources"]["example_vrroom_input"]["forbids"],
                         {"2": [{"example_avr_main_power": "ON", "example_avr_main_input": "AUX2"}]})
        self.assertEqual(desc["resources"]["example_vrroom_input"]["release"], "0")
        self.assertEqual(desc["endpoints"][CINEMA]["choices"][routing.OFF]["release"]["example_vrroom_input"], "0")

        # Room policy expected_plan verifies VRROOM parked on off_input (0) on Off.
        off_plan = expected_plan(house, CINEMA, routing.OFF)
        self.assertEqual({f.item: f.value for f in off_plan.fields}["example_vrroom_input"], "0")

        # Diagnostics & topology: switch-local box bypasses AVR for video and returns audio via hdmi_audio -> AUX2.
        conf = oh_render.build(house)
        diag = remote_diagnostics.manifest(house, conf)["rooms"][CINEMA]["sources"]
        self.assertEqual([n["device"] for n in diag["example_box"]["nodes"]],
                         ["example_box", "example_vrroom", "example_screen"])
        self.assertEqual((diag["example_box"]["nodes"][1]["input"], diag["example_box"]["nodes"][1]["output"]), (0, 0))
        self.assertEqual([n["device"] for n in diag["example_box"]["audioNodes"]],
                         ["example_box", "example_vrroom", "example_avr"])
        self.assertEqual((diag["example_box"]["audioNodes"][1]["output"], diag["example_box"]["audioNodes"][2]["input"]),
                         ("hdmi_audio", "AUX2"))
        self.assertEqual([n["device"] for n in diag["example_apple"]["nodes"]],
                         ["example_apple", "example_avr", "example_vrroom", "example_screen"])
        self.assertNotIn("audioNodes", diag["example_apple"])
        opts = conf.item("example_vrroom_input")["metadata"]["stateDescription"]["config"]["options"]
        self.assertIn("0=Box", opts)
        self.assertIn("1=HDMI matrix", opts)
        self.assertIn("2=Example Avr (Marantz CINEMA 60)", opts)

        if shutil.which("node"):
            for states, expected in (
                ({"example_screen_power": "OFF", "example_avr_main_power": "OFF",
                  "example_vrroom_input": "0"}, "off"),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "0",
                  "example_avr_main_power": "ON", "example_avr_main_input": "AUX2",
                  "example_matrix_output3_input": "8"}, "example_box"),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "1",
                  "example_avr_main_power": "ON", "example_avr_main_input": "AUX2",
                  "example_matrix_output3_input": "1"}, COMPUTER),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "2",
                  "example_avr_main_power": "ON", "example_avr_main_input": "MPLAY",
                  "example_matrix_output3_input": "8"}, "example_apple"),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "0",
                  "example_avr_main_power": "ON", "example_avr_main_input": "MPLAY",
                  "example_matrix_output3_input": "8"}, "partial"),
                ({"example_screen_power": "ON", "example_screen_input": "hdmi4", "example_vrroom_input": "2",
                  "example_avr_main_power": "ON", "example_avr_main_input": "AUX2",
                  "example_matrix_output3_input": "8"}, "partial"),
            ):
                self.assertEqual(hops.evaluate_readback(table["rooms"][CINEMA], lambda item, s=states: s.get(item)), expected)
                self.assertEqual(run_routing_js_shown(table, CINEMA, states), expected)


if __name__ == "__main__":
    unittest.main()
