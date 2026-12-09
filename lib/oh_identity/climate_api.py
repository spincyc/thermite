"""Gateway Climate REST API, Named Presets, Weekly Schedules, Dated Events,
Per-Zone Holds/Policies, History, and SSE Event Stream.

Access policy (owner decision 2026-12-08):
  - climate.read    (Guest, Member, Admin): read overview, presets, schedules,
                    events, history, and SSE stream.
  - climate.control (Member, Admin):        command zones, set/clear holds,
                    dry-run and apply Named Presets. LAN Guests get 401.
  - climate.manage  (Admin):                create/edit/delete presets,
                    schedules, calendar events, and per-zone policies.
"""
from __future__ import annotations

import atexit
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import threading
from typing import Any

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.http import JsonResponse
from django.utils import timezone as dj_timezone
import httpx

from oh_climate import scheduler
import oh_ports

from . import climate_history, climate_hub, trail
from .auth import api, not_allowed, principal, problem_response, require_admin
from .models import ClimateCalendarEvent, ClimatePreset, ClimateSchedule, ClimateZonePolicy
from .runtime import get_adapter
from .security import permissions
from .services import Problem, admin_actor, audit
from .views import body

LOG = logging.getLogger(__name__)
UTC = timezone.utc

HELPER_TIMEOUT_SECONDS = 6.0
HELPER_MAX_BYTES = 2 * 1024 * 1024

_client_lock = threading.Lock()
_helper_client: httpx.Client | None = None
_helper_client_factory: Any = None


def close_client() -> None:
    global _helper_client, _helper_client_factory
    with _client_lock:
        client, _helper_client, _helper_client_factory = _helper_client, None, None
    if client is not None and not client.is_closed:
        client.close()


atexit.register(close_client)


def _http_client() -> httpx.Client:
    global _helper_client, _helper_client_factory
    factory = httpx.Client
    old = None
    with _client_lock:
        if _helper_client is None or _helper_client.is_closed or _helper_client_factory is not factory:
            old = _helper_client
            _helper_client = factory(
                timeout=HELPER_TIMEOUT_SECONDS,
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
            _helper_client_factory = factory
        client = _helper_client
    if old is not None and not old.is_closed:
        old.close()
    return client


def _helper_port(contract: Any) -> int:
    climate = contract.climate
    if climate and isinstance(climate.get("port"), int):
        return int(climate["port"])
    return int(oh_ports.CLIMATE_PORT)


def _helper_get(port: int, path: str) -> dict[str, Any] | None:
    """GET JSON from localhost climate helper; returns None if unreachable or 404."""
    client = _http_client()
    try:
        with client.stream("GET", f"http://127.0.0.1:{port}{path}") as response:
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                return None
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw += chunk
                if len(raw) > HELPER_MAX_BYTES:
                    return None
        parsed = json.loads(bytes(raw))
        return parsed if isinstance(parsed, dict) else None
    except (httpx.HTTPError, ValueError, OSError):
        return None


def _helper_post(port: int, path: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
    """POST JSON command to localhost climate helper; raises Problem on failure."""
    client = _http_client()
    try:
        kwargs: dict[str, Any] = {"json": payload}
        if timeout is not None:
            kwargs["timeout"] = timeout
        response = client.post(f"http://127.0.0.1:{port}{path}", **kwargs)
    except httpx.HTTPError:
        raise Problem("climate_unavailable", 502) from None
    if response.status_code in (200, 202):
        try:
            data = response.json()
            return data if isinstance(data, dict) else {"ok": True}
        except ValueError:
            return {"ok": True}
    err_code = None
    try:
        body_json = response.json()
        if isinstance(body_json, dict) and isinstance(body_json.get("error"), str):
            err_code = body_json["error"]
    except ValueError:
        body_json = None
    if response.status_code == 400:
        raise Problem("invalid_command", 400)
    if response.status_code == 401:
        if path.startswith("/tekmar/"):
            raise Problem("tekmar_auth_failed", 422)
        raise Problem("login_required", 401)
    if response.status_code == 404:
        raise Problem("unknown_zone", 404)
    if response.status_code == 409:
        if err_code == "tekmar_auth_required":
            raise Problem("tekmar_auth_required", 409)
        if path == "/tekmar/sync":
            raise Problem("tekmar_sync_conflict", 409)
        raise Problem("climate_forbidden", 403)
    raise Problem("climate_unavailable", 502)


def _query(request, allowed: tuple[str, ...]) -> dict[str, str | None]:
    if set(request.GET) - set(allowed) or any(len(request.GET.getlist(key)) > 1 for key in request.GET):
        raise Problem("invalid_query")
    return {key: request.GET.get(key) for key in allowed}


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _safe_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return round(val, 2) if math.isfinite(val) else None


def _safe_bool(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        upper = raw.strip().upper()
        if upper in ("ON", "TRUE", "1"):
            return True
        if upper in ("OFF", "FALSE", "0"):
            return False
    return None


def _read_item(adapter: Any, item_name: str | None) -> str | None:
    if not item_name or item_name not in adapter.contract.states:
        return None
    try:
        val = adapter.read(item_name)
    except Problem:
        return None
    return None if val in ("NULL", "UNDEF", None) else val


def _contract_meta(adapter: Any) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], str]:
    """Static building and zone metadata from contract.climate or contract.house."""
    contract = adapter.contract
    climate = contract.climate
    if climate:
        buildings = {k: dict(v) for k, v in (climate.get("buildings") or {}).items()}
        zones = {k: dict(v) for k, v in (climate.get("zones") or {}).items()}
        units = str(climate.get("units") or "F")
        return buildings, zones, units

    # Derive cleanly from contract.house for contracts compiled without climate block.
    house_data = contract._plain_house if hasattr(contract, "_plain_house") else {}
    rooms = house_data.get("rooms") or {}
    devices = house_data.get("devices") or []

    def building_of(room_id: str) -> tuple[str, str]:
        seen: set[str] = set()
        cur: str | None = room_id
        while isinstance(cur, str) and cur not in seen:
            seen.add(cur)
            entry = rooms.get(cur)
            if not isinstance(entry, dict):
                break
            if entry.get("tag") in ("Building", "House"):
                return cur, str(entry.get("label") or cur)
            parent = entry.get("in")
            cur = parent if isinstance(parent, str) else None
        return "house", "House"

    buildings: dict[str, dict[str, Any]] = {}
    zones: dict[str, dict[str, Any]] = {}
    units = "F"
    by_id = {d["id"]: d for d in devices if isinstance(d, dict) and isinstance(d.get("id"), str)}
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        controls = dev.get("controls") or {}
        all_ctrl = {*(controls.get("observe") or ()), *(controls.get("control") or ())}
        provider = (
            "tekmar_cloud" if "tekmar_cloud" in all_ctrl
            else "nuheat_http" if "nuheat_http" in all_ctrl
            else None
        )
        if provider is None:
            continue
        dev_id = dev["id"]
        room_id = dev.get("room") or "house"
        room_label = str((rooms.get(room_id) or {}).get("label") or room_id)
        cfg = (dev.get("config") or {}).get(provider) or {}
        via_dev = by_id.get(dev.get("via")) if isinstance(dev.get("via"), str) else None
        explicit_bldg = (
            cfg.get("building")
            or (((via_dev.get("config") or {}).get("tekmar_cloud") or {}).get("building") if via_dev else None)
        )
        if isinstance(explicit_bldg, str) and explicit_bldg:
            b_id = explicit_bldg
            b_label = str((rooms.get(b_id) or {}).get("label") or b_id.replace("_", " ").title())
        else:
            b_id, b_label = building_of(room_id)
        if dev.get("kind") in ("climate_gateway", "boiler", "climate_plant"):
            b_entry = buildings.setdefault(b_id, {"id": b_id, "label": b_label, "provider": provider})
            if dev.get("kind") == "climate_gateway":
                if provider in (controls.get("control") or ()):
                    b_entry["gateway_control"] = True
                if dev.get("name") and not b_entry.get("gateway_name"):
                    b_entry["gateway_name"] = str(dev["name"])
            continue
        buildings.setdefault(b_id, {"id": b_id, "label": b_label, "provider": provider})
        scale = str(cfg.get("scale") or "F").upper()
        if scale in ("F", "C"):
            units = scale
        if provider == "nuheat_http":
            step = 1 if scale == "F" else 0.5
            zones[dev_id] = {
                "id": dev_id,
                "building": b_id,
                "room": room_id,
                "room_label": room_label,
                "label": str(dev.get("name") or room_label or dev_id),
                "provider": provider,
                "model": str(dev.get("model") or "Signature"),
                "scale": scale,
                "step": step,
                "emitter": "electric_floor",
                "flooring": "tile",
                "modes": ["Auto", "Hold", "Manual"],
                "hard_min": 41.0 if scale == "F" else 5.0,
                "hard_max": 95.0 if scale == "F" else 35.0,
                "hard_floor_max": 95.0 if scale == "F" else 35.0,
                "control": provider in (controls.get("control") or ()),
                "items": {
                    "temperature": f"{dev_id}_temperature",
                    "setpoint": f"{dev_id}_climate_setpoint",
                    "mode": f"{dev_id}_climate_mode",
                    "heating_call": f"{dev_id}_heating_call",
                    "hold_until": f"{dev_id}_hold_until",
                    "online": f"{dev_id}_online",
                    "has_error": f"{dev_id}_has_error",
                    "stale": f"{dev_id}_stale",
                    "write_state": f"{dev_id}_write_state",
                    "climate_status": f"{dev_id}_climate_status",
                },
            }
        else:
            zones[dev_id] = {
                "id": dev_id,
                "building": b_id,
                "room": room_id,
                "room_label": room_label,
                "label": str(dev.get("name") or room_label or dev_id),
                "provider": provider,
                "model": str(dev.get("model") or "Tekmar"),
                "address": cfg.get("address"),
                "scale": scale,
                "step": float(cfg.get("step") or (1.0 if scale == "F" else 0.5)),
                "emitter": str(cfg["emitter"]) if cfg.get("emitter") else None,
                "flooring": str(cfg["flooring"]) if cfg.get("flooring") else None,
                "modes": ["off", "heat", "cool", "auto"],
                "hard_min": float(cfg.get("hard_min") or (45.0 if scale == "F" else 7.0)),
                "hard_max": float(cfg.get("hard_max") or (85.0 if scale == "F" else 29.5)),
                "hard_floor_max": float(cfg["hard_floor_max"]) if cfg.get("hard_floor_max") is not None else None,
                "control": provider in (controls.get("control") or ()),
                "items": {
                    "air_temp": f"{dev_id}_air_temp",
                    "floor_temp": f"{dev_id}_floor_temp",
                    "humidity": f"{dev_id}_humidity",
                    "heat_setpoint": f"{dev_id}_heat_setpoint",
                    "cool_setpoint": f"{dev_id}_cool_setpoint",
                    "floor_setpoint": f"{dev_id}_floor_setpoint",
                    "mode": f"{dev_id}_climate_mode",
                    "heating_call": f"{dev_id}_heating_call",
                    "cooling_call": f"{dev_id}_cooling_call",
                    "online": f"{dev_id}_online",
                    "has_error": f"{dev_id}_has_error",
                    "stale": f"{dev_id}_stale",
                    "write_state": f"{dev_id}_write_state",
                    "climate_status": f"{dev_id}_climate_status",
                },
            }
    return buildings, zones, units


def _nuheat_raw_to_temp(raw_val: float | None, scale: str) -> float | None:
    if raw_val is None:
        return None
    # NuHeat raw setpoint is centidegrees C or F when > 200 (e.g. 2250 -> 22.5 C, 7200 -> 72.0 F).
    if abs(raw_val) > 200:
        return round(raw_val / 100.0, 2)
    return round(raw_val, 2)


def _temp_to_nuheat_raw(temp: float) -> int:
    return int(round(temp * 100))


def _live_zone_from_items(adapter: Any, meta: dict[str, Any]) -> dict[str, Any]:
    items = meta.get("items") or {}
    provider = meta.get("provider", "tekmar_cloud")
    scale = str(meta.get("scale") or "F")
    if provider == "nuheat_http":
        temp = _safe_float(_read_item(adapter, items.get("temperature")))
        sp_raw = _safe_float(_read_item(adapter, items.get("setpoint")))
        sp = _nuheat_raw_to_temp(sp_raw, scale)
        mode = _read_item(adapter, items.get("mode"))
        heating = _safe_bool(_read_item(adapter, items.get("heating_call"))) or False
        online = _safe_bool(_read_item(adapter, items.get("online")))
        stale = _safe_bool(_read_item(adapter, items.get("stale"))) or False
        has_error = _safe_bool(_read_item(adapter, items.get("has_error"))) or False
        write_state = _read_item(adapter, items.get("write_state")) or "idle"
        status = _read_item(adapter, items.get("climate_status")) or ("ok" if online is not False else "offline")
        return {
            **{k: v for k, v in meta.items() if k != "items"},
            "air_temp": temp,
            "floor_temp": temp,
            "humidity": None,
            "heat_setpoint": sp,
            "cool_setpoint": None,
            "floor_setpoint": sp,
            "mode": mode,
            "demand": "heat" if heating else "idle",
            "heating": heating,
            "cooling": False,
            "limit_active": False,
            "online": True if online is None else online,
            "stale": stale,
            "has_error": has_error,
            "status": status,
            "write_state": write_state,
            **({"writes_enabled": bool(meta["control"])} if "control" in meta else {}),
            "received_at": None,
            "time_basis": "poll_receipt",
            "native_sched": mode == "Auto",
            "native_event": None,
        }

    air = _safe_float(_read_item(adapter, items.get("air_temp") or items.get("temperature")))
    floor = _safe_float(_read_item(adapter, items.get("floor_temp") or items.get("floor_temperature")))
    hum = _safe_float(_read_item(adapter, items.get("humidity")))
    heat_sp = _safe_float(_read_item(adapter, items.get("heat_setpoint") or items.get("setpoint")))
    cool_sp = _safe_float(_read_item(adapter, items.get("cool_setpoint")))
    floor_sp = _safe_float(_read_item(adapter, items.get("floor_setpoint")))
    mode = _read_item(adapter, items.get("mode"))
    heating = _safe_bool(_read_item(adapter, items.get("heating_call") or items.get("heating"))) or False
    cooling = _safe_bool(_read_item(adapter, items.get("cooling_call") or items.get("cooling"))) or False
    online = _safe_bool(_read_item(adapter, items.get("online")))
    stale = _safe_bool(_read_item(adapter, items.get("stale"))) or False
    has_error = _safe_bool(_read_item(adapter, items.get("has_error") or items.get("error"))) or False
    write_state = _read_item(adapter, items.get("write_state")) or "idle"
    status = _read_item(adapter, items.get("climate_status") or items.get("status")) or ("ok" if online is not False else "offline")
    demand = "heat" if heating else "cool" if cooling else "idle"
    return {
        **{k: v for k, v in meta.items() if k != "items"},
        "air_temp": air,
        "floor_temp": floor,
        "humidity": hum,
        "heat_setpoint": heat_sp,
        "cool_setpoint": cool_sp,
        "floor_setpoint": floor_sp,
        "mode": mode,
        "demand": demand,
        "heating": heating,
        "cooling": cooling,
        "limit_active": False,
        "online": True if online is None else online,
        "stale": stale,
        "has_error": has_error,
        "status": status,
        "write_state": write_state,
        **({"writes_enabled": bool(meta["control"])} if "control" in meta else {}),
        "received_at": None,
        "time_basis": "cloud_receipt",
        "native_sched": False,
        "native_event": None,
    }


def _normalize_plant(raw_b: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize either an already-frozen `plant` block or daemon.py's `system` block."""
    if isinstance(raw_b.get("plant"), dict):
        return raw_b["plant"]
    sys_block = raw_b.get("system")
    if not isinstance(sys_block, dict):
        return None
    settings_map = sys_block.get("settings") if isinstance(sys_block.get("settings"), dict) else {}
    reset_keys = ("design_indoor", "design_outdoor", "design_supply", "boil_min", "boil_max")
    reset_curve = {k: settings_map[k] for k in reset_keys if k in settings_map}
    boilers = []
    for b in sys_block.get("boilers") or ():
        if not isinstance(b, dict):
            continue
        boilers.append({
            "name": b.get("name") or "Boiler",
            "type": b.get("type") or "",
            "demand": bool(b.get("demand")),
            "status": b.get("status") or "idle",
            "output_pct": b.get("output_pct"),
            "pump": b.get("pump"),
            "runtime_hr": b.get("runtime_hr", b.get("runtime_hours")),
            "runtime_basis": b.get("runtime_basis") or "relay_command",
        })
    loops = []
    for lp in sys_block.get("loops") or ():
        if not isinstance(lp, dict):
            continue
        loops.append({
            "name": lp.get("name") or "Loop",
            "demand": bool(lp.get("demand")),
            "supply": lp.get("supply"),
            "return": lp.get("return"),
            "target": lp.get("target"),
            "delta_t": lp.get("delta_t"),
            "output_pct": lp.get("output_pct"),
            "pump": lp.get("pump"),
        })
    tanks = []
    for tk in sys_block.get("tanks") or ():
        if not isinstance(tk, dict):
            continue
        tanks.append({
            "name": tk.get("name") or "DHW",
            "demand": bool(tk.get("demand")),
            "temp": tk.get("temp"),
            "target": tk.get("target"),
            "pump": tk.get("pump"),
        })
    return {
        "controller": f"{raw_b.get('id', 'plant')}_{sys_block.get('product') or '403'}",
        "model": str(sys_block.get("product") or ""),
        "version": str(sys_block.get("version") or ""),
        "outdoor_temp": sys_block.get("outdoor"),
        "dhw_priority": any(t.get("demand") for t in tanks),
        "wwsd": bool(settings_map.get("wwsd")),
        "loops": loops,
        "boilers": boilers,
        "tanks": tanks,
        "reset_curve": reset_curve or None,
        "errors": list(raw_b.get("errors") or ()),
        "error_history": list(raw_b.get("error_history") or ()),
        "alerts": list(raw_b.get("alerts") or (0, 0, 0)),
    }


def _merge_helper_overview(
    helper_data: dict[str, Any] | None,
    buildings_meta: dict[str, dict[str, Any]],
    zones_meta: dict[str, dict[str, Any]],
    adapter: Any,
    default_units: str,
) -> tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    units = str((helper_data or {}).get("units") or default_units).upper()
    if units not in ("F", "C"):
        units = "F"

    buildings: dict[str, dict[str, Any]] = {}
    for b_id, meta in buildings_meta.items():
        buildings[b_id] = {
            "id": b_id,
            "label": meta.get("label") or b_id,
            "provider": meta.get("provider") or "tekmar_cloud",
            "online": True,
            "stale": False,
            "status": "ok",
            "updated_at": None,
            "time_basis": "cloud_receipt",
            "outdoor_temp": None,
            "active_preset": None,
            "active_preset_label": None,
            "drifted_count": 0,
            "scene": None,
            "scenes": [],
            "zone_ids": [],
            "plant": None,
        }

    zones: dict[str, dict[str, Any]] = {}
    for z_id, meta in zones_meta.items():
        zones[z_id] = _live_zone_from_items(adapter, meta)

    if isinstance(helper_data, dict):
        raw_buildings_field = helper_data.get("buildings")
        raw_buildings: list[dict[str, Any]] = []
        raw_zones: list[dict[str, Any]] = []
        if isinstance(raw_buildings_field, dict):
            for b_key, b_val in raw_buildings_field.items():
                if not isinstance(b_val, dict):
                    continue
                entry = {"id": b_val.get("id") or b_key, **b_val}
                raw_buildings.append(entry)
                if isinstance(b_val.get("zones"), dict):
                    for z_key, z_val in b_val["zones"].items():
                        if isinstance(z_val, dict):
                            raw_zones.append({"id": z_val.get("id") or z_key, "building": entry["id"], **z_val})
        elif isinstance(raw_buildings_field, list):
            raw_buildings = [b for b in raw_buildings_field if isinstance(b, dict) and isinstance(b.get("id"), str)]
        if isinstance(helper_data.get("zones"), list):
            raw_zones.extend(z for z in helper_data["zones"] if isinstance(z, dict) and isinstance(z.get("id"), str))

        for raw_b in raw_buildings:
            b_id = str(raw_b["id"])
            if isinstance(raw_b.get("units"), str) and raw_b["units"].upper() in ("F", "C"):
                units = raw_b["units"].upper()
            base = buildings.get(b_id) or {
                "id": b_id,
                "label": raw_b.get("label") or raw_b.get("name") or b_id,
                "provider": raw_b.get("provider") or "tekmar_cloud",
                "zone_ids": [],
            }
            plant = _normalize_plant(raw_b)
            outdoor = raw_b.get("outdoor_temp")
            if outdoor is None and isinstance(plant, dict):
                outdoor = plant.get("outdoor_temp")
            scenes = raw_b.get("scenes")
            if scenes is None:
                scenes = raw_b.get("scene_enum") or []
            raw_b_online = raw_b.get("online")
            b_error = raw_b.get("error")
            b_initializing = b_error == "initializing" or (raw_b_online is None and raw_b.get("ok") is True)
            merged_b = {
                **base,
                "label": raw_b.get("label") or base.get("label") or raw_b.get("name") or b_id,
                "provider": raw_b.get("provider") or base.get("provider") or "tekmar_cloud",
                "online": True if b_initializing else (True if raw_b_online is None else bool(raw_b_online)),
                "stale": False if b_initializing else bool(raw_b.get("stale", False)),
                "status": "initializing" if b_initializing else (raw_b.get("status") or ("ok" if raw_b_online is not False else "offline")),
                "helper_error": b_error if isinstance(b_error, str) and b_error else None,
                "updated_at": raw_b.get("updated_at") or raw_b.get("gateway_updated_at") or raw_b.get("received_at"),
                "time_basis": raw_b.get("time_basis") or "cloud_receipt",
                "outdoor_temp": outdoor,
                "active_preset": None,
                "active_preset_label": None,
                "drifted_count": 0,
                "scene": raw_b.get("scene"),
                "scenes": list(scenes),
                "zone_ids": list(base.get("zone_ids") or ()),
                "plant": plant,
            }
            buildings[b_id] = merged_b

        for raw_z in raw_zones:
            z_id = str(raw_z["id"])
            meta = zones.get(z_id) or {}
            b_id = str(raw_z.get("building") or meta.get("building") or "house")
            if b_id not in buildings:
                buildings[b_id] = {
                    "id": b_id,
                    "label": b_id.replace("_", " ").title(),
                    "provider": raw_z.get("provider") or "tekmar_cloud",
                    "online": True,
                    "stale": False,
                    "status": "ok",
                    "updated_at": None,
                    "time_basis": "cloud_receipt",
                    "outdoor_temp": None,
                    "active_preset": None,
                    "active_preset_label": None,
                    "drifted_count": 0,
                    "scene": None,
                    "scenes": [],
                    "zone_ids": [],
                    "plant": None,
                }
            heating = bool(raw_z.get("heating") if "heating" in raw_z else raw_z.get("heating_call"))
            cooling = bool(raw_z.get("cooling") if "cooling" in raw_z else raw_z.get("cooling_call"))
            modes = raw_z.get("modes") or raw_z.get("writable_modes") or meta.get("modes") or ["off", "heat", "cool", "auto"]
            z_scale = str(raw_z.get("scale") or raw_z.get("unit") or meta.get("scale") or units).upper()
            emitter = raw_z.get("emitter") if raw_z.get("emitter") is not None else meta.get("emitter")
            flooring = raw_z.get("flooring") if raw_z.get("flooring") is not None else meta.get("flooring")
            raw_fan_modes = raw_z.get("fan_modes")
            if isinstance(raw_fan_modes, list) and raw_fan_modes:
                fan_modes = list(raw_fan_modes)
            elif emitter in ("forced_air", "fan_coil"):
                fan_modes = ["Off", "Auto", "On"]
            else:
                fan_modes = list(meta.get("fan_modes") or ())
            if emitter in ("forced_air", "fan_coil"):
                # Ensure forced-air zones always expose Off / Auto / On fan options,
                # plus any active custom value (e.g. intermittent circulation %) so it highlights.
                present_low = {str(m).lower() for m in fan_modes}
                for opt in ("Off", "Auto", "On"):
                    if opt.lower() not in present_low:
                        fan_modes.append(opt)
                        present_low.add(opt.lower())
                cur_fan = raw_z.get("fan_mode")
                if isinstance(cur_fan, str) and cur_fan.strip() and cur_fan.strip().lower() not in present_low:
                    fan_modes.append(cur_fan.strip())
                order = {"off": 0, "auto": 1, "on": 2}
                fan_modes.sort(key=lambda m: (order.get(str(m).lower(), 5), str(m)))
            writes_enabled = (
                bool(raw_z["writes_enabled"])
                if "writes_enabled" in raw_z
                else (bool(meta["control"]) if "control" in meta else True)
            )
            raw_z_online = raw_z.get("online")
            z_error = raw_z.get("error")
            z_missing = z_error == "zone_not_reported"
            z_initializing = (not z_missing) and (
                z_error == "initializing"
                or (
                    raw_z_online is None
                    and raw_z.get("ok") is True
                    and raw_z.get("temp") is None
                    and raw_z.get("air_temp") is None
                )
            )
            z_unavailable = (
                (not z_missing)
                and raw_z_online is None
                and isinstance(z_error, str)
                and bool(z_error)
                and z_error != "initializing"
                and z_error != "not_commissioned"
            )
            z_online = False if z_missing else (True if (z_initializing or z_unavailable or raw_z_online is None) else bool(raw_z_online))
            z_status = raw_z.get("status") or (
                "offline" if z_missing
                else "initializing" if z_initializing
                else "uncommissioned" if z_error == "not_commissioned"
                else "unavailable" if z_unavailable
                else "error" if raw_z.get("has_error")
                else "stale" if raw_z.get("stale")
                else "ok" if z_online
                else "offline"
            )
            zones[z_id] = {
                "id": z_id,
                "building": b_id,
                "room": raw_z.get("room") or meta.get("room") or z_id,
                "label": raw_z.get("label") or meta.get("label") or raw_z.get("name") or z_id,
                "provider": raw_z.get("provider") or meta.get("provider") or "tekmar_cloud",
                "model": str(raw_z.get("model") or raw_z.get("product") or meta.get("model") or ""),
                "address": raw_z.get("address", raw_z.get("addr", meta.get("address"))),
                "scale": z_scale if z_scale in ("F", "C") else units,
                "step": raw_z.get("step") or meta.get("step") or (1.0 if units == "F" else 0.5),
                "emitter": emitter,
                "flooring": flooring,
                "air_temp": raw_z.get("air_temp") if "air_temp" in raw_z else raw_z.get("temp"),
                "floor_temp": raw_z.get("floor_temp"),
                "humidity": raw_z.get("humidity"),
                "heat_setpoint": raw_z.get("heat_setpoint"),
                "cool_setpoint": raw_z.get("cool_setpoint"),
                "floor_setpoint": raw_z.get("floor_setpoint"),
                "mode": raw_z.get("mode"),
                "modes": list(modes),
                "fan_mode": raw_z.get("fan_mode"),
                "fan_modes": fan_modes,
                "fan_active": raw_z.get("fan_active"),
                "demand": raw_z.get("demand") or ("heat" if heating else "cool" if cooling else "idle"),
                "heating": heating,
                "cooling": cooling,
                "limit_active": bool(raw_z.get("limit_active")),
                "online": z_online,
                "stale": False if z_initializing else bool(raw_z.get("stale", False)),
                "has_error": bool(raw_z.get("has_error", False)),
                "status": z_status,
                "helper_error": z_error if isinstance(z_error, str) and z_error else None,
                "write_state": raw_z.get("write_state") or raw_z.get("last_write_state") or "idle",
                "writes_enabled": writes_enabled,
                "received_at": raw_z.get("received_at"),
                "time_basis": raw_z.get("time_basis") or "cloud_receipt",
                "hard_min": raw_z.get("hard_min") if raw_z.get("hard_min") is not None else meta.get("hard_min", 45.0 if units == "F" else 7.0),
                "hard_max": raw_z.get("hard_max") if raw_z.get("hard_max") is not None else meta.get("hard_max", 85.0 if units == "F" else 29.5),
                "hard_floor_max": raw_z.get("hard_floor_max") if raw_z.get("hard_floor_max") is not None else meta.get("hard_floor_max"),
                "native_sched": bool(raw_z.get("native_sched") if "native_sched" in raw_z else raw_z.get("schedule", False)),
                "native_event": raw_z.get("native_event") if "native_event" in raw_z else raw_z.get("event"),
            }

    for z_id, zone in zones.items():
        b_id = zone.get("building") or "house"
        if b_id in buildings and z_id not in buildings[b_id]["zone_ids"]:
            buildings[b_id]["zone_ids"].append(z_id)

    return units, buildings, zones


def _serialize_preset(row: ClimatePreset) -> dict[str, Any]:
    return {
        "slug": row.slug,
        "name": row.name,
        "scope": row.scope,
        "targets": dict(row.targets or {}),
        "revision": row.revision,
        "updated_at": _iso(row.updated_at),
    }


def _serialize_schedule(row: ClimateSchedule) -> dict[str, Any]:
    return {
        "building": row.building,
        "enabled": row.enabled,
        "revision": row.revision,
        "updated_at": _iso(row.updated_at),
        "rules": list(row.rules or []),
    }


def _serialize_event(row: ClimateCalendarEvent) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "building": row.building,
        "name": row.name,
        "preset": row.preset,
        "starts_at": _iso(row.starts_at),
        "ends_at": _iso(row.ends_at),
        "preheat_hours": row.preheat_hours,
        "preheat_preset": row.preheat_preset or None,
    }


def build_overview(adapter: Any, user: Any = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Assemble the complete frozen /api/v1/climate payload."""
    current_now = (now or dj_timezone.now()).astimezone(UTC)
    tz_name = getattr(settings, "TIME_ZONE", "UTC") or "UTC"
    buildings_meta, zones_meta, default_units = _contract_meta(adapter)
    helper_data = _helper_get(_helper_port(adapter.contract), "/tekmar/overview")
    units, buildings, zones = _merge_helper_overview(helper_data, buildings_meta, zones_meta, adapter, default_units)

    preset_rows = list(ClimatePreset.objects.order_by("slug"))
    schedule_rows = {row.building: row for row in ClimateSchedule.objects.all()}
    event_rows = list(ClimateCalendarEvent.objects.order_by("starts_at"))
    policy_rows = {row.zone_id: row for row in ClimateZonePolicy.objects.all()}

    presets_list = [_serialize_preset(row) for row in preset_rows]
    presets_by_slug = {item["slug"]: item for item in presets_list}
    events_list = [_serialize_event(row) for row in event_rows]
    schedules_map: dict[str, dict[str, Any]] = {}
    for b_id in buildings:
        row = schedule_rows.get(b_id)
        if row is not None:
            schedules_map[b_id] = _serialize_schedule(row)
        else:
            schedules_map[b_id] = {
                "building": b_id,
                "enabled": False,
                "revision": 0,
                "updated_at": None,
                "rules": [],
            }
    for b_id, row in schedule_rows.items():
        if b_id not in schedules_map:
            schedules_map[b_id] = _serialize_schedule(row)

    next_by_building: dict[str, dict[str, Any] | None] = {}
    active_by_building: dict[str, str | None] = {}
    for b_id in buildings:
        sched_dict = schedules_map.get(b_id)
        next_by_building[b_id] = scheduler.next_transition(
            current_now, b_id, sched_dict, events_list, presets_by_slug, tz_name
        )
        # Active preset: scheduled/event target when active, else last manually applied preset.
        eval_target = scheduler.evaluate_building_target(current_now, b_id, sched_dict, events_list, tz_name)
        stored_row = schedule_rows.get(b_id)
        if stored_row and stored_row.active_preset and stored_row.active_preset in presets_by_slug:
            active_slug = stored_row.active_preset
        elif eval_target and eval_target["preset"] in presets_by_slug:
            active_slug = eval_target["preset"]
        else:
            active_slug = None
        active_by_building[b_id] = active_slug
        buildings[b_id]["active_preset"] = active_slug
        buildings[b_id]["active_preset_label"] = presets_by_slug[active_slug]["name"] if active_slug else None
        buildings[b_id]["drifted_count"] = 0

    enriched_zones: list[dict[str, Any]] = []
    for z_id, zone in zones.items():
        b_id = zone["building"]
        pol = policy_rows.get(z_id)
        participation = pol.participation if pol else "normal"
        schedule_owner = pol.schedule_owner if pol else "observe_only"
        hold_kind = pol.hold_kind if pol else "none"
        hold_until = pol.hold_until if pol else None
        hold_target = dict(pol.hold_target or {}) if pol else {}
        if hold_kind in ("timed", "until_next_change") and hold_until is not None and current_now >= hold_until.astimezone(UTC):
            hold_kind = "none"
            hold_until = None
            hold_target = {}

        active_slug = active_by_building.get(b_id)
        preset_target = None
        drifted = False
        if active_slug and participation == "normal":
            raw_target = (presets_by_slug[active_slug].get("targets") or {}).get(z_id)
            if raw_target and raw_target.get("include", True) is not False:
                preset_target = {k: raw_target.get(k) for k in ("heat", "cool", "floor", "mode", "fan") if k in raw_target}
                drifted = not scheduler._zone_matches_target(zone, raw_target)
                if drifted and b_id in buildings:
                    buildings[b_id]["drifted_count"] += 1

        enriched_zones.append({
            **zone,
            "participation": participation,
            "schedule_owner": schedule_owner,
            "hold": {
                "kind": hold_kind,
                "until": _iso(hold_until),
                "target": hold_target or None,
            },
            "preset_target": preset_target,
            "drifted": drifted,
            "next_transition": next_by_building.get(b_id),
        })

    result: dict[str, Any] = {
        "version": 1,
        "units": units,
        "buildings": list(buildings.values()),
        "zones": enriched_zones,
        "presets": presets_list,
        "schedules": schedules_map,
        "events": events_list,
    }
    if user is not None:
        perms = permissions(user)
        result["permissions"] = {
            "can_read": "climate.read" in perms,
            "can_control": "climate.control" in perms,
            "can_manage": "climate.manage" in perms,
        }
        if "climate.manage" in perms:
            tekmar_expected = sorted(
                b_id for b_id, b in buildings.items() if b.get("provider") == "tekmar_cloud"
            )
            if tekmar_expected:
                result["providers"] = {
                    "tekmar_cloud": _tekmar_provider_status(adapter, tekmar_expected),
                }
    return result


def _tekmar_provider_status(adapter: Any, expected_buildings: list[str]) -> dict[str, Any]:
    auth_info = _helper_get(_helper_port(adapter.contract), "/tekmar/auth")
    if auth_info is None:
        return {
            "helper_reachable": False,
            "configured": None,
            "email_masked": None,
            "has_token": False,
            "token_valid": False,
            "auth_circuit_open": False,
            "last_error": "helper_unreachable",
            "buildings_commissioned": [],
            "uncommissioned_buildings": list(expected_buildings),
            "needs_auth": False,
            "needs_sync": False,
        }
    commissioned = [
        str(b) for b in (auth_info.get("buildings_commissioned") or ()) if isinstance(b, str)
    ]
    uncommissioned = [b for b in expected_buildings if b not in commissioned]
    configured = bool(auth_info.get("configured"))
    circuit_open = bool(auth_info.get("auth_circuit_open"))
    return {
        "helper_reachable": True,
        "configured": configured,
        "email_masked": auth_info.get("email_masked"),
        "has_token": bool(auth_info.get("has_token")),
        "token_valid": bool(auth_info.get("token_valid")),
        "expires_at": auth_info.get("expires_at"),
        "auth_circuit_open": circuit_open,
        "last_error": auth_info.get("last_error"),
        "buildings_commissioned": commissioned,
        "uncommissioned_buildings": uncommissioned,
        "needs_auth": (not configured) or circuit_open,
        "needs_sync": configured and bool(uncommissioned),
    }


def _tekmar_sync_specs(adapter: Any, *, read_only: bool = False) -> list[dict[str, Any]]:
    """Build non-secret Tekmar building sync specs from the compiled site contract / house."""
    buildings_meta, zones_meta, _ = _contract_meta(adapter)
    # Also read house devices as fallback for address/gateway_control if compiled by an older contract.
    house_data = getattr(adapter.contract, "_plain_house", None)
    house_devices = (house_data.get("devices") or []) if isinstance(house_data, dict) else []
    dev_by_id = {d["id"]: d for d in house_devices if isinstance(d, dict) and isinstance(d.get("id"), str)}

    by_building: dict[str, dict[str, Any]] = {}
    for b_id, b_meta in buildings_meta.items():
        if b_meta.get("provider") != "tekmar_cloud":
            continue
        by_building[b_id] = {
            "building_id": b_id,
            "gateway_name": b_meta.get("gateway_name") or b_meta.get("label") or b_id,
            "gateway_control": bool(b_meta.get("gateway_control", False)),
            "zones": [],
        }

    for dev in house_devices:
        if not isinstance(dev, dict) or dev.get("kind") != "climate_gateway":
            continue
        controls = dev.get("controls") or {}
        if "tekmar_cloud" not in (*(controls.get("observe") or ()), *(controls.get("control") or ())):
            continue
        cfg = (dev.get("config") or {}).get("tekmar_cloud") or {}
        b_id = cfg.get("building")
        if isinstance(b_id, str) and b_id in by_building:
            if "tekmar_cloud" in (controls.get("control") or ()):
                by_building[b_id]["gateway_control"] = True
            if dev.get("name") and not by_building[b_id].get("gateway_name"):
                by_building[b_id]["gateway_name"] = str(dev["name"])

    default_modes = ["Off", "Heat", "Cool", "Auto", "Vent"]
    default_scenes = ["Normal", "Away", "Perm UnOcc", "Temp Occ"]
    for z_id, z_meta in sorted(zones_meta.items()):
        if z_meta.get("provider") != "tekmar_cloud":
            continue
        b_id = str(z_meta.get("building") or "house")
        bucket = by_building.setdefault(
            b_id,
            {"building_id": b_id, "gateway_name": b_id, "gateway_control": False, "zones": []},
        )
        addr = z_meta.get("address")
        if not addr:
            raw_dev = dev_by_id.get(z_id)
            if isinstance(raw_dev, dict):
                addr = ((raw_dev.get("config") or {}).get("tekmar_cloud") or {}).get("address")
        if not isinstance(addr, str) or not addr.strip():
            continue
        z_writes = (not read_only) and bool(z_meta.get("control", False))
        bucket["zones"].append({
            "device_id": z_id,
            "addr": addr.strip(),
            "writes_enabled": z_writes,
            "hard_min": z_meta.get("hard_min"),
            "hard_max": z_meta.get("hard_max"),
            "hard_floor_min": None,
            "hard_floor_max": z_meta.get("hard_floor_max"),
            "writable_modes": default_modes,
        })

    specs: list[dict[str, Any]] = []
    for b_id in sorted(by_building):
        bucket = by_building[b_id]
        gw_ctrl = (not read_only) and bool(bucket["gateway_control"])
        any_zone = any(z["writes_enabled"] for z in bucket["zones"])
        specs.append({
            "building_id": b_id,
            "gateway_name": bucket["gateway_name"],
            "writes_enabled": (not read_only) and (gw_ctrl or any_zone),
            "writable_scenes": default_scenes if gw_ctrl else [],
            "zones": bucket["zones"],
        })
    return specs


def dispatch_zone_target(
    adapter: Any,
    zone: dict[str, Any],
    target: dict[str, Any],
    *,
    user: Any = None,
    origin: Any = None,
    origin_kind: str = "manual",
) -> list[dict[str, Any]]:
    """Send validated climate target fields to either the Tekmar helper or openHAB items."""
    zone_id = zone["id"]
    provider = zone.get("provider") or "tekmar_cloud"
    cmd_origin = origin or trail.Origin(origin_kind)
    dispatched: list[dict[str, Any]] = []

    if provider == "nuheat_http":
        _, zones_meta, _ = _contract_meta(adapter)
        items = (zones_meta.get(zone_id) or {}).get("items") or {}
        if "mode" in target and target["mode"] is not None:
            item = items.get("mode") or f"{zone_id}_climate_mode"
            val = str(target["mode"])
            with trail.Command(cmd_origin, user, room=None, device=zone_id, action="climate_mode", item=item, value=val) as rec:
                adapter._send(item, val, rec)
            dispatched.append({"field": "mode", "value": val})
        sp = target.get("heat") if target.get("heat") is not None else target.get("floor")
        if sp is not None:
            item = items.get("setpoint") or f"{zone_id}_climate_setpoint"
            raw_val = str(_temp_to_nuheat_raw(float(sp)))
            with trail.Command(cmd_origin, user, room=None, device=zone_id, action="climate_setpoint", item=item, value=raw_val) as rec:
                adapter._send(item, raw_val, rec)
            dispatched.append({"field": "setpoint", "value": float(sp)})
        return dispatched

    # Tekmar Cloud provider: send via localhost climate helper (or openHAB items if helper absent in tests).
    payload: dict[str, Any] = {}
    if "mode" in target and target["mode"] is not None:
        payload["mode"] = str(target["mode"])
    if "heat" in target and target["heat"] is not None:
        payload["heat_setpoint"] = float(target["heat"])
    if "cool" in target and target["cool"] is not None:
        payload["cool_setpoint"] = float(target["cool"])
    if "floor" in target and target["floor"] is not None:
        payload["floor_setpoint"] = float(target["floor"])
    if "fan" in target and target["fan"] is not None:
        payload["fan"] = str(target["fan"])
    if not payload:
        return dispatched

    with trail.Command(
        cmd_origin,
        user,
        room=None,
        device=zone_id,
        action="climate_command",
        item=f"{zone_id}_climate",
        value=json.dumps(payload, separators=(",", ":"), sort_keys=True),
    ):
        _helper_post(_helper_port(adapter.contract), f"/tekmar/devices/{zone_id}/command", payload)
    for k, v in payload.items():
        dispatched.append({"field": k, "value": v})
    return dispatched


def _zone_current_snapshot(zone: dict[str, Any]) -> dict[str, Any]:
    return {
        "mode": zone.get("mode"),
        "heat": zone.get("heat_setpoint"),
        "cool": zone.get("cool_setpoint"),
        "floor": zone.get("floor_setpoint"),
    }


def _check_zone_hard_limits(zone: dict[str, Any], target: dict[str, Any]) -> None:
    hard_min = zone.get("hard_min")
    hard_max = zone.get("hard_max")
    hard_floor_max = zone.get("hard_floor_max")
    for field in ("heat", "cool"):
        val = target.get(field)
        if val is None:
            continue
        if (isinstance(hard_min, (int, float)) and val < float(hard_min)) or (
            isinstance(hard_max, (int, float)) and val > float(hard_max)
        ):
            raise Problem(
                "climate_limit_clamped",
                400,
                detail={"field": field, "min": hard_min, "max": hard_max},
            )
    floor_val = target.get("floor")
    if floor_val is not None:
        if (isinstance(hard_min, (int, float)) and floor_val < float(hard_min)) or (
            isinstance(hard_floor_max, (int, float)) and floor_val > float(hard_floor_max)
        ):
            raise Problem(
                "climate_limit_clamped",
                400,
                detail={"field": "floor", "min": hard_min, "max": hard_floor_max},
            )


# ---------------------------------------------------------------- views


@api("climate.read")
def overview(request):
    _query(request, ())
    return JsonResponse(build_overview(get_adapter(), request.identity_user))


@api("climate.read")
def climate_history_view(request):
    values = _query(request, ("window",))
    window = values["window"] or climate_history.DEFAULT_WINDOW
    return JsonResponse(climate_history.read(get_adapter().contract, window))


def _authorize_events(request):
    try:
        user = principal(request)
        if "climate.read" not in permissions(user):
            raise Problem("login_required", 401) if getattr(user, "is_guest", False) else Problem("climate_forbidden", 403)
        adapter = get_adapter()
        return user, adapter
    finally:
        _close_if_idle()


async def events_stream(request):
    """Snapshot-first SSE event stream for the Climate page (GET /api/v1/events/climate)."""
    if request.method != "GET":
        return not_allowed("GET")
    try:
        if request.GET:
            raise Problem("not_found", 404)
        from asgiref.sync import sync_to_async
        user, adapter = await sync_to_async(_authorize_events)(request)
        from . import streams
        return streams.respond(
            request,
            user,
            adapter,
            climate_hub.VIEW,
            lambda _joined: 1,
            hub=lambda: climate_hub.hub_for(adapter),
        )
    except Problem as exc:
        return problem_response(exc)


@api("climate.control", methods=("POST",))
def zone_command(request, zone):
    data = body(request)
    allowed = {"mode", "fan", "fan_mode", "heat_setpoint", "cool_setpoint", "floor_setpoint", "hold_kind", "hold_minutes", "resume"}
    if not data or set(data) - allowed:
        raise Problem("invalid_command")

    adapter = get_adapter()
    user = request.identity_user
    now = dj_timezone.now().astimezone(UTC)
    snapshot = build_overview(adapter, user, now=now)
    zones_by_id = {z["id"]: z for z in snapshot["zones"]}
    target_zone = zones_by_id.get(zone)
    if target_zone is None:
        raise Problem("unknown_zone", 404)
    if target_zone["participation"] == "locked":
        raise Problem("zone_locked", 423)
    if target_zone.get("writes_enabled") is False:
        raise Problem("climate_forbidden", 403)

    resume = data.get("resume", False)
    if not isinstance(resume, bool):
        raise Problem("invalid_command")

    target: dict[str, Any] = {}
    if "mode" in data and data["mode"] is not None:
        mode = data["mode"]
        valid_modes_list = list(target_zone.get("modes") or scheduler.VALID_MODES)
        valid_by_low = {str(m).lower(): str(m) for m in valid_modes_list}
        if not isinstance(mode, str) or mode.strip().lower() not in valid_by_low:
            raise Problem("invalid_command")
        target["mode"] = valid_by_low[mode.strip().lower()]
    raw_fan = data.get("fan") if data.get("fan") is not None else data.get("fan_mode")
    if raw_fan is not None:
        valid_fans = list(target_zone.get("fan_modes") or ("Off", "Auto", "On"))
        valid_fan_by_low = {str(m).lower(): str(m) for m in (*valid_fans, "Off", "Auto", "On")}
        if not isinstance(raw_fan, str) or raw_fan.strip().lower() not in valid_fan_by_low:
            raise Problem("invalid_command")
        target["fan"] = valid_fan_by_low[raw_fan.strip().lower()]
    low, high = scheduler.TEMP_BOUNDS.get(str(target_zone.get("scale") or "F").upper(), scheduler.TEMP_BOUNDS["F"])
    for body_key, target_key in (("heat_setpoint", "heat"), ("cool_setpoint", "cool"), ("floor_setpoint", "floor")):
        if body_key in data and data[body_key] is not None:
            raw_num = data[body_key]
            if isinstance(raw_num, bool) or not isinstance(raw_num, (int, float)) or not math.isfinite(raw_num):
                raise Problem("invalid_command")
            val = round(float(raw_num), 2)
            if not (low <= val <= high):
                raise Problem("invalid_command")
            target[target_key] = val
    if "heat" in target and "cool" in target and target["heat"] > target["cool"]:
        raise Problem("invalid_command")
    _check_zone_hard_limits(target_zone, target)

    hold_kind = data.get("hold_kind")
    hold_minutes = data.get("hold_minutes")
    if isinstance(hold_kind, str):
        hold_kind = {"temporary": "timed", "until_next": "until_next_change"}.get(hold_kind, hold_kind)
    if hold_kind is not None:
        if not isinstance(hold_kind, str) or hold_kind not in scheduler.HOLD_KINDS:
            raise Problem("invalid_command")
    if hold_minutes is not None:
        if isinstance(hold_minutes, bool) or not isinstance(hold_minutes, int) or not 1 <= hold_minutes <= scheduler.MAX_HOLD_MINUTES:
            raise Problem("invalid_command")

    hold_until: datetime | None = None
    if resume:
        hold_kind = "none"
        tz_name = getattr(settings, "TIME_ZONE", "UTC") or "UTC"
        b_id = target_zone["building"]
        sched = snapshot["schedules"].get(b_id)
        b_target = scheduler.evaluate_building_target(now, b_id, sched, snapshot["events"], tz_name)
        presets_by_slug = {p["slug"]: p for p in snapshot["presets"]}
        if b_target and b_target["preset"] in presets_by_slug:
            raw_p = (presets_by_slug[b_target["preset"]].get("targets") or {}).get(zone)
            if raw_p and raw_p.get("include", True) is not False:
                clamped, _ = scheduler.clamp_target_to_zone(raw_p, target_zone)
                target = {k: v for k, v in clamped.items() if k in ("mode", "heat", "cool", "floor") and v is not None}
    elif hold_kind == "timed":
        minutes = hold_minutes if hold_minutes is not None else 120
        hold_until = now + timedelta(minutes=minutes)
    elif hold_kind == "until_next_change":
        nxt = target_zone.get("next_transition")
        if nxt and nxt.get("at"):
            hold_until = scheduler.parse_aware_datetime(nxt["at"], code="invalid_command")
        else:
            hold_until = now + timedelta(hours=12)
    elif hold_kind is None and target and target_zone.get("schedule_owner") == "thermite":
        # Manual setpoint tweak on a thermite-scheduled zone defaults to until_next_change.
        hold_kind = "until_next_change"
        nxt = target_zone.get("next_transition")
        if nxt and nxt.get("at"):
            hold_until = scheduler.parse_aware_datetime(nxt["at"], code="invalid_command")
        else:
            hold_until = now + timedelta(hours=12)

    dispatched = dispatch_zone_target(adapter, target_zone, target, user=user, origin=trail.origin(request)) if target else []

    with transaction.atomic():
        if hold_kind is not None:
            pol, _ = ClimateZonePolicy.objects.get_or_create(zone_id=zone)
            pol.hold_kind = hold_kind
            pol.hold_until = hold_until
            pol.hold_target = target if hold_kind != "none" else {}
            pol.revision += 1
            pol.updated_by = user if not getattr(user, "is_guest", False) else None
            pol.save()
            audit(user, "climate.zone.resume" if resume else f"climate.zone.hold.{hold_kind}", zone, request=request)

    climate_hub.notify_changed(adapter)
    return JsonResponse(
        {
            "accepted": True,
            "zone": zone,
            "dispatched": dispatched,
            "hold": {
                "kind": hold_kind or target_zone["hold"]["kind"],
                "until": _iso(hold_until) if hold_kind is not None else target_zone["hold"]["until"],
                "target": (target if hold_kind not in (None, "none") else None),
            },
        },
        status=202,
    )


@api("climate.control", methods=("POST",))
def preset_apply(request):
    data = body(request)
    if set(data) - {"preset", "building", "dry_run"} or "preset" not in data:
        raise Problem("invalid_command")
    slug = data["preset"]
    building = data.get("building")
    dry_run = data.get("dry_run", False)
    if not isinstance(slug, str) or not isinstance(dry_run, bool):
        raise Problem("invalid_command")
    if building is not None and not isinstance(building, str):
        raise Problem("invalid_command")

    preset_row = ClimatePreset.objects.filter(slug=slug).first()
    if preset_row is None:
        raise Problem("unknown_preset", 404)

    adapter = get_adapter()
    user = request.identity_user
    now = dj_timezone.now().astimezone(UTC)
    snapshot = build_overview(adapter, user, now=now)
    known_buildings = {b["id"] for b in snapshot["buildings"]}
    effective_scope = building or preset_row.scope or "all"
    if effective_scope != "all" and effective_scope not in known_buildings:
        raise Problem("unknown_building", 404)

    zones_by_id = {z["id"]: z for z in snapshot["zones"]}
    targets = dict(preset_row.targets or {})
    advisories = scheduler.hydronic_advisories(targets, zones_by_id, units=snapshot["units"])
    results: list[dict[str, Any]] = []
    touched_buildings: set[str] = set()
    cleared_hold_zones: list[str] = []

    for zone in snapshot["zones"]:
        z_id = zone["id"]
        b_id = zone["building"]
        if effective_scope != "all" and b_id != effective_scope:
            continue
        before = _zone_current_snapshot(zone)
        if zone["participation"] == "locked":
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "skipped", "from": before, "to": None, "reason": "zone_locked"})
            continue
        if zone["participation"] == "independent":
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "skipped", "from": before, "to": None, "reason": "zone_independent"})
            continue
        if zone.get("writes_enabled") is False:
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "skipped", "from": before, "to": None, "reason": "read_only"})
            continue
        raw_t = targets.get(z_id)
        if not raw_t or raw_t.get("include", True) is False:
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "skipped", "from": before, "to": None, "reason": "excluded"})
            continue
        clamped, was_clamped = scheduler.clamp_target_to_zone(raw_t, zone)
        desired = {k: v for k, v in clamped.items() if k in ("mode", "heat", "cool", "floor", "fan") and v is not None}
        if scheduler._zone_matches_target(zone, desired):
            touched_buildings.add(b_id)
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "unchanged", "from": before, "to": desired, "clamped": was_clamped})
            continue
        if dry_run:
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "would_change", "from": before, "to": desired, "clamped": was_clamped})
            continue
        try:
            dispatch_zone_target(adapter, zone, desired, user=user, origin=trail.origin(request))
            touched_buildings.add(b_id)
            cleared_hold_zones.append(z_id)
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "applied", "from": before, "to": desired, "clamped": was_clamped})
        except Problem as err:
            results.append({"zone": z_id, "label": zone["label"], "building": b_id, "status": "failed", "from": before, "to": desired, "reason": err.code})

    if not dry_run:
        with transaction.atomic():
            if cleared_hold_zones:
                ClimateZonePolicy.objects.filter(
                    zone_id__in=cleared_hold_zones,
                    hold_kind__in=("timed", "until_next_change"),
                ).update(hold_kind="none", hold_until=None, hold_target={})
            for b_id in touched_buildings or ({effective_scope} if effective_scope != "all" else known_buildings):
                sched_row, _ = ClimateSchedule.objects.get_or_create(building=b_id)
                sched_row.active_preset = slug
                sched_row.active_preset_at = now
                sched_row.save(update_fields=["active_preset", "active_preset_at"])
            audit(user, "climate.preset.apply", f"{slug}:{effective_scope}", request=request)
        climate_hub.notify_changed(adapter)

    return JsonResponse(
        {
            "ok": all(r["status"] != "failed" for r in results),
            "dry_run": dry_run,
            "preset": slug,
            "scope": effective_scope,
            "advisories": advisories,
            "results": results,
        },
        status=200 if dry_run else 202,
    )


@api("climate.read", methods=("GET", "POST"))
def presets_collection(request):
    adapter = get_adapter()
    if request.method == "GET":
        _query(request, ())
        return JsonResponse({"presets": [_serialize_preset(row) for row in ClimatePreset.objects.order_by("slug")]})

    require_admin(request.identity_user)
    actor = admin_actor(request.identity_user)
    if "climate.manage" not in permissions(actor):
        raise Problem("climate_forbidden", 403)
    data = body(request)
    if set(data) - {"slug", "name", "scope", "targets"}:
        raise Problem("invalid_preset")
    if ClimatePreset.objects.count() >= scheduler.MAX_PRESETS:
        raise Problem("invalid_preset")
    snapshot = build_overview(adapter, actor)
    known_buildings = {b["id"] for b in snapshot["buildings"]}
    zones_by_id = {z["id"]: z for z in snapshot["zones"]}
    raw_slug = data.get("slug")
    if not raw_slug and isinstance(data.get("name"), str):
        import re as _re
        raw_slug = _re.sub(r"[^a-z0-9]+", "_", data["name"].strip().lower()).strip("_")[:64]
        if raw_slug and not raw_slug[0].isalpha():
            raw_slug = "p_" + raw_slug[:62]
    try:
        validated = scheduler.validate_preset(
            raw_slug,
            data.get("name"),
            data.get("scope", "all"),
            data.get("targets", {}),
            known_buildings=known_buildings if known_buildings else None,
            known_zones=set(zones_by_id) if zones_by_id else None,
            units=snapshot["units"],
        )
    except scheduler.ClimateValidationError as err:
        raise Problem(err.code, 400) from None

    with transaction.atomic():
        if ClimatePreset.objects.filter(slug=validated["slug"]).exists():
            raise Problem("revision_conflict", 409)
        row = ClimatePreset.objects.create(
            slug=validated["slug"],
            name=validated["name"],
            scope=validated["scope"],
            targets=validated["targets"],
            revision=1,
            updated_by=actor,
        )
        audit(actor, "climate.preset.create", row.slug, request=request)
    climate_hub.notify_changed(adapter)
    return JsonResponse(
        {
            **_serialize_preset(row),
            "advisories": scheduler.hydronic_advisories(row.targets, zones_by_id, units=snapshot["units"]),
        },
        status=201,
    )


@api("climate.manage", methods=("PUT", "DELETE"), admin=True)
def preset_detail(request, preset):
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    row = ClimatePreset.objects.filter(slug=preset).first()
    if row is None:
        raise Problem("unknown_preset", 404)
    if request.method == "DELETE":
        with transaction.atomic():
            row.delete()
            audit(actor, "climate.preset.delete", preset, request=request)
        climate_hub.notify_changed(adapter)
        return JsonResponse({"deleted": preset})

    data = body(request)
    if set(data) - {"name", "scope", "targets", "revision"}:
        raise Problem("invalid_preset")
    if "revision" in data and data["revision"] != row.revision:
        raise Problem("revision_conflict", 409)
    snapshot = build_overview(adapter, actor)
    known_buildings = {b["id"] for b in snapshot["buildings"]}
    zones_by_id = {z["id"]: z for z in snapshot["zones"]}
    try:
        validated = scheduler.validate_preset(
            preset,
            data.get("name", row.name),
            data.get("scope", row.scope),
            data.get("targets", row.targets),
            known_buildings=known_buildings if known_buildings else None,
            known_zones=set(zones_by_id) if zones_by_id else None,
            units=snapshot["units"],
        )
    except scheduler.ClimateValidationError as err:
        raise Problem(err.code, 400) from None

    with transaction.atomic():
        fresh = ClimatePreset.objects.select_for_update().filter(slug=preset).first()
        if fresh is None:
            raise Problem("unknown_preset", 404)
        if "revision" in data and data["revision"] != fresh.revision:
            raise Problem("revision_conflict", 409)
        fresh.name = validated["name"]
        fresh.scope = validated["scope"]
        fresh.targets = validated["targets"]
        fresh.revision += 1
        fresh.updated_by = actor
        fresh.save()
        audit(actor, "climate.preset.update", preset, request=request)
    climate_hub.notify_changed(adapter)
    return JsonResponse({
        **_serialize_preset(fresh),
        "advisories": scheduler.hydronic_advisories(fresh.targets, zones_by_id, units=snapshot["units"]),
    })


@api("climate.read", methods=("GET", "PUT"))
def schedule_detail(request, building):
    adapter = get_adapter()
    snapshot = build_overview(adapter, request.identity_user)
    known_buildings = {b["id"] for b in snapshot["buildings"]}
    if known_buildings and building not in known_buildings:
        raise Problem("unknown_building", 404)

    if request.method == "GET":
        _query(request, ())
        row = ClimateSchedule.objects.filter(building=building).first()
        sched = _serialize_schedule(row) if row else {
            "building": building, "enabled": False, "revision": 0, "updated_at": None, "rules": []
        }
        return JsonResponse(sched)

    require_admin(request.identity_user)
    actor = admin_actor(request.identity_user)
    if "climate.manage" not in permissions(actor):
        raise Problem("climate_forbidden", 403)
    data = body(request)
    if set(data) - {"enabled", "rules", "revision"}:
        raise Problem("invalid_schedule")
    known_presets = set(ClimatePreset.objects.values_list("slug", flat=True))
    try:
        validated = scheduler.validate_schedule(
            building,
            data.get("enabled", False),
            data.get("rules", []),
            known_presets=known_presets,
        )
    except scheduler.ClimateValidationError as err:
        raise Problem(err.code, 400) from None

    with transaction.atomic():
        row = ClimateSchedule.objects.select_for_update().filter(building=building).first()
        current_rev = row.revision if row else 0
        if "revision" in data and data["revision"] != current_rev:
            raise Problem("revision_conflict", 409)
        if row is None:
            row = ClimateSchedule.objects.create(
                building=building,
                enabled=validated["enabled"],
                rules=validated["rules"],
                revision=1,
                updated_by=actor,
            )
        else:
            row.enabled = validated["enabled"]
            row.rules = validated["rules"]
            row.revision += 1
            row.updated_by = actor
            row.save()
        audit(actor, "climate.schedule.update", building, request=request)

    presets_by_slug = {p["slug"]: p for p in snapshot["presets"]}
    zones_in_b = {z["id"]: z for z in snapshot["zones"] if z["building"] == building}
    advisories = scheduler.schedule_hydronic_advisories(row.rules, presets_by_slug, zones_in_b, units=snapshot["units"])
    climate_hub.notify_changed(adapter)
    return JsonResponse({**_serialize_schedule(row), "advisories": advisories})


@api("climate.read", methods=("GET", "POST"))
def events_collection(request):
    adapter = get_adapter()
    if request.method == "GET":
        _query(request, ())
        return JsonResponse({"events": [_serialize_event(row) for row in ClimateCalendarEvent.objects.order_by("starts_at")]})

    require_admin(request.identity_user)
    actor = admin_actor(request.identity_user)
    if "climate.manage" not in permissions(actor):
        raise Problem("climate_forbidden", 403)
    if ClimateCalendarEvent.objects.count() >= scheduler.MAX_EVENTS:
        raise Problem("invalid_event")
    data = body(request)
    if set(data) - {"building", "name", "preset", "starts_at", "ends_at", "preheat_hours", "preheat_preset"}:
        raise Problem("invalid_event")
    snapshot = build_overview(adapter, actor)
    known_buildings = {b["id"] for b in snapshot["buildings"]}
    known_presets = set(ClimatePreset.objects.values_list("slug", flat=True))
    try:
        validated = scheduler.validate_event(
            data.get("building", "all"),
            data.get("name"),
            data.get("preset"),
            data.get("starts_at"),
            data.get("ends_at"),
            preheat_hours=data.get("preheat_hours", 0),
            preheat_preset=data.get("preheat_preset") or "",
            known_buildings=known_buildings if known_buildings else None,
            known_presets=known_presets,
        )
    except scheduler.ClimateValidationError as err:
        raise Problem(err.code, 400) from None

    with transaction.atomic():
        row = ClimateCalendarEvent.objects.create(**validated, updated_by=actor)
        audit(actor, "climate.event.create", f"{row.building}:{row.preset}", request=request)
    climate_hub.notify_changed(adapter)
    return JsonResponse(_serialize_event(row), status=201)


@api("climate.manage", methods=("DELETE",), admin=True)
def event_detail(request, ident):
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    row = ClimateCalendarEvent.objects.filter(pk=ident).first()
    if row is None:
        raise Problem("unknown_event", 404)
    with transaction.atomic():
        target = f"{row.building}:{row.preset}"
        row.delete()
        audit(actor, "climate.event.delete", target, request=request)
    climate_hub.notify_changed(adapter)
    return JsonResponse({"deleted": str(ident)})


@api("climate.manage", methods=("PUT",), admin=True)
def zone_policy_detail(request, zone):
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    snapshot = build_overview(adapter, actor)
    zones_by_id = {z["id"]: z for z in snapshot["zones"]}
    if zone not in zones_by_id:
        raise Problem("unknown_zone", 404)
    data = body(request)
    if not data or set(data) - {"participation", "schedule_owner"}:
        raise Problem("invalid_policy")
    part_val = data.get("participation")
    if isinstance(part_val, str):
        part_val = {"follow": "normal"}.get(part_val, part_val)
    owner_val = data.get("schedule_owner")
    if isinstance(owner_val, str):
        owner_val = {"observe": "observe_only"}.get(owner_val, owner_val)
    if "participation" in data and part_val not in scheduler.PARTICIPATIONS:
        raise Problem("invalid_policy")
    if "schedule_owner" in data and owner_val not in scheduler.SCHEDULE_OWNERS:
        raise Problem("invalid_policy")

    with transaction.atomic():
        row, _ = ClimateZonePolicy.objects.get_or_create(zone_id=zone)
        if "participation" in data:
            row.participation = part_val
        if "schedule_owner" in data:
            row.schedule_owner = owner_val
        row.revision += 1
        row.updated_by = actor
        row.save()
        audit(actor, "climate.zone.policy", f"{zone}:{row.participation}:{row.schedule_owner}", request=request)
    climate_hub.notify_changed(adapter)
    return JsonResponse({
        "zone": zone,
        "participation": row.participation,
        "schedule_owner": row.schedule_owner,
        "revision": row.revision,
    })


@api("climate.manage", methods=("GET", "POST"), admin=True)
def tekmar_auth_view(request):
    """Inspect or update Tekmar 486 Cloud credentials (admin-only, never returns secrets)."""
    adapter = get_adapter()
    buildings_meta, _, _ = _contract_meta(adapter)
    expected = sorted(b_id for b_id, b in buildings_meta.items() if b.get("provider") == "tekmar_cloud")
    if request.method == "GET":
        _query(request, ())
        return JsonResponse(_tekmar_provider_status(adapter, expected))

    actor = admin_actor(request.identity_user)
    data = body(request)
    if set(data) - {"email", "password", "access_token", "verify"}:
        raise Problem("invalid_command")
    verify = data.get("verify", True)
    if not isinstance(verify, bool):
        raise Problem("invalid_command")
    email = data.get("email")
    password = data.get("password")
    access_token = data.get("access_token")
    payload: dict[str, Any] = {"verify": verify}
    if isinstance(email, str) and email.strip():
        payload["email"] = email.strip()
    if isinstance(password, str) and password:
        payload["password"] = password
    if isinstance(access_token, str) and access_token.strip():
        payload["access_token"] = access_token.strip()
    if ("email" in payload) != ("password" in payload) and "access_token" not in payload:
        raise Problem("invalid_command")
    if "email" not in payload and "access_token" not in payload:
        raise Problem("invalid_command")

    # Never log credential values; forward strictly over loopback to the climate helper.
    answer = _helper_post(_helper_port(adapter.contract), "/tekmar/auth", payload, timeout=30.0)
    audit(actor, "climate.tekmar_auth", "verified" if answer.get("verified") else "updated", request=request)
    climate_hub.notify_changed(adapter)
    status_out = _tekmar_provider_status(adapter, expected)
    status_out["verified"] = bool(answer.get("verified"))
    if answer.get("buildings_discovered") is not None:
        status_out["buildings_discovered"] = answer["buildings_discovered"]
    return JsonResponse(status_out)


@api("climate.manage", methods=("POST",), admin=True)
def tekmar_sync_view(request):
    """Sync Tekmar building contracts from the compiled house inventory (admin-only)."""
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    data = body(request) if request.body else {}
    if set(data) - {"dry_run", "discover", "read_only"}:
        raise Problem("invalid_command")
    dry_run = bool(data.get("dry_run", False))
    discover = bool(data.get("discover", False))
    read_only = bool(data.get("read_only", False))

    specs = _tekmar_sync_specs(adapter, read_only=read_only)
    if not specs:
        raise Problem("climate_not_configured", 404)
    answer = _helper_post(
        _helper_port(adapter.contract),
        "/tekmar/sync",
        {"buildings": specs, "discover": discover, "dry_run": dry_run},
        timeout=30.0,
    )
    if not dry_run:
        changed = ",".join(answer.get("changed") or ()) or "none"
        audit(actor, "climate.tekmar_sync", changed, request=request)
        climate_hub.notify_changed(adapter)
    return JsonResponse(answer)


def _close_if_idle() -> None:
    if not connection.in_atomic_block:
        close_old_connections()
