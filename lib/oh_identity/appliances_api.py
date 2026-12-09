"""Gateway Appliances REST API, History, Provider Auth/Sync, and SSE Stream.

Access policy (mirrors Climate):
  - appliance.read    (Guest, Member, Admin): read overview, history, and SSE stream.
  - appliance.control (Member, Admin):        command appliance zones/toggles/lights
                                              and force refresh. LAN Guests get 401.
  - appliance.manage  (Admin):                configure Liebherr SmartDevice HomeAPI
                                              key, discover cloud appliances, and sync
                                              appliance contracts.
"""
from __future__ import annotations

import atexit
import json
import logging
import math
import threading
from typing import Any

from django.db import close_old_connections, connection
from django.http import JsonResponse
import httpx

import oh_ports

from . import appliances_history, appliances_hub, trail
from .auth import api, not_allowed, principal, problem_response
from .runtime import get_adapter
from .security import permissions
from .services import Problem, admin_actor, audit
from .views import body

LOG = logging.getLogger(__name__)

HELPER_TIMEOUT_SECONDS = 8.0
HELPER_MAX_BYTES = 2 * 1024 * 1024

_APPLIANCE_KINDS = frozenset({"refrigerator", "freezer", "wine_cooler"})
_ICEMAKER_MODES = frozenset({"OFF", "ON", "MAX_ICE"})
_HYDROBREEZE_MODES = frozenset({"OFF", "LOW", "MEDIUM", "HIGH"})
_AUTODOOR_ACTIONS = frozenset({"open", "close"})
_TOGGLE_CONTROLS = frozenset({"supercool", "superfrost", "partymode", "nightmode"})
_ZONE_TOGGLE_CONTROLS = frozenset({"supercool", "superfrost"})
_VALID_CONTROLS = frozenset({
    "temperature",
    "supercool",
    "superfrost",
    "partymode",
    "nightmode",
    "icemaker",
    "hydrobreeze",
    "biofreshplus",
    "presentationlight",
    "autodoor",
})
_ABS_TEMP_BOUNDS: dict[str, tuple[float, float]] = {
    "F": (-40.0, 80.0),
    "C": (-40.0, 30.0),
}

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
    appliances = getattr(contract, "appliances", None)
    if appliances and isinstance(appliances.get("port"), int):
        return int(appliances["port"])
    return int(oh_ports.APPLIANCES_PORT)


def _helper_get(port: int, path: str) -> dict[str, Any] | None:
    """GET JSON from localhost appliances helper; returns None if unreachable or non-200."""
    client = _http_client()
    try:
        with client.stream("GET", f"http://127.0.0.1:{port}{path}") as response:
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


def _helper_post(
    port: int,
    path: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """POST JSON command to localhost appliances helper; raises Problem on failure."""
    client = _http_client()
    try:
        kwargs: dict[str, Any] = {"json": payload}
        if timeout is not None:
            kwargs["timeout"] = timeout
        response = client.post(f"http://127.0.0.1:{port}{path}", **kwargs)
    except httpx.HTTPError:
        raise Problem("appliance_unavailable", 502) from None
    if response.status_code in (200, 202, 204):
        if response.status_code == 204 or not response.content:
            return {"ok": True}
        try:
            data = response.json()
            return data if isinstance(data, dict) else {"ok": True}
        except ValueError:
            return {"ok": True}
    err_code = None
    err_detail: dict[str, Any] | None = None
    try:
        body_json = response.json()
        if isinstance(body_json, dict):
            if isinstance(body_json.get("error"), str):
                err_code = body_json["error"]
            if err_code == "limit_clamped":
                err_detail = {
                    k: body_json[k]
                    for k in ("field", "min", "max")
                    if k in body_json and isinstance(body_json[k], (int, float, str))
                }
    except ValueError:
        body_json = None
    if response.status_code == 400:
        if err_code in ("limit_clamped", "appliance_limit_clamped", "out_of_range"):
            raise Problem("appliance_limit_clamped", 400, detail=err_detail)
        raise Problem("invalid_command", 400)
    if response.status_code == 401:
        if path.startswith("/liebherr/"):
            raise Problem("liebherr_auth_failed", 422)
        raise Problem("login_required", 401)
    if response.status_code == 403:
        raise Problem("appliance_forbidden", 403)
    if response.status_code == 404:
        raise Problem("unknown_appliance", 404)
    if response.status_code == 409:
        if err_code in ("liebherr_auth_required", "auth_required", "not_authenticated"):
            raise Problem("liebherr_auth_required", 409)
        if path == "/liebherr/sync":
            raise Problem("liebherr_sync_conflict", 409)
        raise Problem("appliance_forbidden", 403)
    if response.status_code == 422:
        if path.startswith("/liebherr/auth"):
            raise Problem("liebherr_auth_failed", 422)
        raise Problem("invalid_command", 400)
    if response.status_code == 429:
        retry_after = None
        raw_retry = response.headers.get("Retry-After")
        if raw_retry:
            try:
                retry_after = max(1, int(float(raw_retry)))
            except ValueError:
                retry_after = None
        raise Problem("appliance_unavailable", 503, retry_after=retry_after)
    raise Problem("appliance_unavailable", 502)


def _query(request, allowed: tuple[str, ...]) -> dict[str, str | None]:
    if set(request.GET) - set(allowed) or any(len(request.GET.getlist(key)) > 1 for key in request.GET):
        raise Problem("invalid_query")
    return {key: request.GET.get(key) for key in allowed}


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


def _contract_meta(adapter: Any) -> tuple[dict[str, dict[str, Any]], str]:
    """Static appliance metadata from contract.appliances or contract.house."""
    contract = adapter.contract
    appliances = getattr(contract, "appliances", None)
    if appliances:
        devices = {k: dict(v) for k, v in (appliances.get("devices") or {}).items()}
        units = str(appliances.get("units") or "F").upper()
        return devices, (units if units in ("F", "C") else "F")

    house_data = contract._plain_house if hasattr(contract, "_plain_house") else {}
    rooms = house_data.get("rooms") or {}
    raw_devices = house_data.get("devices") or []
    devices: dict[str, dict[str, Any]] = {}
    units = "F"
    for dev in raw_devices:
        if not isinstance(dev, dict) or not isinstance(dev.get("id"), str):
            continue
        controls = dev.get("controls") or {}
        all_ctrl = {*(controls.get("observe") or ()), *(controls.get("control") or ())}
        if "liebherr_cloud" not in all_ctrl and dev.get("kind") not in _APPLIANCE_KINDS:
            continue
        if "liebherr_cloud" not in all_ctrl:
            continue
        dev_id = dev["id"]
        room_id = dev.get("room") or "house"
        room_label = str((rooms.get(room_id) or {}).get("label") or room_id)
        cfg = (dev.get("config") or {}).get("liebherr_cloud") or {}
        scale = str(cfg.get("scale") or "F").upper()
        if scale in ("F", "C"):
            units = scale
        devices[dev_id] = {
            "id": dev_id,
            "room": room_id,
            "room_label": room_label,
            "label": str(dev.get("name") or room_label or dev_id),
            "kind": str(dev.get("kind") or "refrigerator"),
            "model": str(dev.get("model") or ""),
            "provider": "liebherr_cloud",
            "scale": scale if scale in ("F", "C") else "F",
            "nickname": str(cfg.get("nickname") or "") or None,
            "poll_interval_s": int(cfg["poll_interval_s"]) if isinstance(cfg.get("poll_interval_s"), int) else 90,
            "control": "liebherr_cloud" in (controls.get("control") or ()),
            "items": {
                "online": f"{dev_id}_online",
                "stale": f"{dev_id}_stale",
                "has_error": f"{dev_id}_has_error",
                "status": f"{dev_id}_appliance_status",
                "write_state": f"{dev_id}_write_state",
                "fridge_temp": f"{dev_id}_fridge_temp",
                "fridge_target": f"{dev_id}_fridge_target",
                "freezer_temp": f"{dev_id}_freezer_temp",
                "freezer_target": f"{dev_id}_freezer_target",
                "supercool": f"{dev_id}_supercool",
                "superfrost": f"{dev_id}_superfrost",
                "partymode": f"{dev_id}_partymode",
                "nightmode": f"{dev_id}_nightmode",
                "icemaker": f"{dev_id}_icemaker",
                "hydrobreeze": f"{dev_id}_hydrobreeze",
            },
        }
    return devices, units


def _fallback_device_from_items(adapter: Any, meta: dict[str, Any]) -> dict[str, Any]:
    items = meta.get("items") or {}
    scale = str(meta.get("scale") or "F").upper()
    online = _safe_bool(_read_item(adapter, items.get("online")))
    stale = _safe_bool(_read_item(adapter, items.get("stale"))) or False
    has_error = _safe_bool(_read_item(adapter, items.get("has_error"))) or False
    write_state = _read_item(adapter, items.get("write_state")) or "idle"
    status = _read_item(adapter, items.get("status")) or ("ok" if online is not False else "offline")
    zones: list[dict[str, Any]] = []
    fridge_temp = _safe_float(_read_item(adapter, items.get("fridge_temp")))
    fridge_target = _safe_float(_read_item(adapter, items.get("fridge_target")))
    if fridge_temp is not None or fridge_target is not None:
        zones.append({
            "zone_id": 0,
            "position": "top",
            "name": "Fridge",
            "temp": fridge_temp,
            "target": fridge_target,
            "min": 36.0 if scale == "F" else 2.0,
            "max": 48.0 if scale == "F" else 9.0,
            "unit": scale,
        })
    freezer_temp = _safe_float(_read_item(adapter, items.get("freezer_temp")))
    freezer_target = _safe_float(_read_item(adapter, items.get("freezer_target")))
    if freezer_temp is not None or freezer_target is not None:
        zones.append({
            "zone_id": 1,
            "position": "bottom",
            "name": "Freezer",
            "temp": freezer_temp,
            "target": freezer_target,
            "min": -15.0 if scale == "F" else -26.0,
            "max": 6.0 if scale == "F" else -14.0,
            "unit": scale,
        })
    toggles: dict[str, bool] = {}
    for key in ("partymode", "nightmode"):
        val = _safe_bool(_read_item(adapter, items.get(key)))
        if val is not None:
            toggles[key] = val
    return {
        **{k: v for k, v in meta.items() if k != "items"},
        "online": False if online is None and not zones else (True if online is None else online),
        "stale": stale,
        "has_error": has_error,
        "status": "unavailable" if online is None and not zones else status,
        "helper_error": "helper_unreachable" if online is None and not zones else None,
        "write_state": write_state,
        "writes_enabled": bool(meta.get("control", False)),
        "received_at": None,
        "time_basis": "cloud_receipt",
        "device_name": meta.get("nickname") or meta.get("label"),
        "device_type": None,
        "zones": zones,
        "toggles": toggles,
        "lights": [],
        "alarms": [],
        "capabilities": [],
    }


def _normalize_alarms(raw_alarms: Any, raw_device: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize helper alarms (dict like {door: true, temp: false} or list) to UI list."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    labels = {
        "door": "Door open alarm",
        "temp": "Temperature alarm",
        "power": "Power failure alarm",
    }
    if isinstance(raw_alarms, dict):
        for key, active in sorted(raw_alarms.items()):
            if active is True:
                code = str(key).strip().lower()
                if code and code not in seen:
                    seen.add(code)
                    out.append({"code": code, "message": labels.get(code, f"{code.replace('_', ' ').title()} alarm")})
    elif isinstance(raw_alarms, list):
        for item in raw_alarms:
            if isinstance(item, dict):
                out.append(dict(item))
                code = str(item.get("code") or "").strip().lower()
                if code:
                    seen.add(code)
            elif isinstance(item, str) and item.strip():
                out.append({"message": item.strip()})
    for flag, code in (("door_alarm", "door"), ("temp_alarm", "temp")):
        if raw_device.get(flag) is True and code not in seen:
            seen.add(code)
            out.append({"code": code, "message": labels[code]})
    return out


def _normalize_zone(raw_z: dict[str, Any], default_scale: str) -> dict[str, Any]:
    zone_id = raw_z.get("zone_id", raw_z.get("zoneId", 0))
    try:
        zid = int(zone_id)
    except (TypeError, ValueError):
        zid = 0
    unit = str(raw_z.get("unit") or raw_z.get("scale") or default_scale).upper()
    if unit not in ("F", "C"):
        unit = default_scale
    position = raw_z.get("position") or raw_z.get("zone_position") or raw_z.get("zonePosition") or ""
    name = raw_z.get("name") or raw_z.get("label") or (str(position).replace("_", " ").title() if position else f"Zone {zid}")
    temp = _safe_float(raw_z.get("temp") if "temp" in raw_z else raw_z.get("value"))
    target = _safe_float(raw_z.get("target"))
    z_min = _safe_float(raw_z.get("min"))
    z_max = _safe_float(raw_z.get("max"))
    out: dict[str, Any] = {
        "zone_id": zid,
        "position": str(position),
        "name": str(name),
        "label": str(name),
        "temp": temp,
        "target": target,
        "min": z_min,
        "max": z_max,
        "unit": unit,
    }
    for key in (
        "zone_key",
        "kind",
        "supercool",
        "superfrost",
        "icemaker",
        "has_max_ice",
        "hydrobreeze",
        "biofreshplus",
        "biofreshplus_modes",
        "supported_modes",
        "autodoor",
        "temp_alarm",
        "drift",
    ):
        if key in raw_z:
            out[key] = raw_z[key]
    return out


def _merge_helper_overview(
    helper_data: dict[str, Any] | None,
    devices_meta: dict[str, dict[str, Any]],
    adapter: Any,
    default_units: str,
) -> tuple[str, list[dict[str, Any]]]:
    units = str((helper_data or {}).get("units") or default_units).upper()
    if units not in ("F", "C"):
        units = "F"

    devices: dict[str, dict[str, Any]] = {}
    for d_id, meta in devices_meta.items():
        devices[d_id] = _fallback_device_from_items(adapter, meta)

    if isinstance(helper_data, dict):
        raw_devices_field = helper_data.get("devices")
        raw_list: list[dict[str, Any]] = []
        if isinstance(raw_devices_field, dict):
            for d_key, d_val in raw_devices_field.items():
                if isinstance(d_val, dict):
                    raw_list.append({"id": d_val.get("id") or d_key, **d_val})
        elif isinstance(raw_devices_field, list):
            raw_list = [d for d in raw_devices_field if isinstance(d, dict) and isinstance(d.get("id"), str)]

        for raw_d in raw_list:
            d_id = str(raw_d["id"])
            meta = devices_meta.get(d_id) or {}
            d_scale = str(raw_d.get("scale") or raw_d.get("unit") or meta.get("scale") or units).upper()
            if d_scale not in ("F", "C"):
                d_scale = units
            raw_online = raw_d.get("online")
            d_error = raw_d.get("error")
            initializing = d_error == "initializing" or (
                raw_online is None and raw_d.get("ok") is True and not raw_d.get("zones")
            )
            uncommissioned = d_error == "not_commissioned"
            unavailable = (
                raw_online is None
                and isinstance(d_error, str)
                and bool(d_error)
                and not initializing
                and not uncommissioned
            )
            online = False if uncommissioned else (
                True if (initializing or raw_online is None and not unavailable) else bool(raw_online)
            )
            stale = False if initializing else bool(raw_d.get("stale", False))
            has_error = bool(raw_d.get("has_error", False))
            status = raw_d.get("status") or (
                "initializing" if initializing
                else "uncommissioned" if uncommissioned
                else "unavailable" if unavailable
                else "error" if has_error
                else "stale" if stale
                else "ok" if online
                else "offline"
            )
            writes_enabled = (
                bool(raw_d["writes_enabled"])
                if "writes_enabled" in raw_d
                else bool(meta.get("control", True))
            )
            zones_in = raw_d.get("zones") or ()
            zones = [_normalize_zone(z, d_scale) for z in zones_in if isinstance(z, dict)]
            raw_toggles = raw_d.get("toggles")
            toggles = dict(raw_toggles) if isinstance(raw_toggles, dict) else {}
            raw_modes = raw_d.get("modes")
            modes = dict(raw_modes) if isinstance(raw_modes, dict) else {}
            raw_lights = raw_d.get("lights")
            lights = [dict(x) for x in raw_lights if isinstance(x, dict)] if isinstance(raw_lights, list) else []
            alarms = _normalize_alarms(raw_d.get("alarms"), raw_d)
            raw_caps = raw_d.get("capabilities")
            caps = [str(c) for c in raw_caps if isinstance(c, str)] if isinstance(raw_caps, list) else []
            retry_after_s = raw_d.get("retry_after_s") if "retry_after_s" in raw_d else raw_d.get("retry_after")

            devices[d_id] = {
                "id": d_id,
                "label": str(raw_d.get("label") or meta.get("label") or raw_d.get("device_name") or raw_d.get("nickname") or d_id),
                "room": str(raw_d.get("room") or meta.get("room") or "kitchen"),
                "room_label": str(raw_d.get("room_label") or meta.get("room_label") or meta.get("room") or "Kitchen"),
                "kind": str(raw_d.get("kind") or meta.get("kind") or "refrigerator"),
                "model": str(raw_d.get("model") or meta.get("model") or raw_d.get("device_type") or ""),
                "provider": str(raw_d.get("provider") or meta.get("provider") or "liebherr_cloud"),
                "scale": d_scale,
                "online": online,
                "stale": stale,
                "has_error": has_error or bool(alarms),
                "status": str(status),
                "helper_error": d_error if isinstance(d_error, str) and d_error else None,
                "write_state": str(raw_d.get("write_state") or raw_d.get("last_write_state") or "idle"),
                "writes_enabled": writes_enabled,
                "received_at": raw_d.get("received_at"),
                "time_basis": str(raw_d.get("time_basis") or "cloud_receipt"),
                "device_name": raw_d.get("device_name") or raw_d.get("nickname") or meta.get("nickname"),
                "device_type": raw_d.get("device_type"),
                "rate_limited": bool(raw_d.get("rate_limited")) or d_error == "rate_limited",
                "retry_after_s": retry_after_s,
                "zones": zones,
                "toggles": toggles,
                **({"modes": modes} if modes else {}),
                "lights": lights,
                "alarms": alarms,
                "capabilities": caps,
            }

    return units, list(devices.values())


def _liebherr_provider_status(adapter: Any, expected_devices: list[str]) -> dict[str, Any]:
    auth_info = _helper_get(_helper_port(adapter.contract), "/liebherr/auth")
    if auth_info is None:
        return {
            "helper_reachable": False,
            "configured": None,
            "key_hint": None,
            "auth_circuit_open": False,
            "last_error": "helper_unreachable",
            "devices_commissioned": [],
            "uncommissioned_devices": list(expected_devices),
            "needs_auth": False,
            "needs_sync": False,
        }
    commissioned = [
        str(d) for d in (auth_info.get("devices_commissioned") or ()) if isinstance(d, str)
    ]
    uncommissioned = [d for d in expected_devices if d not in commissioned]
    configured = bool(auth_info.get("configured"))
    circuit_open = bool(auth_info.get("auth_circuit_open"))
    return {
        "helper_reachable": True,
        "configured": configured,
        "key_hint": auth_info.get("key_hint"),
        "auth_circuit_open": circuit_open,
        "last_error": auth_info.get("last_error"),
        "devices_commissioned": commissioned,
        "uncommissioned_devices": uncommissioned,
        "needs_auth": (not configured) or circuit_open,
        "needs_sync": configured and bool(uncommissioned),
    }


def _liebherr_sync_specs(
    adapter: Any,
    *,
    read_only: bool = False,
    device_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Build non-secret Liebherr device sync specs from the compiled house contract."""
    devices_meta, _ = _contract_meta(adapter)
    specs: list[dict[str, Any]] = []
    for d_id in sorted(devices_meta):
        meta = devices_meta[d_id]
        if meta.get("provider") != "liebherr_cloud":
            continue
        spec: dict[str, Any] = {
            "device_id": d_id,
            "label": meta.get("label") or d_id,
            "nickname": meta.get("nickname") or meta.get("label") or d_id,
            "kind": meta.get("kind") or "refrigerator",
            "model": meta.get("model") or "",
            "room": meta.get("room") or "kitchen",
            "scale": meta.get("scale") or "F",
            "poll_interval_s": int(meta.get("poll_interval_s") or 90),
            "writes_enabled": (not read_only) and bool(meta.get("control", False)),
        }
        if device_map and d_id in device_map:
            spec["cloud_device_id"] = device_map[d_id]
        specs.append(spec)
    return specs


def build_overview(adapter: Any, user: Any = None) -> dict[str, Any]:
    """Assemble the complete /api/v1/appliances payload."""
    devices_meta, default_units = _contract_meta(adapter)
    helper_data = _helper_get(_helper_port(adapter.contract), "/liebherr/overview")
    units, devices_list = _merge_helper_overview(helper_data, devices_meta, adapter, default_units)
    result: dict[str, Any] = {
        "version": 1,
        "units": units,
        "devices": devices_list,
    }
    if isinstance(helper_data, dict) and "auth_circuit_open" in helper_data:
        result["auth_circuit_open"] = bool(helper_data.get("auth_circuit_open"))
    if user is not None:
        perms = permissions(user)
        result["permissions"] = {
            "can_read": "appliance.read" in perms,
            "can_control": "appliance.control" in perms,
            "can_manage": "appliance.manage" in perms,
        }
        if "appliance.manage" in perms:
            expected = sorted(
                d_id for d_id, d in devices_meta.items() if d.get("provider") == "liebherr_cloud"
            )
            if expected or (isinstance(helper_data, dict) and helper_data.get("provider") == "liebherr_cloud"):
                result["providers"] = {
                    "liebherr_cloud": _liebherr_provider_status(adapter, expected),
                }
    return result


def _find_zone(device: dict[str, Any], zone_id: int) -> dict[str, Any] | None:
    for z in device.get("zones") or ():
        if isinstance(z, dict) and z.get("zone_id") == zone_id:
            return z
    return None


def _validate_command(device: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a Liebherr appliance command payload."""
    control = data.get("control")
    if not isinstance(control, str):
        raise Problem("invalid_command")
    control = control.strip().lower()
    if control not in _VALID_CONTROLS:
        raise Problem("invalid_command")

    if control == "temperature":
        if set(data) - {"control", "zone_id", "target", "unit"}:
            raise Problem("invalid_command")
        zone_id = data.get("zone_id")
        target = data.get("target")
        if isinstance(zone_id, bool) or not isinstance(zone_id, int) or not 0 <= zone_id <= 16:
            raise Problem("invalid_command")
        if isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target):
            raise Problem("invalid_command")
        zone = _find_zone(device, zone_id)
        unit = str(data.get("unit") or (zone or {}).get("unit") or device.get("scale") or "F").upper()
        if unit not in ("F", "C"):
            raise Problem("invalid_command")
        abs_min, abs_max = _ABS_TEMP_BOUNDS[unit]
        val = round(float(target), 1)
        if not (abs_min <= val <= abs_max):
            raise Problem("appliance_limit_clamped", 400, detail={"field": "target", "min": abs_min, "max": abs_max})
        if zone is not None:
            z_min, z_max = zone.get("min"), zone.get("max")
            if (isinstance(z_min, (int, float)) and val < float(z_min)) or (
                isinstance(z_max, (int, float)) and val > float(z_max)
            ):
                raise Problem("appliance_limit_clamped", 400, detail={"field": "target", "min": z_min, "max": z_max})
        return {"control": "temperature", "zone_id": zone_id, "target": val, "unit": unit}

    if control in _TOGGLE_CONTROLS:
        allowed = {"control", "value", "zone_id"} if control in _ZONE_TOGGLE_CONTROLS else {"control", "value"}
        if set(data) - allowed:
            raise Problem("invalid_command")
        val_b = data.get("value")
        if not isinstance(val_b, bool):
            raise Problem("invalid_command")
        out: dict[str, Any] = {"control": control, "value": val_b}
        if control in _ZONE_TOGGLE_CONTROLS and "zone_id" in data and data["zone_id"] is not None:
            zid = data["zone_id"]
            if isinstance(zid, bool) or not isinstance(zid, int) or not 0 <= zid <= 16:
                raise Problem("invalid_command")
            out["zone_id"] = zid
        return out

    if control == "icemaker":
        if set(data) - {"control", "zone_id", "mode"}:
            raise Problem("invalid_command")
        mode = data.get("mode")
        if not isinstance(mode, str) or mode.strip().upper() not in _ICEMAKER_MODES:
            raise Problem("invalid_command")
        norm_mode = mode.strip().upper()
        out = {"control": "icemaker", "mode": norm_mode}
        if "zone_id" in data and data["zone_id"] is not None:
            zid = data["zone_id"]
            if isinstance(zid, bool) or not isinstance(zid, int) or not 0 <= zid <= 16:
                raise Problem("invalid_command")
            zone = _find_zone(device, zid)
            if zone is not None and norm_mode == "MAX_ICE" and zone.get("has_max_ice") is False:
                raise Problem("invalid_command")
            out["zone_id"] = zid
        return out

    if control == "hydrobreeze":
        if set(data) - {"control", "zone_id", "mode"}:
            raise Problem("invalid_command")
        mode = data.get("mode")
        if not isinstance(mode, str) or mode.strip().upper() not in _HYDROBREEZE_MODES:
            raise Problem("invalid_command")
        out = {"control": "hydrobreeze", "mode": mode.strip().upper()}
        if "zone_id" in data and data["zone_id"] is not None:
            zid = data["zone_id"]
            if isinstance(zid, bool) or not isinstance(zid, int) or not 0 <= zid <= 16:
                raise Problem("invalid_command")
            out["zone_id"] = zid
        return out

    if control == "biofreshplus":
        if set(data) - {"control", "zone_id", "mode"}:
            raise Problem("invalid_command")
        mode = data.get("mode")
        if not isinstance(mode, str) or not 1 <= len(mode.strip()) <= 40 or not mode.isprintable():
            raise Problem("invalid_command")
        norm_mode = mode.strip()
        out = {"control": "biofreshplus", "mode": norm_mode}
        if "zone_id" in data and data["zone_id"] is not None:
            zid = data["zone_id"]
            if isinstance(zid, bool) or not isinstance(zid, int) or not 0 <= zid <= 16:
                raise Problem("invalid_command")
            zone = _find_zone(device, zid)
            supported = (zone or {}).get("biofreshplus_modes") or (zone or {}).get("supported_modes")
            if isinstance(supported, list) and supported and norm_mode not in supported:
                raise Problem("invalid_command")
            out["zone_id"] = zid
        return out

    if control == "presentationlight":
        if set(data) - {"control", "target", "value"}:
            raise Problem("invalid_command")
        raw_t = data.get("target") if "target" in data else data.get("value")
        if isinstance(raw_t, bool) or not isinstance(raw_t, int) or raw_t < 0:
            raise Problem("invalid_command")
        lights = device.get("lights") or []
        max_level = lights[0].get("max") if lights and isinstance(lights[0], dict) and isinstance(lights[0].get("max"), int) else 100
        if raw_t > max_level:
            raise Problem("appliance_limit_clamped", 400, detail={"field": "target", "min": 0, "max": max_level})
        return {"control": "presentationlight", "target": raw_t}

    # autodoor
    if set(data) - {"control", "zone_id", "action"}:
        raise Problem("invalid_command")
    zid = data.get("zone_id")
    if isinstance(zid, bool) or not isinstance(zid, int) or not 0 <= zid <= 16:
        raise Problem("invalid_command")
    action = str(data.get("action") or "open").strip().lower()
    if action not in _AUTODOOR_ACTIONS:
        raise Problem("invalid_command")
    return {"control": "autodoor", "zone_id": zid, "action": action}


# ---------------------------------------------------------------- views


@api("appliance.read")
def overview(request):
    _query(request, ())
    return JsonResponse(build_overview(get_adapter(), request.identity_user))


@api("appliance.read")
def appliances_history_view(request):
    values = _query(request, ("window",))
    window = values["window"] or appliances_history.DEFAULT_WINDOW
    return JsonResponse(appliances_history.read(get_adapter().contract, window))


def _authorize_events(request):
    try:
        user = principal(request)
        if "appliance.read" not in permissions(user):
            raise Problem("login_required", 401) if getattr(user, "is_guest", False) else Problem("appliance_forbidden", 403)
        adapter = get_adapter()
        return user, adapter
    finally:
        _close_if_idle()


async def events_stream(request):
    """Snapshot-first SSE event stream for the Appliances page (GET /api/v1/events/appliances)."""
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
            appliances_hub.VIEW,
            lambda _joined: 1,
            hub=lambda: appliances_hub.hub_for(adapter),
        )
    except Problem as exc:
        return problem_response(exc)


@api("appliance.control", methods=("POST",))
def appliance_command(request, appliance):
    data = body(request)
    if not data:
        raise Problem("invalid_command")
    adapter = get_adapter()
    user = request.identity_user
    snapshot = build_overview(adapter, user)
    devices_by_id = {d["id"]: d for d in snapshot["devices"]}
    target_device = devices_by_id.get(appliance)
    if target_device is None:
        raise Problem("unknown_appliance", 404)
    if target_device.get("writes_enabled") is False:
        raise Problem("appliance_forbidden", 403)

    payload = _validate_command(target_device, data)
    cmd_origin = trail.origin(request)
    with trail.Command(
        cmd_origin,
        user,
        room=None,
        device=appliance,
        action=f"appliance_{payload['control']}",
        item=f"{appliance}_appliance",
        value=json.dumps(payload, separators=(",", ":"), sort_keys=True),
    ):
        answer = _helper_post(_helper_port(adapter.contract), f"/liebherr/devices/{appliance}/command", payload)

    appliances_hub.notify_changed(adapter)
    state_obj = answer.get("state") if isinstance(answer.get("state"), dict) else (answer if "zones" in answer else None)
    return JsonResponse({
        "accepted": True,
        "appliance": appliance,
        "command": payload,
        **({"state": state_obj} if isinstance(state_obj, dict) else {}),
    })


@api("appliance.control", methods=("POST",))
def appliance_refresh(request, appliance):
    if request.body:
        data = body(request)
        if data:
            raise Problem("invalid_command")
    adapter = get_adapter()
    user = request.identity_user
    snapshot = build_overview(adapter, user)
    devices_by_id = {d["id"]: d for d in snapshot["devices"]}
    if appliance not in devices_by_id:
        raise Problem("unknown_appliance", 404)

    answer = _helper_post(_helper_port(adapter.contract), f"/liebherr/devices/{appliance}/refresh", {})
    appliances_hub.notify_changed(adapter)
    state_obj = answer.get("state") if isinstance(answer.get("state"), dict) else (answer if "zones" in answer else None)
    return JsonResponse({
        "accepted": True,
        "appliance": appliance,
        **({"state": state_obj} if isinstance(state_obj, dict) else {}),
    })


@api("appliance.manage", methods=("GET", "POST"), admin=True)
def liebherr_auth_view(request):
    """Inspect or update Liebherr SmartDevice HomeAPI key (admin-only, never returns secrets)."""
    adapter = get_adapter()
    devices_meta, _ = _contract_meta(adapter)
    expected = sorted(d_id for d_id, d in devices_meta.items() if d.get("provider") == "liebherr_cloud")
    if request.method == "GET":
        _query(request, ())
        return JsonResponse(_liebherr_provider_status(adapter, expected))

    actor = admin_actor(request.identity_user)
    data = body(request)
    if set(data) - {"api_key", "verify"}:
        raise Problem("invalid_command")
    verify = data.get("verify", True)
    if not isinstance(verify, bool):
        raise Problem("invalid_command")
    api_key = data.get("api_key")
    if not isinstance(api_key, str) or not 8 <= len(api_key.strip()) <= 512:
        raise Problem("invalid_command")

    # Never log or echo the API key; forward strictly over loopback to the appliances helper.
    answer = _helper_post(
        _helper_port(adapter.contract),
        "/liebherr/auth",
        {"api_key": api_key.strip(), "verify": verify},
        timeout=20.0,
    )
    audit(actor, "appliances.liebherr_auth", "verified" if answer.get("verified") else "updated", request=request)
    appliances_hub.notify_changed(adapter)
    status_out = _liebherr_provider_status(adapter, expected)
    status_out["verified"] = bool(answer.get("verified"))
    if answer.get("devices_discovered") is not None:
        status_out["devices_discovered"] = answer["devices_discovered"]
    return JsonResponse(status_out)


@api("appliance.manage", methods=("POST",), admin=True)
def liebherr_discover_view(request):
    """Discover Liebherr SmartDevice appliances on the configured HomeAPI account (admin-only)."""
    adapter = get_adapter()
    if request.body:
        data = body(request)
        if data:
            raise Problem("invalid_command")
    answer = _helper_post(_helper_port(adapter.contract), "/liebherr/discover", {}, timeout=20.0)
    return JsonResponse(answer)


@api("appliance.manage", methods=("POST",), admin=True)
def liebherr_sync_view(request):
    """Sync Liebherr appliance contracts from the compiled house inventory (admin-only)."""
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    data = body(request) if request.body else {}
    if set(data) - {"dry_run", "discover", "read_only", "device_map"}:
        raise Problem("invalid_command")
    dry_run = bool(data.get("dry_run", False))
    discover = bool(data.get("discover", False))
    read_only = bool(data.get("read_only", False))
    raw_map = data.get("device_map")
    device_map: dict[str, str] | None = None
    if raw_map is not None:
        if not isinstance(raw_map, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in raw_map.items()
        ):
            raise Problem("invalid_command")
        device_map = {k: v.strip() for k, v in raw_map.items()}

    specs = _liebherr_sync_specs(adapter, read_only=read_only, device_map=device_map)
    if not specs:
        raise Problem("appliance_not_configured", 404)
    answer = _helper_post(
        _helper_port(adapter.contract),
        "/liebherr/sync",
        {"devices": specs, "discover": discover, "dry_run": dry_run},
        timeout=25.0,
    )
    if not dry_run:
        changed = ",".join(answer.get("changed") or ()) or "none"
        audit(actor, "appliances.liebherr_sync", changed, request=request)
        appliances_hub.notify_changed(adapter)
    return JsonResponse(answer)


def _close_if_idle() -> None:
    if not connection.in_atomic_block:
        close_old_connections()
