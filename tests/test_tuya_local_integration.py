"""Integration tests for tuya_local openHAB rendering, JS rule execution,
Prometheus scrape/alerts/Grafana dashboard, and systemd quadlet gating."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

import oh_deploy as deploy  # noqa: E402
import oh_host  # noqa: E402
import oh_inventory  # noqa: E402
import oh_metrics  # noqa: E402
from oh_metrics import alerts as alert_rules, dashboards, power as power_metrics  # noqa: E402
import oh_ports  # noqa: E402
import oh_render  # noqa: E402
from oh_conf import House  # noqa: E402
from oh_integrations import tuya_local  # noqa: E402


def sample_power_house(*, control: bool = True) -> House:
    controls: dict[str, list[str]] = {"observe": ["network_ping", "tuya_local"]}
    if control:
        controls["control"] = ["tuya_local"]
    return House({
        "version": 2,
        "rooms": {"dock": {"label": "Boat Dock", "tag": "Outdoor"}},
        "devices": [
            {
                "id": "dock_aerator",
                "room": "dock",
                "kind": "smart_plug",
                "make": "Tuya",
                "model": "Smart Plug",
                "name": "Dock Aerator",
                "ip": "192.0.2.41",
                "controls": controls,
                "config": {
                    "tuya_local": {
                        "version": "3.5",
                        "product_key": "exampleprod",
                        "switch_dp": 1,
                        "expected_min_watts": 250,
                        "expected_max_watts": 900,
                    }
                },
            }
        ],
    })


class TuyaLocalIntegrationTests(unittest.TestCase):
    def test_validation_accepts_valid_and_rejects_bad_config(self) -> None:
        house = sample_power_house()
        self.assertEqual(oh_inventory.validate(house.data), [])
        self.assertEqual(tuya_local.validate(house.devices[0]), [])

        bad_ver = sample_power_house()
        bad_ver.data["devices"][0]["config"]["tuya_local"]["version"] = "9.9"
        self.assertTrue(any("version" in p for p in tuya_local.validate(bad_ver.devices[0])))

        bad_range = sample_power_house()
        bad_range.data["devices"][0]["config"]["tuya_local"]["expected_min_watts"] = 950
        bad_range.data["devices"][0]["config"]["tuya_local"]["expected_max_watts"] = 200
        self.assertTrue(any("expected_min_watts" in p for p in tuya_local.validate(bad_range.devices[0])))

    def test_openhab_render_items_no_collision_with_network_ping(self) -> None:
        house = sample_power_house(control=True)
        conf = oh_render.build(house)
        self.assertIn("yaml/power.yaml", conf.yaml)
        self.assertIn("yaml/network.yaml", conf.yaml)
        power_items = set(conf.yaml["yaml/power.yaml"].items)
        net_items = set(conf.yaml["yaml/network.yaml"].items)
        # Zero Item collision between network_ping (<id>_online) and tuya_local (<id>_connected).
        self.assertEqual(power_items & net_items, set())
        for name in (
            "dock_aerator_power",
            "dock_aerator_connected",
            "dock_aerator_stale",
            "dock_aerator_has_error",
            "dock_aerator_power_status",
            "dock_aerator_write_state",
            "dock_aerator_power_watts",
            "dock_aerator_current_amps",
            "dock_aerator_voltage_volts",
            "dock_aerator_energy_kwh",
            "dock_aerator_problem",
        ):
            self.assertIn(name, power_items)
        self.assertEqual(tuya_local.HELPER, f"http://127.0.0.1:{oh_ports.POWER_PORT}")

    def test_metrics_alerts_and_grafana_dashboard_conditional(self) -> None:
        house = sample_power_house()
        host = oh_host.load(AREA / "instance/host.yaml")
        rendered = oh_metrics.render(house, host, conf=oh_render.build(house))
        self.assertIn("grafana/dashboards/power.json", rendered)
        prom_yml = rendered["prometheus/prometheus.yml"]
        self.assertIn(power_metrics.JOB, prom_yml)
        self.assertIn(f"127.0.0.1:{oh_ports.POWER_PORT}", prom_yml)

        rules_yml = rendered["prometheus/alerts.yml"]
        for name in (
            "ThermitePowerLoadUnexpected",
            "ThermitePowerDeviceOffline",
            "ThermitePowerDeviceStale",
            "ThermitePowerIndeterminateWrite",
            "thermite:power_online_ratio",
            "thermite:power_total_watts",
        ):
            self.assertIn(name, rules_yml)

        dash = json.loads(rendered["grafana/dashboards/power.json"])
        self.assertEqual(dash["uid"], power_metrics.DASHBOARD_UID)
        self.assertEqual(dash["title"], power_metrics.DASHBOARD_TITLE)
        self.assertEqual(dashboards.UIDS["power"], "thermite-power")
        self.assertIn("ThermitePowerLoadUnexpected", alert_rules.CRITICAL)

        # A house without power devices emits neither the power dashboard nor power scrape job.
        plain = House({
            "version": 2,
            "rooms": {"den": {"label": "Den", "tag": "Room"}},
            "devices": [],
        })
        plain_rendered = oh_metrics.render(plain, host, conf=oh_render.build(plain))
        self.assertNotIn("grafana/dashboards/power.json", plain_rendered)
        self.assertNotIn(power_metrics.JOB, plain_rendered["prometheus/prometheus.yml"])

    def test_js_rule_executes_poll_stale_and_command_in_node(self) -> None:
        house = sample_power_house(control=True)
        conf = oh_render.build(house)
        script = conf.files[tuya_local.rule_path(house.devices[0])]
        driver = """
const vm = require('vm');
const assert = require('assert');
const script = process.env.SCRIPT;
const updates = [];
const rules = [];
const httpCalls = [];
let nextResponse = { status: 200, body: JSON.stringify({
  ok: true, id: 'dock_aerator', commissioned: true, online: true, stale: false,
  has_error: false, write_state: 'idle', switch_on: true,
  power_watts: 540.5, current_amps: 4.5, voltage_volts: 120.1, energy_kwh: 12.34
}) };
const itemState = new Map();
const openhab = {
  rules: { JSRule: (r) => rules.push(r) },
  triggers: {
    GenericCronTrigger: (c) => ({ type: 'cron', c }),
    ItemCommandTrigger: (i) => ({ type: 'cmd', i }),
  },
  items: {
    getItem: (name) => ({
      name,
      get state() { return itemState.get(name) ?? 'NULL'; },
      postUpdate: (v) => { itemState.set(name, String(v)); updates.push([name, String(v)]); },
    }),
  },
};
const Java = {
  type: (cls) => {
    if (cls === 'java.net.URL') {
      return function URL(u) {
        return {
          openConnection: () => ({
            setRequestMethod: (m) => { this._m = m; },
            setConnectTimeout: () => {},
            setReadTimeout: () => {},
            setRequestProperty: () => {},
            setDoOutput: () => {},
            getOutputStream: () => ({ write: () => {}, close: () => {} }),
            getResponseCode: () => nextResponse.status,
            getInputStream: () => ({ readAllBytes: () => Buffer.from(nextResponse.body) }),
            getErrorStream: () => ({ readAllBytes: () => Buffer.from(nextResponse.body) }),
            disconnect: () => {},
          }),
        };
      };
    }
    if (cls === 'java.lang.String') {
      return function JString(bytes) { return String(bytes); };
    }
    if (cls === 'java.lang.System') {
      return { nanoTime: () => BigInt(Date.now()) * 1000000n, currentTimeMillis: () => Date.now() };
    }
    return { MILLISECONDS: { toNanos: (ms) => ms * 1e6 } };
  },
};
const ctx = vm.createContext({
  console: { info() {}, warn() {}, error() {}, debug() {} },
  require: (m) => { if (m === 'openhab') return openhab; throw new Error(m); },
  Java,
  __stubHttp: (url, method, body) => {
    httpCalls.push({ url, method, body });
    return { getStatus: () => nextResponse.status, getContentAsString: () => nextResponse.body };
  },
  Date, JSON, Object, Array, Number, String, Boolean, Math, Error, Map, Set, RegExp,
});
vm.runInContext(script, ctx);
vm.runInContext('thermiteIO.http = __stubHttp;', ctx);
const pollRule = rules.find((r) => r.id && r.id.includes('_poll'));
const cmdRule = rules.find((r) => r.id && r.id.includes('_command'));
assert(pollRule, 'poll rule missing');
assert(cmdRule, 'command rule missing');

pollRule.execute({});
assert.equal(itemState.get('dock_aerator_power'), 'ON');
assert.equal(itemState.get('dock_aerator_power_watts'), '540.5');
assert.equal(itemState.get('dock_aerator_connected'), 'ON');
assert.equal(itemState.get('dock_aerator_power_status'), 'ok');

// Stale snapshot must post UNDEF on telemetry items.
nextResponse = { status: 200, body: JSON.stringify({
  ok: false, id: 'dock_aerator', commissioned: true, online: true, stale: true,
  has_error: false, write_state: 'idle', switch_on: true, power_watts: 540.5
}) };
pollRule.execute({});
assert.equal(itemState.get('dock_aerator_power'), 'UNDEF');
assert.equal(itemState.get('dock_aerator_power_watts'), 'UNDEF');
assert.equal(itemState.get('dock_aerator_stale'), 'ON');
assert.equal(itemState.get('dock_aerator_power_status'), 'stale');

// Command ON/OFF posts to helper and applies snapshot.
nextResponse = { status: 200, body: JSON.stringify({
  ok: true, write_state: 'confirmed',
  device: {
    ok: true, id: 'dock_aerator', commissioned: true, online: true, stale: false,
    has_error: false, write_state: 'confirmed', switch_on: false, power_watts: 0.4
  }
}) };
cmdRule.execute({ itemName: 'dock_aerator_power', receivedCommand: 'OFF' });
assert.equal(itemState.get('dock_aerator_power'), 'OFF');
assert.equal(itemState.get('dock_aerator_write_state'), 'confirmed');
assert(httpCalls.some((c) => c.method === 'POST' && c.url.endsWith('/power/devices/dock_aerator/command')));
"""
        proc = subprocess.run(
            ["node", "-e", driver],
            env={"PATH": "/usr/bin:/bin:/usr/local/bin", "SCRIPT": script},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_deploy_needs_power_gating(self) -> None:
        self.assertTrue(deploy.needs_power(sample_power_house()))
        self.assertFalse(deploy.needs_power(House({"version": 2, "rooms": {}, "devices": []})))


if __name__ == "__main__":
    unittest.main()
