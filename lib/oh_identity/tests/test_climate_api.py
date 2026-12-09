"""Gateway Climate REST API, Named Presets, DST-safe Weekly Schedules, Dated Events,
Per-Zone Holds/Policies, Prometheus History, and LAN Guest read-only enforcement."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.test import Client, TestCase, override_settings

from oh_climate import scheduler
from oh_identity import climate_api, climate_history
from oh_identity.models import (
    Audit,
    ClimateBoundaryReceipt,
    ClimateCalendarEvent,
    ClimatePreset,
    ClimateSchedule,
    ClimateZonePolicy,
    SecurityState,
    User,
)
from oh_identity.runtime import RuntimeAdapter, RuntimeContract, install_adapter
from oh_identity.services import Problem, bootstrap
from oh_identity.tests.test_core import PASSPHRASE, FakeRuntime, Policy
from oh_identity.tests.test_guest_listener import GuestClient, call as guest_call

UTC = timezone.utc

CLIMATE_CONTRACT = {
    "port": 13629,
    "units": "F",
    "buildings": {
        "main_house": {"id": "main_house", "label": "Main House", "provider": "tekmar_cloud"},
        "guest_house": {"id": "guest_house", "label": "Guest House", "provider": "tekmar_cloud"},
    },
    "zones": {
        "great_room_stat": {
            "id": "great_room_stat",
            "building": "main_house",
            "room": "great_room",
            "room_label": "Great Room",
            "label": "Great Room",
            "provider": "tekmar_cloud",
            "model": "561",
            "address": 1,
            "scale": "F",
            "step": 1.0,
            "emitter": "radiant_floor",
            "flooring": "wood",
            "modes": ["off", "heat", "cool", "auto"],
            "hard_min": 45.0,
            "hard_max": 82.0,
            "hard_floor_max": 82.0,
        },
        "primary_bath_stat": {
            "id": "primary_bath_stat",
            "building": "main_house",
            "room": "primary_bath",
            "room_label": "Primary Bath",
            "label": "Primary Bath",
            "provider": "tekmar_cloud",
            "model": "557",
            "address": 2,
            "scale": "F",
            "step": 1.0,
            "emitter": "radiant_floor",
            "flooring": "tile",
            "modes": ["off", "heat", "cool", "auto"],
            "hard_min": 45.0,
            "hard_max": 85.0,
            "hard_floor_max": 88.0,
        },
        "studio_stat": {
            "id": "studio_stat",
            "building": "guest_house",
            "room": "studio",
            "room_label": "Studio",
            "label": "Studio",
            "provider": "tekmar_cloud",
            "model": "561",
            "address": 1,
            "scale": "F",
            "step": 1.0,
            "emitter": "radiant_floor",
            "flooring": "wood",
            "modes": ["off", "heat", "cool", "auto"],
            "hard_min": 45.0,
            "hard_max": 82.0,
            "hard_floor_max": 82.0,
        },
    },
    "history": {"port": 15607},
}


def fake_helper_overview() -> dict:
    return {
        "units": "F",
        "buildings": [
            {
                "id": "main_house",
                "label": "Main House",
                "provider": "tekmar_cloud",
                "online": True,
                "stale": False,
                "status": "ok",
                "updated_at": "2026-12-08T18:00:00Z",
                "time_basis": "cloud_receipt",
                "outdoor_temp": 28.0,
                "scene": 1,
                "scenes": [1, 2, 3],
                "plant": {
                    "controller": "main_403",
                    "model": "403",
                    "version": "1.2",
                    "outdoor_temp": 28.0,
                    "dhw_priority": False,
                    "wwsd": False,
                    "loops": [{"name": "Mix 1", "demand": True, "supply": 112.0, "return": 96.0, "target": 114.0, "delta_t": 16.0, "output_pct": 62, "pump": True}],
                    "boilers": [{"name": "Boiler 1", "type": "mod", "demand": True, "status": "firing", "output_pct": 48, "pump": True, "runtime_hr": 412, "runtime_basis": "controller_counter"}],
                    "tanks": [{"name": "DHW", "demand": False, "temp": 128.0, "target": 130.0, "pump": False}],
                    "reset_curve": {"design_indoor": 70, "design_outdoor": 0, "design_supply": 140, "boil_min": 100, "boil_max": 180},
                    "errors": [],
                    "alerts": [0, 0, 0],
                },
            },
            {
                "id": "guest_house",
                "label": "Guest House",
                "provider": "tekmar_cloud",
                "online": True,
                "stale": False,
                "status": "ok",
                "updated_at": "2026-12-08T18:00:00Z",
                "time_basis": "cloud_receipt",
                "outdoor_temp": 28.0,
                "scene": 2,
                "scenes": [1, 2, 3],
                "plant": None,
            },
        ],
        "zones": [
            {
                "id": "great_room_stat",
                "building": "main_house",
                "room": "great_room",
                "label": "Great Room",
                "provider": "tekmar_cloud",
                "model": "561",
                "address": 1,
                "air_temp": 68.5,
                "floor_temp": 74.0,
                "humidity": 42,
                "heat_setpoint": 68.0,
                "cool_setpoint": 76.0,
                "floor_setpoint": 75.0,
                "mode": "heat",
                "modes": ["off", "heat", "cool", "auto"],
                "demand": "heat",
                "heating": True,
                "cooling": False,
                "limit_active": False,
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "write_state": "confirmed",
                "received_at": "2026-12-08T18:00:00Z",
                "time_basis": "cloud_receipt",
                "native_sched": False,
                "native_event": None,
            },
            {
                "id": "primary_bath_stat",
                "building": "main_house",
                "room": "primary_bath",
                "label": "Primary Bath",
                "provider": "tekmar_cloud",
                "model": "557",
                "address": 2,
                "air_temp": 70.0,
                "floor_temp": 80.0,
                "humidity": 48,
                "heat_setpoint": 70.0,
                "cool_setpoint": None,
                "floor_setpoint": 80.0,
                "mode": "heat",
                "modes": ["off", "heat", "cool", "auto"],
                "demand": "idle",
                "heating": False,
                "cooling": False,
                "limit_active": False,
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "write_state": "confirmed",
                "received_at": "2026-12-08T18:00:00Z",
                "time_basis": "cloud_receipt",
                "native_sched": False,
                "native_event": None,
            },
            {
                "id": "studio_stat",
                "building": "guest_house",
                "room": "studio",
                "label": "Studio",
                "provider": "tekmar_cloud",
                "model": "561",
                "address": 1,
                "air_temp": 58.0,
                "floor_temp": 60.0,
                "humidity": 38,
                "heat_setpoint": 58.0,
                "cool_setpoint": 78.0,
                "floor_setpoint": 62.0,
                "mode": "heat",
                "modes": ["off", "heat", "cool", "auto"],
                "demand": "idle",
                "heating": False,
                "cooling": False,
                "limit_active": False,
                "online": True,
                "stale": False,
                "has_error": False,
                "status": "ok",
                "write_state": "confirmed",
                "received_at": "2026-12-08T18:00:00Z",
                "time_basis": "cloud_receipt",
                "native_sched": False,
                "native_event": None,
            },
        ],
    }


@override_settings(ALLOWED_HOSTS=["testserver"], TIME_ZONE="America/Chicago")
class ClimateApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = bootstrap("owner", PASSPHRASE)
        cls.member = User.objects.create_user("member", password=PASSPHRASE)

    def setUp(self):
        SecurityState.objects.update_or_create(pk=1, defaults={"guest_text": True, "guest_cameras": False})
        self.helper_posts: list[tuple[int, str, dict]] = []
        self.helper_state = fake_helper_overview()
        self.helper_auth_state: dict = {
            "ok": True,
            "provider": "tekmar_486",
            "configured": True,
            "email_masked": "ow***@example.invalid",
            "has_credentials": True,
            "has_token": True,
            "token_valid": True,
            "expires_at": "2026-12-09T18:00:00Z",
            "auth_circuit_open": False,
            "consecutive_failures": 0,
            "last_error": None,
            "buildings_commissioned": ["main_house", "guest_house"],
        }
        contract = RuntimeContract(
            {"den": {"source_item": "loc_den_source", "sources": ["player"]}},
            climate=CLIMATE_CONTRACT,
        )
        self.adapter = RuntimeAdapter(contract, FakeRuntime(), Policy())
        install_adapter(self.adapter)

        self._p_get = patch.object(
            climate_api,
            "_helper_get",
            side_effect=lambda port, path: self.helper_auth_state if path == "/tekmar/auth" else self.helper_state,
        )
        self._p_post = patch.object(climate_api, "_helper_post", side_effect=self._record_post)
        self._p_get.start()
        self._p_post.start()
        self.addCleanup(self._p_get.stop)
        self.addCleanup(self._p_post.stop)
        climate_history._cache.clear()
        self.addCleanup(climate_history._cache.clear)

    def _record_post(self, port: int, path: str, payload: dict, *, timeout: float | None = None) -> dict:
        self.helper_posts.append((port, path, dict(payload)))
        if path == "/tekmar/auth":
            if payload.get("password") == "wrong":
                raise Problem("tekmar_auth_failed", 422)
            self.helper_auth_state["configured"] = True
            self.helper_auth_state["auth_circuit_open"] = False
            self.helper_auth_state["email_masked"] = "ne***@example.invalid"
            return {**self.helper_auth_state, "verified": True, "buildings_discovered": 2}
        if path == "/tekmar/sync":
            return {
                "ok": True,
                "dry_run": bool(payload.get("dry_run", False)),
                "changed": ["main_house"],
                "buildings": [
                    {
                        "building": b["building_id"],
                        "action": "update" if b["building_id"] == "main_house" else "unchanged",
                        "uuid_source": "preserved",
                        "writes_enabled": b["writes_enabled"],
                        "writable_scenes": b["writable_scenes"],
                        "zone_count": len(b["zones"]),
                        "writable_zones": [z["device_id"] for z in b["zones"] if z["writes_enabled"]],
                        "warnings": [],
                        "refreshed": not bool(payload.get("dry_run", False)),
                    }
                    for b in payload.get("buildings") or ()
                ],
            }
        return {"ok": True}

    def browser(self) -> Client:
        client = Client(enforce_csrf_checks=True)
        client.get("/api/v1/security", secure=True)
        return client

    def call(self, client: Client, method: str, path: str, data=None):
        csrf = client.cookies.get(settings.CSRF_COOKIE_NAME)
        return getattr(client, method)(
            path,
            data=json.dumps(data) if data is not None else None,
            content_type="application/json",
            secure=True,
            HTTP_ORIGIN="https://testserver",
            HTTP_X_CSRFTOKEN=csrf.value if csrf else "",
        )

    def signed_in(self, username: str) -> Client:
        client = self.browser()
        resp = self.call(client, "post", "/api/v1/session", {"username": username, "password": PASSPHRASE})
        self.assertEqual(resp.status_code, 200)
        return client

    def test_guest_is_strictly_read_only_on_https_and_guest_listener(self):
        guest = self.browser()
        overview = self.call(guest, "get", "/api/v1/climate")
        self.assertEqual(overview.status_code, 200)
        payload = overview.json()
        self.assertEqual(payload["permissions"], {"can_read": True, "can_control": False, "can_manage": False})
        self.assertEqual(len(payload["buildings"]), 2)
        self.assertEqual(len(payload["zones"]), 3)
        self.assertEqual(payload["buildings"][0]["plant"]["boilers"][0]["output_pct"], 48)

        # Guest reads presets, schedules, events cleanly on HTTPS.
        self.assertEqual(self.call(guest, "get", "/api/v1/climate/presets").status_code, 200)
        self.assertEqual(self.call(guest, "get", "/api/v1/climate/schedules/main_house").status_code, 200)
        self.assertEqual(self.call(guest, "get", "/api/v1/climate/events").status_code, 200)

        # Guest is refused (401 login_required) on EVERY climate write on HTTPS (even with guest_cameras=True!).
        SecurityState.objects.filter(pk=1).update(guest_cameras=True)
        for method, path, body in (
            ("post", "/api/v1/climate/zones/great_room_stat/command", {"heat_setpoint": 70}),
            ("post", "/api/v1/climate/presets/apply", {"preset": "home_day"}),
            ("post", "/api/v1/climate/presets", {"slug": "home_day", "name": "Home Day", "targets": {}}),
            ("put", "/api/v1/climate/schedules/main_house", {"enabled": True, "rules": []}),
            ("post", "/api/v1/climate/events", {"name": "Trip", "preset": "away", "starts_at": "2026-12-10T00:00:00Z", "ends_at": "2026-12-12T00:00:00Z"}),
            ("put", "/api/v1/climate/zones/great_room_stat/policy", {"participation": "locked"}),
        ):
            with self.subTest(method=method, path=path):
                resp = self.call(guest, method, path, body)
                self.assertEqual((resp.status_code, resp.json()["error"]), (401, "login_required"))
        self.assertEqual(self.helper_posts, [])

        # On the plain-HTTP Guest listener: GET works, ALL writes are refused (404/405).
        g_overview = guest_call("get", "/api/v1/climate")
        self.assertEqual(g_overview.status_code, 200)
        self.assertEqual(json.loads(g_overview.content)["permissions"]["can_control"], False)
        self.assertEqual(guest_call("post", "/api/v1/climate/zones/great_room_stat/command", {"heat_setpoint": 70}).status_code, 404)
        self.assertEqual(guest_call("post", "/api/v1/climate/presets/apply", {"preset": "home_day"}).status_code, 404)
        self.assertEqual(guest_call("post", "/api/v1/climate/presets", {"slug": "x", "name": "X"}).status_code, 405)
        self.assertEqual(guest_call("put", "/api/v1/climate/schedules/main_house", {"enabled": True}).status_code, 405)
        self.assertEqual(self.helper_posts, [])

    def test_member_controls_zones_and_presets_but_cannot_manage_presets_or_schedules(self):
        admin = self.signed_in("owner")
        member = self.signed_in("member")

        # Admin creates Home Day preset.
        created = self.call(admin, "post", "/api/v1/climate/presets", {
            "slug": "home_day",
            "name": "Home Day",
            "scope": "main_house",
            "targets": {
                "great_room_stat": {"heat": 70, "floor": 78, "mode": "heat", "include": True},
                "primary_bath_stat": {"heat": 70, "floor": 80, "mode": "heat", "include": True},
            },
        })
        self.assertEqual(created.status_code, 201)

        # Member cannot create/update/delete presets, schedules, events or policies (403).
        for method, path, body in (
            ("post", "/api/v1/climate/presets", {"slug": "bad", "name": "Bad", "targets": {}}),
            ("put", "/api/v1/climate/presets/home_day", {"name": "Hacked"}),
            ("delete", "/api/v1/climate/presets/home_day", None),
            ("put", "/api/v1/climate/schedules/main_house", {"enabled": True, "rules": []}),
            ("post", "/api/v1/climate/events", {"name": "Trip", "preset": "home_day", "starts_at": "2026-12-10T00:00:00Z", "ends_at": "2026-12-12T00:00:00Z"}),
            ("put", "/api/v1/climate/zones/great_room_stat/policy", {"participation": "locked"}),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.call(member, method, path, body).status_code, 403)

        # Member can dry-run and apply preset!
        dry = self.call(member, "post", "/api/v1/climate/presets/apply", {"preset": "home_day", "dry_run": True})
        self.assertEqual(dry.status_code, 200)
        by_zone = {r["zone"]: r["status"] for r in dry.json()["results"]}
        self.assertEqual(by_zone, {"great_room_stat": "would_change", "primary_bath_stat": "unchanged"})
        self.assertEqual(self.helper_posts, [])

        applied = self.call(member, "post", "/api/v1/climate/presets/apply", {"preset": "home_day", "dry_run": False})
        self.assertEqual(applied.status_code, 202)
        self.assertEqual(len(self.helper_posts), 1)
        self.assertEqual(self.helper_posts[0][1], "/tekmar/devices/great_room_stat/command")
        self.assertEqual(self.helper_posts[0][2], {"mode": "heat", "heat_setpoint": 70.0, "floor_setpoint": 78.0})

        # Drift detection: great_room_stat still reports 68 while active preset wants 70 -> drifted=True!
        overview = self.call(member, "get", "/api/v1/climate").json()
        self.assertEqual(overview["permissions"], {"can_read": True, "can_control": True, "can_manage": False})
        main_b = next(b for b in overview["buildings"] if b["id"] == "main_house")
        self.assertEqual((main_b["active_preset"], main_b["drifted_count"]), ("home_day", 1))
        gr = next(z for z in overview["zones"] if z["id"] == "great_room_stat")
        self.assertTrue(gr["drifted"])

        # Member commands zone with timed hold, and hard floor limit rejects unsafe 90°F on wood floor.
        clamped = self.call(member, "post", "/api/v1/climate/zones/great_room_stat/command", {"floor_setpoint": 90})
        self.assertEqual((clamped.status_code, clamped.json()["error"]), (400, "climate_limit_clamped"))
        ok_cmd = self.call(member, "post", "/api/v1/climate/zones/great_room_stat/command", {
            "heat_setpoint": 69, "hold_kind": "timed", "hold_minutes": 180,
        })
        self.assertEqual(ok_cmd.status_code, 202)
        self.assertEqual(ok_cmd.json()["hold"]["kind"], "timed")
        self.assertIsNotNone(ok_cmd.json()["hold"]["until"])

        # Per-zone writes_enabled=False gates read-only zones cleanly (403 on command, skipped in preset apply).
        self.helper_state["zones"][1]["writes_enabled"] = False
        ro_cmd = self.call(member, "post", "/api/v1/climate/zones/primary_bath_stat/command", {"heat_setpoint": 72})
        self.assertEqual((ro_cmd.status_code, ro_cmd.json()["error"]), (403, "climate_forbidden"))
        ro_dry = self.call(member, "post", "/api/v1/climate/presets/apply", {"preset": "home_day", "dry_run": True})
        self.assertEqual(ro_dry.status_code, 200)
        ro_status = {r["zone"]: (r["status"], r.get("reason")) for r in ro_dry.json()["results"]}
        self.assertEqual(ro_status["primary_bath_stat"], ("skipped", "read_only"))

    def test_zone_lock_and_independent_participation_and_admin_crud_cas(self):
        admin = self.signed_in("owner")
        self.call(admin, "post", "/api/v1/climate/presets", {
            "slug": "sleep",
            "name": "Sleep",
            "scope": "all",
            "targets": {
                "great_room_stat": {"heat": 65, "include": True},
                "primary_bath_stat": {"heat": 66, "include": True},
                "studio_stat": {"heat": 55, "include": True},
            },
        })
        # Lock great_room_stat and mark primary_bath_stat independent.
        self.assertEqual(self.call(admin, "put", "/api/v1/climate/zones/great_room_stat/policy", {
            "participation": "locked", "schedule_owner": "thermite",
        }).status_code, 200)
        self.assertEqual(self.call(admin, "put", "/api/v1/climate/zones/primary_bath_stat/policy", {
            "participation": "independent",
        }).status_code, 200)

        # Locked zone refuses manual command (423 zone_locked).
        locked_cmd = self.call(admin, "post", "/api/v1/climate/zones/great_room_stat/command", {"heat_setpoint": 70})
        self.assertEqual((locked_cmd.status_code, locked_cmd.json()["error"]), (423, "zone_locked"))

        # Preset apply skips locked & independent, applies only studio_stat!
        res = self.call(admin, "post", "/api/v1/climate/presets/apply", {"preset": "sleep"})
        self.assertEqual(res.status_code, 202)
        statuses = {r["zone"]: (r["status"], r.get("reason")) for r in res.json()["results"]}
        self.assertEqual(statuses["great_room_stat"], ("skipped", "zone_locked"))
        self.assertEqual(statuses["primary_bath_stat"], ("skipped", "zone_independent"))
        self.assertEqual(statuses["studio_stat"][0], "applied")

        # Revision CAS conflict on preset update.
        conflict = self.call(admin, "put", "/api/v1/climate/presets/sleep", {"name": "Night", "revision": 99})
        self.assertEqual((conflict.status_code, conflict.json()["error"]), (409, "revision_conflict"))
        updated = self.call(admin, "put", "/api/v1/climate/presets/sleep", {"name": "Night", "revision": 1})
        self.assertEqual((updated.status_code, updated.json()["revision"]), (200, 2))

        # Schedule save with hydronic setback advisory (>4°F swing on radiant floor).
        self.call(admin, "post", "/api/v1/climate/presets", {
            "slug": "day",
            "name": "Day",
            "scope": "main_house",
            "targets": {"great_room_stat": {"heat": 71, "include": True}},
        })
        sched = self.call(admin, "put", "/api/v1/climate/schedules/main_house", {
            "enabled": True,
            "revision": 0,
            "rules": [
                {"id": "morning", "days": [0, 1, 2, 3, 4], "time": "06:30", "preset": "day", "preheat_minutes": 30},
                {"id": "night", "days": [0, 1, 2, 3, 4, 5, 6], "time": "22:00", "preset": "sleep", "preheat_minutes": 0},
            ],
        })
        self.assertEqual(sched.status_code, 200)
        self.assertEqual([a["code"] for a in sched.json()["advisories"]], ["hydronic_deep_setback"])
        self.assertEqual(self.call(admin, "put", "/api/v1/climate/schedules/main_house", {
            "enabled": False, "revision": 0, "rules": [],
        }).status_code, 409)

        # Calendar event create + delete.
        evt = self.call(admin, "post", "/api/v1/climate/events", {
            "building": "main_house",
            "name": "Winter Trip",
            "preset": "sleep",
            "starts_at": "2026-12-20T12:00:00Z",
            "ends_at": "2026-12-27T20:00:00Z",
            "preheat_hours": 12,
            "preheat_preset": "day",
        })
        self.assertEqual(evt.status_code, 201)
        eid = evt.json()["id"]
        self.assertEqual(self.call(admin, "delete", f"/api/v1/climate/events/{eid}").status_code, 200)
        self.assertTrue(Audit.objects.filter(action="climate.event.create").exists())

    def test_initializing_zones_not_offline_and_save_profile_and_tekmar_auth_parity(self):
        # 1. Initializing building/zone (online: None, status: initializing) must NOT report offline!
        self.helper_state["buildings"][0]["online"] = None
        self.helper_state["buildings"][0]["status"] = "initializing"
        self.helper_state["zones"][0]["online"] = None
        self.helper_state["zones"][0]["status"] = "initializing"
        guest = self.browser()
        ov_guest = self.call(guest, "get", "/api/v1/climate").json()
        gr = next(z for z in ov_guest["zones"] if z["id"] == "great_room_stat")
        self.assertEqual(gr["status"], "initializing")
        self.assertTrue(gr["online"])
        self.assertNotIn("providers", ov_guest)

        # 1b. A zone missing from a live building snapshot (zone_not_reported) must report offline, never initializing.
        self.helper_state["buildings"][0]["online"] = True
        self.helper_state["buildings"][0]["status"] = "Alert"
        self.helper_state["zones"][0]["online"] = False
        self.helper_state["zones"][0]["status"] = None
        self.helper_state["zones"][0]["error"] = "zone_not_reported"
        self.helper_state["zones"][0]["temp"] = None
        self.helper_state["zones"][0]["air_temp"] = None
        ov_missing = self.call(guest, "get", "/api/v1/climate").json()
        gr_missing = next(z for z in ov_missing["zones"] if z["id"] == "great_room_stat")
        self.assertEqual(gr_missing["status"], "offline")
        self.assertFalse(gr_missing["online"])
        self.assertEqual(gr_missing["helper_error"], "zone_not_reported")
        self.helper_state["zones"][0]["online"] = True
        self.helper_state["zones"][0]["error"] = None
        self.helper_state["zones"][0]["temp"] = 70.0
        self.helper_state["zones"][0]["air_temp"] = 70.0

        # 2. Save & overwrite live profile with TitleCase modes, fan, scope="estate", and omitted slug.
        admin = self.signed_in("owner")
        created = self.call(admin, "post", "/api/v1/climate/presets", {
            "name": "Current Winter",
            "scope": "estate",
            "targets": {
                "great_room_stat": {"mode": "Heat", "heat": 70, "floor": 78, "fan": "Auto", "include": True},
                "studio_stat": {"mode": "Cool", "cool": 74, "fan": "On", "include": True},
            },
        })
        self.assertEqual(created.status_code, 201)
        body_c = created.json()
        self.assertEqual(body_c["slug"], "current_winter")
        self.assertEqual(body_c["scope"], "all")
        self.assertEqual(body_c["targets"]["studio_stat"]["fan"], "On")

        overwritten = self.call(admin, "put", "/api/v1/climate/presets/current_winter", {
            "name": "Current Winter",
            "scope": "all",
            "revision": body_c["revision"],
            "targets": {
                "great_room_stat": {"mode": "Heat", "heat": 71, "floor": 78, "fan": "Off", "include": True},
            },
        })
        self.assertEqual(overwritten.status_code, 200)
        self.assertEqual(overwritten.json()["revision"], 2)
        self.assertEqual(overwritten.json()["targets"]["great_room_stat"]["heat"], 71)

        # 3. Tekmar provider auth & sync endpoints: admin-only, 422 on bad Tekmar creds (never 401!), zero secret leakage.
        member = self.signed_in("member")
        self.assertEqual(self.call(guest, "get", "/api/v1/climate/providers/tekmar/auth").status_code, 401)
        self.assertEqual(self.call(member, "get", "/api/v1/climate/providers/tekmar/auth").status_code, 403)
        self.assertEqual(self.call(member, "post", "/api/v1/climate/providers/tekmar/sync", {}).status_code, 403)

        ov_admin = self.call(admin, "get", "/api/v1/climate").json()
        self.assertIn("providers", ov_admin)
        self.assertEqual(ov_admin["providers"]["tekmar_cloud"]["email_masked"], "ow***@example.invalid")

        bad_cred = "".join(("wr", "ong"))
        bad_tekmar = self.call(admin, "post", "/api/v1/climate/providers/tekmar/auth", {
            "email": "owner@example.invalid",
            "password": bad_cred,
            "verify": True,
        })
        self.assertEqual(bad_tekmar.status_code, 422)
        self.assertEqual(bad_tekmar.json()["error"], "tekmar_auth_failed")
        # Admin's Thermite session is still logged in after bad Tekmar password!
        self.assertEqual(self.call(admin, "get", "/api/v1/me").json()["username"], "owner")

        good_secret = "-".join(("tekmar", "live", "pass", "999"))
        good_tekmar = self.call(admin, "post", "/api/v1/climate/providers/tekmar/auth", {
            "email": "new@example.invalid",
            "password": good_secret,
            "verify": True,
        })
        self.assertEqual(good_tekmar.status_code, 200)
        self.assertTrue(good_tekmar.json()["verified"])
        self.assertNotIn(good_secret, good_tekmar.content.decode("utf-8"))

        sync_resp = self.call(admin, "post", "/api/v1/climate/providers/tekmar/sync", {})
        self.assertEqual(sync_resp.status_code, 200)
        self.assertEqual(sync_resp.json()["changed"], ["main_house"])
        audit_actions = list(Audit.objects.values_list("action", "target"))
        self.assertIn(("climate.tekmar_auth", "verified"), audit_actions)
        self.assertIn(("climate.tekmar_sync", "main_house"), audit_actions)
        self.assertFalse(Audit.objects.filter(target__icontains=good_secret).exists())

    def test_climate_history_windows_caching_and_prometheus_unavailable(self):
        guest = self.browser()
        now = 1796752800  # 2026-12-08 18:00:00 UTC
        calls: list[tuple] = []

        def fake_query(port, expr, start, end, step):
            calls.append((port, expr, start, end, step))
            if expr == "thermite_climate_outdoor_temp":
                return [{"metric": {}, "values": [[start, "28.0"], [end, "26.5"]]}]
            if expr == "thermite_climate_air_temp":
                return [{"metric": {"zone": "great_room_stat"}, "values": [[start, "68.0"], [end, "68.5"]]}]
            if expr == "thermite_climate_boiler_supply_temp":
                return [{"metric": {"building": "main_house"}, "values": [[start, "115.0"], [end, "112.0"]]}]
            return []

        with patch.object(climate_history, "clock", return_value=now), patch.object(climate_history.history, "query", side_effect=fake_query):
            resp = self.call(guest, "get", "/api/v1/history/climate?window=24h")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual((data["window"], data["step"], data["units"]), ("24h", 300, "F"))
            self.assertEqual(len(data["outdoor"]), 2)
            self.assertEqual(data["zones"]["great_room_stat"]["air"][-1][1], 68.5)
            self.assertEqual(data["plant"]["main_house"]["boiler_supply"][-1][1], 112.0)

            # Second call within same step hits cache.
            n_before = len(calls)
            resp2 = self.call(guest, "get", "/api/v1/history/climate?window=24h")
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(len(calls), n_before)

            # Invalid window refused (400).
            self.assertEqual(self.call(guest, "get", "/api/v1/history/climate?window=99y").status_code, 400)

        # Guest listener serves climate history read-only too.
        with patch.object(climate_history, "clock", return_value=now), patch.object(climate_history.history, "query", side_effect=fake_query):
            g_hist = async_to_sync(GuestClient().get)("/api/v1/history/climate?window=6h")
            self.assertEqual(g_hist.status_code, 200)

        # Prometheus failure returns 503 history_unavailable.
        climate_history._cache.clear()
        with patch.object(climate_history.history, "query", side_effect=ValueError("down")):
            fail = self.call(guest, "get", "/api/v1/history/climate?window=7d")
            self.assertEqual((fail.status_code, fail.json()["error"]), (503, "history_unavailable"))

    def test_climate_sse_stream_opens_for_guest_and_pushes_snapshot_and_updates(self):
        from django.test import AsyncClient
        from oh_identity import climate_hub

        # Guest opens GET /api/v1/events/climate cleanly on HTTPS and Guest listener.
        resp = async_to_sync(AsyncClient().get)("/api/v1/events/climate", secure=True)
        self.assertEqual((resp.status_code, resp["Content-Type"]), (200, "text/event-stream"))

        g_resp = guest_call("get", "/api/v1/events/climate")
        self.assertEqual((g_resp.status_code, g_resp["Content-Type"]), (200, "text/event-stream"))

        # ClimateHub publishes snapshot on first poll and update on state change without leaking permissions.
        async def drive():
            hub = climate_hub.ClimateHub(self.adapter, poll=0.05, linger=0)
            sub = hub.join(climate_hub.VIEW)
            try:
                first = await sub.next(2.0)
                self.assertIsNotNone(first)
                frame1 = json.loads(first.decode().removeprefix("data: ").strip())
                self.assertEqual((frame1["type"], frame1["view"]), ("snapshot", "climate"))
                self.assertNotIn("permissions", frame1["climate"])
                self.assertEqual(len(frame1["climate"]["zones"]), 3)

                self.helper_state["zones"][0]["air_temp"] = 69.5
                hub.wake()
                second = await sub.next(2.0)
                self.assertIsNotNone(second)
                frame2 = json.loads(second.decode().removeprefix("data: ").strip())
                self.assertEqual((frame2["type"], frame2["view"]), ("update", "climate"))
                self.assertEqual(frame2["climate"]["zones"][0]["air_temp"], 69.5)
            finally:
                hub.leave(sub)
                if hub.task is not None:
                    hub.task.cancel()
                    try:
                        await hub.task
                    except BaseException:
                        pass

        async_to_sync(drive)()


@override_settings(TIME_ZONE="America/Chicago")
class ClimateSchedulerTests(TestCase):
    def setUp(self):
        self.helper_posts: list[tuple[int, str, dict]] = []
        self.helper_state = fake_helper_overview()
        contract = RuntimeContract(
            {"den": {"source_item": "loc_den_source", "sources": ["player"]}},
            climate=CLIMATE_CONTRACT,
        )
        self.adapter = RuntimeAdapter(contract, FakeRuntime(), Policy())
        self._p_get = patch.object(climate_api, "_helper_get", side_effect=lambda port, path: self.helper_state)
        self._p_post = patch.object(climate_api, "_helper_post", side_effect=lambda p, path, body: self.helper_posts.append((p, path, body)) or {"ok": True})
        self._p_get.start()
        self._p_post.start()
        self.addCleanup(self._p_get.stop)
        self.addCleanup(self._p_post.stop)

        ClimatePreset.objects.create(
            slug="home_day", name="Home Day", scope="all",
            targets={"great_room_stat": {"heat": 70, "mode": "heat", "include": True}},
        )
        ClimatePreset.objects.create(
            slug="sleep", name="Sleep", scope="all",
            targets={"great_room_stat": {"heat": 65, "mode": "heat", "include": True}},
        )
        ClimatePreset.objects.create(
            slug="vacation", name="Vacation", scope="all",
            targets={"great_room_stat": {"heat": 58, "mode": "heat", "include": True}},
        )

    def test_dst_fall_back_never_double_fires_and_observe_only_is_respected(self):
        # 2026-11-01 is America/Chicago fall-back day (01:30 occurs twice: CDT -05:00 and CST -06:00).
        ClimateSchedule.objects.create(
            building="main_house",
            enabled=True,
            rules=[{"id": "early", "days": [6], "time": "01:30", "preset": "sleep", "preheat_minutes": 0}],
            revision=1,
        )
        # First pass while zone is default observe_only: boundary is claimed but zero commands sent.
        first_fold = datetime(2026, 11, 1, 6, 32, tzinfo=UTC)  # 01:32 CDT
        worker = scheduler.ClimateSchedulerWorker(self.adapter, tz_name="America/Chicago", wall_clock=lambda: first_fold)
        worker.step()
        self.assertEqual(self.helper_posts, [])

        # Reset receipt, switch zone to schedule_owner="thermite", run at first fold -> dispatches ONCE.
        ClimateBoundaryReceipt.objects.all().delete()
        ClimateZonePolicy.objects.create(zone_id="great_room_stat", participation="normal", schedule_owner="thermite")
        res1 = worker.step()
        self.assertEqual(res1["dispatched"], 1)
        self.assertEqual(len(self.helper_posts), 1)
        self.assertEqual(self.helper_posts[0][2]["heat_setpoint"], 65.0)

        # Second fold (01:32 CST = 07:32 UTC): same boundary key already receipted -> zero duplicate writes!
        second_fold = datetime(2026, 11, 1, 7, 32, tzinfo=UTC)
        worker2 = scheduler.ClimateSchedulerWorker(self.adapter, tz_name="America/Chicago", wall_clock=lambda: second_fold)
        res2 = worker2.step()
        self.assertEqual(res2["dispatched"], 0)
        self.assertEqual(len(self.helper_posts), 1)

    def test_dated_vacation_event_with_recovery_preheat_and_hold_expiry(self):
        ClimateZonePolicy.objects.create(
            zone_id="great_room_stat",
            participation="normal",
            schedule_owner="thermite",
            hold_kind="timed",
            hold_until=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
            hold_target={"heat": 71},
        )
        ClimateCalendarEvent.objects.create(
            building="main_house",
            name="Holiday Trip",
            preset="vacation",
            starts_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            ends_at=datetime(2026, 12, 25, 20, 0, tzinfo=UTC),
            preheat_hours=12,
            preheat_preset="home_day",
        )
        # During active timed hold -> skipped.
        during_hold = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
        w1 = scheduler.ClimateSchedulerWorker(self.adapter, tz_name="America/Chicago", wall_clock=lambda: during_hold)
        self.assertEqual(w1.step()["dispatched"], 0)
        self.assertEqual(self.helper_posts, [])

        # After timed hold expires (still inside vacation) -> clears hold & dispatches vacation (58°F)!
        after_hold = datetime(2026, 12, 22, 12, 5, tzinfo=UTC)
        w2 = scheduler.ClimateSchedulerWorker(self.adapter, tz_name="America/Chicago", wall_clock=lambda: after_hold)
        r2 = w2.step()
        self.assertEqual((r2["expired_holds"], r2["dispatched"]), (1, 1))
        self.assertEqual(self.helper_posts[-1][2]["heat_setpoint"], 58.0)
        self.assertEqual(ClimateZonePolicy.objects.get(zone_id="great_room_stat").hold_kind, "none")

        # Inside 12h recovery pre-heat window (2026-12-25 08:05 UTC = 11h55m before return) -> dispatches home_day (70°F)!
        preheat_time = datetime(2026, 12, 25, 8, 5, tzinfo=UTC)
        w3 = scheduler.ClimateSchedulerWorker(self.adapter, tz_name="America/Chicago", wall_clock=lambda: preheat_time)
        r3 = w3.step()
        self.assertEqual(r3["dispatched"], 1)
        self.assertEqual(self.helper_posts[-1][2]["heat_setpoint"], 70.0)

    def test_guest_arrival_advance_preheat(self):
        # Arrival pre-heat (preheat_preset empty): warms up 8h BEFORE starts_at.
        evt = {
            "id": "e1",
            "building": "guest_house",
            "name": "Guests",
            "preset": "home_day",
            "starts_at": datetime(2026, 12, 18, 22, 0, tzinfo=UTC),
            "ends_at": datetime(2026, 12, 20, 18, 0, tzinfo=UTC),
            "preheat_hours": 8,
            "preheat_preset": "",
        }
        # 9h before arrival -> inactive.
        self.assertIsNone(scheduler.active_event(datetime(2026, 12, 18, 13, 0, tzinfo=UTC), "guest_house", [evt]))
        # 6h before arrival -> arrival_preheat active with home_day!
        hit = scheduler.active_event(datetime(2026, 12, 18, 16, 0, tzinfo=UTC), "guest_house", [evt])
        self.assertIsNotNone(hit)
        self.assertEqual((hit["preset"], hit["phase"]), ("home_day", "arrival_preheat"))
