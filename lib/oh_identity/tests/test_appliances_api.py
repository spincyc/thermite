"""Gateway Appliances REST API, Prometheus History, SSE Hub, Provider Auth/Sync,
and LAN Guest read-only enforcement."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from django.test import Client, TestCase

from oh_identity import appliances_api, appliances_history, appliances_hub
from oh_identity.models import Audit, SecurityState, User
from oh_identity.runtime import RuntimeAdapter, RuntimeContract, install_adapter
from oh_identity.services import bootstrap
from oh_identity.tests.test_core import PASSPHRASE, FakeRuntime, Policy
from oh_identity.tests.test_guest_listener import call as guest_call

APPLIANCES_CONTRACT = {
    "port": 13630,
    "units": "F",
    "devices": {
        "kitchen_fridge": {
            "id": "kitchen_fridge",
            "room": "kitchen",
            "room_label": "Kitchen",
            "label": "Kitchen Fridge",
            "kind": "refrigerator",
            "model": "CS 2092",
            "provider": "liebherr_cloud",
            "scale": "F",
            "nickname": "Kitchen Fridge",
            "poll_interval_s": 90,
            "control": True,
            "items": {},
        },
        "cellar_wine": {
            "id": "cellar_wine",
            "room": "cellar",
            "room_label": "Cellar",
            "label": "Wine Cabinet",
            "kind": "wine_cooler",
            "model": "WSbl 4201",
            "provider": "liebherr_cloud",
            "scale": "F",
            "nickname": "Wine Cabinet",
            "poll_interval_s": 90,
            "control": False,
            "items": {},
        },
    },
    "history": {"port": 15607},
}


def fake_helper_overview() -> dict:
    return {
        "ok": True,
        "provider": "liebherr_cloud",
        "units": "F",
        "auth_circuit_open": False,
        "received_at": "2026-12-09T18:00:00Z",
        "devices": {
            "kitchen_fridge": {
                "id": "kitchen_fridge",
                "label": "Kitchen Fridge",
                "device_name": "Kitchen Fridge",
                "device_type": "FRIDGE_FREEZER",
                "scale": "F",
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "write_state": "idle",
                "writes_enabled": True,
                "received_at": "2026-12-09T18:00:00Z",
                "zones": [
                    {
                        "zone_id": 0,
                        "position": "top",
                        "name": "Fridge",
                        "temp": 38.0,
                        "target": 38.0,
                        "min": 36.0,
                        "max": 48.0,
                        "unit": "F",
                        "supercool": False,
                        "hydrobreeze": "LOW",
                        "biofreshplus": "FRUIT_VEG",
                        "supported_modes": ["FRUIT_VEG", "MEAT_DAIRY", "FISH"],
                    },
                    {
                        "zone_id": 1,
                        "position": "bottom",
                        "name": "Freezer",
                        "temp": 0.0,
                        "target": 0.0,
                        "min": -15.0,
                        "max": 6.0,
                        "unit": "F",
                        "superfrost": False,
                        "icemaker": "ON",
                        "has_max_ice": True,
                    },
                ],
                "toggles": {"partymode": False, "nightmode": False},
                "lights": [{"name": "presentationlight", "target": 2, "max": 4}],
                "alarms": [],
                "capabilities": ["temperature", "supercool", "superfrost", "icemaker", "hydrobreeze", "partymode", "nightmode", "presentationlight"],
            },
            "cellar_wine": {
                "id": "cellar_wine",
                "label": "Wine Cabinet",
                "device_name": "Wine Cabinet",
                "device_type": "WINE",
                "scale": "F",
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "write_state": "idle",
                "writes_enabled": False,
                "received_at": "2026-12-09T18:00:00Z",
                "zones": [
                    {
                        "zone_id": 0,
                        "position": "top",
                        "name": "Upper Wine",
                        "temp": 54.0,
                        "target": 55.0,
                        "min": 41.0,
                        "max": 68.0,
                        "unit": "F",
                        "icemaker": "OFF",
                        "has_max_ice": False,
                    },
                ],
                "toggles": {"partymode": False, "nightmode": True},
                "lights": [{"name": "presentationlight", "target": 1, "max": 3}],
                "alarms": [],
                "capabilities": ["temperature", "nightmode", "presentationlight"],
            },
        },
    }


def fake_auth_status() -> dict:
    return {
        "configured": True,
        "key_hint": "lh_...9f42",
        "auth_circuit_open": False,
        "last_error": None,
        "devices_commissioned": ["kitchen_fridge"],
    }


def _contract() -> RuntimeContract:
    return RuntimeContract(
        rooms={"kitchen": {"sources": ["off"], "source_item": "kitchen_source"}},
        appliances=APPLIANCES_CONTRACT,
        build="0123456789abcdef",
    )


class AppliancesAPITests(TestCase):
    def setUp(self):
        SecurityState.objects.get_or_create(pk=1)
        self.admin = bootstrap("owner", PASSPHRASE)
        self.member = User.objects.create_user(username="member", password=PASSPHRASE, admin=False)
        self.adapter = RuntimeAdapter(_contract(), FakeRuntime(), Policy())
        install_adapter(self.adapter)

        self.guest_https = Client()
        self.member_client = Client()
        self.member_client.force_login(self.member)
        m_sess = self.member_client.session
        m_sess["identity_revision"] = self.member.auth_revision
        m_sess.save()
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        a_sess = self.admin_client.session
        a_sess["identity_revision"] = self.admin.auth_revision
        a_sess.save()

    def _get(self, client, path):
        return client.get(path, secure=True)

    def _post(self, client, path, data=None):
        body = "" if data is None else (data if isinstance(data, str) else json.dumps(data))
        return client.post(path, data=body, content_type="application/json", secure=True)

    def _mock_get(self, port, path):
        if path == "/liebherr/overview":
            return fake_helper_overview()
        if path == "/liebherr/auth":
            return fake_auth_status()
        return None

    def test_guest_reads_overview_on_https_and_guest_listener_but_cannot_write(self):
        with patch.object(appliances_api, "_helper_get", side_effect=self._mock_get):
            res = self._get(self.guest_https, "/api/v1/appliances")
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertEqual(body["version"], 1)
            self.assertEqual(len(body["devices"]), 2)
            self.assertEqual(body["permissions"], {"can_read": True, "can_control": False, "can_manage": False})
            self.assertNotIn("providers", body)

            # HTTPS anonymous write -> 401 login_required
            cmd = self._post(
                self.guest_https,
                "/api/v1/appliances/kitchen_fridge/command",
                {"control": "supercool", "zone_id": 0, "value": True},
            )
            self.assertEqual(cmd.status_code, 401)
            self.assertEqual(cmd.json()["error"], "login_required")

            # Guest plain-HTTP listener read -> 200; write -> 404
            g_read = guest_call("get", "/api/v1/appliances")
            self.assertEqual(g_read.status_code, 200)
            self.assertEqual(len(g_read.json()["devices"]), 2)

            g_write = guest_call(
                "post",
                "/api/v1/appliances/kitchen_fridge/command",
                {"control": "partymode", "value": True},
            )
            self.assertEqual(g_write.status_code, 404)

            g_auth = guest_call("get", "/api/v1/appliances/providers/liebherr/auth")
            self.assertEqual(g_auth.status_code, 404)

    def test_member_controls_appliances_and_validation_enforced(self):
        posts: list[tuple[str, dict]] = []

        def fake_post(port, path, payload, *, timeout=None):
            posts.append((path, payload))
            return {"ok": True, "state": {"online": True}}

        with patch.object(appliances_api, "_helper_get", side_effect=self._mock_get), \
             patch.object(appliances_api, "_helper_post", side_effect=fake_post):
            # Valid temperature command
            res = self._post(
                self.member_client,
                "/api/v1/appliances/kitchen_fridge/command",
                {"control": "temperature", "zone_id": 0, "target": 37},
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(posts[-1], ("/liebherr/devices/kitchen_fridge/command",
                                         {"control": "temperature", "zone_id": 0, "target": 37.0, "unit": "F"}))

            # Out-of-bounds temperature -> 400 appliance_limit_clamped
            clamped = self._post(
                self.member_client,
                "/api/v1/appliances/kitchen_fridge/command",
                {"control": "temperature", "zone_id": 0, "target": 60},
            )
            self.assertEqual(clamped.status_code, 400)
            self.assertEqual(clamped.json()["error"], "appliance_limit_clamped")
            self.assertEqual(clamped.json()["min"], 36.0)
            self.assertEqual(clamped.json()["max"], 48.0)

            # Valid icemaker, hydrobreeze, partymode, presentationlight
            for payload in (
                {"control": "icemaker", "zone_id": 1, "mode": "max_ice"},
                {"control": "hydrobreeze", "zone_id": 0, "mode": "HIGH"},
                {"control": "biofreshplus", "zone_id": 0, "mode": "FISH"},
                {"control": "partymode", "value": True},
                {"control": "presentationlight", "target": 3},
            ):
                r = self._post(self.member_client, "/api/v1/appliances/kitchen_fridge/command", payload)
                self.assertEqual(r.status_code, 200, payload)

            # Unsupported power off rejected
            bad_power = self._post(
                self.member_client,
                "/api/v1/appliances/kitchen_fridge/command",
                {"control": "power", "value": False},
            )
            self.assertEqual(bad_power.status_code, 400)
            self.assertEqual(bad_power.json()["error"], "invalid_command")

            # Read-only appliance refused
            ro = self._post(
                self.member_client,
                "/api/v1/appliances/cellar_wine/command",
                {"control": "nightmode", "value": False},
            )
            self.assertEqual(ro.status_code, 403)
            self.assertEqual(ro.json()["error"], "appliance_forbidden")

            # Unknown appliance -> 404
            unk = self._post(
                self.member_client,
                "/api/v1/appliances/ghost_fridge/command",
                {"control": "partymode", "value": True},
            )
            self.assertEqual(unk.status_code, 404)
            self.assertEqual(unk.json()["error"], "unknown_appliance")

            # Refresh works for member
            ref = self._post(self.member_client, "/api/v1/appliances/kitchen_fridge/refresh")
            self.assertEqual(ref.status_code, 200)
            self.assertEqual(posts[-1], ("/liebherr/devices/kitchen_fridge/refresh", {}))

            # Member cannot access admin provider endpoints
            for path in (
                "/api/v1/appliances/providers/liebherr/auth",
                "/api/v1/appliances/providers/liebherr/discover",
                "/api/v1/appliances/providers/liebherr/sync",
            ):
                denied = self._post(self.member_client, path, {})
                self.assertEqual(denied.status_code, 403)

    def test_admin_auth_discover_sync_and_no_secret_leak(self):
        secret_key = "lh_test_super_secret_homeapi_key_99999"

        def fake_post(port, path, payload, *, timeout=None):
            if path == "/liebherr/auth":
                self.assertEqual(payload["api_key"], secret_key)
                return {"ok": True, "verified": True, "devices_discovered": 2}
            if path == "/liebherr/discover":
                return {"ok": True, "devices": [{"cloud_device_id": "cloud-1", "nickname": "Kitchen Fridge"}]}
            if path == "/liebherr/sync":
                self.assertEqual(len(payload["devices"]), 2)
                return {"ok": True, "changed": ["kitchen_fridge"]}
            raise AssertionError(path)

        with patch.object(appliances_api, "_helper_get", side_effect=self._mock_get), \
             patch.object(appliances_api, "_helper_post", side_effect=fake_post):
            ov = self._get(self.admin_client, "/api/v1/appliances")
            self.assertEqual(ov.status_code, 200)
            prov = ov.json()["providers"]["liebherr_cloud"]
            self.assertTrue(prov["configured"])
            self.assertEqual(prov["uncommissioned_devices"], ["cellar_wine"])
            self.assertTrue(prov["needs_sync"])

            res = self._post(
                self.admin_client,
                "/api/v1/appliances/providers/liebherr/auth",
                {"api_key": secret_key, "verify": True},
            )
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json()["verified"])
            self.assertNotIn(secret_key, res.content.decode())
            # Audit log never contains raw secret
            audit_rows = list(Audit.objects.filter(action="appliances.liebherr_auth").values_list("target", flat=True))
            self.assertEqual(audit_rows, ["verified"])
            self.assertNotIn(secret_key, "".join(audit_rows))

            disc = self._post(self.admin_client, "/api/v1/appliances/providers/liebherr/discover", {})
            self.assertEqual(disc.status_code, 200)
            self.assertEqual(len(disc.json()["devices"]), 1)

            sync = self._post(
                self.admin_client,
                "/api/v1/appliances/providers/liebherr/sync",
                {"dry_run": False},
            )
            self.assertEqual(sync.status_code, 200)
            self.assertEqual(sync.json()["changed"], ["kitchen_fridge"])

    def test_history_and_hub_deduplicate_volatile_timestamps(self):
        def fake_fetch(port, expr, start, end, step):
            if "zone_temp" in expr:
                return [{"metric": {"device": "kitchen_fridge", "zone": "0"}, "values": [[start + step, "38.2"], [end, "38.0"]]}]
            if "zone_target" in expr:
                return [{"metric": {"device": "kitchen_fridge", "zone": "0"}, "values": [[start + step, "38.0"], [end, "38.0"]]}]
            return []

        hist = appliances_history.read(self.adapter.contract, "6h", now=1700000000.0, fetch=fake_fetch)
        self.assertEqual(hist["window"], "6h")
        self.assertEqual(len(hist["devices"]["kitchen_fridge"]["0"]["temp"]), 2)
        self.assertEqual(hist["devices"]["kitchen_fridge"]["0"]["target"][0][1], 38.0)

        async def check_hub():
            hub = appliances_hub.AppliancesHub(self.adapter)
            ov = {
                "version": 1,
                "units": "F",
                "devices": [{"id": "kitchen_fridge", "received_at": "2026-12-09T18:00:00Z", "online": True}],
                "permissions": {"can_control": True},
                "providers": {"liebherr_cloud": {"configured": True}},
            }
            hub._publish(ov)
            snap = json.loads(hub.snapshot(appliances_hub.VIEW).decode().split("data: ", 1)[1])
            self.assertEqual(snap["type"], "snapshot")
            self.assertEqual(snap["view"], "appliances")
            self.assertNotIn("permissions", snap["appliances"])
            self.assertNotIn("providers", snap["appliances"])
            before_events = hub.counters["events"]
            # Volatile timestamp change only -> no update frame
            ov2 = {
                "version": 1,
                "units": "F",
                "devices": [{"id": "kitchen_fridge", "received_at": "2026-12-09T18:01:00Z", "online": True}],
            }
            hub._publish(ov2)
            self.assertEqual(hub.counters["events"], before_events)
            # Actual state change -> emits update frame
            ov3 = {
                "version": 1,
                "units": "F",
                "devices": [{"id": "kitchen_fridge", "received_at": "2026-12-09T18:02:00Z", "online": False}],
            }
            hub._publish(ov3)
            self.assertEqual(hub.counters["events"], before_events + 1)

        asyncio.run(check_hub())
