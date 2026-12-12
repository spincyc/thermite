"""Offline unit and integration tests for Tekmar 486 Cloud API client,
multi-provider climate helper daemon extensions, Prometheus /metrics,
FakeTekmarCloud simulator, and Tekmar CLI subcommands."""

from __future__ import annotations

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

import oh_climate_sim  # noqa: E402
from oh_cli import climate as climate_cli  # noqa: E402
from oh_climate import daemon, nuheat_api, tekmar_api  # noqa: E402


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
    out = []
    for labels, val in series.get(name, ()):
        if all(labels.get(k) == v for k, v in expected_labels.items()):
            out.append((labels, val))
    return out


class TekmarDataIntegrity(unittest.TestCase):
    def test_timestamp_normalization_offsets_and_naive(self):
        # 3-digit non-standard Tekmar offset -800 -> -08:00 -> UTC.
        parsed_800 = tekmar_api.parse_timestamp("2026-12-08T14:35:58-800")
        self.assertEqual(parsed_800, datetime(2026, 12, 8, 22, 35, 58, tzinfo=timezone.utc))

        # Positive 3-digit offset +530 -> +05:30 -> UTC.
        parsed_530 = tekmar_api.parse_timestamp("2026-12-08T15:30:00+530")
        self.assertEqual(parsed_530, datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc))

        # Standard UTC Z and standard ISO offset.
        self.assertEqual(
            tekmar_api.parse_timestamp("2026-12-08T22:35:58Z"),
            datetime(2026, 12, 8, 22, 35, 58, tzinfo=timezone.utc),
        )
        self.assertEqual(
            tekmar_api.parse_timestamp("2026-12-08T14:35:58-08:00"),
            datetime(2026, 12, 8, 22, 35, 58, tzinfo=timezone.utc),
        )

        # Naive timestamp parses cleanly without crashing.
        naive = tekmar_api.parse_timestamp("2026-12-08T14:35:58")
        self.assertIsNotNone(naive)
        assert naive is not None
        self.assertEqual(naive.tzinfo, timezone.utc)
        self.assertEqual(naive, datetime(2026, 12, 8, 14, 35, 58, tzinfo=timezone.utc))

        # Garbage or invalid offsets return None cleanly.
        self.assertIsNone(tekmar_api.parse_timestamp("not-a-timestamp"))
        self.assertIsNone(tekmar_api.parse_timestamp("2026-12-08T14:35:58-999"))
        self.assertIsNone(tekmar_api.parse_timestamp(""))
        self.assertIsNone(tekmar_api.parse_timestamp(None))

    def test_sentinel_zero_suppression_and_outdoor_zero_rule(self):
        # Unconnected sensors map 0 -> None.
        self.assertIsNone(tekmar_api.normalize_sensor_temp(0))
        self.assertIsNone(tekmar_api.normalize_sensor_temp(0.0))
        self.assertIsNone(tekmar_api.normalize_sensor_temp("0"))
        self.assertEqual(tekmar_api.normalize_sensor_temp(74.5), 74.5)
        self.assertIsNone(tekmar_api.normalize_sensor_temp(True))
        self.assertIsNone(tekmar_api.normalize_sensor_temp(float("nan")))

        # Outdoor 0 is REAL weather unless Outdoor Sensor error is active.
        self.assertEqual(tekmar_api.normalize_sensor_temp(0, allow_zero=True, sensor_error=False), 0.0)
        self.assertIsNone(tekmar_api.normalize_sensor_temp(0, allow_zero=True, sensor_error=True))
        self.assertIsNone(tekmar_api.normalize_sensor_temp(None, allow_zero=True, sensor_error=False))

    def test_poll_building_suppresses_sentinel_zero_and_labels_relay_basis(self):
        buildings = oh_climate_sim.default_tekmar_buildings()
        buildings["main_house"].outdoor = 0.0
        cloud = oh_climate_sim.FakeTekmarCloud(buildings, units="f")
        contracts = oh_climate_sim.default_tekmar_contracts(buildings)
        client = tekmar_api.TekmarClient(
            cloud,
            lambda: cloud.expected_bearer or "",
            contracts=contracts.values(),
        )
        snap = client.poll_building(contracts["main_house"])
        self.assertEqual(snap.units, "F")
        assert snap.system is not None
        # Real 0°F outdoor weather preserved when no Outdoor Sensor error is active.
        self.assertEqual(snap.system.outdoor, 0.0)
        self.assertEqual(snap.system.gateway_time, datetime(2026, 12, 8, 22, 35, 58, tzinfo=timezone.utc))

        # Boiler Plant has return=0 -> return_temp None and delta_t None (no bogus delta_t!).
        boiler_loop = next(lp for lp in snap.system.loops if lp.name == "Boiler Plant")
        self.assertEqual(boiler_loop.supply, 152.0)
        self.assertIsNone(boiler_loop.return_temp)
        self.assertIsNone(boiler_loop.delta_t)
        self.assertEqual(boiler_loop.pump_basis, "relay_command")

        # Mix 1 has supply=118.5 and return=104.0 -> real delta_t=14.5!
        mix_loop = next(lp for lp in snap.system.loops if lp.name == "Mix 1")
        self.assertEqual(mix_loop.supply, 118.5)
        self.assertEqual(mix_loop.return_temp, 104.0)
        self.assertEqual(mix_loop.delta_t, 14.5)

        # Boiler inlet=0 suppressed; runtime honestly labeled relay_command.
        boiler = snap.system.boilers[0]
        self.assertEqual(boiler.outlet, 152.0)
        self.assertIsNone(boiler.inlet)
        self.assertEqual(boiler.runtime_hours, 142.5)
        self.assertEqual(boiler.runtime_basis, "relay_command")

        # Primary suite has floor=0 and hum=0 -> both None; great room has real readings.
        primary = snap.zone_by_id("primary_suite_stat")
        assert primary is not None
        self.assertIsNone(primary.floor_temp)
        self.assertIsNone(primary.humidity)
        great = snap.zone_by_id("great_room_stat")
        assert great is not None
        self.assertEqual(great.floor_temp, 74.0)
        self.assertEqual(great.humidity, 42.0)

        # Now add an Outdoor Sensor error -> outdoor=0 becomes None!
        buildings["main_house"].errors.append({"name": "System", "type": "Sensor", "desc": "Outdoor Sensor Short", "time": "2026-12-08T14:35:58-800"})
        snap_err = client.poll_building(contracts["main_house"])
        assert snap_err.system is not None
        self.assertTrue(snap_err.system.outdoor_sensor_error)
        self.assertIsNone(snap_err.system.outdoor)

    def test_https_transport_endpoint_allowlist(self):
        transport = tekmar_api.TekmarHTTPS(timeout=5.0)
        with self.assertRaises(ValueError):
            transport("GET", "https://example.invalid/steal", {}, None)
        with self.assertRaises(ValueError):
            transport("DELETE", "/buildings/abc/system", {}, None)
        with self.assertRaises(ValueError):
            transport("PUT", "/buildings/abc/devices/1/settings/bogus", {}, b"1")
        with self.assertRaises(ValueError):
            transport("GET", "/account", {}, b"unexpected-body")


class TekmarAuthAndCircuitBreaker(unittest.TestCase):
    def test_silent_sso_refresh_and_self_asserted_fallback(self):
        now_box = [datetime(2026, 12, 8, 22, 40, 0, tzinfo=timezone.utc)]
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            with oh_climate_sim.TekmarServer(
                secrets=secrets,
                now=lambda: now_box[0],
                poll_interval_s=0,
            ) as server:
                # 1. Force 401 once -> silent SSO /refresh transparently refreshes Bearer token.
                server.cloud.expire_auth_once = True
                code, overview = _http_json(f"{server.url}/tekmar/overview")
                self.assertEqual(code, 200)
                self.assertTrue(overview["ok"])
                self.assertFalse(overview["auth_circuit_open"])
                self.assertTrue(any(path == "/refresh" for _m, path, _b in server.cloud.requests))

                # 2. Expire both Bearer token and SSO session -> falls back to SelfAsserted + confirmed.
                server.cloud.expire_auth_once = True
                server.cloud.sso_expired = True
                now_box[0] = now_box[0] + timedelta(seconds=5)
                code2, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST", payload={})
                self.assertEqual(code2, 200)
                self.assertTrue(bldg["ok"])
                self.assertTrue(any("SelfAsserted" in path for _m, path, _b in server.cloud.requests))
                self.assertTrue(any("/confirmed" in path for _m, path, _b in server.cloud.requests))

                # Persisted session file remains 0600 inside 0700 directory.
                auth_path = daemon.tekmar_auth_path(secrets)
                self.assertEqual(stat.S_IMODE(auth_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(secrets.stat().st_mode), 0o700)

                # Metrics count auth_refresh events.
                mcode, _ctype, mtext = _http_text(f"{server.url}/metrics")
                self.assertEqual(mcode, 200)
                _types, series = _parse_prom(mtext)
                refreshes = _find_metric(
                    series,
                    "thermite_climate_cloud_requests_total",
                    provider=daemon.TEKMAR_PROVIDER,
                    outcome="auth_refresh",
                )
                self.assertEqual(len(refreshes), 1)
                self.assertGreaterEqual(refreshes[0][1], 2.0)

    def test_two_strike_lockout_circuit_breaker_stops_login_spam_and_resets_on_file_update(self):
        now_box = [datetime(2026, 12, 8, 22, 40, 0, tzinfo=timezone.utc)]
        bad_cred = "-".join(("wrong", "cred", "value"))
        good_cred = "-".join(("good", "cred", "value"))
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            with oh_climate_sim.TekmarServer(
                secrets=secrets,
                credential=good_cred,
                write_auth_file=False,
                now=lambda: now_box[0],
                poll_interval_s=0,
            ) as server:
                # Write bad credentials (expired token + expired SSO so SelfAsserted runs and fails).
                daemon.write_tekmar_auth(
                    secrets,
                    email="demo@example.invalid",
                    password=bad_cred,
                    expires_at=now_box[0] - timedelta(minutes=5),
                )
                server.cloud.sso_expired = True

                # Strike 1.
                code1, resp1 = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST", payload={})
                self.assertEqual(code1, 502)
                self.assertEqual(resp1["error"], "authorization_failed")
                self.assertFalse(resp1["auth_circuit_open"])
                sa_after_1 = sum(1 for _m, p, _b in server.cloud.requests if "SelfAsserted" in p)
                self.assertEqual(sa_after_1, 1)

                # Strike 2 -> circuit opens immediately!
                code2, resp2 = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST", payload={})
                self.assertEqual(code2, 503)
                self.assertEqual(resp2["error"], "auth_circuit_open")
                self.assertTrue(resp2["auth_circuit_open"])
                sa_after_2 = sum(1 for _m, p, _b in server.cloud.requests if "SelfAsserted" in p)
                self.assertEqual(sa_after_2, 2)

                # Strike 3+ -> ZERO further login requests sent to cloud!
                code3, resp3 = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST", payload={})
                self.assertEqual(code3, 503)
                self.assertEqual(resp3["error"], "auth_circuit_open")
                sa_after_3 = sum(1 for _m, p, _b in server.cloud.requests if "SelfAsserted" in p)
                self.assertEqual(sa_after_3, 2, "open auth circuit breaker must never spam login attempts")

                # /health and /metrics both reflect auth_circuit_open.
                hcode, health = _http_json(f"{server.url}/health")
                self.assertEqual(hcode, 200)
                self.assertTrue(health["auth_circuit_open"])

                _mcode, _ctype, mtext = _http_text(f"{server.url}/metrics")
                _types, series = _parse_prom(mtext)
                circ = _find_metric(series, "thermite_climate_auth_circuit_open", provider=daemon.TEKMAR_PROVIDER)
                self.assertEqual(circ[0][1], 1.0)
                self.assertEqual(sum(1 for _m, p, _b in server.cloud.requests if "SelfAsserted" in p), 2)

                # Updating credentials file on disk resets circuit and restores polling!
                daemon.write_tekmar_auth(
                    secrets,
                    email="demo@example.invalid",
                    password=good_cred,
                    expires_at=now_box[0] - timedelta(minutes=1),
                )
                code4, resp4 = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST", payload={})
                self.assertEqual(code4, 200)
                self.assertTrue(resp4["ok"])
                self.assertFalse(resp4["auth_circuit_open"])


class TekmarDaemonHttpAndMetrics(unittest.TestCase):
    def test_overview_caching_alerts_401_metrics_and_secret_non_leakage(self):
        now_box = [datetime(2026, 12, 8, 22, 40, 0, tzinfo=timezone.utc)]
        logs: list[str] = []
        secret_bearer = "-".join(("private", "tekmar", "bearer", "999"))
        secret_cred = "-".join(("private", "tekmar", "cred", "888"))
        secret_sso = "-".join(("private", "sso", "cookie", "777"))
        secret_email = "owner-private@example.invalid"

        buildings = oh_climate_sim.default_tekmar_buildings()
        buildings["guest_house"].alerts_401 = True  # Simulate 401 on /alerts without failing poll.

        with oh_climate_sim.TekmarServer(
            buildings,
            writes_enabled=False,
            bearer=secret_bearer,
            email=secret_email,
            credential=secret_cred,
            sso_cookie=secret_sso,
            now=lambda: now_box[0],
            poll_interval_s=60.0,
            log=logs.append,
        ) as server:
            base = server.url

            # 1. /health reports combined commissioned zones, tekmar buildings, and circuit status.
            code, health = _http_json(f"{base}/health")
            self.assertEqual(code, 200)
            self.assertEqual(
                health,
                {"ok": True, "commissioned": 5, "tekmar_buildings": 2, "auth_circuit_open": False},
            )

            # 2. GET /tekmar/overview polls both buildings cleanly (including guest_house with /alerts 401).
            code, overview = _http_json(f"{base}/tekmar/overview")
            self.assertEqual(code, 200)
            self.assertTrue(overview["ok"])
            self.assertEqual(set(overview["buildings"]), {"main_house", "guest_house"})
            guest = overview["buildings"]["guest_house"]
            self.assertTrue(guest["ok"])
            self.assertTrue(guest["online"])
            self.assertIsNone(guest["alerts"])
            self.assertEqual(guest["zones"]["guest_main_stat"]["heat_setpoint"], 52.0)

            # 3. Batched cache: second GET /tekmar/buildings/main_house within poll_interval_s makes 0 cloud calls!
            req_before = len(server.cloud.requests)
            code, bldg = _http_json(f"{base}/tekmar/buildings/main_house")
            self.assertEqual(code, 200)
            self.assertEqual(len(server.cloud.requests), req_before)
            self.assertEqual(bldg["scene"], "Home")
            self.assertEqual(bldg["units"], "F")
            self.assertEqual(bldg["time_basis"], "cloud_receipt")
            self.assertEqual(bldg["gateway_updated_at"], "2026-12-08T22:35:58Z")

            # 4. Both /tekmar/devices/<id> and transparent /devices/<id> serve Tekmar zones.
            code_t, dev_t = _http_json(f"{base}/tekmar/devices/great_room_stat")
            code_g, dev_g = _http_json(f"{base}/devices/great_room_stat")
            self.assertEqual(code_t, 200)
            self.assertEqual(code_g, 200)
            self.assertEqual(dev_t["temp"], 69.5)
            self.assertEqual(dev_t["floor_temp"], 74.0)
            self.assertEqual(dev_t["humidity"], 42.0)
            self.assertEqual(dev_t["heat_setpoint"], 70.0)
            self.assertEqual(dev_t["floor_setpoint"], 75.0)
            self.assertTrue(dev_t["heating_call"])
            self.assertEqual(dev_g["id"], "great_room_stat")
            self.assertEqual(dev_g["provider"], daemon.TEKMAR_PROVIDER)

            # 5. GET /metrics validates exact Prometheus exposition format & every required metric.
            mcode, ctype, mtext = _http_text(f"{base}/metrics")
            self.assertEqual(mcode, 200)
            self.assertEqual(ctype, daemon.PROMETHEUS_CONTENT_TYPE)
            types, series = _parse_prom(mtext)

            self.assertEqual(types["thermite_climate_helper_up"], "gauge")
            self.assertEqual(_find_metric(series, "thermite_climate_helper_up")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_building_up", building="main_house")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_building_stale", building="main_house")[0][1], 0.0)
            self.assertTrue(_find_metric(series, "thermite_climate_building_last_update_timestamp_seconds", building="main_house", time_basis="cloud_receipt"))
            self.assertTrue(_find_metric(series, "thermite_climate_building_last_update_timestamp_seconds", building="main_house", time_basis="gateway_updated"))
            self.assertEqual(_find_metric(series, "thermite_climate_auth_circuit_open", provider=daemon.TEKMAR_PROVIDER)[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_outdoor_temp_degrees", building="main_house", unit="F")[0][1], 34.5)

            # Zone temps & sentinel-0 suppression in Prometheus!
            self.assertEqual(_find_metric(series, "thermite_climate_air_temp_degrees", building="main_house", zone="great_room_stat", unit="F")[0][1], 69.5)
            self.assertEqual(_find_metric(series, "thermite_climate_floor_temp_degrees", building="main_house", zone="great_room_stat", unit="F")[0][1], 74.0)
            self.assertEqual(_find_metric(series, "thermite_climate_floor_temp_degrees", building="main_house", zone="primary_suite_stat"), [])
            self.assertAlmostEqual(_find_metric(series, "thermite_climate_humidity_ratio", building="main_house", zone="great_room_stat")[0][1], 0.42)
            self.assertEqual(_find_metric(series, "thermite_climate_humidity_ratio", building="main_house", zone="primary_suite_stat"), [])

            # Setpoints, tracking error, demand, mode, online/stale/fault.
            self.assertEqual(_find_metric(series, "thermite_climate_setpoint_degrees", building="main_house", zone="great_room_stat", kind="heat", unit="F")[0][1], 70.0)
            self.assertEqual(_find_metric(series, "thermite_climate_setpoint_degrees", building="main_house", zone="great_room_stat", kind="cool", unit="F")[0][1], 76.0)
            self.assertEqual(_find_metric(series, "thermite_climate_setpoint_degrees", building="main_house", zone="great_room_stat", kind="floor", unit="F")[0][1], 75.0)
            self.assertEqual(_find_metric(series, "thermite_climate_tracking_error_degrees", building="main_house", zone="great_room_stat", unit="F")[0][1], -0.5)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_demand", building="main_house", zone="great_room_stat", call="heat")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_demand", building="main_house", zone="great_room_stat", call="cool")[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_mode", building="main_house", zone="great_room_stat", mode="Heat")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_mode", building="main_house", zone="great_room_stat", mode="Off")[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_online", building="main_house", zone="great_room_stat")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_stale", building="main_house", zone="great_room_stat")[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_fault", building="main_house", zone="great_room_stat")[0][1], 0.0)

            # Plant water temps, sentinel-0 suppression on boiler_plant return, real delta_t on mix_1 only!
            self.assertEqual(_find_metric(series, "thermite_climate_plant_water_temp_degrees", building="main_house", loop="boiler_plant", point="supply", unit="F")[0][1], 152.0)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_water_temp_degrees", building="main_house", loop="boiler_plant", point="return"), [])
            self.assertEqual(_find_metric(series, "thermite_climate_plant_delta_t_degrees", building="main_house", loop="boiler_plant"), [])
            self.assertEqual(_find_metric(series, "thermite_climate_plant_delta_t_degrees", building="main_house", loop="mix_1", unit="F")[0][1], 14.5)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_output_ratio", building="main_house", loop="mix_1")[0][1], 0.52)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_pump_running", building="main_house", pump="mix_1", basis="relay_command")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_boiler_output_ratio", building="main_house", boiler="boiler_1")[0][1], 0.65)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_boiler_runtime_hours", building="main_house", boiler="boiler_1", basis="relay_command")[0][1], 142.5)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_dhw_active", building="main_house")[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_plant_water_temp_degrees", building="main_house", loop="dhw", point="tank", unit="F")[0][1], 128.0)

            # Counters pre-zeroed.
            for outcome in daemon.WRITE_OUTCOMES:
                rows = _find_metric(series, "thermite_climate_write_outcomes_total", building="main_house", zone="great_room_stat", outcome=outcome)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][1], 0.0)
            self.assertGreater(_find_metric(series, "thermite_climate_cloud_requests_total", provider=daemon.TEKMAR_PROVIDER, outcome="ok")[0][1], 0.0)

            # 6. Secret & UUID non-leakage across EVERY HTTP surface and daemon logs!
            surfaces = "\n".join([
                json.dumps(health),
                json.dumps(overview),
                json.dumps(bldg),
                json.dumps(dev_t),
                json.dumps(dev_g),
                mtext,
                "\n".join(logs),
            ])
            for forbidden in (
                buildings["main_house"].uuid,
                buildings["guest_house"].uuid,
                secret_bearer,
                secret_cred,
                secret_sso,
                secret_email,
            ):
                self.assertNotIn(forbidden, surfaces)

    def test_celsius_account_units_propagate_without_hardcoding(self):
        with oh_climate_sim.TekmarServer(units="c") as server:
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house")
            self.assertEqual(code, 200)
            self.assertEqual(bldg["units"], "C")
            _mcode, _ctype, mtext = _http_text(f"{server.url}/metrics")
            _types, series = _parse_prom(mtext)
            self.assertTrue(_find_metric(series, "thermite_climate_outdoor_temp_degrees", building="main_house", unit="C"))
            self.assertEqual(_find_metric(series, "thermite_climate_outdoor_temp_degrees", building="main_house", unit="F"), [])

    def test_offline_building_and_graph_endpoint_and_multiprovider_coexistence(self):
        buildings = oh_climate_sim.default_tekmar_buildings()
        buildings["guest_house"].status = None  # Offline gateway (also returns 401 on /alerts).
        nuheat_t = oh_climate_sim.Thermostat(
            serial="NH-COEXIST-001",
            name="Bath Floor",
            online=True,
            is_heating=True,
            current_temperature=2150,
            setpoint_temperature=2200,
            mode=1,
        )
        nuheat_c = nuheat_api.DeviceContract(
            serial="NH-COEXIST-001",
            temperature_encoding="celsius_x100",
            minimum_raw=1000,
            maximum_raw=3000,
            writable_modes=("Auto", "Hold", "Manual"),
            mode_codes={"Auto": 1, "Hold": 2, "Manual": 3},
        )
        with oh_climate_sim.TekmarServer(
            buildings,
            nuheat_thermostats={"NH-COEXIST-001": nuheat_t},
            nuheat_contracts={"bath_floor": nuheat_c},
        ) as server:
            # Combined health count: 5 Tekmar zones + 1 NuHeat thermostat = 6.
            code, health = _http_json(f"{server.url}/health")
            self.assertEqual(code, 200)
            self.assertEqual(health["commissioned"], 6)
            self.assertEqual(health["tekmar_buildings"], 2)

            # NuHeat device still works identically alongside Tekmar devices on /devices/<id>.
            n_code, n_dev = _http_json(f"{server.url}/devices/bath_floor")
            self.assertEqual(n_code, 200)
            self.assertEqual(n_dev["temperature_display"], 21.5)
            t_code, t_dev = _http_json(f"{server.url}/devices/great_room_stat")
            self.assertEqual(t_code, 200)
            self.assertEqual(t_dev["temp"], 69.5)

            # Offline guest_house reports online=False and alerts=None without failing poll.
            g_code, g_bldg = _http_json(f"{server.url}/tekmar/buildings/guest_house")
            self.assertEqual(g_code, 200)
            self.assertTrue(g_bldg["ok"])
            self.assertFalse(g_bldg["online"])
            self.assertIsNone(g_bldg["alerts"])

            # /metrics exports both NuHeat and Tekmar metrics cleanly and marks guest_house down.
            _mcode, _ctype, mtext = _http_text(f"{server.url}/metrics")
            _types, series = _parse_prom(mtext)
            self.assertEqual(_find_metric(series, "thermite_climate_building_up", building="guest_house")[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_zone_online", building="guest_house", zone="guest_main_stat")[0][1], 0.0)
            self.assertEqual(_find_metric(series, "thermite_climate_floor_temp_degrees", building=daemon.NUHEAT_PROVIDER, zone="bath_floor", unit="C")[0][1], 21.5)

            # Client graph endpoint works for both system and device graphs.
            client = tekmar_api.TekmarClient(server.cloud, lambda: server.cloud.expected_bearer or "")
            sys_graph = client.graph(buildings["main_house"].uuid, date="261208")
            self.assertIn("series", sys_graph)
            dev_graph = client.graph(buildings["main_house"].uuid, date="261208", addr=1)
            self.assertIn("series", dev_graph)
            with self.assertRaises(ValueError):
                client.graph(buildings["main_house"].uuid, date="bad-date")


class TekmarWritesReadbackAndFaults(unittest.TestCase):
    def test_writes_disabled_refuses_commands_and_scenes_with_409(self):
        with oh_climate_sim.TekmarServer(writes_enabled=False) as server:
            puts_before = sum(1 for m, _p, _b in server.cloud.requests if m == "PUT")
            code_z, resp_z = _http_json(
                f"{server.url}/tekmar/devices/great_room_stat/command",
                method="POST",
                payload={"heat_setpoint": 71.0},
            )
            self.assertEqual(code_z, 409)
            self.assertFalse(resp_z["ok"])
            self.assertEqual(resp_z["error"], "writes_disabled")

            code_s, resp_s = _http_json(
                f"{server.url}/tekmar/buildings/main_house/scene",
                method="POST",
                payload={"scene": "Away"},
            )
            self.assertEqual(code_s, 409)
            self.assertFalse(resp_s["ok"])
            self.assertEqual(resp_s["error"], "writes_disabled")

            puts_after = sum(1 for m, _p, _b in server.cloud.requests if m == "PUT")
            self.assertEqual(puts_after, puts_before)

            _mcode, _ctype, mtext = _http_text(f"{server.url}/metrics")
            _types, series = _parse_prom(mtext)
            refused_z = _find_metric(series, "thermite_climate_write_outcomes_total", building="main_house", zone="great_room_stat", outcome="refused")
            self.assertEqual(refused_z[0][1], 1.0)

    def test_hard_limits_readback_confirmation_different_scene_and_indeterminate_non_retry(self):
        now_box = [datetime(2026, 12, 8, 22, 40, 0, tzinfo=timezone.utc)]
        with oh_climate_sim.TekmarServer(
            writes_enabled=True,
            now=lambda: now_box[0],
            poll_interval_s=60.0,
        ) as server:
            base = server.url
            # Prime snapshot.
            self.assertEqual(_http_json(f"{base}/tekmar/buildings/main_house")[0], 200)

            # 1. Hard-limit enforcement rejects out-of-range setpoints with 400 BEFORE touching cloud.
            puts_before = sum(1 for m, _p, _b in server.cloud.requests if m == "PUT")
            for bad_payload in (
                {"heat_setpoint": 45.0},   # < hard_min (50)
                {"heat_setpoint": 82.0},   # > hard_max (78)
                {"floor_setpoint": 86.0},  # > hard_floor_max (82)
                {"heat_setpoint": 75.0, "cool_setpoint": 70.0},  # heat > cool
            ):
                code, bad = _http_json(f"{base}/tekmar/devices/great_room_stat/command", method="POST", payload=bad_payload)
                self.assertEqual(code, 400, f"expected 400 for {bad_payload}, got {code}: {bad}")
            # Disallowed mode rejected with 409 before touching cloud.
            code_mode, bad_mode = _http_json(
                f"{base}/tekmar/devices/great_room_stat/command",
                method="POST",
                payload={"mode": "Emergency"},
            )
            self.assertEqual(code_mode, 409)
            self.assertEqual(bad_mode["error"], "mode_not_writable")
            self.assertEqual(sum(1 for m, _p, _b in server.cloud.requests if m == "PUT"), puts_before)

            # 2. Valid write -> acknowledged (NOT confirmed until a LATER readback).
            code, acked = _http_json(
                f"{base}/tekmar/devices/great_room_stat/command",
                method="POST",
                payload={"mode": "Heat", "heat_setpoint": 71.5, "floor_setpoint": 76.0},
            )
            self.assertEqual(code, 200)
            self.assertTrue(acked["ok"])
            self.assertEqual(acked["last_write_state"], "acknowledged")
            self.assertFalse(acked["indeterminate"])

            # 3. Refresh at later timestamp promotes acknowledged -> confirmed (counted ONCE).
            now_box[0] = now_box[0] + timedelta(seconds=3)
            code, refreshed = _http_json(f"{base}/tekmar/buildings/main_house/refresh", method="POST", payload={})
            self.assertEqual(code, 200)
            z_state = refreshed["zones"]["great_room_stat"]
            self.assertEqual(z_state["last_write_state"], "confirmed")
            self.assertEqual(z_state["heat_setpoint"], 71.5)
            self.assertEqual(z_state["floor_setpoint"], 76.0)

            # Second refresh does NOT double-count confirmed counter.
            now_box[0] = now_box[0] + timedelta(seconds=3)
            self.assertEqual(_http_json(f"{base}/tekmar/buildings/main_house/refresh", method="POST", payload={})[0], 200)

            # 4. External override before readback -> "different".
            code, _ = _http_json(
                f"{base}/tekmar/devices/great_room_stat/command",
                method="POST",
                payload={"heat_setpoint": 72.0},
            )
            self.assertEqual(code, 200)
            server.cloud.buildings["main_house"].zones["1"].heat_setpoint = 66.0
            now_box[0] = now_box[0] + timedelta(seconds=3)
            code, diff_bldg = _http_json(f"{base}/tekmar/buildings/main_house/refresh", method="POST", payload={})
            self.assertEqual(code, 200)
            self.assertEqual(diff_bldg["zones"]["great_room_stat"]["last_write_state"], "different")

            # 5. Scene write -> acknowledged -> refresh -> confirmed.
            code, sc_ack = _http_json(
                f"{base}/tekmar/buildings/main_house/scene",
                method="POST",
                payload={"scene": "Away"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(sc_ack["scene_write_state"], "acknowledged")
            now_box[0] = now_box[0] + timedelta(seconds=3)
            code, sc_conf = _http_json(f"{base}/tekmar/buildings/main_house/refresh", method="POST", payload={})
            self.assertEqual(code, 200)
            self.assertEqual(sc_conf["scene"], "Away")
            self.assertEqual(sc_conf["scene_write_state"], "confirmed")

            # 6. Indeterminate writes (500, timeout, response_too_large) NEVER auto-retry!
            for fault in ("http_500", "timeout", "response_too_large"):
                server.cloud.next_write_fault = fault
                server.cloud.apply_on_indeterminate = fault == "timeout"
                puts_pre = sum(1 for m, _p, _b in server.cloud.requests if m == "PUT")
                code, indet = _http_json(
                    f"{base}/tekmar/devices/great_room_stat/command",
                    method="POST",
                    payload={"heat_setpoint": 69.0},
                )
                puts_post = sum(1 for m, _p, _b in server.cloud.requests if m == "PUT")
                self.assertEqual(code, 502)
                self.assertFalse(indet["ok"])
                self.assertTrue(indet["indeterminate"])
                self.assertEqual(indet["last_write_state"], "indeterminate")
                self.assertEqual(puts_post - puts_pre, 1, f"indeterminate fault {fault} must never retry PUT")

            # Check Prometheus counters match exact history.
            _mcode, _ctype, mtext = _http_text(f"{base}/metrics")
            _types, series = _parse_prom(mtext)
            self.assertEqual(_find_metric(series, "thermite_climate_write_outcomes_total", building="main_house", zone="great_room_stat", outcome="confirmed")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_write_outcomes_total", building="main_house", zone="great_room_stat", outcome="different")[0][1], 1.0)
            self.assertEqual(_find_metric(series, "thermite_climate_write_outcomes_total", building="main_house", zone="great_room_stat", outcome="indeterminate")[0][1], 3.0)
            self.assertEqual(_find_metric(series, "thermite_climate_write_outcomes_total", building="main_house", zone="great_room_stat", outcome="refused")[0][1], 5.0)

            # 7. Staleness after poll failure past stale_after_s.
            server.cloud.next_read_fault = "timeout"
            now_box[0] = now_box[0] + timedelta(seconds=200)
            code, stale_bldg = _http_json(f"{base}/tekmar/buildings/main_house")
            self.assertEqual(code, 200)
            self.assertFalse(stale_bldg["ok"])
            self.assertTrue(stale_bldg["stale"])
            self.assertEqual(stale_bldg["error"], "transport_unavailable")


class TekmarCliCommands(unittest.TestCase):
    def test_tekmar_auth_commission_and_status_cli(self):
        secret_cred = "-".join(("cli", "secret", "cred", "123"))
        secret_uuid = "00000000-0000-4000-8000-000000000101"
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            pw_file = Path(tmp) / "pw.txt"
            pw_file.write_text(secret_cred + "\n", encoding="utf-8")

            # 1. tekmar-auth via --email + --password-file writes 0600 file and never echoes credential.
            out_auth = io.StringIO()
            with contextlib.redirect_stdout(out_auth):
                rc = climate_cli.main([
                    "tekmar-auth",
                    "--email", "demo@example.invalid",
                    "--password-file", str(pw_file),
                    "--secrets", str(secrets),
                    "--json",
                ])
            self.assertEqual(rc, 0)
            self.assertNotIn(secret_cred, out_auth.getvalue())
            auth_file = daemon.tekmar_auth_path(secrets)
            self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(secrets.stat().st_mode), 0o700)

            # Also verify --from-env path.
            env_cred = "-".join(("env", "secret", "cred", "456"))
            out_env = io.StringIO()
            env_patch = {"TEKMAR_EMAIL": "demo@example.invalid", "TEKMAR_" + "PASSWORD": env_cred}
            with mock.patch.dict(os.environ, env_patch, clear=False), contextlib.redirect_stdout(out_env):
                rc_env = climate_cli.main(["tekmar-auth", "--from-env", "--secrets", str(secrets)])
            self.assertEqual(rc_env, 0)
            self.assertNotIn(env_cred, out_env.getvalue())

            # 2. tekmar-commission writes 0600 building contract and never echoes UUID.
            out_comm = io.StringIO()
            with contextlib.redirect_stdout(out_comm):
                rc_c = climate_cli.main([
                    "tekmar-commission", "main_house",
                    "--uuid", secret_uuid,
                    "--writes-enabled",
                    "--writable-scenes", "Home,Away",
                    "--zone", "id=great_room_stat,addr=1,hard_min=50,hard_max=78,hard_floor_max=82,modes=Off|Heat|Cool|Auto",
                    "--secrets", str(secrets),
                    "--json",
                ])
            self.assertEqual(rc_c, 0)
            self.assertNotIn(secret_uuid, out_comm.getvalue())
            bpath = daemon.tekmar_building_path(secrets, "main_house")
            self.assertEqual(stat.S_IMODE(bpath.stat().st_mode), 0o600)
            loaded = daemon.read_tekmar_building(secrets, "main_house")
            assert loaded is not None
            self.assertEqual(loaded.building_uuid, secret_uuid)
            self.assertTrue(loaded.writes_enabled)
            self.assertEqual(loaded.writable_scenes, ("Home", "Away"))
            zone = loaded.zone_by_id("great_room_stat")
            assert zone is not None
            self.assertEqual(zone.addr, "1")
            self.assertEqual(zone.hard_min, 50.0)
            self.assertEqual(zone.hard_max, 78.0)
            self.assertEqual(zone.hard_floor_max, 82.0)

            # 3. status CLI against live TekmarServer (whole house + single zone, text + --json).
            with oh_climate_sim.TekmarServer(
                secrets=secrets,
                contracts={"main_house": loaded},
                credential=env_cred,
            ) as server:
                out_all = io.StringIO()
                with contextlib.redirect_stdout(out_all):
                    rc_s = climate_cli.main(["status", "--url", server.url, "--secrets", str(secrets)])
                self.assertEqual(rc_s, 0)
                text_out = out_all.getvalue()
                self.assertIn("tekmar/main_house: online", text_out)
                self.assertIn("great_room_stat: online", text_out)
                self.assertNotIn(secret_uuid, text_out)

                out_json = io.StringIO()
                with contextlib.redirect_stdout(out_json):
                    rc_j = climate_cli.main(["status", "--url", server.url, "--secrets", str(secrets), "--json"])
                self.assertEqual(rc_j, 0)
                parsed = json.loads(out_json.getvalue())
                self.assertTrue(parsed["ok"])
                self.assertIn("tekmar", parsed)
                self.assertIn("main_house", parsed["tekmar"]["buildings"])
                self.assertNotIn(secret_uuid, out_json.getvalue())

                out_one = io.StringIO()
                with contextlib.redirect_stdout(out_one):
                    rc_1 = climate_cli.main(["status", "great_room_stat", "--url", server.url])
                self.assertEqual(rc_1, 0)
                self.assertIn("great_room_stat: online", out_one.getvalue())
                self.assertIn("floor=74.0F", out_one.getvalue())

    def test_tekmar_discover_cli_reads_buildings_plant_and_zones_without_writes(self):
        cred = "-".join(("disc", "secret", "cred", "789"))
        uuid = "00000000-0000-4000-8000-000000000101"
        cloud = oh_climate_sim.FakeTekmarCloud(valid_email="demo@example.invalid", valid_credential=cred)
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            daemon.write_tekmar_auth(secrets, email="demo@example.invalid", password=cred)

            # Default output redacts full UUID and never echoes credentials.
            out_text = io.StringIO()
            with mock.patch.object(climate_cli, "_tekmar_transport", return_value=cloud), \
                    contextlib.redirect_stdout(out_text):
                rc = climate_cli.main(["tekmar-discover", "--secrets", str(secrets)])
            self.assertEqual(rc, 0)
            text = out_text.getvalue()
            self.assertIn("Tekmar 486 Cloud discovery (read-only)", text)
            self.assertIn("...0101", text)
            self.assertNotIn(uuid, text)
            self.assertNotIn(cred, text)
            self.assertIn("addr=1", text)
            self.assertIn("Plant:", text)

            # --show-uuids --json returns structured discovery with full UUID and zero cloud writes.
            out_json = io.StringIO()
            with mock.patch.object(climate_cli, "_tekmar_transport", return_value=cloud), \
                    contextlib.redirect_stdout(out_json):
                rc_j = climate_cli.main(["tekmar-discover", "--secrets", str(secrets), "--show-uuids", "--json"])
            self.assertEqual(rc_j, 0)
            data = json.loads(out_json.getvalue())
            self.assertTrue(data["ok"])
            self.assertEqual(data["units"], "F")
            self.assertEqual(len(data["buildings"]), 2)
            bldg = data["buildings"][0]
            self.assertEqual(bldg["uuid"], uuid)
            self.assertTrue(bldg["online"])
            self.assertIsNotNone(bldg["plant"])
            self.assertGreaterEqual(len(bldg["zones"]), 1)
            self.assertNotIn(cred, out_json.getvalue())
            self.assertFalse(any(m in ("PUT", "POST") and "/buildings/" in p for m, p, _b in cloud.requests))

            # --from-house commissions all tekmar_cloud thermostats for a building from devices.yaml.
            house_yaml = Path(tmp) / "devices.yaml"
            house_yaml.write_text(
                "version: 2\n"
                "rooms:\n"
                "  den: {label: Den, tag: LivingRoom}\n"
                "devices:\n"
                "  - id: main_gw\n"
                "    room: den\n"
                "    kind: climate_gateway\n"
                "    controls: {observe: [tekmar_cloud]}\n"
                "    config:\n"
                "      tekmar_cloud: {building: main_house, scale: F}\n"
                "  - id: den_stat\n"
                "    room: den\n"
                "    kind: thermostat\n"
                "    via: main_gw\n"
                "    controls: {observe: [tekmar_cloud]}\n"
                "    config:\n"
                "      tekmar_cloud: {address: b04, scale: F, hard_min: 50, hard_max: 78, hard_floor_max: 80}\n",
                encoding="utf-8",
            )
            out_fh = io.StringIO()
            with contextlib.redirect_stdout(out_fh):
                rc_fh = climate_cli.main([
                    "tekmar-commission", "main_house",
                    "--uuid", uuid,
                    "--from-house", str(house_yaml),
                    "--secrets", str(secrets),
                    "--json",
                ])
            self.assertEqual(rc_fh, 0)
            fh_data = json.loads(out_fh.getvalue())
            self.assertFalse(fh_data["writes_enabled"])
            self.assertEqual([z["device_id"] for z in fh_data["zones"]], ["den_stat"])
            self.assertEqual(fh_data["zones"][0]["addr"], "b04")
            self.assertFalse(fh_data["zones"][0]["writes_enabled"])
            self.assertNotIn(uuid, out_fh.getvalue())

    def test_background_poll_returns_cached_snapshot_without_blocking(self):
        import asyncio
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            now_box = [datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)]
            buildings = {"main_house": oh_climate_sim.default_tekmar_buildings()["main_house"]}
            cloud = oh_climate_sim.FakeTekmarCloud(buildings, expected_bearer="test-token")
            for contract in oh_climate_sim.default_tekmar_contracts(buildings, writes_enabled=False).values():
                daemon.write_tekmar_building(secrets, contract)

            gate = threading.Event()
            slow_mode = [False]

            def transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tekmar_api.TekmarResponse:
                if slow_mode[0]:
                    gate.wait(timeout=5.0)
                return cloud(method, url, headers, body)

            service = daemon.ClimateService(
                secrets,
                tekmar_transport=transport,
                tekmar_token_provider=lambda: "test-token",
                now=lambda: now_box[0],
                poll_interval_s=55.0,
                background_poll=True,
                log=lambda _m: None,
            )

            async def _exercise() -> None:
                code1, data1 = await service.get_tekmar_overview()
                self.assertEqual(code1, 200)
                self.assertTrue(data1["ok"])
                self.assertIn("main_house", data1["buildings"])
                first_temp = data1["buildings"]["main_house"]["zones"]["great_room_stat"]["temp"]
                self.assertIsNotNone(first_temp)

                # Advance past poll_interval_s and stall the cloud transport; GET must return cached data immediately!
                now_box[0] += timedelta(seconds=60)
                slow_mode[0] = True
                t0 = time.monotonic()
                code2, data2 = await service.get_tekmar_overview()
                elapsed = time.monotonic() - t0
                self.assertEqual(code2, 200)
                self.assertLess(elapsed, 0.5)
                self.assertEqual(data2["buildings"]["main_house"]["zones"]["great_room_stat"]["temp"], first_temp)

                gate.set()
                await service.close()

            asyncio.run(_exercise())

    def test_error_history_not_treated_as_active_fault_when_building_ok(self):
        buildings = {"main_house": oh_climate_sim.default_tekmar_buildings()["main_house"]}
        cloud = oh_climate_sim.FakeTekmarCloud(buildings, expected_bearer="test-token")
        contracts = oh_climate_sim.default_tekmar_contracts(buildings, writes_enabled=False)

        # Simulate Tekmar 486: building summary has status="Okay" and errors=[], while
        # /buildings/{uuid}/errors holds an old historical "Internet Unavailable" log entry.
        hist_entry = {
            "name": "Internet Unavailable",
            "type": "Warning",
            "desc": "The tekmarNet Gateway is unable to connect to the Watts Cloud.",
            "time": "2026-10-01T04:12:00Z",
        }

        def transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tekmar_api.TekmarResponse:
            if method == "GET" and url.endswith("/errors"):
                return tekmar_api.TekmarResponse(200, json.dumps([hist_entry]).encode("utf-8"), {"Content-Type": "application/json"})
            return cloud(method, url, headers, body)

        client = tekmar_api.TekmarClient(transport, lambda: "test-token", contracts=tuple(contracts.values()))
        snap = client.poll_building(contracts["main_house"])
        self.assertTrue(snap.online)
        self.assertEqual(snap.errors, ())
        self.assertEqual(len(snap.error_history), 1)
        self.assertEqual(snap.error_history[0].name, "Internet Unavailable")
        self.assertIsNotNone(snap.error_history[0].time)

    def test_short_active_error_token_matches_history_and_missing_zone_reports_offline(self):
        buildings = {"main_house": oh_climate_sim.default_tekmar_buildings()["main_house"]}
        cloud = oh_climate_sim.FakeTekmarCloud(buildings, expected_bearer="test-token")
        contracts = oh_climate_sim.default_tekmar_contracts(buildings, writes_enabled=False)
        contract = contracts["main_house"]
        dropped_zone = contract.zones[0]
        kept_zone = contract.zones[1]

        bus_err = {
            "name": "Mix 2 Bus",
            "type": "Error",
            "desc": "Communication has been lost on the tN4 Mix 2 Bus.",
            "time": "2026-12-09T15:52:45Z",
        }

        def transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tekmar_api.TekmarResponse:
            resp = cloud(method, url, headers, body)
            if method == "GET" and url.startswith("/buildings?"):
                rows = json.loads(resp.body)
                rows[0]["status"] = "Alert"
                rows[0]["errors"] = ["lost"]
                return tekmar_api.TekmarResponse(200, json.dumps(rows).encode("utf-8"), resp.headers)
            if method == "GET" and url.endswith("/errors"):
                return tekmar_api.TekmarResponse(200, json.dumps([bus_err]).encode("utf-8"), resp.headers)
            if method == "GET" and url.endswith("/devices"):
                devs = [d for d in json.loads(resp.body) if str(d.get("addr")) != dropped_zone.addr]
                return tekmar_api.TekmarResponse(200, json.dumps(devs).encode("utf-8"), resp.headers)
            return resp

        # Active short token "lost" resolves to the matching error_history entry.
        client = tekmar_api.TekmarClient(transport, lambda: "test-token", contracts=tuple(contracts.values()))
        snap = client.poll_building(contract)
        self.assertTrue(snap.online)
        self.assertEqual(len(snap.errors), 1)
        self.assertEqual(snap.errors[0].name, "Mix 2 Bus")
        self.assertIn("lost", snap.errors[0].desc or "")

        # Defensive address matching handles leading-zero and case differences.
        padded_contract = tekmar_api.TekmarBuildingContract(
            building_id="test_b",
            building_uuid="test-uuid-1",
            zones=(
                tekmar_api.TekmarZoneContract(device_id="z_five", addr="05"),
                tekmar_api.TekmarZoneContract(device_id="z_bfour", addr="b04"),
            ),
        )
        self.assertEqual(padded_contract.zone_by_addr("5").device_id, "z_five")  # type: ignore[union-attr]
        self.assertEqual(padded_contract.zone_by_addr("B04").device_id, "z_bfour")  # type: ignore[union-attr]

        # Daemon payload marks a zone missing from a live building snapshot offline (zone_not_reported), not unknown/initializing.
        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp)
            daemon.write_tekmar_building(sec, contract)
            state = daemon._TekmarBuildingState("main_house")
            state.snapshot = snap
            svc = daemon.ClimateService(secrets=sec, tekmar_transport=transport, now=lambda: datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc))
            missing_payload = svc.tekmar_zone_payload(dropped_zone.device_id, contract, dropped_zone, state)
            kept_payload = svc.tekmar_zone_payload(kept_zone.device_id, contract, kept_zone, state)
            self.assertIs(missing_payload["online"], False)
            self.assertEqual(missing_payload["error"], "zone_not_reported")
            self.assertTrue(missing_payload["stale"])
            self.assertIs(kept_payload["online"], True)
            self.assertIsNone(kept_payload["error"])

    def test_fan_setting_numeric_enum_decodes_and_maps_wire_value(self):
        spec = tekmar_api._parse_setting_spec({
            "name": "Fan",
            "val": 0,
            "min": 0,
            "max": 100,
            "steps": 100,
            "units": "%",
            "enum": [{"val": 0, "text": "Auto"}, {"val": 100, "text": "On"}],
        })
        assert spec is not None
        self.assertEqual(spec.val, "Auto")
        self.assertEqual(spec.enum, ("Auto", "On"))
        self.assertEqual(spec.enum_values.get("auto"), "0")
        self.assertEqual(spec.enum_values.get("on"), "100")

    def test_mode_lowercase_wire_put_and_fan_readback_confirmation(self):
        now_box = [datetime(2026, 12, 8, 22, 40, 0, tzinfo=timezone.utc)]
        with oh_climate_sim.TekmarServer(
            writes_enabled=True,
            now=lambda: now_box[0],
            poll_interval_s=60.0,
        ) as server:
            base = server.url
            # Prime snapshot so fan_spec is cached.
            self.assertEqual(_http_json(f"{base}/tekmar/buildings/main_house")[0], 200)

            # Lowercase mode input is accepted and sent lowercase to Tekmar Cloud (official SPA format).
            code, acked = _http_json(
                f"{base}/tekmar/devices/great_room_stat/command",
                method="POST",
                payload={"mode": "cool", "cool_setpoint": 73.0, "fan_mode": "On"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(acked["last_write_state"], "acknowledged")

            mode_puts = [b for m, p, b in server.cloud.requests if m == "PUT" and p.endswith("/settings/mode")]
            self.assertEqual(mode_puts[-1], "cool")

            # Later readback confirms mode, cool setpoint, AND fan enum mapping cleanly.
            now_box[0] = now_box[0] + timedelta(seconds=5)
            code2, refreshed = _http_json(f"{base}/tekmar/buildings/main_house/refresh", method="POST", payload={})
            self.assertEqual(code2, 200)
            z = refreshed["zones"]["great_room_stat"]
            self.assertEqual(z["mode"], "Cool")
            self.assertEqual(z["cool_setpoint"], 73.0)
            self.assertEqual(z["fan_mode"], "On")
            self.assertEqual(z["last_write_state"], "confirmed")

    def test_empty_writable_scenes_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            contract = tekmar_api.TekmarBuildingContract(
                building_id="main_house",
                building_uuid="00000000-0000-4000-8000-000000000101",
                writes_enabled=True,
                writable_scenes=(),
                zones=(
                    tekmar_api.TekmarZoneContract(
                        device_id="great_room_stat",
                        addr="1",
                        writes_enabled=True,
                        hard_min=50.0,
                        hard_max=78.0,
                        writable_modes=("Off", "Heat", "Cool", "Auto"),
                    ),
                ),
            )
            with oh_climate_sim.TekmarServer(secrets=secrets, contracts={"main_house": contract}) as server:
                code, body = _http_json(
                    f"{server.url}/tekmar/buildings/main_house/scene",
                    method="POST",
                    payload={"scene": "Away"},
                )
                self.assertEqual(code, 409)
                self.assertEqual(body["error"], "scene_not_writable")

    def test_silent_refresh_error_falls_back_to_self_asserted(self):
        cred = "-".join(("fallback", "cred", "test"))
        cloud = oh_climate_sim.FakeTekmarCloud(valid_email="demo@example.invalid", valid_credential=cred)
        calls: list[str] = []

        def flaky_transport(method: str, url_or_path: str, headers: dict[str, str], body: bytes | None):
            calls.append(f"{method} {url_or_path}")
            if url_or_path == "/refresh":
                raise tekmar_api.TekmarError("cloud_unreachable")
            return cloud(method, url_or_path, headers, body)

        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            auth_path = daemon.write_tekmar_auth(secrets, email="demo@example.invalid", password=cred)
            auth = tekmar_api.TekmarAuthSession(auth_path, transport=flaky_transport)
            tok = auth.refresh(force=True)
            self.assertTrue(bool(tok))
            self.assertFalse(auth.auth_circuit_open)
            self.assertEqual(auth.consecutive_failures, 0)
            self.assertIn("GET /refresh", calls)

    def test_status_uses_http_devices_without_local_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            with oh_climate_sim.TekmarServer(secrets=secrets) as server:
                code, dlist = _http_json(f"{server.url}/devices")
                self.assertEqual(code, 200)
                self.assertEqual(dlist, {"ok": True, "devices": []})

                # Status succeeds even when pointing to no local secrets dir.
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = climate_cli.main(["status", "--url", server.url, "--json"])
                self.assertEqual(rc, 0)
                parsed = json.loads(out.getvalue())
                self.assertTrue(parsed["ok"])
                self.assertIn("main_house", parsed["tekmar"]["buildings"])

    def test_daemon_tekmar_auth_and_sync_endpoints(self):
        cred = "-".join(("web", "auth", "cred", "321"))
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets"
            with oh_climate_sim.TekmarServer(
                secrets=secrets,
                contracts={},
                email="admin@example.invalid",
                credential=cred,
                write_auth_file=False,
            ) as server:
                base = server.url
                # Initially unconfigured.
                code0, st0 = _http_json(f"{base}/tekmar/auth")
                self.assertEqual(code0, 200)
                self.assertFalse(st0["configured"])

                # Wrong password fails with 401 and does not persist credentials.
                bad_cred = "-".join(("wrong", "cred"))
                code_bad, bad = _http_json(
                    f"{base}/tekmar/auth",
                    method="POST",
                    payload={"email": "admin@example.invalid", "password": bad_cred, "verify": True},
                )
                self.assertEqual(code_bad, 401)
                self.assertFalse(bad["ok"])
                self.assertFalse(daemon.tekmar_auth_path(secrets).exists())

                # Valid credentials verify live, store 0600 file, mask email, and never leak secret.
                code_ok, ok_body = _http_json(
                    f"{base}/tekmar/auth",
                    method="POST",
                    payload={"email": "admin@example.invalid", "password": cred, "verify": True},
                )
                self.assertEqual(code_ok, 200)
                self.assertTrue(ok_body["configured"])
                self.assertTrue(ok_body["verified"])
                self.assertEqual(ok_body["email_masked"], "ad***@example.invalid")
                self.assertNotIn(cred, json.dumps(ok_body))
                self.assertEqual(stat.S_IMODE(daemon.tekmar_auth_path(secrets).stat().st_mode), 0o600)

                # POST /tekmar/sync auto-discovers and matches buildings by bus address without leaking UUIDs.
                sync_payload = {
                    "buildings": [
                        {
                            "building_id": "main_house",
                            "gateway_name": "Main House",
                            "writes_enabled": True,
                            "writable_scenes": [],
                            "zones": [
                                {
                                    "device_id": "great_room_stat",
                                    "addr": "1",
                                    "writes_enabled": True,
                                    "hard_min": 50.0,
                                    "hard_max": 78.0,
                                    "hard_floor_max": 80.0,
                                    "writable_modes": ["Off", "Heat", "Cool", "Auto", "Vent"],
                                }
                            ],
                        }
                    ]
                }
                code_s, sync_res = _http_json(f"{base}/tekmar/sync", method="POST", payload=sync_payload)
                self.assertEqual(code_s, 200)
                self.assertEqual(sync_res["changed"], ["main_house"])
                self.assertEqual(sync_res["buildings"][0]["action"], "create")
                self.assertEqual(sync_res["buildings"][0]["uuid_source"], "discovered")
                self.assertNotIn("00000000-0000-4000-8000-000000000101", json.dumps(sync_res))

                # Second identical sync is idempotent and preserves UUID without cloud discovery.
                code_s2, sync_res2 = _http_json(f"{base}/tekmar/sync", method="POST", payload=sync_payload)
                self.assertEqual(code_s2, 200)
                self.assertEqual(sync_res2["changed"], [])
                self.assertEqual(sync_res2["buildings"][0]["action"], "unchanged")
                self.assertEqual(sync_res2["buildings"][0]["uuid_source"], "preserved")

    def test_cli_sync_and_secrets_install_preserve_uuids_and_enforce_custody(self):
        from oh_install import secrets as secrets_installer

        cred = "-".join(("sync", "cli", "cred", "654"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secrets_dir = root / "secrets"
            daemon.write_tekmar_auth(secrets_dir, email="demo@example.invalid", password=cred)
            house_yaml = root / "devices.yaml"
            house_yaml.write_text(
                "version: 2\n"
                "rooms:\n"
                "  great_room: {label: Great Room, tag: LivingRoom}\n"
                "devices:\n"
                "  - id: main_gw\n"
                "    room: great_room\n"
                "    kind: climate_gateway\n"
                "    controls: {observe: [tekmar_cloud]}\n"
                "    config:\n"
                "      tekmar_cloud: {building: main_house, scale: F}\n"
                "  - id: great_room_stat\n"
                "    room: great_room\n"
                "    kind: thermostat\n"
                "    via: main_gw\n"
                "    controls: {observe: [tekmar_cloud], control: [tekmar_cloud]}\n"
                "    config:\n"
                "      tekmar_cloud: {address: '1', scale: F, hard_min: 50, hard_max: 78, hard_floor_max: 80}\n",
                encoding="utf-8",
            )
            # 1 & 2. Dry-run previews without writing; real sync creates contract & hot-refreshes live helper.
            with oh_climate_sim.TekmarServer(
                secrets=secrets_dir,
                contracts={},
                email="demo@example.invalid",
                credential=cred,
                write_auth_file=False,
            ) as server:
                out_dry = io.StringIO()
                with mock.patch.object(climate_cli, "_tekmar_transport", return_value=server.cloud), \
                        contextlib.redirect_stdout(out_dry):
                    rc_dry = climate_cli.main([
                        "sync", "--house", str(house_yaml), "--secrets", str(secrets_dir),
                        "--dry-run", "--no-refresh", "--json",
                    ])
                self.assertEqual(rc_dry, 0)
                dry_data = json.loads(out_dry.getvalue())
                self.assertEqual(dry_data["buildings"][0]["action"], "create")
                self.assertTrue(dry_data["buildings"][0]["writes_enabled"])
                self.assertFalse(daemon.tekmar_building_path(secrets_dir, "main_house").exists())

                out_sync = io.StringIO()
                with mock.patch.object(climate_cli, "_tekmar_transport", return_value=server.cloud), \
                        contextlib.redirect_stdout(out_sync):
                    rc_sync = climate_cli.main([
                        "sync", "--house", str(house_yaml), "--secrets", str(secrets_dir),
                        "--url", server.url, "--json",
                    ])
                self.assertEqual(rc_sync, 0)
                sync_data = json.loads(out_sync.getvalue())
                self.assertEqual(sync_data["changed"], ["main_house"])
                self.assertTrue(sync_data["buildings"][0]["refreshed"])
                self.assertNotIn("00000000-0000-4000-8000-000000000101", out_sync.getvalue())

                # 3. Re-sync with --read-only flips writes_enabled=False while preserving UUID.
                out_ro = io.StringIO()
                with contextlib.redirect_stdout(out_ro):
                    rc_ro = climate_cli.main([
                        "sync", "--house", str(house_yaml), "--secrets", str(secrets_dir),
                        "--read-only", "--url", server.url, "--json",
                    ])
                self.assertEqual(rc_ro, 0)
                ro_data = json.loads(out_ro.getvalue())
                self.assertEqual(ro_data["buildings"][0]["action"], "update")
                self.assertEqual(ro_data["buildings"][0]["uuid_source"], "preserved")
                self.assertFalse(ro_data["buildings"][0]["writes_enabled"])
                loaded = daemon.read_tekmar_building(secrets_dir, "main_house")
                assert loaded is not None
                self.assertEqual(loaded.building_uuid, "00000000-0000-4000-8000-000000000101")
                self.assertFalse(loaded.writes_enabled)

            # 4. oh_install.secrets.install_climate + climate_status preserve UUIDs and redact secrets.
            runtime_root = root / "runtime"
            runtime_root.mkdir()
            uid, gid = os.geteuid(), os.getegid()
            if uid > 0 and gid > 0:
                stage1 = root / "stage1"
                stage1.mkdir(mode=0o700)
                os.chmod(stage1, 0o700)
                daemon.write_tekmar_auth(stage1, email="demo@example.invalid", password=cred)
                daemon.write_tekmar_building(
                    stage1,
                    tekmar_api.TekmarBuildingContract(
                        building_id="main_house",
                        building_uuid="00000000-0000-4000-8000-000000000101",
                        writes_enabled=False,
                        zones=(tekmar_api.TekmarZoneContract(device_id="z1", addr="1", writes_enabled=False),),
                    ),
                )
                res1 = secrets_installer.install_climate(runtime_root, source=stage1, uid=uid, gid=gid)
                self.assertTrue(res1["installed"])

                # Status returns metadata only — never password or building_uuid!
                st = secrets_installer.climate_status(runtime_root, uid=uid, gid=gid)
                self.assertTrue(st["has_tekmar_auth"])
                self.assertTrue(st["buildings"]["main_house"]["has_uuid"])
                self.assertNotIn(cred, json.dumps(st))
                self.assertNotIn("00000000-0000-4000-8000-000000000101", json.dumps(st))

                # KEEP_EXISTING_UUID updates contract without exposing or losing the UUID.
                stage2 = root / "stage2"
                stage2.mkdir(mode=0o700)
                os.chmod(stage2, 0o700)
                staged_payload = tekmar_api.TekmarBuildingContract(
                    building_id="main_house",
                    building_uuid="00000000-0000-4000-8000-000000000000",
                    writes_enabled=True,
                    zones=(tekmar_api.TekmarZoneContract(device_id="z1", addr="1", writes_enabled=True),),
                ).to_dict()
                staged_payload["building_uuid"] = secrets_installer.KEEP_EXISTING_UUID
                daemon._write_private_json(daemon.tekmar_building_path(stage2, "main_house"), staged_payload)
                res2 = secrets_installer.install_climate(runtime_root, source=stage2, uid=uid, gid=gid)
                self.assertIn("tekmar_buildings/main_house.json", res2["changed"])
                installed_b = daemon.read_tekmar_building(runtime_root / "climate/secrets", "main_house")
                assert installed_b is not None
                self.assertEqual(installed_b.building_uuid, "00000000-0000-4000-8000-000000000101")
                self.assertTrue(installed_b.writes_enabled)

    def test_transient_null_status_blip_holds_online_when_gateway_fresh_and_drops_if_persisting(self):
        clock = [datetime(2026, 12, 12, 1, 0, 20, tzinfo=timezone.utc)]
        buildings = oh_climate_sim.default_tekmar_buildings()
        buildings["main_house"].updated = "2026-12-12T01:00:10Z"
        with oh_climate_sim.TekmarServer(buildings, now=lambda: clock[0]) as server:
            # 1. Healthy baseline poll.
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house")
            self.assertEqual(code, 200)
            self.assertTrue(bldg["online"])
            self.assertEqual(bldg["status"], "Okay")

            # 2. Single transient status=None poll while gateway_updated_at is fresh (10s old) holds online=True.
            clock[0] = datetime(2026, 12, 12, 1, 1, 20, tzinfo=timezone.utc)
            server.cloud.buildings["main_house"].status = None
            server.cloud.buildings["main_house"].updated = "2026-12-12T01:01:10Z"
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST")
            self.assertEqual(code, 200)
            self.assertTrue(bldg["online"])
            self.assertEqual(bldg["status"], "Okay")
            self.assertTrue(bldg["zones"]["great_room_stat"]["online"])
            _, _, mtext = _http_text(f"{server.url}/metrics")
            _, series = _parse_prom(mtext)
            self.assertEqual(_find_metric(series, "thermite_climate_building_up", building="main_house")[0][1], 1.0)

            # 3. Persisting status=None on a 2nd consecutive poll transitions to online=False.
            clock[0] = datetime(2026, 12, 12, 1, 2, 20, tzinfo=timezone.utc)
            server.cloud.buildings["main_house"].updated = "2026-12-12T01:02:10Z"
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST")
            self.assertEqual(code, 200)
            self.assertFalse(bldg["online"])
            self.assertIsNone(bldg["status"])
            self.assertFalse(bldg["zones"]["great_room_stat"]["online"])

            # 4. Recovery resets streak; explicit offline status drops immediately on 1st poll.
            clock[0] = datetime(2026, 12, 12, 1, 3, 20, tzinfo=timezone.utc)
            server.cloud.buildings["main_house"].status = "Okay"
            server.cloud.buildings["main_house"].updated = "2026-12-12T01:03:10Z"
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST")
            self.assertTrue(bldg["online"])
            clock[0] = datetime(2026, 12, 12, 1, 4, 20, tzinfo=timezone.utc)
            server.cloud.buildings["main_house"].status = "Offline"
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST")
            self.assertFalse(bldg["online"])
            self.assertEqual(bldg["status"], "Offline")

            # 5. Recovery again, then status=None with stale gateway_updated_at drops immediately.
            clock[0] = datetime(2026, 12, 12, 1, 5, 20, tzinfo=timezone.utc)
            server.cloud.buildings["main_house"].status = "Okay"
            server.cloud.buildings["main_house"].updated = "2026-12-12T01:05:10Z"
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST")
            self.assertTrue(bldg["online"])
            clock[0] = datetime(2026, 12, 12, 1, 10, 20, tzinfo=timezone.utc)
            server.cloud.buildings["main_house"].status = None
            code, bldg = _http_json(f"{server.url}/tekmar/buildings/main_house/refresh", method="POST")
            self.assertFalse(bldg["online"])


if __name__ == "__main__":
    unittest.main()
