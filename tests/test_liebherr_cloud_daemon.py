"""Offline unit and integration tests for Liebherr SmartDevice HomeAPI client,
localhost appliances helper daemon, Prometheus /metrics, FakeLiebherrCloud
simulator, and appliances CLI subcommands."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

import oh_appliances_sim  # noqa: E402
import oh_integrations  # noqa: E402
import oh_secrets  # noqa: E402
from oh_appliances import daemon, liebherr_api  # noqa: E402
from oh_cli import appliances as appliances_cli  # noqa: E402
from oh_integrations import _hooks as oh_integration_hooks  # noqa: E402


@contextlib.contextmanager
def _with_liebherr_integration_stub():
    """Allow House.load(devices.yaml) in isolated lane tests before oh_integrations.liebherr_cloud lands."""
    if "liebherr_cloud" in oh_integrations.allowed().get("observe", ()):
        yield
        return

    import types

    from oh_shape import NUMBER, TEXT, Key

    stub = types.ModuleType("oh_integrations.liebherr_cloud")
    stub.NAME = "liebherr_cloud"  # type: ignore[attr-defined]
    stub.PHASE = "observe"  # type: ignore[attr-defined]
    stub.CONTROL = True  # type: ignore[attr-defined]
    stub.NEEDS_IP = False  # type: ignore[attr-defined]
    stub.DEVICE_KEYS = {  # type: ignore[attr-defined]
        "scale": Key(TEXT, "temperature scale"),
        "nickname": Key(TEXT, "appliance nickname"),
        "poll_interval_s": Key(NUMBER, "poll interval"),
    }
    stub.HOUSE_KEYS = {}  # type: ignore[attr-defined]
    stub.validate = lambda _device: []  # type: ignore[attr-defined]
    stub.__getattr__ = oh_integration_hooks.absent  # type: ignore[method-assign]
    with mock.patch.object(oh_integrations, "REGISTRY", (*oh_integrations.REGISTRY, stub)):
        yield


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read().decode("utf-8"))
        finally:
            err.close()
        return err.code, body


def _http_text(url: str) -> tuple[int, str, str]:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        ctype = resp.headers.get("Content-Type", "")
        return resp.status, ctype, resp.read().decode("utf-8")


_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([^\s]+)$")
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def _parse_prom(text: str) -> tuple[dict[str, str], dict[str, list[tuple[dict[str, str], float]]]]:
    types: dict[str, str] = {}
    series: dict[str, list[tuple[dict[str, str], float]]] = {}
    seen_keys: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
    for line in text.splitlines():
        if not line or line.startswith("# HELP "):
            continue
        if line.startswith("# TYPE "):
            parts = line.split()
            types[parts[2]] = parts[3]
            continue
        match = _SAMPLE_RE.match(line)
        assert match is not None, f"malformed prometheus line: {line!r}"
        name, raw_labels, raw_val = match.group(1), match.group(2) or "", match.group(3)
        labels: dict[str, str] = {}
        if raw_labels:
            for lm in _LABEL_RE.finditer(raw_labels):
                labels[lm.group(1)] = lm.group(2).replace('\\"', '"').replace("\\\\", "\\")
        key = (name, tuple(sorted(labels.items())))
        assert key not in seen_keys, f"duplicate prometheus series: {key}"
        seen_keys.add(key)
        series.setdefault(name, []).append((labels, float(raw_val)))
    return types, series


def _find_metric(
    series: dict[str, list[tuple[dict[str, str], float]]],
    name: str,
    **expected_labels: str,
) -> list[tuple[dict[str, str], float]]:
    return [
        (labels, val)
        for labels, val in series.get(name, ())
        if all(labels.get(k) == v for k, v in expected_labels.items())
    ]


def _make_sample_key(tag: str = "abcd") -> str:
    return "-".join(("sim", "liebherr", "cred", tag))


class LiebherrApiWireTests(unittest.TestCase):
    def test_https_endpoint_allowlist(self):
        transport = liebherr_api.LiebherrHTTPS(timeout=5.0)
        # Approved paths are recognized; verify invalid ones are refused before any I/O.
        self.assertTrue(liebherr_api._is_approved_path("GET", "/v1/devices"))
        self.assertTrue(liebherr_api._is_approved_path("GET", "/v1/devices/192.0.2.99/controls"))
        self.assertTrue(liebherr_api._is_approved_path("POST", "/v1/devices/192.0.2.99/controls/temperature"))
        self.assertTrue(liebherr_api._is_approved_path("POST", "/v1/devices/192.0.2.99/controls/biofreshplus"))

        for method, target, body in (
            ("GET", "https://example.invalid/v1/devices", None),
            ("GET", "http://home-api.smartdevice.liebherr.com/v1/devices", None),
            ("DELETE", "/v1/devices/192.0.2.99/controls", None),
            ("PUT", "/v1/devices/192.0.2.99/controls/temperature", b"{}"),
            ("GET", "/v1/devices", b"unexpected"),
            ("GET", "/v1/devices/../secrets/controls", None),
            ("GET", "/v1/devices/192.0.2.99/controls?foo=bar", None),
            ("POST", "/v1/devices/192.0.2.99/controls/BadUpperCase", b"{}"),
            ("GET", "/v2/devices", None),
        ):
            with self.subTest(method=method, target=target), self.assertRaises(ValueError):
                transport(method, target, {}, body)

    def test_auth_header_uses_api_key_never_bearer(self):
        key_val = _make_sample_key("9876")
        cloud = oh_appliances_sim.FakeLiebherrCloud(expected_key=key_val)
        client = liebherr_api.LiebherrClient(cloud, lambda: key_val)
        devices = client.list_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].nickname, "Kitchen Fridge")
        self.assertEqual(len(cloud.seen_header_names), 1)
        hdrs = cloud.seen_header_names[0]
        self.assertIn(liebherr_api._HEADER_API_KEY, hdrs)
        self.assertNotIn("authorization", hdrs)

    def test_dynamic_parsing_combi_and_multizone_wine_with_none_temp(self):
        # 1. Default Fahrenheit fridge-freezer combi.
        cloud = oh_appliances_sim.FakeLiebherrCloud()
        key_val = cloud.expected_key or ""
        contract = oh_appliances_sim.default_liebherr_contracts()[next(iter(oh_appliances_sim.default_liebherr_contracts()))]
        client = liebherr_api.LiebherrClient(cloud, lambda: key_val, contracts=(contract,))
        info = client.list_devices()[0]
        snap = client.poll_device(contract, device_info=info)

        self.assertEqual(len(snap.zones), 2)
        self.assertEqual(snap.zones[0].kind, "fridge")
        self.assertEqual(snap.zones[0].label, "Fridge")
        self.assertEqual(snap.zones[0].unit, "F")
        self.assertEqual(snap.zones[0].raw_unit, "°F")
        self.assertEqual(snap.zones[1].kind, "freezer")
        self.assertEqual(snap.zones[1].label, "Freezer")
        self.assertEqual(snap.zones[1].value, 0.0)
        self.assertEqual(snap.icemaker[0].supported_modes, ("OFF", "ON", "MAX_ICE"))
        self.assertEqual(snap.hydrobreeze[0].supported_modes, ("OFF", "LOW", "MEDIUM", "HIGH"))
        self.assertIn("supercool", snap.capabilities)
        self.assertIn("superfrost", snap.capabilities)
        self.assertIn("partymode", snap.capabilities)
        self.assertIn("nightmode", snap.capabilities)

        # 2. Multi-zone Celsius wine cooler with None measured value + BioFreshPlus + PresentationLight + AutoDoor.
        wine_raw = [
            {"zoneId": 0, "zonePosition": "top", "name": "temperature", "type": "TemperatureControl", "value": None, "target": 12, "min": 5, "max": 20, "unit": "°C"},
            {"zoneId": 1, "zonePosition": "middle", "name": "temperature", "type": "TemperatureControl", "value": 14, "target": 14, "min": 5, "max": 20, "unit": "°C"},
            {"zoneId": 2, "zonePosition": "bottom", "name": "temperature", "type": "TemperatureControl", "value": 16, "target": 16, "min": 5, "max": 20, "unit": "°C"},
            {"name": "presentationlight", "type": "PresentationLightControl", "target": 3, "max": 5},
            {"zoneId": 0, "zonePosition": "top", "name": "icemaker", "type": "IceMaker", "iceMakerMode": "OFF", "hasMaxIce": False},
            {"zoneId": 0, "zonePosition": "top", "name": "biofreshplus", "type": "BioFreshPlusControl", "currentMode": "ZERO_ZERO", "supportedModes": ["ZERO_ZERO", "ZERO_MINUS_TWO"]},
            {"zoneId": 0, "zonePosition": "top", "name": "autodoor", "type": "AutoDoor", "value": False, "state": "CLOSED"},
            {"name": "sabbathmode", "type": "ToggleControl", "value": True},
            {"name": "dooralarm", "type": "AlarmControl", "value": True},
        ]
        wine_info = liebherr_api.LiebherrDeviceInfo(
            cloud_device_id="192.0.2.98",
            nickname="Cellar Wine",
            device_name="WTes 5872",
            device_type="WINE",
        )
        wine_snap = liebherr_api.parse_controls_snapshot(
            wine_raw,
            cloud_device_id="192.0.2.98",
            device_id="cellar_wine",
            info=wine_info,
            default_scale="C",
        )
        self.assertEqual([z.label for z in wine_snap.zones], ["Top Wine", "Middle Wine", "Bottom Wine"])
        self.assertEqual([z.zone_key for z in wine_snap.zones], ["wine_top", "wine_middle", "wine_bottom"])
        self.assertIsNone(wine_snap.zones[0].value)
        self.assertEqual(wine_snap.zones[0].raw_unit, "°C")
        self.assertEqual(wine_snap.zones[0].unit, "C")
        self.assertEqual(wine_snap.icemaker[0].supported_modes, ("OFF", "ON"))
        self.assertEqual(wine_snap.biofreshplus[0].supported_modes, ("ZERO_ZERO", "ZERO_MINUS_TWO"))
        assert wine_snap.presentation_light is not None
        self.assertEqual(wine_snap.presentation_light.target, 3)
        self.assertEqual(wine_snap.presentation_light.max_value, 5)
        self.assertFalse(wine_snap.autodoor[0].value)
        sabbath = wine_snap.toggle_by_name("sabbathmode")
        assert sabbath is not None
        self.assertTrue(sabbath.value)
        self.assertTrue(wine_snap.alarms["door"])
        self.assertFalse(wine_snap.alarms["temp"])

    def test_writes_echo_exact_unit_enforce_bounds_accept_200_202_204_and_never_retry(self):
        app = oh_appliances_sim.LiebherrSimAppliance(
            cloud_device_id="192.0.2.23",
            device_id="pantry_fridge",
            nickname="Pantry Fridge",
            device_type="COMBI",
            zones=[
                oh_appliances_sim.LiebherrSimZone(zone_id=0, zone_position="top", value=4, target=4, min_temp=2, max_temp=9, unit="C"),
                oh_appliances_sim.LiebherrSimZone(zone_id=1, zone_position="bottom", value=-18, target=-18, min_temp=-26, max_temp=-15, unit="C"),
            ],
            icemaker_mode="OFF",
            icemaker_has_max_ice=False,
            hydrobreeze_mode="OFF",
            biofreshplus_mode="ZERO_ZERO",
            presentationlight_target=1,
            presentationlight_max=4,
            autodoor_value=False,
        )
        cloud = oh_appliances_sim.FakeLiebherrCloud({app.cloud_device_id: app})
        contract = liebherr_api.LiebherrDeviceContract(
            device_id="pantry_fridge",
            cloud_device_id="192.0.2.23",
            writes_enabled=True,
            nickname="Pantry Fridge",
            scale="C",
        )
        client = liebherr_api.LiebherrClient(cloud, lambda: cloud.expected_key or "", contracts=(contract,), writes_enabled=True)
        snap = client.poll_device(contract)

        # Accept 200, 202, 204 and echo exact raw_unit ("C", not "°C").
        for status_code, target_temp in ((200, 5), (202, 6), (204, 7)):
            cloud.write_status = status_code
            ack = client.send_control("pantry_fridge", snap, "temperature", zone_id=0, target=target_temp)
            self.assertEqual(dict(ack.payload), {"zoneId": 0, "target": target_temp, "unit": "C"})
        self.assertEqual(app.zones[0].target, 7)

        # Bounds enforced strictly before hitting transport.
        before = len(cloud.requests)
        with self.assertRaises(ValueError):
            client.send_control("pantry_fridge", snap, "temperature", zone_id=0, target=1)
        with self.assertRaises(ValueError):
            client.send_control("pantry_fridge", snap, "temperature", zone_id=0, target=10)
        with self.assertRaises(ValueError):
            # hasMaxIce=False rejects MAX_ICE!
            client.send_control("pantry_fridge", snap, "icemaker", zone_id=1, mode="MAX_ICE")
        with self.assertRaises(ValueError):
            client.send_control("pantry_fridge", snap, "hydrobreeze", zone_id=0, mode="TURBO")
        with self.assertRaises(ValueError):
            client.send_control("pantry_fridge", snap, "presentationlight", target=5)
        self.assertEqual(len(cloud.requests), before)

        # Exact payload shapes for all control types.
        client.send_control("pantry_fridge", snap, "supercool", value=True)
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/supercool", {"zoneId": 0, "value": True}))
        client.send_control("pantry_fridge", snap, "partymode", value=True)
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/partymode", {"value": True}))
        client.send_control("pantry_fridge", snap, "icemaker", mode="ON")
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/icemaker", {"zoneId": 1, "iceMakerMode": "ON"}))
        client.send_control("pantry_fridge", snap, "hydrobreeze", mode="HIGH")
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/hydrobreeze", {"zoneId": 0, "hydroBreezeMode": "HIGH"}))
        client.send_control("pantry_fridge", snap, "biofreshplus", mode="ZERO_MINUS_TWO")
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/biofreshplus", {"zoneId": 0, "bioFreshPlusMode": "ZERO_MINUS_TWO"}))
        client.send_control("pantry_fridge", snap, "presentationlight", target=4)
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/presentationlight", {"target": 4}))
        client.send_control("pantry_fridge", snap, "autodoor", value=True)
        self.assertEqual(cloud.requests[-1], ("POST", "/v1/devices/192.0.2.23/controls/autodoor", {"zoneId": 0, "value": True}))

        # Indeterminate 500 and timeout are NEVER retried.
        for fault in ("http_500", "timeout"):
            cloud.next_write_fault = fault
            count_before = len(cloud.requests)
            with self.assertRaises(liebherr_api.LiebherrError) as ctx:
                client.send_control("pantry_fridge", snap, "temperature", zone_id=0, target=4)
            self.assertTrue(ctx.exception.indeterminate)
            self.assertEqual(len(cloud.requests), count_before + 1)

    def test_auth_session_0600_masking_and_two_strike_circuit_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "sec" / "liebherr.json"
            session = liebherr_api.LiebherrAuthSession(auth_path, max_failures=2)
            raw_key = _make_sample_key("wxyz")
            session.save_key(raw_key)

            self.assertEqual(stat.S_IMODE(auth_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(auth_path.parent.stat().st_mode), 0o700)
            summary = session.status_summary()
            self.assertTrue(summary["configured"])
            self.assertEqual(summary["key_hint"], "••••wxyz")
            self.assertFalse(summary["auth_circuit_open"])
            self.assertNotIn(raw_key, repr(session))
            self.assertNotIn(raw_key, json.dumps(summary))

            cloud = oh_appliances_sim.FakeLiebherrCloud(expected_key=_make_sample_key("different"))
            client = liebherr_api.LiebherrClient(cloud, session)

            # Strike 1 -> 401 unauthorized.
            with self.assertRaises(liebherr_api.LiebherrError) as e1:
                client.list_devices()
            self.assertEqual(e1.exception.code, "unauthorized")
            self.assertFalse(session.auth_circuit_open)
            self.assertEqual(len(cloud.requests), 1)

            # Strike 2 -> trips circuit breaker!
            with self.assertRaises(liebherr_api.LiebherrError) as e2:
                client.list_devices()
            self.assertEqual(e2.exception.code, "auth_circuit_open")
            self.assertTrue(session.auth_circuit_open)
            self.assertEqual(len(cloud.requests), 2)

            # Strike 3 -> blocked locally, zero additional cloud traffic!
            with self.assertRaises(liebherr_api.LiebherrError) as e3:
                client.list_devices()
            self.assertEqual(e3.exception.code, "auth_circuit_open")
            self.assertEqual(len(cloud.requests), 2)

            # Updating key on disk resets circuit breaker automatically.
            new_key = _make_sample_key("different")
            daemon.write_liebherr_auth(auth_path.parent, new_key)
            self.assertFalse(session.auth_circuit_open)
            self.assertEqual(len(client.list_devices()), 1)

    def test_rate_limit_retry_after_and_exponential_backoff(self):
        now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(liebherr_api._parse_retry_after("120", now), 120)
        self.assertEqual(liebherr_api._parse_retry_after("99999", now), 1800)
        http_date = "Wed, 09 Dec 2026 12:05:00 GMT"
        self.assertEqual(liebherr_api._parse_retry_after(http_date, now), 300)

        self.assertEqual(liebherr_api.compute_backoff_seconds(1, retry_after=75), 75.0)
        self.assertEqual(liebherr_api.compute_backoff_seconds(1, None, base_s=60.0), 60.0)
        self.assertEqual(liebherr_api.compute_backoff_seconds(2, None, base_s=60.0), 120.0)
        self.assertEqual(liebherr_api.compute_backoff_seconds(10, None, base_s=60.0), 1800.0)

        cloud = oh_appliances_sim.FakeLiebherrCloud()
        cloud.next_read_fault = "http_429"
        cloud.retry_after = "90"
        client = liebherr_api.LiebherrClient(cloud, lambda: cloud.expected_key or "", now=lambda: now)
        with self.assertRaises(liebherr_api.LiebherrError) as ctx:
            client.list_devices()
        self.assertEqual(ctx.exception.code, "rate_limited")
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.retry_after, 90)

    def test_match_cloud_device_tiers_and_fail_closed_ties(self):
        d_fridge = liebherr_api.LiebherrDeviceInfo("192.0.2.11", "Kitchen Fridge", "CBNsda 5753", "COMBI")
        d_wine = liebherr_api.LiebherrDeviceInfo("192.0.2.22", "Cellar Wine", "WTes 5872", "WINE")
        d_fridge2 = liebherr_api.LiebherrDeviceInfo("192.0.2.33", "Pantry Fridge", "CBNsda 5753", "COMBI")

        # 1. Case-insensitive nickname match.
        matched = liebherr_api.match_cloud_device([d_fridge, d_wine, d_fridge2], device_id="fridge_a", nickname="kitchen fridge", kind="refrigerator")
        self.assertEqual(matched, d_fridge)

        # 2. Unique kind match.
        matched_wine = liebherr_api.match_cloud_device([d_fridge, d_wine], device_id="my_cellar", nickname=None, kind="wine_cooler")
        self.assertEqual(matched_wine, d_wine)

        # 3. Single-device fallback when only 1 cloud device exists.
        matched_only = liebherr_api.match_cloud_device([d_fridge], device_id="appliance_one", nickname="Other Name", kind=None)
        self.assertEqual(matched_only, d_fridge)

        # 4. Ambiguous kind tie fails closed!
        with self.assertRaises(ValueError):
            liebherr_api.match_cloud_device([d_fridge, d_fridge2], device_id="some_fridge", nickname=None, kind="refrigerator")

        # 5. Respects taken_ids.
        matched_remaining = liebherr_api.match_cloud_device(
            [d_fridge, d_fridge2],
            device_id="some_fridge",
            nickname=None,
            kind="refrigerator",
            taken_ids={"192.0.2.11"},
        )
        self.assertEqual(matched_remaining, d_fridge2)


class AppliancesDaemonTests(unittest.TestCase):
    def test_health_overview_device_payload_and_secret_hygiene(self):
        secret_key = _make_sample_key("priv")
        now_box = [datetime(2026, 12, 9, 15, 0, 0, tzinfo=timezone.utc)]
        with oh_appliances_sim.LiebherrServer(key_value=secret_key, now=lambda: now_box[0]) as server:
            code, health = _http_json(f"{server.url}/health")
            self.assertEqual(code, 200)
            self.assertEqual(health, {"ok": True, "commissioned": 1, "liebherr_devices": 1, "auth_circuit_open": False})

            code_ov, ov = _http_json(f"{server.url}/liebherr/overview")
            self.assertEqual(code_ov, 200)
            self.assertTrue(ov["ok"])
            self.assertEqual(ov["provider"], "liebherr_cloud")
            self.assertIn("kitchen_fridge", ov["devices"])

            code_dev, dev = _http_json(f"{server.url}/liebherr/devices/kitchen_fridge")
            self.assertEqual(code_dev, 200)
            self.assertTrue(dev["ok"])
            self.assertTrue(dev["online"])
            self.assertFalse(dev["stale"])
            self.assertEqual(dev["primary_temp"], 38.0)
            self.assertEqual(dev["primary_target"], 38.0)
            self.assertEqual(dev["secondary_temp"], 0.0)
            self.assertEqual(dev["secondary_target"], 0.0)
            self.assertFalse(dev["supercool"])
            self.assertFalse(dev["superfrost"])
            self.assertFalse(dev["partymode"])
            self.assertFalse(dev["nightmode"])
            self.assertFalse(dev["door_alarm"])
            self.assertFalse(dev["temp_alarm"])
            self.assertEqual(dev["icemaker"], "ON")
            self.assertEqual(dev["hydrobreeze"], "LOW")
            self.assertEqual(len(dev["zones"]), 2)
            self.assertIn("temperature", dev["capabilities"])

            # Unknown/uncommissioned device returns 404.
            code_404, missing = _http_json(f"{server.url}/liebherr/devices/uncommissioned_unit")
            self.assertEqual(code_404, 404)
            self.assertFalse(missing["commissioned"])
            self.assertEqual(missing["error"], "not_commissioned")

            # Metrics & logs & HTTP payloads NEVER leak API key or cloud_device_id.
            mcode, mtype, mtext = _http_text(f"{server.url}/metrics")
            self.assertEqual(mcode, 200)
            self.assertEqual(mtype, daemon.PROMETHEUS_CONTENT_TYPE)
            combined = json.dumps([health, ov, dev]) + mtext + "\n".join(server.lines())
            self.assertNotIn(secret_key, combined)
            self.assertNotIn("192.0.2.99", combined)

    def test_device_missing_from_v1_devices_marks_not_reported_not_initializing(self):
        appliances = oh_appliances_sim.default_liebherr_appliances()
        contracts = {
            "kitchen_fridge": liebherr_api.LiebherrDeviceContract("kitchen_fridge", "192.0.2.99"),
            "ghost_freezer": liebherr_api.LiebherrDeviceContract("ghost_freezer", "192.0.2.91", nickname="Ghost"),
        }
        with oh_appliances_sim.LiebherrServer(appliances=appliances, contracts=contracts, background_poll=True) as server:
            code, dev = _http_json(f"{server.url}/liebherr/devices/ghost_freezer")
            self.assertEqual(code, 200)
            self.assertFalse(dev["ok"])
            self.assertIs(dev["online"], False)
            self.assertEqual(dev["error"], "device_not_reported")
            self.assertNotEqual(dev["error"], "initializing")

    def test_commands_optimistic_update_readback_confirmation_and_faults(self):
        now_box = [datetime(2026, 12, 9, 16, 0, 0, tzinfo=timezone.utc)]
        with oh_appliances_sim.LiebherrServer(
            writes_enabled=True,
            now=lambda: now_box[0],
            refresh_cooldown_s=15.0,
        ) as server:
            # Shorthand temperature command {"zone_id": 0, "target": 37}.
            code, dev = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"zone_id": 0, "target": 37},
            )
            self.assertEqual(code, 200)
            self.assertTrue(dev["ok"])
            self.assertEqual(dev["primary_target"], 37.0)
            self.assertEqual(dev["last_write_state"], "acknowledged")

            # Refresh confirms write against cloud readback!
            code_ref, ref_dev = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/refresh",
                method="POST",
                payload={},
            )
            self.assertEqual(code_ref, 200)
            self.assertEqual(ref_dev["last_write_state"], "confirmed")

            # Immediate second refresh hits 15s cooldown -> 429 without hitting cloud!
            req_before = len(server.cloud.requests)
            code_cd, cd_dev = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/refresh",
                method="POST",
                payload={},
            )
            self.assertEqual(code_cd, 429)
            self.assertEqual(cd_dev["error"], "refresh_cooldown")
            self.assertEqual(len(server.cloud.requests), req_before)

            # Toggle supercool, then mutate cloud to disagree -> readback marks "different".
            code_sc, sc_dev = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "supercool", "value": True},
            )
            self.assertEqual(code_sc, 200)
            self.assertTrue(sc_dev["supercool"])
            self.assertEqual(sc_dev["last_write_state"], "acknowledged")

            server.cloud.appliances["192.0.2.99"].supercool = False
            now_box[0] = now_box[0] + timedelta(seconds=20)
            code_diff, diff_dev = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/refresh",
                method="POST",
                payload={},
            )
            self.assertEqual(code_diff, 200)
            self.assertEqual(diff_dev["last_write_state"], "different")

            # IceMaker MAX_ICE and HydroBreeze HIGH succeed.
            c_im, d_im = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "icemaker", "mode": "MAX_ICE"},
            )
            self.assertEqual(c_im, 200)
            self.assertEqual(d_im["icemaker"], "MAX_ICE")

            c_hb, d_hb = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "hydrobreeze", "mode": "HIGH"},
            )
            self.assertEqual(c_hb, 200)
            self.assertEqual(d_hb["hydrobreeze"], "HIGH")

            # Out-of-range temperature -> 400.
            c_bad, _ = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "temperature", "zone_id": 0, "target": 99},
            )
            self.assertEqual(c_bad, 400)

            # Indeterminate 500 -> 502 with indeterminate=True and zero retries.
            server.cloud.next_write_fault = "http_500"
            reqs_before = len(server.cloud.requests)
            c_502, d_502 = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "partymode", "value": True},
            )
            self.assertEqual(c_502, 502)
            self.assertTrue(d_502["indeterminate"])
            self.assertEqual(d_502["last_write_state"], "indeterminate")
            self.assertEqual(len(server.cloud.requests), reqs_before + 1)

            # 429 rate-limited -> 429 with retry_after and engages backoff.
            server.cloud.next_write_fault = "http_429"
            server.cloud.retry_after = "60"
            c_429, d_429 = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "nightmode", "value": True},
            )
            self.assertEqual(c_429, 429)
            self.assertEqual(d_429["retry_after"], 60)

            # Subsequent command during backoff is rejected locally without touching cloud!
            reqs_at_backoff = len(server.cloud.requests)
            c_back, d_back = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "nightmode", "value": True},
            )
            self.assertEqual(c_back, 429)
            self.assertEqual(len(server.cloud.requests), reqs_at_backoff)

    def test_read_only_contract_returns_409_and_uncommissioned_returns_404(self):
        with oh_appliances_sim.LiebherrServer(writes_enabled=False) as server:
            c409, d409 = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"action": "temperature", "zone_id": 0, "target": 37},
            )
            self.assertEqual(c409, 409)
            self.assertEqual(d409["error"], "writes_disabled")

            c404, _ = _http_json(
                f"{server.url}/liebherr/devices/unknown_box/command",
                method="POST",
                payload={"action": "partymode", "value": True},
            )
            self.assertEqual(c404, 404)

    def test_auth_discover_and_sync_endpoints(self):
        valid_key = _make_sample_key("good")
        bad_key = _make_sample_key("bad1")
        wine = oh_appliances_sim.LiebherrSimAppliance(
            cloud_device_id="192.0.2.44",
            device_id="cellar_wine",
            nickname="Cellar Wine",
            device_name="WTes 5872",
            device_type="WINE",
            zones=[oh_appliances_sim.LiebherrSimZone(zone_id=0, zone_position="top", value=None, target=55, min_temp=41, max_temp=68, unit="°F")],
            supercool=None,
            superfrost=None,
            icemaker_mode=None,
            hydrobreeze_mode=None,
            presentationlight_target=2,
        )
        appliances = oh_appliances_sim.default_liebherr_appliances()
        appliances[wine.cloud_device_id] = wine

        # Start with zero commissioned contracts and no auth file!
        with oh_appliances_sim.LiebherrServer(
            appliances=appliances,
            contracts={},
            key_value=valid_key,
            write_auth_file=False,
        ) as server:
            c_get, auth_before = _http_json(f"{server.url}/liebherr/auth")
            self.assertEqual(c_get, 200)
            self.assertFalse(auth_before["configured"])

            # Invalid key with verify=True -> 401 and stays unconfigured.
            c_bad, _ = _http_json(
                f"{server.url}/liebherr/auth",
                method="POST",
                payload={liebherr_api._KEY_API: bad_key, "verify": True},
            )
            self.assertEqual(c_bad, 401)
            _, auth_still = _http_json(f"{server.url}/liebherr/auth")
            self.assertFalse(auth_still["configured"])

            # Valid key -> 200, saves 0600, reports key_hint.
            c_ok, auth_after = _http_json(
                f"{server.url}/liebherr/auth",
                method="POST",
                payload={liebherr_api._KEY_API: valid_key, "verify": True},
            )
            self.assertEqual(c_ok, 200)
            self.assertTrue(auth_after["configured"])
            self.assertTrue(auth_after["verified"])
            self.assertEqual(auth_after["devices_discovered"], 2)
            self.assertEqual(auth_after["key_hint"], "••••good")
            self.assertEqual(stat.S_IMODE(daemon.liebherr_auth_path(server.secrets).stat().st_mode), 0o600)

            # Discover read-only.
            c_disc, disc = _http_json(f"{server.url}/liebherr/discover", method="POST", payload={})
            self.assertEqual(c_disc, 200)
            self.assertEqual(len(disc["devices"]), 2)
            self.assertNotIn("cloud_device_id", disc["devices"][0])

            # Sync dry-run writes nothing.
            sync_specs = [
                {"device_id": "kitchen_fridge", "nickname": "Kitchen Fridge", "kind": "refrigerator", "scale": "F", "writes_enabled": True},
                {"device_id": "cellar_wine", "nickname": "Cellar Wine", "kind": "wine_cooler", "scale": "F", "writes_enabled": False},
                {"device_id": "missing_chest", "nickname": "Garage Freezer", "kind": "freezer", "scale": "F", "writes_enabled": False},
            ]
            c_dry, dry = _http_json(
                f"{server.url}/liebherr/sync",
                method="POST",
                payload={"devices": sync_specs, "dry_run": True},
            )
            self.assertEqual(c_dry, 200)
            self.assertEqual(dry["created"], ["kitchen_fridge", "cellar_wine"])
            self.assertEqual(dry["unmatched"], ["missing_chest"])
            self.assertTrue(dry["warnings"])
            self.assertEqual(daemon.load_device_contracts(server.secrets), {})

            # Real sync creates 0600 contracts and hot-refreshes.
            c_sync, synced = _http_json(
                f"{server.url}/liebherr/sync",
                method="POST",
                payload={"devices": sync_specs, "dry_run": False},
            )
            self.assertEqual(c_sync, 200)
            self.assertEqual(synced["created"], ["kitchen_fridge", "cellar_wine"])
            self.assertEqual(synced["unmatched"], ["missing_chest"])
            c_path = daemon.device_contract_path(server.secrets, "kitchen_fridge")
            self.assertEqual(stat.S_IMODE(c_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(c_path.parent.stat().st_mode), 0o700)

            # Second sync preserves existing cloud_device_id and reports unchanged!
            reqs_before = len(server.cloud.requests)
            c_re, resynced = _http_json(
                f"{server.url}/liebherr/sync",
                method="POST",
                payload={"devices": sync_specs[:2], "dry_run": False},
            )
            self.assertEqual(c_re, 200)
            self.assertEqual(resynced["unchanged"], ["kitchen_fridge", "cellar_wine"])
            self.assertEqual(len(server.cloud.requests), reqs_before)

    def test_prometheus_metrics_families_labels_and_null_value_zone(self):
        appliances = oh_appliances_sim.default_liebherr_appliances()
        appliances["192.0.2.99"].zones[1].value = None  # Tolerate None measured temp!
        appliances["192.0.2.99"].door_alarm = True
        appliances["192.0.2.99"].temp_alarm = False
        appliances["192.0.2.99"].supercool = True

        with oh_appliances_sim.LiebherrServer(appliances=appliances, writes_enabled=True) as server:
            code, _ctype, text = _http_text(f"{server.url}/metrics")
            self.assertEqual(code, 200)
            types, series = _parse_prom(text)

            expected_families = (
                "thermite_appliances_helper_up",
                "thermite_appliances_auth_circuit_open",
                "thermite_appliances_rate_limit_backoff_seconds",
                "thermite_appliances_device_online",
                "thermite_appliances_device_stale",
                "thermite_appliances_device_last_update_timestamp_seconds",
                "thermite_appliances_zone_temp_degrees",
                "thermite_appliances_zone_target_degrees",
                "thermite_appliances_zone_min_degrees",
                "thermite_appliances_zone_max_degrees",
                "thermite_appliances_mode_active",
                "thermite_appliances_mode_state",
                "thermite_appliances_alarm_active",
                "thermite_appliances_write_outcomes_total",
                "thermite_appliances_cloud_requests_total",
                "thermite_appliances_cloud_request_duration_seconds_sum",
                "thermite_appliances_cloud_request_duration_seconds_count",
            )
            for family in expected_families:
                self.assertIn(family, types, f"missing metric family {family}")
                self.assertIn(family, series, f"missing samples for {family}")

            # Discrete mode state gauge + cloud request timing counters.
            im_on = _find_metric(series, "thermite_appliances_mode_state", device="kitchen_fridge", mode="icemaker", state="ON")
            im_max = _find_metric(series, "thermite_appliances_mode_state", device="kitchen_fridge", mode="icemaker", state="MAX_ICE")
            self.assertEqual(im_on[0][1], 1.0)
            self.assertEqual(im_max[0][1], 0.0)
            dur_count = _find_metric(series, "thermite_appliances_cloud_request_duration_seconds_count", provider="liebherr_cloud")
            self.assertGreaterEqual(dur_count[0][1], 1.0)

            # Fridge temp emitted; freezer temp omitted because value is None, while freezer target IS emitted.
            fridge_temp = _find_metric(series, "thermite_appliances_zone_temp_degrees", device="kitchen_fridge", zone="fridge", unit="F")
            self.assertEqual(len(fridge_temp), 1)
            self.assertEqual(fridge_temp[0][1], 38.0)
            freezer_temp = _find_metric(series, "thermite_appliances_zone_temp_degrees", device="kitchen_fridge", zone="freezer")
            self.assertEqual(freezer_temp, [])
            freezer_target = _find_metric(series, "thermite_appliances_zone_target_degrees", device="kitchen_fridge", zone="freezer", unit="F")
            self.assertEqual(len(freezer_target), 1)
            self.assertEqual(freezer_target[0][1], 0.0)

            # Mode and alarm gauges.
            sc_metric = _find_metric(series, "thermite_appliances_mode_active", device="kitchen_fridge", mode="supercool")
            self.assertEqual(sc_metric[0][1], 1.0)
            door_alarm = _find_metric(series, "thermite_appliances_alarm_active", device="kitchen_fridge", alarm="door")
            self.assertEqual(door_alarm[0][1], 1.0)
            temp_alarm = _find_metric(series, "thermite_appliances_alarm_active", device="kitchen_fridge", alarm="temp")
            self.assertEqual(temp_alarm[0][1], 0.0)

    def test_refuses_non_loopback_without_allow_remote(self):
        with self.assertRaises(ValueError):
            daemon.check_listen("0.0.0.0", allow_remote=False)
        daemon.check_listen("127.0.0.1", allow_remote=False)
        daemon.check_listen("0.0.0.0", allow_remote=True)

    def test_gateway_control_payload_shape_zone_capabilities_and_429_header(self):
        appliances = oh_appliances_sim.default_liebherr_appliances()
        appliances["192.0.2.99"].autodoor_value = False
        appliances["192.0.2.99"].presentationlight_target = 2
        with oh_appliances_sim.LiebherrServer(appliances=appliances, writes_enabled=True) as server:
            code, dev = _http_json(f"{server.url}/liebherr/devices/kitchen_fridge")
            self.assertEqual(code, 200)
            self.assertEqual(dev["toggles"], {"partymode": False, "nightmode": False})
            self.assertEqual(dev["lights"], [{"target": 2, "max": 5, "zone_id": None}])
            self.assertEqual(dev["zones"][0]["hydrobreeze"], "LOW")
            self.assertEqual(dev["zones"][1]["icemaker"], "ON")
            self.assertTrue(dev["zones"][1]["has_max_ice"])

            # Gateway-style {"control": "temperature", "zone_id": 0, "target": 39, "unit": "F"}
            c_t, d_t = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"control": "temperature", "zone_id": 0, "target": 39, "unit": "F"},
            )
            self.assertEqual(c_t, 200)
            self.assertEqual(d_t["primary_target"], 39.0)

            # Gateway-style {"control": "autodoor", "zone_id": 0, "action": "open"}
            c_ad, d_ad = _http_json(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                method="POST",
                payload={"control": "autodoor", "zone_id": 0, "action": "open"},
            )
            self.assertEqual(c_ad, 200)
            self.assertTrue(d_ad["autodoor"])

            # 429 includes HTTP Retry-After header.
            server.cloud.next_write_fault = "http_429"
            server.cloud.retry_after = "30"
            req = urllib.request.Request(
                f"{server.url}/liebherr/devices/kitchen_fridge/command",
                data=json.dumps({"control": "partymode", "value": True}).encode("utf-8"),
                method="POST",
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            try:
                self.assertEqual(ctx.exception.code, 429)
                self.assertEqual(ctx.exception.headers.get("Retry-After"), "30")
            finally:
                ctx.exception.close()


class AppliancesCliAndHygieneTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = appliances_cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_auth_file_env_stdin_never_prints_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secrets_dir = root / "secrets"
            key_file = root / "k.txt"
            key_val = _make_sample_key("file")
            key_file.write_text(key_val + "\n", encoding="utf-8")

            rc, out, err = self._run_cli([
                "liebherr-auth", "--api-key-file", str(key_file), "--secrets", str(secrets_dir), "--json",
            ])
            self.assertEqual(rc, 0, err)
            parsed = json.loads(out)
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["key_hint"], "••••file")
            self.assertNotIn(key_val, out + err)
            self.assertEqual(stat.S_IMODE(daemon.liebherr_auth_path(secrets_dir).stat().st_mode), 0o600)

            env_key = _make_sample_key("env9")
            with mock.patch.dict(os.environ, {appliances_cli._ENV_API_KEY: env_key}):
                rc2, out2, err2 = self._run_cli([
                    "liebherr-auth", "--from-env", "--secrets", str(secrets_dir), "--json",
                ])
            self.assertEqual(rc2, 0, err2)
            self.assertEqual(json.loads(out2)["key_hint"], "••••env9")
            self.assertNotIn(env_key, out2 + err2)

            stdin_key = _make_sample_key("std1")
            with mock.patch.object(sys, "stdin", io.StringIO(stdin_key + "\n")):
                rc3, out3, err3 = self._run_cli([
                    "liebherr-auth", "--api-key-stdin", "--secrets", str(secrets_dir),
                ])
            self.assertEqual(rc3, 0, err3)
            self.assertIn("••••std1", out3)
            self.assertNotIn(stdin_key, out3 + err3)

    def test_cli_discover_sync_and_status_against_sim_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            house_path = Path(tmp) / "devices.yaml"
            house_path.write_text(
                "\n".join([
                    "version: 2",
                    "rooms:",
                    "  kitchen: {label: Kitchen, tag: Kitchen}",
                    "devices:",
                    "  - id: kitchen_fridge",
                    "    room: kitchen",
                    "    kind: refrigerator",
                    "    name: Kitchen Fridge",
                    "    controls:",
                    "      observe: [liebherr_cloud]",
                    "      control: [liebherr_cloud]",
                    "    config:",
                    "      liebherr_cloud:",
                    "        scale: F",
                    "        nickname: Kitchen Fridge",
                ]) + "\n",
                encoding="utf-8",
            )

            with _with_liebherr_integration_stub(), oh_appliances_sim.LiebherrServer(contracts={}) as server:
                # Discover via running helper (--show-ids and --raw).
                rc_d, out_d, err_d = self._run_cli([
                    "liebherr-discover", "--url", server.url, "--show-ids", "--raw", "--json",
                ])
                self.assertEqual(rc_d, 0, err_d)
                disc_data = json.loads(out_d)
                self.assertTrue(disc_data["ok"])
                self.assertEqual(disc_data["devices"][0]["cloud_device_id"], "192.0.2.99")
                self.assertIn("raw_controls", disc_data["devices"][0])

                # Sync via running helper.
                rc_s, out_s, err_s = self._run_cli([
                    "sync", "--house", str(house_path), "--url", server.url, "--json",
                ])
                self.assertEqual(rc_s, 0, out_s + err_s)
                sync_data = json.loads(out_s)
                self.assertEqual(sync_data["created"], ["kitchen_fridge"])

                # Status overview & single device.
                rc_st, out_st, err_st = self._run_cli(["status", "--url", server.url])
                self.assertEqual(rc_st, 0, err_st)
                self.assertIn("kitchen_fridge: online", out_st)
                self.assertIn("Fridge=38.0F", out_st)

                rc_one, out_one, err_one = self._run_cli([
                    "status", "kitchen_fridge", "--url", server.url, "--json",
                ])
                self.assertEqual(rc_one, 0, err_one)
                self.assertEqual(json.loads(out_one)["primary_temp"], 38.0)

                # Local --secrets sync with explicit --map.
                local_sec = Path(tmp) / "local_sec"
                rc_loc, out_loc, err_loc = self._run_cli([
                    "sync",
                    "--house", str(house_path),
                    "--secrets", str(local_sec),
                    "--map", "kitchen_fridge=192.0.2.99",
                    "--read-only",
                    "--json",
                ])
                self.assertEqual(rc_loc, 0, err_loc)
                loc_data = json.loads(out_loc)
                self.assertEqual(loc_data["created"], ["kitchen_fridge"])
                written_contract = daemon.read_device_contract(local_sec, "kitchen_fridge")
                assert written_contract is not None
                self.assertFalse(written_contract.writes_enabled)

    def test_cli_parser_has_no_subaction_config_or_site_and_no_abbrev(self):
        parser = appliances_cli._verb_parser()
        appliances_cli.build(parser.add_subparsers(dest="command", required=True))
        retired = re.compile(r"--site(?![\w-])")

        def _walk(p: argparse.ArgumentParser, depth: int):
            yield depth, p
            for act in p._actions:
                if isinstance(act, argparse._SubParsersAction):
                    for child in act.choices.values():
                        yield from _walk(child, depth + 1)

        for depth, p in _walk(parser, 0):
            self.assertFalse(p.allow_abbrev)
            self.assertIsNone(retired.search(p.format_help()))
            declared = [
                a.option_strings
                for a in p._actions
                if {"--config", "--site"} & set(a.option_strings)
            ]
            self.assertEqual(declared, [["--config"]] if depth == 0 else [])

    def test_raw_redactor_scrubs_secret_fields(self):
        sample = {
            "deviceId": "192.0.2.99",
            "nested": {liebherr_api._KEY_API: _make_sample_key("leak"), "ok": True},
        }
        redacted = appliances_cli._redact_raw(sample)
        self.assertEqual(redacted["nested"][liebherr_api._KEY_API], "***")
        self.assertTrue(redacted["nested"]["ok"])

    def test_no_secret_scan_findings_in_appliances_files(self):
        targets = (
            "lib/oh_appliances/__init__.py",
            "lib/oh_appliances/liebherr_api.py",
            "lib/oh_appliances/daemon.py",
            "lib/oh_appliances_sim.py",
            "lib/oh_cli/appliances.py",
            "tests/test_liebherr_cloud_daemon.py",
        )
        problems = oh_secrets.scan(AREA, list(targets))
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
