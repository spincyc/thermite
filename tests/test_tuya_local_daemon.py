"""Tests for Tuya Local crypto, TCP protocol v3.1–3.5, PowerService daemon,
HTTP server, Prometheus /metrics, CLI, setup helper, and secret custody."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

from oh_cli import power as power_cli  # noqa: E402
from oh_install import secrets as install_secrets  # noqa: E402
from oh_power import daemon, setup as power_setup, tuya_crypto, tuya_local  # noqa: E402
from oh_power_sim import FakeTuyaPlugServer  # noqa: E402


TEST_KEY = "0123456789abcdef"
TEST_GW_ID = "eb001122334455667788aa"


class TuyaCryptoTests(unittest.TestCase):
    def test_aes128_fips197_appendix_b_vector(self) -> None:
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        pt = bytes.fromhex("3243f6a8885a308d313198a2e0370734")
        expected = bytes.fromhex("3925841d02dc09fbdc118597196a0b32")
        ct = tuya_crypto.aes128_encrypt_block(key, pt)
        self.assertEqual(ct, expected)
        self.assertEqual(tuya_crypto.aes128_decrypt_block(key, ct), pt)

    def test_ecb_pkcs7_roundtrip_and_tamper_rejected(self) -> None:
        key = TEST_KEY.encode("utf-8")
        for msg in (b"", b"a", b"1234567890123456", b'{"dps":{"1":true}}'):
            ct = tuya_crypto.aes128_ecb_encrypt(key, msg)
            self.assertEqual(len(ct) % 16, 0)
            self.assertEqual(tuya_crypto.aes128_ecb_decrypt(key, ct), msg)
        bad = bytearray(tuya_crypto.aes128_ecb_encrypt(key, b"hello"))
        bad[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            tuya_crypto.aes128_ecb_decrypt(key, bytes(bad))

    def test_gcm_roundtrip_and_aad_authentication(self) -> None:
        key = TEST_KEY.encode("utf-8")
        iv = b"123456789012"
        aad = b"\x00\x00\x00\x01\x00\x00\x00\x0a\x00\x00\x00\x20"
        pt = b'{"dps":{"1":true,"19":5400}}'
        ct, tag = tuya_crypto.aes128_gcm_encrypt(key, iv, pt, aad)
        self.assertEqual(len(tag), 16)
        self.assertEqual(tuya_crypto.aes128_gcm_decrypt(key, iv, ct, tag, aad), pt)
        with self.assertRaises(ValueError):
            tuya_crypto.aes128_gcm_decrypt(key, iv, ct, tag, aad + b"\x00")
        bad_tag = bytes([tag[0] ^ 1]) + tag[1:]
        with self.assertRaises(ValueError):
            tuya_crypto.aes128_gcm_decrypt(key, iv, ct, bad_tag, aad)


class TuyaProtocolEndToEndTests(unittest.TestCase):
    def test_all_protocol_versions_status_and_switch(self) -> None:
        for version in ("3.1", "3.3", "3.4", "3.5"):
            with self.subTest(version=version):
                with FakeTuyaPlugServer(
                    gw_id=TEST_GW_ID,
                    local_key=TEST_KEY,
                    version=version,
                    initial_dps={"1": False, "18": 0, "19": 0, "20": 1205, "17": 125},
                ) as plug:
                    client = tuya_local.TuyaLocalClient(
                        plug.host,
                        TEST_GW_ID,
                        TEST_KEY,
                        version=version,
                        port=plug.port,
                        timeout=3.0,
                    )
                    dps = client.status()
                    reading = tuya_local.decode_plug_dps(dps)
                    self.assertIs(reading.switch_on, False)
                    self.assertEqual(reading.voltage_volts, 120.5)

                    dps_on = client.set_dps({"1": True})
                    reading_on = tuya_local.decode_plug_dps(dps_on)
                    self.assertIs(reading_on.switch_on, True)

                    dps_off = client.set_dps({"1": False})
                    self.assertIs(tuya_local.decode_plug_dps(dps_off).switch_on, False)

    def test_wrong_key_raises_auth_error(self) -> None:
        with FakeTuyaPlugServer(gw_id=TEST_GW_ID, local_key=TEST_KEY, version="3.5") as plug:
            client = tuya_local.TuyaLocalClient(
                plug.host,
                TEST_GW_ID,
                "fedcba9876543210",
                version="3.5",
                port=plug.port,
                timeout=2.0,
            )
            with self.assertRaises(tuya_local.TuyaAuthError):
                client.status()

    def test_udp_packet_decoders_6699_and_55aa(self) -> None:
        payload = json.dumps({
            "ip": "192.0.2.41",
            "gwId": TEST_GW_ID,
            "productKey": "examplekey1234",
            "version": "3.5",
        }).encode("utf-8")
        frame6699 = tuya_local.pack_6699(
            1,
            tuya_local.CMD_REQ_DEVINFO,
            struct.pack(">I", 0) + payload,
            tuya_local.UDP_KEY,
            iv=b"0123456789ab",
        )
        decoded = tuya_local.decode_udp_packet(frame6699, "192.0.2.41")
        self.assertIsNotNone(decoded)
        assert decoded is not None
        self.assertEqual(decoded.gw_id, TEST_GW_ID)
        self.assertEqual(decoded.version, "3.5")
        self.assertNotIn(TEST_GW_ID, json.dumps(decoded.to_public_dict(include_ids=False)))
        self.assertEqual(decoded.to_public_dict(include_ids=True)["gw_id"], TEST_GW_ID)

        frame55aa = tuya_local.pack_55aa(
            2,
            tuya_local.CMD_UDP_NEW,
            struct.pack(">I", 0) + tuya_crypto.aes128_ecb_encrypt(tuya_local.UDP_KEY, payload),
        )
        decoded2 = tuya_local.decode_udp_packet(frame55aa, "192.0.2.41")
        self.assertIsNotNone(decoded2)
        assert decoded2 is not None
        self.assertEqual(decoded2.gw_id, TEST_GW_ID)


class PowerServiceAndDaemonTests(unittest.TestCase):
    def test_commission_poll_command_metrics_and_secret_redaction(self) -> None:
        now = [datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)]
        mono = [100.0]

        with tempfile.TemporaryDirectory() as tmp, FakeTuyaPlugServer(
            gw_id=TEST_GW_ID,
            local_key=TEST_KEY,
            version="3.5",
            initial_dps={"1": True, "18": 4500, "19": 5400, "20": 1200, "17": 1842},
        ) as plug:
            secrets_dir = Path(tmp) / "secrets"
            svc = daemon.PowerService(
                secrets_dir,
                clock=lambda: now[0],
                monotonic=lambda: mono[0],
            )
            status, res = svc.commission({
                "device_id": "dock_aerator",
                "ip": plug.host,
                "port": plug.port,
                "gw_id": TEST_GW_ID,
                "local_key": TEST_KEY,
                "version": "3.5",
                "label": "Dock Aerator",
                "room": "dock",
                "room_label": "Boat Dock",
                "expected_min_watts": 250.0,
                "expected_max_watts": 900.0,
                "verify": True,
            })
            self.assertEqual(status, 200)
            self.assertTrue(res["verified"])
            secret_path = secrets_dir / "devices" / "dock_aerator.json"
            self.assertEqual(stat.S_IMODE(secret_path.stat().st_mode), 0o600)

            # Public overview must NEVER expose raw local_key or gw_id.
            ov_text = json.dumps(svc.overview())
            self.assertNotIn(TEST_KEY, ov_text)
            self.assertNotIn(TEST_GW_ID, ov_text)

            dev = svc.get_device("dock_aerator")
            assert dev is not None
            self.assertTrue(dev["online"])
            self.assertTrue(dev["switch_on"])
            self.assertEqual(dev["power_watts"], 540.0)
            self.assertEqual(dev["current_amps"], 4.5)
            self.assertEqual(dev["voltage_volts"], 120.0)
            self.assertEqual(dev["energy_kwh"], 18.42)
            self.assertIsNone(dev["load_warning"])

            # Toggle OFF and verify confirmed outcome + metrics.
            c_status, c_res = svc.command_device("dock_aerator", {"state": "OFF"})
            self.assertEqual(c_status, 200)
            self.assertEqual(c_res["write_state"], "confirmed")
            self.assertFalse(c_res["device"]["switch_on"])

            metrics = svc.metrics_text()
            self.assertIn("thermite_power_helper_up 1", metrics)
            self.assertIn('thermite_power_switch_on{provider="tuya_local",device="dock_aerator"} 0', metrics)
            self.assertIn('thermite_power_expected_min_watts{provider="tuya_local",device="dock_aerator"} 250', metrics)
            self.assertIn('thermite_power_write_outcomes_total{provider="tuya_local",device="dock_aerator",outcome="confirmed"} 1', metrics)
            self.assertNotIn(TEST_KEY, metrics)
            self.assertNotIn(TEST_GW_ID, metrics)

            # Indeterminate write on timeout must NEVER auto-retry.
            class TimeoutClient:
                calls = 0

                def set_dps(self, _dps):
                    TimeoutClient.calls += 1
                    raise tuya_local.TuyaTimeoutError("timed out")

            svc._client_factory = lambda _c: TimeoutClient()
            t_status, t_res = svc.command_device("dock_aerator", {"state": "ON"})
            self.assertEqual(t_status, 504)
            self.assertEqual(t_res["write_state"], "indeterminate")
            self.assertEqual(TimeoutClient.calls, 1)

            # Stale detection after clock advances beyond threshold.
            now[0] = now[0] + timedelta(seconds=300)
            stale_dev = svc.get_device("dock_aerator")
            assert stale_dev is not None
            self.assertTrue(stale_dev["stale"])

    def test_read_only_device_refuses_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = daemon.PowerService(Path(tmp) / "secrets")
            svc.commission({
                "device_id": "ro_plug",
                "ip": "192.0.2.41",
                "gw_id": TEST_GW_ID,
                "local_key": TEST_KEY,
                "version": "3.5",
                "control": False,
                "verify": False,
            })
            code, res = svc.command_device("ro_plug", {"state": "ON"})
            self.assertEqual(code, 403)
            self.assertEqual(res["error"], "read_only")

    def test_http_server_loopback_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeTuyaPlugServer(
            gw_id=TEST_GW_ID,
            local_key=TEST_KEY,
            version="3.5",
            initial_dps={"1": False},
        ) as plug:
            svc = daemon.PowerService(Path(tmp) / "secrets")
            svc.commission({
                "device_id": "dock_plug",
                "ip": plug.host,
                "port": plug.port,
                "gw_id": TEST_GW_ID,
                "local_key": TEST_KEY,
                "version": "3.5",
                "verify": True,
            })

            port_ready: list[int] = []
            stop_ev: list[asyncio.Event] = []
            loop_ref: list[asyncio.AbstractEventLoop] = []

            def run_srv() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_ref.append(loop)
                ev = asyncio.Event()
                stop_ev.append(ev)

                async def main() -> None:
                    server = daemon.PowerHTTPServer(svc, host="127.0.0.1", port=0)
                    await server.start()
                    port_ready.append(server.port)
                    try:
                        await ev.wait()
                    finally:
                        await server.stop()

                loop.run_until_complete(main())
                loop.close()

            th = threading.Thread(target=run_srv, daemon=True)
            th.start()
            while not port_ready:
                pass
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port_ready[0], timeout=5)
                conn.request("GET", "/health")
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                self.assertTrue(json.loads(r.read())["ok"])

                conn.request("GET", "/metrics")
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                self.assertIn(b"thermite_power_helper_up 1", r.read())

                body = json.dumps({"state": "ON"}).encode("utf-8")
                conn.request("POST", "/power/devices/dock_plug/command", body=body, headers={"Content-Type": "application/json"})
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                data = json.loads(r.read())
                self.assertEqual(data["write_state"], "confirmed")
                self.assertTrue(data["device"]["switch_on"])
                conn.close()
            finally:
                loop_ref[0].call_soon_threadsafe(stop_ev[0].set)
                th.join(timeout=3)


class SetupAndSecretsTests(unittest.TestCase):
    def test_setup_upsert_preserves_yaml_comments(self) -> None:
        sample = (
            "version: 2\n"
            "# Site rooms comment\n"
            "rooms:\n"
            "  exterior: {label: Exterior, tag: Outdoor}\n"
            "devices:\n"
            "  - id: existing_cam\n"
            "    room: exterior\n"
            "    kind: camera\n"
            "    make: Example\n"
            "    model: Cam\n"
            "    ip: 192.0.2.10\n"
            "    controls: {observe: [network_ping]}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.yaml"
            path.write_text(sample, encoding="utf-8")
            import oh_conf

            house = oh_conf.House.load(path)
            plug = tuya_local.DiscoveredPlug(
                ip="192.0.2.41",
                gw_id=TEST_GW_ID,
                version="3.5",
                product_key="exampleprod",
            )
            proposals = power_setup.build_proposals(
                house.data,
                [plug],
                room="exterior",
                device_id="dock_aerator",
                name="Dock Aerator",
                writes_enabled=True,
            )
            self.assertEqual(len(proposals), 1)
            self.assertEqual(proposals[0].action, "create")
            changed, _ = power_setup.apply_house_update(path, proposals)
            self.assertTrue(changed)
            text = path.read_text(encoding="utf-8")
            self.assertIn("# Site rooms comment", text)
            self.assertIn("id: dock_aerator", text)
            self.assertIn("product_key: exampleprod", text)
            # Re-running with the same IP reports unchanged without duplicating.
            house2 = oh_conf.House.load(path)
            proposals2 = power_setup.build_proposals(house2.data, [plug], room="exterior")
            self.assertEqual(proposals2[0].action, "unchanged")
            changed2, _ = power_setup.apply_house_update(path, proposals2)
            self.assertFalse(changed2)
            self.assertEqual(path.read_text(encoding="utf-8").count("id: dock_aerator"), 1)

    def test_install_secrets_power_and_cli_commission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "runtime"
            runtime.mkdir()
            staging = root / "staging"
            staging.mkdir(mode=0o700)
            os.chmod(staging, 0o700)
            devices_dir = staging / "devices"
            devices_dir.mkdir(mode=0o700)
            os.chmod(devices_dir, 0o700)
            staged_file = devices_dir / "dock_aerator.json"
            staged_file.write_text(
                json.dumps({
                    "device_id": "dock_aerator",
                    "provider": "tuya_local",
                    "ip": "192.0.2.41",
                    "gw_id": TEST_GW_ID,
                    "local_key": TEST_KEY,
                    "version": "3.5",
                }),
                encoding="utf-8",
            )
            os.chmod(staged_file, 0o600)

            res = install_secrets.install_power(
                runtime,
                source=staging,
                uid=os.geteuid(),
                gid=os.getegid(),
            )
            self.assertTrue(res["installed"])
            installed = runtime / "power" / "secrets" / "devices" / "dock_aerator.json"
            self.assertTrue(installed.is_file())
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o600)
            st = install_secrets.power_status(runtime, uid=os.geteuid(), gid=os.getegid())
            self.assertIn("dock_aerator", st["devices"])
            self.assertTrue(st["devices"]["dock_aerator"]["has_gw_id"])
            self.assertTrue(st["devices"]["dock_aerator"]["has_local_key"])
            self.assertNotIn(TEST_KEY, json.dumps(st))
            self.assertNotIn(TEST_GW_ID, json.dumps(st))

            # CLI commission via local state dir (no live verify, key from env).
            sec_dir = runtime / "power" / "secrets"
            with patch.dict(os.environ, {"TUYA_LOCAL_KEY": TEST_KEY}):
                rc = power_cli.main([
                    "commission",
                    "patio_plug",
                    "--ip", "192.0.2.42",
                    "--gw-id", TEST_GW_ID,
                    "--from-env",
                    "--version", "3.5",
                    "--secrets", str(sec_dir),
                ])
                self.assertEqual(rc, 0)
            self.assertTrue((sec_dir / "devices" / "patio_plug.json").is_file())


if __name__ == "__main__":
    unittest.main()
