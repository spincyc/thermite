"""Gateway Power REST API, Prometheus History, SSE Hub, Tuya Local admin
commissioning, and LAN Guest read-only enforcement."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from django.test import Client, TestCase

from oh_identity import power_api, power_history, power_hub
from oh_identity.models import Audit, SecurityState, User
from oh_identity.runtime import RuntimeAdapter, RuntimeContract, install_adapter
from oh_identity.services import bootstrap
from oh_identity.tests.test_core import PASSPHRASE, FakeRuntime, Policy
from oh_identity.tests.test_guest_listener import call as guest_call


POWER_CONTRACT = {
    "port": 13631,
    "devices": {
        "dock_aerator": {
            "id": "dock_aerator",
            "room": "dock",
            "room_label": "Boat Dock",
            "label": "Dock Aerator",
            "kind": "smart_plug",
            "model": "Smart Plug",
            "provider": "tuya_local",
            "version": "3.5",
            "ip": "192.0.2.41",
            "poll_interval_s": 30,
            "control": True,
            "expected_min_watts": 250,
            "expected_max_watts": 900,
            "items": {},
        },
        "patio_ro": {
            "id": "patio_ro",
            "room": "patio",
            "room_label": "Patio",
            "label": "Patio Meter",
            "kind": "smart_plug",
            "model": "Smart Plug",
            "provider": "tuya_local",
            "version": "3.5",
            "ip": "192.0.2.42",
            "poll_interval_s": 30,
            "control": False,
            "items": {},
        },
    },
    "history": {"port": 15607},
}


def fake_helper_overview() -> dict:
    return {
        "ok": True,
        "generated_at": "2026-12-10T18:00:00Z",
        "devices": [
            {
                "ok": True,
                "id": "dock_aerator",
                "provider": "tuya_local",
                "label": "Dock Aerator",
                "room": "dock",
                "room_label": "Boat Dock",
                "kind": "smart_plug",
                "ip": "192.0.2.41",
                "version": "3.5",
                "gw_id_hint": "eb01...9a01",
                "key_configured": True,
                "commissioned": True,
                "control": True,
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "error": None,
                "load_warning": None,
                "expected_min_watts": 250,
                "expected_max_watts": 900,
                "write_state": "confirmed",
                "received_at": "2026-12-10T18:00:00Z",
                "switch_on": True,
                "power_watts": 540.0,
                "current_amps": 4.5,
                "voltage_volts": 120.0,
                "energy_kwh": 18.4,
                "metered": True,
            },
            {
                "ok": True,
                "id": "patio_ro",
                "provider": "tuya_local",
                "label": "Patio Meter",
                "room": "patio",
                "room_label": "Patio",
                "kind": "smart_plug",
                "ip": "192.0.2.42",
                "version": "3.5",
                "gw_id_hint": "eb02...9a02",
                "key_configured": True,
                "commissioned": True,
                "control": False,
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "error": None,
                "load_warning": None,
                "write_state": "idle",
                "received_at": "2026-12-10T18:00:00Z",
                "switch_on": False,
                "power_watts": None,
                "current_amps": None,
                "voltage_volts": None,
                "energy_kwh": None,
                "metered": False,
            },
        ],
    }


class PowerApiTests(TestCase):
    def setUp(self) -> None:
        SecurityState.objects.get_or_create(pk=1)
        self.admin = bootstrap("owner", PASSPHRASE)
        self.member = User.objects.create_user(username="operator", password=PASSPHRASE, admin=False)
        contract = RuntimeContract(
            rooms={"den": {"sources": ["player"], "source_item": "loc_den_source"}},
            power=POWER_CONTRACT,
            build="0123456789abcdef",
        )
        self.adapter = RuntimeAdapter(contract, FakeRuntime(), Policy())
        install_adapter(self.adapter)

    def _client(self, username: str | None = None) -> Client:
        client = Client()
        if username:
            resp = client.post(
                "/api/v1/session",
                data=json.dumps({"username": username, "password": PASSPHRASE}),
                content_type="application/json",
                secure=True,
            )
            self.assertEqual(resp.status_code, 200)
        return client

    def test_guest_can_read_overview_and_history_but_cannot_control(self) -> None:
        with patch.object(power_api, "_helper_get", return_value=fake_helper_overview()):
            resp = self._client().get("/api/v1/power", secure=True)
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(len(body["devices"]), 2)
            self.assertEqual(body["permissions"], {"can_read": True, "can_control": False, "can_manage": False})
            self.assertNotIn("providers", body)

            # Plain-HTTP LAN guest listener reads GET /api/v1/power and refuses POST command with 404.
            g_resp = guest_call("get", "/api/v1/power")
            self.assertEqual(g_resp.status_code, 200)
            self.assertEqual(guest_call("post", "/api/v1/power/dock_aerator/command", {"state": "OFF"}).status_code, 404)

        # HTTPS guest gets 401 on control endpoint.
        resp = self._client().post(
            "/api/v1/power/dock_aerator/command",
            data=json.dumps({"state": "OFF"}),
            content_type="application/json",
            secure=True,
        )
        self.assertEqual(resp.status_code, 401)

    def test_member_can_command_and_refresh_writable_plug_only(self) -> None:
        member = self._client("operator")
        with (
            patch.object(power_api, "_helper_get", return_value=fake_helper_overview()),
            patch.object(power_api, "_helper_post", return_value={"ok": True, "write_state": "confirmed", "device": {"id": "dock_aerator", "switch_on": False}}) as mock_post,
        ):
            resp = member.post(
                "/api/v1/power/dock_aerator/command",
                data=json.dumps({"state": "OFF"}),
                content_type="application/json",
                secure=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["write_state"], "confirmed")
            mock_post.assert_called_once_with(13631, "/power/devices/dock_aerator/command", {"state": "OFF"})

            # Read-only plug refused with 403.
            ro_resp = member.post(
                "/api/v1/power/patio_ro/command",
                data=json.dumps({"state": "ON"}),
                content_type="application/json",
                secure=True,
            )
            self.assertEqual(ro_resp.status_code, 403)

            # Admin-only endpoints refused for Member with 403.
            adm_resp = member.post(
                "/api/v1/power/providers/tuya/discover",
                data=json.dumps({}),
                content_type="application/json",
                secure=True,
            )
            self.assertEqual(adm_resp.status_code, 403)

    def test_admin_commission_redacts_secret_and_audits(self) -> None:
        admin = self._client("owner")
        secret_key = "0123456789abcdef"
        gw_id = "eb001122334455667788aa"
        with (
            patch.object(power_api, "_helper_get", return_value=fake_helper_overview()),
            patch.object(power_api, "_helper_post", return_value={"ok": True, "verified": True, "device": {"id": "dock_aerator", "commissioned": True}}) as mock_post,
        ):
            resp = admin.post(
                "/api/v1/power/providers/tuya/commission",
                data=json.dumps({
                    "device_id": "dock_aerator",
                    "ip": "192.0.2.41",
                    "gw_id": gw_id,
                    "local_key": secret_key,
                    "version": "3.5",
                    "verify": True,
                }),
                content_type="application/json",
                secure=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn(secret_key, resp.content.decode("utf-8"))
            self.assertNotIn(gw_id, resp.content.decode("utf-8"))
            self.assertTrue(mock_post.called)
            audit_rows = list(Audit.objects.filter(action="power.tuya_commission").values_list("target", flat=True))
            self.assertEqual(audit_rows, ["dock_aerator:verified"])
            self.assertNotIn(secret_key, " ".join(audit_rows))

    def test_power_history_and_hub_snapshot(self) -> None:
        def fake_fetch(_port, expr, start, end, _step):
            if expr == "thermite_power_switch_on":
                return [{"metric": {"device": "dock_aerator"}, "values": [[start, "1"], [end, "0"]]}]
            if expr == "thermite_power_watts":
                return [{"metric": {"device": "dock_aerator"}, "values": [[start, "540.5"], [end, "0.4"]]}]
            return []

        hist = power_history.read(self.adapter.contract, "24h", now=1765389600, fetch=fake_fetch)
        self.assertEqual(hist["window"], "24h")
        self.assertEqual(len(hist["devices"]["dock_aerator"]["switch_on"]), 2)
        self.assertEqual(hist["devices"]["dock_aerator"]["power_watts"][0][1], 540.5)

        async def check_hub() -> str:
            hub = power_hub.PowerHub(self.adapter, poll=60.0)
            hub._publish(fake_helper_overview())
            return hub.snapshot(power_hub.VIEW).decode("utf-8")

        snap_frame = asyncio.run(check_hub())
        self.assertIn('"view":"power"', snap_frame)
        self.assertIn("dock_aerator", snap_frame)
        self.assertNotIn("permissions", snap_frame)
