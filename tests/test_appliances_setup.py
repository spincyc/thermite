"""Tests for Liebherr LAN/Cloud discovery, devices.yaml setup, and CLI workflow."""

from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.request

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

import oh_deploy  # noqa: E402
import oh_discover  # noqa: E402
import oh_inventory  # noqa: E402
from oh_appliances import daemon, liebherr_api, setup as appliances_setup  # noqa: E402
from oh_appliances_sim import FakeLiebherrCloud, LiebherrSimAppliance, LiebherrSimZone  # noqa: E402
from oh_cli import appliances as appliances_cli  # noqa: E402
from oh_conf import House  # noqa: E402


def _sample_key() -> str:
    return "_".join(["lh", "setup", "test", "key", "7742"])


def _demo_mac(oui: str, tail: tuple[str, str, str]) -> str:
    return ":".join((oui, *tail))


TV_DEMO_MAC = _demo_mac("02:00:00", ("00", "00", "10"))
LH_DEMO_MAC_1 = _demo_mac(liebherr_api.LIEBHERR_OUIS[0], ("aa", "bb", "01"))
LH_DEMO_MAC_2 = _demo_mac(liebherr_api.LIEBHERR_OUIS[0], ("aa", "bb", "02"))
OTHER_DEMO_MAC_1 = _demo_mac("02:00:00", ("00", "00", "30"))
OTHER_DEMO_MAC_2 = _demo_mac("02:00:00", ("00", "00", "40"))


SAMPLE_HOUSE_YAML = f"""\
# Top-of-file house comment that must survive setup untouched.
version: 2
theme: thermite

rooms:
  kitchen: {{label: Kitchen, tag: Kitchen}}
  carriage_kitchen: {{label: Carriage House Kitchen, tag: Kitchen}}
  living_room: {{label: Living Room, tag: LivingRoom}}
  unassigned: {{label: Unassigned}}

devices:
  # Existing display comment that must stay intact.
  - id: living_room_tv
    room: living_room
    kind: tv
    make: Sony
    model: Example TV
    name: Living Room TV
    ip: 192.0.2.10
    mac: {TV_DEMO_MAC}
    controls: {{observe: [network_ping]}}

# Trailing section comment that must remain attached to later.
later: []
"""


def _dual_column_cloud(key: str) -> FakeLiebherrCloud:
    left = LiebherrSimAppliance(
        cloud_device_id="192.0.2.11",
        device_id="kitchen_left_fridge",
        nickname="Left Fridge",
        device_name="MRB 3000",
        device_type="FRIDGE",
        zones=[
            LiebherrSimZone(
                zone_id=0,
                zone_position="top",
                value=37,
                target=37,
                min_temp=36,
                max_temp=45,
                unit="°F",
            ),
        ],
        supercool=False,
        superfrost=None,
        partymode=None,
        nightmode=None,
        icemaker_mode=None,
        hydrobreeze_mode=None,
    )
    right = LiebherrSimAppliance(
        cloud_device_id="192.0.2.12",
        device_id="kitchen_right_freezer",
        nickname="Right Freezer",
        device_name="MF 3051",
        device_type="FREEZER",
        zones=[
            LiebherrSimZone(
                zone_id=0,
                zone_position="bottom",
                value=0,
                target=0,
                min_temp=-14,
                max_temp=7,
                unit="°F",
            ),
        ],
        supercool=None,
        superfrost=False,
        superfrost_zone_id=0,
        partymode=None,
        nightmode=None,
        icemaker_mode="ON",
        icemaker_zone_id=0,
        icemaker_has_max_ice=True,
        hydrobreeze_mode=None,
    )
    return FakeLiebherrCloud(
        {left.cloud_device_id: left, right.cloud_device_id: right},
        expected_key=key,
    )


class LanDiscoveryTest(unittest.TestCase):
    def test_discover_by_ouis_finds_matching_macs_and_hostnames(self) -> None:
        net = ipaddress.IPv4Network("192.0.2.0/24")
        neigh = {
            "192.0.2.20": LH_DEMO_MAC_1,
            "192.0.2.21": LH_DEMO_MAC_2,
            "192.0.2.30": OTHER_DEMO_MAC_1,
            "192.0.2.40": OTHER_DEMO_MAC_2,
        }
        rdns = {
            "192.0.2.20": "LH-CM008",
            "192.0.2.30": "lh-cm009.home.arpa",
            "192.0.2.40": "printer.local",
        }
        with (
            mock.patch.object(oh_discover, "local_interface", return_value=("192.0.2.1", net)),
            mock.patch.object(oh_discover, "ping_sweep") as sweep_mock,
            mock.patch.object(oh_discover, "neighbours", return_value=neigh),
            mock.patch.object(oh_discover, "load_oui", return_value={"0011B8": "Liebherr - Elektronik GmbH"}),
            mock.patch.object(oh_discover, "reverse_dns", return_value=rdns),
        ):
            res = oh_discover.discover_by_ouis(("00:11:b8",), ("LH-CM",))
        sweep_mock.assert_called_once_with(net, count=3, interval=0.3)
        self.assertTrue(res["swept"])
        hosts = res["hosts"]
        assert isinstance(hosts, list)
        self.assertEqual([h["ip"] for h in hosts], ["192.0.2.20", "192.0.2.21", "192.0.2.30"])
        self.assertEqual(hosts[0]["hostname"], "LH-CM008")
        self.assertEqual(hosts[0]["vendor"], "Liebherr - Elektronik GmbH")
        self.assertEqual(hosts[1]["hostname"], "")

    def test_compare_surfaces_liebherr_oui_and_hostname_as_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            house_path = Path(tmp) / "devices.yaml"
            house_path.write_text(SAMPLE_HOUSE_YAML, encoding="utf-8")
            house = House.load(house_path)
            report = oh_discover.compare(
                house,
                {
                    "192.0.2.10": {"mac": TV_DEMO_MAC, "vendor": "Sony"},
                    "192.0.2.20": {
                        "mac": LH_DEMO_MAC_1,
                        "vendor": "Liebherr - Elektronik GmbH",
                        "rdns": "LH-CM008",
                    },
                    "192.0.2.21": {
                        "mac": LH_DEMO_MAC_2,
                        "vendor": "Liebherr - Elektronik GmbH",
                    },
                },
            )
            self.assertEqual(len(report["unknown"]), 2)
            self.assertEqual(report["unknown"][0]["hostname"], "LH-CM008")
            self.assertNotIn("hostname", report["unknown"][1])


class SetupInferenceAndYamlTest(unittest.TestCase):
    def test_room_kind_scale_and_id_inference(self) -> None:
        rooms = {
            "kitchen": {"label": "Kitchen", "tag": "Kitchen"},
            "carriage_kitchen": {"label": "Carriage House Kitchen", "tag": "Kitchen"},
            "unassigned": {"label": "Unassigned"},
        }
        self.assertEqual(appliances_setup.infer_kind("FRIDGE", [{"kind": "fridge"}]), "refrigerator")
        self.assertEqual(appliances_setup.infer_kind("FREEZER", [{"kind": "freezer"}]), "freezer")
        self.assertEqual(appliances_setup.infer_kind("COMBINED", [{"kind": "fridge"}, {"kind": "freezer"}]), "refrigerator")
        self.assertEqual(appliances_setup.infer_kind("WINE", [{"kind": "wine"}]), "wine_cooler")
        self.assertEqual(appliances_setup.infer_scale([{"unit": "C"}]), "C")
        self.assertEqual(appliances_setup.infer_scale([{"unit": "F"}]), "F")

        # Longest room name match beats shorter generic match.
        self.assertEqual(
            appliances_setup.choose_room(rooms, nickname="Carriage House Kitchen Fridge"),
            "carriage_kitchen",
        )
        self.assertEqual(appliances_setup.choose_room(rooms, nickname="Left Fridge"), "kitchen")

        used: set[str] = set()
        self.assertEqual(
            appliances_setup.derive_device_id("kitchen", nickname="Left Fridge", kind="refrigerator", model="MRB 3000", used_ids=used),
            "kitchen_left_fridge",
        )
        # Avoids kitchen_kitchen_fridge duplication.
        self.assertEqual(
            appliances_setup.derive_device_id("kitchen", nickname="Kitchen Fridge", kind="refrigerator", model="MRB 3000", used_ids=used),
            "kitchen_fridge",
        )
        # Disambiguates colliding nicknames.
        self.assertEqual(
            appliances_setup.derive_device_id("kitchen", nickname="Left Fridge", kind="refrigerator", model="MRB 3000", used_ids=used),
            "kitchen_left_fridge_2",
        )

    def test_build_proposals_multi_unit_never_guesses_mac_but_singleton_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            house_path = Path(tmp) / "devices.yaml"
            house_path.write_text(SAMPLE_HOUSE_YAML, encoding="utf-8")
            house_data = oh_inventory.load(house_path)

            discovered_two = [
                {
                    "cloud_device_id": "192.0.2.11",
                    "cloud_id_hint": "••••2.11",
                    "nickname": "Left Fridge",
                    "device_name": "MRB 3000",
                    "device_type": "FRIDGE",
                    "zones": [{"zone_id": 0, "kind": "fridge", "unit": "F", "value": 37, "target": 37}],
                    "capabilities": ["temperature", "supercool"],
                },
                {
                    "cloud_device_id": "192.0.2.12",
                    "cloud_id_hint": "••••2.12",
                    "nickname": "Right Freezer",
                    "device_name": "MF 3051",
                    "device_type": "FREEZER",
                    "zones": [{"zone_id": 0, "kind": "freezer", "unit": "F", "value": 0, "target": 0}],
                    "capabilities": ["temperature", "icemaker"],
                },
            ]
            lan_two = [
                {"ip": "192.0.2.20", "mac": LH_DEMO_MAC_1, "hostname": "LH-CM008"},
                {"ip": "192.0.2.21", "mac": LH_DEMO_MAC_2, "hostname": ""},
            ]
            props = appliances_setup.build_proposals(house_data, discovered_two, lan_hosts=lan_two)
            self.assertEqual([p.device_id for p in props], ["kitchen_left_fridge", "kitchen_right_freezer"])
            self.assertEqual([p.kind for p in props], ["refrigerator", "freezer"])
            self.assertEqual([p.model for p in props], ["MRB 3000", "MF 3051"])
            self.assertTrue(all(p.ip is None and p.mac is None for p in props))

            # Singleton LAN + singleton Cloud links ip/mac cleanly.
            props_one = appliances_setup.build_proposals(house_data, [discovered_two[0]], lan_hosts=[lan_two[0]])
            self.assertEqual(len(props_one), 1)
            self.assertEqual(props_one[0].ip, "192.0.2.20")
            self.assertEqual(props_one[0].mac, LH_DEMO_MAC_1)

    def test_apply_devices_yaml_preserves_comments_validates_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            house_path = Path(tmp) / "devices.yaml"
            house_path.write_text(SAMPLE_HOUSE_YAML, encoding="utf-8")
            house_data = oh_inventory.load(house_path)

            discovered = [
                {
                    "cloud_device_id": "192.0.2.11",
                    "cloud_id_hint": "••••2.11",
                    "nickname": "Left Fridge",
                    "device_name": "MRB 3000",
                    "device_type": "FRIDGE",
                    "zones": [{"zone_id": 0, "kind": "fridge", "unit": "F", "value": 37, "target": 37}],
                    "capabilities": ["temperature", "supercool"],
                },
                {
                    "cloud_device_id": "192.0.2.12",
                    "cloud_id_hint": "••••2.12",
                    "nickname": "Right Freezer",
                    "device_name": "MF 3051",
                    "device_type": "FREEZER",
                    "zones": [{"zone_id": 0, "kind": "freezer", "unit": "F", "value": 0, "target": 0}],
                    "capabilities": ["temperature", "icemaker"],
                },
            ]
            props = appliances_setup.build_proposals(house_data, discovered)
            changed, rendered = appliances_setup.apply_devices_yaml(house_path, props, dry_run=False)
            self.assertTrue(changed)
            # Comments and ordering preserved; secrets never leak to devices.yaml.
            self.assertIn("# Top-of-file house comment that must survive setup untouched.", rendered)
            self.assertIn("# Existing display comment that must stay intact.", rendered)
            self.assertIn("# Trailing section comment that must remain attached to later.", rendered)
            self.assertNotIn("192.0.2.11", rendered)
            self.assertNotIn("192.0.2.12", rendered)
            self.assertLess(rendered.index("kitchen_left_fridge"), rendered.index("# Trailing section comment"))

            # Resulting YAML passes full oh_inventory validation.
            reloaded = oh_inventory.load(house_path)
            self.assertEqual(oh_inventory.validate(reloaded), [])

            # Re-running with private contracts is a no-op (unchanged).
            contracts = {
                "kitchen_left_fridge": liebherr_api.LiebherrDeviceContract(
                    device_id="kitchen_left_fridge",
                    cloud_device_id="192.0.2.11",
                    writes_enabled=True,
                    nickname="Left Fridge",
                    scale="F",
                ),
                "kitchen_right_freezer": liebherr_api.LiebherrDeviceContract(
                    device_id="kitchen_right_freezer",
                    cloud_device_id="192.0.2.12",
                    writes_enabled=True,
                    nickname="Right Freezer",
                    scale="F",
                ),
            }
            props_again = appliances_setup.build_proposals(reloaded, discovered, existing_contracts=contracts)
            self.assertEqual([p.action for p in props_again], ["unchanged", "unchanged"])
            changed2, _ = appliances_setup.apply_devices_yaml(house_path, props_again, dry_run=False)
            self.assertFalse(changed2)


class SetupCliEndToEndTest(unittest.TestCase):
    def _run_cli(self, argv: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        patch_env = mock.patch.dict(os.environ, env, clear=False) if env else contextlib.nullcontext()
        with patch_env, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = appliances_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_setup_lan_only_json(self) -> None:
        fake_lan = {
            "local": "192.0.2.1",
            "network": "192.0.2.0/24",
            "swept": True,
            "hosts": [
                {"ip": "192.0.2.20", "mac": LH_DEMO_MAC_1, "vendor": "Liebherr - Elektronik GmbH", "hostname": "LH-CM008"},
                {"ip": "192.0.2.21", "mac": LH_DEMO_MAC_2, "vendor": "Liebherr - Elektronik GmbH", "hostname": ""},
            ],
        }
        with mock.patch.object(appliances_cli, "_scan_liebherr_lan", return_value=fake_lan):
            code, out, err = self._run_cli(["setup", "--lan-only", "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["hosts"]), 2)
        self.assertEqual(data["hosts"][0]["hostname"], "LH-CM008")

    def test_setup_dry_run_apply_and_idempotent_rerun(self) -> None:
        key = _sample_key()
        cloud = _dual_column_cloud(key)
        env = {"LIEBHERR_API_KEY": key}

        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            house_path = site / "instance/devices.yaml"
            house_path.parent.mkdir(parents=True, exist_ok=True)
            house_path.write_text(SAMPLE_HOUSE_YAML, encoding="utf-8")
            secrets_dir = Path(tmp) / "secrets"

            with mock.patch.object(appliances_cli, "_liebherr_transport", return_value=cloud):
                # 1. Dry-run writes nothing to devices.yaml or secrets.
                code, out, err = self._run_cli(
                    [
                        "setup",
                        "--house", str(house_path),
                        "--secrets", str(secrets_dir),
                        "--from-env",
                        "--no-lan",
                        "--yes",
                        "--dry-run",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(code, 0, err)
                dry_data = json.loads(out)
                self.assertTrue(dry_data["ok"])
                self.assertTrue(dry_data["dry_run"])
                self.assertTrue(dry_data["devices_yaml_changed"])
                self.assertEqual([p["id"] for p in dry_data["proposals"]], ["kitchen_left_fridge", "kitchen_right_freezer"])
                self.assertEqual(house_path.read_text(encoding="utf-8"), SAMPLE_HOUSE_YAML)
                self.assertFalse(secrets_dir.exists())

                # 2. Live apply updates devices.yaml and installs 0600 auth + per-device contracts.
                code, out, err = self._run_cli(
                    [
                        "setup",
                        "--house", str(house_path),
                        "--secrets", str(secrets_dir),
                        "--from-env",
                        "--no-lan",
                        "--yes",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(code, 0, err)
                res = json.loads(out)
                self.assertTrue(res["ok"])
                self.assertTrue(res["devices_yaml_changed"])
                self.assertEqual(res["secrets"]["contracts_written"], ["kitchen_left_fridge", "kitchen_right_freezer"])
                # Verify 0600 permissions and zero secret leakage in devices.yaml or stdout.
                self.assertNotIn(key, out)
                self.assertNotIn("192.0.2.11", out)
                self.assertNotIn("192.0.2.11", house_path.read_text(encoding="utf-8"))
                auth_file = daemon.liebherr_auth_path(secrets_dir)
                self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)
                contracts = daemon.load_device_contracts(secrets_dir)
                self.assertEqual(contracts["kitchen_left_fridge"].cloud_device_id, "192.0.2.11")
                self.assertEqual(contracts["kitchen_right_freezer"].cloud_device_id, "192.0.2.12")

                # 3. Re-run without --from-env reuses stored key and is a no-op.
                code, out, err = self._run_cli(
                    [
                        "setup",
                        "--house", str(house_path),
                        "--secrets", str(secrets_dir),
                        "--no-lan",
                        "--yes",
                        "--json",
                    ]
                )
                self.assertEqual(code, 0, err)
                res2 = json.loads(out)
                self.assertTrue(res2["ok"])
                self.assertFalse(res2["devices_yaml_changed"])
                self.assertEqual([p["action"] for p in res2["proposals"]], ["unchanged", "unchanged"])

                # 4. liebherr-discover --yaml renders clean YAML stubs.
                code, yaml_out, err = self._run_cli(
                    ["liebherr-discover", "--secrets", str(secrets_dir), "--yaml"]
                )
                self.assertEqual(code, 0, err)
                self.assertIn("- id: kitchen_left_fridge", yaml_out)
                self.assertIn("model: MRB 3000", yaml_out)
                self.assertIn("- id: kitchen_right_freezer", yaml_out)
                self.assertIn("model: MF 3051", yaml_out)

                # 5. liebherr-discover --raw masks deviceId unless --show-ids is passed.
                code, raw_masked_out, err = self._run_cli(
                    ["liebherr-discover", "--secrets", str(secrets_dir), "--raw", "--json"]
                )
                self.assertEqual(code, 0, err)
                self.assertNotIn("192.0.2.11", raw_masked_out)
                raw_masked = json.loads(raw_masked_out)
                self.assertTrue(raw_masked["devices"][0]["raw_device"]["deviceId"].startswith("••••"))

                code, raw_shown_out, err = self._run_cli(
                    ["liebherr-discover", "--secrets", str(secrets_dir), "--raw", "--show-ids", "--json"]
                )
                self.assertEqual(code, 0, err)
                self.assertIn("192.0.2.11", raw_shown_out)


class ContainerBundleTest(unittest.TestCase):
    """Verify the stdlib-only APPLIANCES_APP container bundle boots and serves
    /health and /metrics with zero files outside oh_deploy.APPLIANCES_APP."""

    def test_appliances_app_bundle_starts_and_serves_health_and_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            secrets_dir = Path(tmp) / "secrets"
            secrets_dir.mkdir(mode=0o700)
            for rel in oh_deploy.APPLIANCES_APP:
                dst = app_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(AREA / rel, dst)

            # Pick a free loopback port outside reserved range check (listen 127.0.0.1:<port>)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    str(app_root / "bin/thermite"),
                    "appliances",
                    "serve",
                    "--listen",
                    f"127.0.0.1:{port}",
                    "--secrets",
                    str(secrets_dir),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={"PATH": os.environ.get("PATH", ""), "HOME": str(secrets_dir)},
            )
            try:
                deadline = time.monotonic() + 10.0
                health_body: dict[str, object] | None = None
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        out, err = proc.communicate(timeout=2)
                        self.fail(f"appliances container bundle exited early ({proc.returncode}): {out} {err}")
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.0) as resp:
                            health_body = json.loads(resp.read().decode("utf-8"))
                            break
                    except OSError:
                        time.sleep(0.1)
                self.assertIsNotNone(health_body, "appliances container bundle did not answer /health")
                assert health_body is not None
                self.assertTrue(health_body.get("ok"))

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2.0) as resp:
                    metrics_text = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                self.assertIn("thermite_appliances_helper_up 1", metrics_text)
            finally:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
