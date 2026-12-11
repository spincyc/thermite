"""Gateway Power REST API, History, Tuya Provider Admin, and SSE Stream.

Access policy (mirrors Climate and Appliances):
  - power.read    (Guest, Member, Admin): read overview, history, and SSE stream.
  - power.control (Member, Admin):        toggle smart plug switches and force
                                          refresh. LAN Guests receive 401.
  - power.manage  (Admin):                LAN Tuya UDP discovery, commissioning
                                          0600 credentials (never logged or
                                          echoed), and syncing house specs.
"""
from __future__ import annotations

import atexit
import ipaddress
import json
import logging
import math
import re
import threading
from typing import Any

from django.db import close_old_connections, connection
from django.http import JsonResponse
import httpx

import oh_ports

from . import power_history, power_hub, trail
from .auth import api, not_allowed, principal, problem_response
from .runtime import get_adapter
from .security import permissions
from .services import Problem, admin_actor, audit
from .views import body

LOG = logging.getLogger(__name__)

HELPER_TIMEOUT_SECONDS = 8.0
HELPER_MAX_BYTES = 2 * 1024 * 1024

_DEVICE_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_TUYA_VERSIONS = frozenset({"3.1", "3.3", "3.4", "3.5"})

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
    power = contract.power
    if power and isinstance(power.get("port"), int):
        return int(power["port"])
    return int(oh_ports.POWER_PORT)


def _helper_get(port: int, path: str) -> dict[str, Any] | None:
    """GET JSON from localhost power helper; returns None if unreachable or non-200."""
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
    """POST JSON command to localhost power helper; raises Problem on failure."""
    client = _http_client()
    try:
        kwargs: dict[str, Any] = {"json": payload}
        if timeout is not None:
            kwargs["timeout"] = timeout
        response = client.post(f"http://127.0.0.1:{port}{path}", **kwargs)
    except httpx.HTTPError:
        raise Problem("power_unavailable", 502) from None
    if response.status_code in (200, 202, 204):
        if response.status_code == 204 or not response.content:
            return {"ok": True}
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
        if path == "/power/commission":
            raise Problem("tuya_commission_failed", 400)
        raise Problem("invalid_command", 400)
    if response.status_code == 401:
        raise Problem("tuya_auth_failed", 422)
    if response.status_code == 403:
        raise Problem("power_forbidden", 403)
    if response.status_code == 404:
        raise Problem("unknown_power_device", 404)
    if response.status_code == 409:
        if err_code == "not_commissioned":
            raise Problem("tuya_commission_failed", 409)
        raise Problem("power_unavailable", 409)
    if response.status_code == 504:
        raise Problem("power_unavailable", 504)
    raise Problem("power_unavailable", 502)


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
    return round(val, 3) if math.isfinite(val) else None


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


def _contract_meta(adapter: Any) -> dict[str, dict[str, Any]]:
    """Static power device metadata from contract.power or contract.house."""
    contract = adapter.contract
    power = contract.power
    if power:
        return {k: dict(v) for k, v in (power.get("devices") or {}).items()}

    house_data = contract._plain_house if hasattr(contract, "_plain_house") else {}
    rooms = house_data.get("rooms") or {}
    raw_devices = house_data.get("devices") or []
    devices: dict[str, dict[str, Any]] = {}
    for dev in raw_devices:
        if not isinstance(dev, dict) or not isinstance(dev.get("id"), str):
            continue
        controls = dev.get("controls") or {}
        all_ctrl = {*(controls.get("observe") or ()), *(controls.get("control") or ())}
        if "tuya_local" not in all_ctrl:
            continue
        dev_id = dev["id"]
        room_id = dev.get("room") or "house"
        room_label = str((rooms.get(room_id) or {}).get("label") or room_id)
        cfg = (dev.get("config") or {}).get("tuya_local") or {}
        entry: dict[str, Any] = {
            "id": dev_id,
            "room": room_id,
            "room_label": room_label,
            "label": str(dev.get("name") or room_label or dev_id),
            "kind": str(dev.get("kind") or "smart_plug"),
            "model": str(dev.get("model") or ""),
            "provider": "tuya_local",
            "version": str(cfg.get("version") or "3.5"),
            "poll_interval_s": int(cfg["poll_interval_s"]) if isinstance(cfg.get("poll_interval_s"), int) else 30,
            "control": "tuya_local" in (controls.get("control") or ()),
            "items": {
                "switch": f"{dev_id}_power",
                "connected": f"{dev_id}_connected",
                "stale": f"{dev_id}_stale",
                "has_error": f"{dev_id}_has_error",
                "status": f"{dev_id}_power_status",
                "write_state": f"{dev_id}_write_state",
                "power_watts": f"{dev_id}_power_watts",
                "current_amps": f"{dev_id}_current_amps",
                "voltage_volts": f"{dev_id}_voltage_volts",
                "energy_kwh": f"{dev_id}_energy_kwh",
            },
        }
        if dev.get("ip"):
            entry["ip"] = str(dev["ip"])
        if cfg.get("product_key"):
            entry["product_key"] = str(cfg["product_key"])
        for opt in (
            "switch_dp", "current_dp", "power_dp", "voltage_dp", "energy_dp",
            "current_scale", "power_scale", "voltage_scale", "energy_scale",
            "expected_min_watts", "expected_max_watts",
        ):
            if opt in cfg and cfg[opt] is not None:
                entry[opt] = cfg[opt]
        devices[dev_id] = entry
    return devices


def _fallback_device_from_items(adapter: Any, meta: dict[str, Any]) -> dict[str, Any]:
    items = meta.get("items") or {}
    online = _safe_bool(_read_item(adapter, items.get("connected")))
    stale = _safe_bool(_read_item(adapter, items.get("stale"))) or False
    has_error = _safe_bool(_read_item(adapter, items.get("has_error"))) or False
    write_state = _read_item(adapter, items.get("write_state")) or "idle"
    status = _read_item(adapter, items.get("status")) or ("ok" if online is True else "unavailable")
    switch_on = _safe_bool(_read_item(adapter, items.get("switch")))
    power_watts = _safe_float(_read_item(adapter, items.get("power_watts")))
    current_amps = _safe_float(_read_item(adapter, items.get("current_amps")))
    voltage_volts = _safe_float(_read_item(adapter, items.get("voltage_volts")))
    energy_kwh = _safe_float(_read_item(adapter, items.get("energy_kwh")))
    metered = any(v is not None for v in (power_watts, current_amps, voltage_volts, energy_kwh))
    return {
        "id": meta["id"],
        "label": str(meta.get("label") or meta["id"]),
        "room": str(meta.get("room") or "house"),
        "room_label": str(meta.get("room_label") or meta.get("room") or "House"),
        "kind": str(meta.get("kind") or "smart_plug"),
        "model": str(meta.get("model") or ""),
        "provider": str(meta.get("provider") or "tuya_local"),
        "version": str(meta.get("version") or "3.5"),
        "ip": meta.get("ip"),
        "product_key": meta.get("product_key"),
        "gw_id_hint": "",
        "key_configured": False,
        "commissioned": False,
        "online": bool(online) if online is not None else False,
        "stale": stale,
        "has_error": has_error,
        "status": "unavailable" if online is None and switch_on is None else status,
        "error": "helper_unreachable" if online is None and switch_on is None else None,
        "load_warning": None,
        "expected_min_watts": meta.get("expected_min_watts"),
        "expected_max_watts": meta.get("expected_max_watts"),
        "write_state": write_state,
        "writes_enabled": bool(meta.get("control", False)),
        "received_at": None,
        "last_attempt_at": None,
        "last_write_at": None,
        "time_basis": "local_lan_poll",
        "switch_on": switch_on,
        "power_watts": power_watts,
        "current_amps": current_amps,
        "voltage_volts": voltage_volts,
        "energy_kwh": energy_kwh,
        "metered": metered,
    }


def _merge_helper_overview(
    helper_data: dict[str, Any] | None,
    devices_meta: dict[str, dict[str, Any]],
    adapter: Any,
) -> list[dict[str, Any]]:
    devices: dict[str, dict[str, Any]] = {
        d_id: _fallback_device_from_items(adapter, meta)
        for d_id, meta in devices_meta.items()
    }
    if isinstance(helper_data, dict):
        raw_list = helper_data.get("devices")
        if isinstance(raw_list, list):
            for raw in raw_list:
                if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
                    continue
                d_id = str(raw["id"])
                meta = devices_meta.get(d_id) or {}
                writes_enabled = (
                    bool(raw["control"])
                    if "control" in raw
                    else bool(meta.get("control", True))
                )
                devices[d_id] = {
                    "id": d_id,
                    "label": str(raw.get("label") or meta.get("label") or d_id),
                    "room": str(raw.get("room") or meta.get("room") or "house"),
                    "room_label": str(raw.get("room_label") or meta.get("room_label") or meta.get("room") or "House"),
                    "kind": str(raw.get("kind") or meta.get("kind") or "smart_plug"),
                    "model": str(meta.get("model") or ""),
                    "provider": str(raw.get("provider") or meta.get("provider") or "tuya_local"),
                    "version": str(raw.get("version") or meta.get("version") or "3.5"),
                    "ip": raw.get("ip") or meta.get("ip"),
                    "product_key": raw.get("product_key") or meta.get("product_key"),
                    "gw_id_hint": str(raw.get("gw_id_hint") or ""),
                    "key_configured": bool(raw.get("key_configured", False)),
                    "commissioned": bool(raw.get("commissioned", False)),
                    "online": bool(raw.get("online", False)),
                    "stale": bool(raw.get("stale", False)),
                    "has_error": bool(raw.get("has_error", False)),
                    "status": str(raw.get("status") or "unavailable"),
                    "error": raw.get("error") if isinstance(raw.get("error"), str) else None,
                    "load_warning": raw.get("load_warning") if isinstance(raw.get("load_warning"), str) else None,
                    "expected_min_watts": raw.get("expected_min_watts") if "expected_min_watts" in raw else meta.get("expected_min_watts"),
                    "expected_max_watts": raw.get("expected_max_watts") if "expected_max_watts" in raw else meta.get("expected_max_watts"),
                    "write_state": str(raw.get("write_state") or "idle"),
                    "writes_enabled": writes_enabled,
                    "received_at": raw.get("received_at"),
                    "last_attempt_at": raw.get("last_attempt_at"),
                    "last_write_at": raw.get("last_write_at"),
                    "time_basis": str(raw.get("time_basis") or "local_lan_poll"),
                    "switch_on": raw.get("switch_on") if isinstance(raw.get("switch_on"), bool) else None,
                    "power_watts": _safe_float(raw.get("power_watts")),
                    "current_amps": _safe_float(raw.get("current_amps")),
                    "voltage_volts": _safe_float(raw.get("voltage_volts")),
                    "energy_kwh": _safe_float(raw.get("energy_kwh")),
                    "metered": bool(raw.get("metered", False)),
                }
    return [devices[k] for k in sorted(devices)]


def _tuya_provider_status(helper_data: dict[str, Any] | None, devices_list: list[dict[str, Any]]) -> dict[str, Any]:
    if helper_data is None:
        return {
            "helper_reachable": False,
            "devices_commissioned": [],
            "uncommissioned_devices": [d["id"] for d in devices_list],
            "needs_commission": False,
        }
    commissioned = [d["id"] for d in devices_list if d.get("commissioned")]
    uncommissioned = [d["id"] for d in devices_list if not d.get("commissioned")]
    return {
        "helper_reachable": True,
        "devices_commissioned": commissioned,
        "uncommissioned_devices": uncommissioned,
        "needs_commission": bool(uncommissioned),
    }


def _tuya_sync_specs(adapter: Any, *, read_only: bool = False) -> list[dict[str, Any]]:
    devices_meta = _contract_meta(adapter)
    specs: list[dict[str, Any]] = []
    for d_id in sorted(devices_meta):
        meta = devices_meta[d_id]
        if meta.get("provider") != "tuya_local":
            continue
        spec: dict[str, Any] = {
            "device_id": d_id,
            "provider": "tuya_local",
            "label": meta.get("label") or d_id,
            "room": meta.get("room") or "house",
            "room_label": meta.get("room_label") or meta.get("room") or "House",
            "kind": meta.get("kind") or "smart_plug",
            "version": meta.get("version") or "3.5",
            "poll_interval_s": int(meta.get("poll_interval_s") or 30),
            "control": (not read_only) and bool(meta.get("control", False)),
        }
        if meta.get("ip"):
            spec["ip"] = meta["ip"]
        if meta.get("product_key"):
            spec["product_key"] = meta["product_key"]
        for opt in (
            "switch_dp", "current_dp", "power_dp", "voltage_dp", "energy_dp",
            "current_scale", "power_scale", "voltage_scale", "energy_scale",
            "expected_min_watts", "expected_max_watts",
        ):
            if opt in meta and meta[opt] is not None:
                spec[opt] = meta[opt]
        specs.append(spec)
    return specs


def build_overview(adapter: Any, user: Any = None) -> dict[str, Any]:
    """Assemble the complete /api/v1/power payload."""
    devices_meta = _contract_meta(adapter)
    helper_data = _helper_get(_helper_port(adapter.contract), "/power/overview")
    devices_list = _merge_helper_overview(helper_data, devices_meta, adapter)
    result: dict[str, Any] = {
        "version": 1,
        "devices": devices_list,
    }
    if user is not None:
        perms = permissions(user)
        result["permissions"] = {
            "can_read": "power.read" in perms,
            "can_control": "power.control" in perms,
            "can_manage": "power.manage" in perms,
        }
        if "power.manage" in perms:
            result["providers"] = {
                "tuya_local": _tuya_provider_status(helper_data, devices_list),
            }
    return result


def _validate_command(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a smart plug switch command payload."""
    if set(data) - {"state", "action", "value"}:
        raise Problem("invalid_command")
    if "state" in data:
        raw = data["state"]
        if not isinstance(raw, str) or raw.strip().upper() not in ("ON", "OFF"):
            raise Problem("invalid_command")
        return {"state": raw.strip().upper()}
    action = str(data.get("action") or "switch").strip().lower()
    if action not in ("switch", "power"):
        raise Problem("invalid_command")
    val = data.get("value")
    if isinstance(val, bool):
        return {"state": "ON" if val else "OFF"}
    if isinstance(val, str) and val.strip().upper() in ("ON", "OFF"):
        return {"state": val.strip().upper()}
    raise Problem("invalid_command")


# ---------------------------------------------------------------- views


@api("power.read")
def overview(request):
    _query(request, ())
    return JsonResponse(build_overview(get_adapter(), request.identity_user))


@api("power.read")
def power_history_view(request):
    values = _query(request, ("window",))
    window = values["window"] or power_history.DEFAULT_WINDOW
    return JsonResponse(power_history.read(get_adapter().contract, window))


def _authorize_events(request):
    try:
        user = principal(request)
        if "power.read" not in permissions(user):
            raise Problem("login_required", 401) if getattr(user, "is_guest", False) else Problem("power_forbidden", 403)
        adapter = get_adapter()
        return user, adapter
    finally:
        _close_if_idle()


async def events_stream(request):
    """Snapshot-first SSE event stream for the Power page (GET /api/v1/events/power)."""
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
            power_hub.VIEW,
            lambda _joined: 1,
            hub=lambda: power_hub.hub_for(adapter),
        )
    except Problem as exc:
        return problem_response(exc)


@api("power.control", methods=("POST",))
def device_command(request, device):
    data = body(request)
    if not data:
        raise Problem("invalid_command")
    adapter = get_adapter()
    user = request.identity_user
    snapshot = build_overview(adapter, user)
    devices_by_id = {d["id"]: d for d in snapshot["devices"]}
    target = devices_by_id.get(device)
    if target is None:
        raise Problem("unknown_power_device", 404)
    if target.get("writes_enabled") is False:
        raise Problem("power_forbidden", 403)

    payload = _validate_command(data)
    cmd_origin = trail.origin(request)
    with trail.Command(
        cmd_origin,
        user,
        room=None,
        device=device,
        action="power_switch",
        item=f"{device}_power",
        value=payload["state"],
    ):
        answer = _helper_post(_helper_port(adapter.contract), f"/power/devices/{device}/command", payload)

    power_hub.notify_changed(adapter)
    return JsonResponse({
        "accepted": True,
        "device": device,
        "command": payload,
        "write_state": answer.get("write_state", "confirmed"),
        **({"state": answer["device"]} if isinstance(answer.get("device"), dict) else {}),
    })


@api("power.control", methods=("POST",))
def device_refresh(request, device):
    if request.body:
        data = body(request)
        if data:
            raise Problem("invalid_command")
    adapter = get_adapter()
    user = request.identity_user
    snapshot = build_overview(adapter, user)
    devices_by_id = {d["id"]: d for d in snapshot["devices"]}
    if device not in devices_by_id:
        raise Problem("unknown_power_device", 404)

    answer = _helper_post(_helper_port(adapter.contract), f"/power/devices/{device}/refresh", {})
    power_hub.notify_changed(adapter)
    return JsonResponse({
        "accepted": True,
        "device": device,
        "throttled": bool(answer.get("throttled", False)),
        **({"state": answer["device"]} if isinstance(answer.get("device"), dict) else {}),
    })


@api("power.manage", methods=("POST",), admin=True)
def tuya_discover_view(request):
    """Read-only LAN UDP discovery for Tuya smart plugs (admin-only)."""
    adapter = get_adapter()
    data = body(request) if request.body else {}
    if set(data) - {"timeout", "ip", "include_ids"}:
        raise Problem("invalid_command")
    req: dict[str, Any] = {}
    if "timeout" in data:
        timeout = _safe_float(data["timeout"])
        if timeout is None or not 1.0 <= timeout <= 15.0:
            raise Problem("invalid_command")
        req["timeout"] = timeout
    if "ip" in data and data["ip"] is not None:
        raw_ip = str(data["ip"]).strip()
        if raw_ip:
            try:
                ipaddress.IPv4Address(raw_ip)
            except ValueError:
                raise Problem("invalid_command") from None
            req["ip"] = raw_ip
    if "include_ids" in data:
        if not isinstance(data["include_ids"], bool):
            raise Problem("invalid_command")
        req["include_ids"] = data["include_ids"]
    answer = _helper_post(_helper_port(adapter.contract), "/power/discover", req, timeout=20.0)
    return JsonResponse(answer)


@api("power.manage", methods=("POST",), admin=True)
def tuya_commission_view(request):
    """Commission a Tuya local smart plug into private 0600 custody (admin-only, never logs/echoes secrets)."""
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    data = body(request)
    allowed = {"device_id", "ip", "gw_id", "local_key", "version", "verify"}
    if set(data) - allowed:
        raise Problem("invalid_command")
    device_id = str(data.get("device_id") or "").strip()
    if not _DEVICE_ID.fullmatch(device_id):
        raise Problem("invalid_command")
    devices_meta = _contract_meta(adapter)
    meta = devices_meta.get(device_id)
    ip = str(data.get("ip") or (meta.get("ip") if meta else "") or "").strip()
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        raise Problem("invalid_command") from None
    gw_id = str(data.get("gw_id") or "").strip()
    local_key = str(data.get("local_key") or "").strip()
    if not gw_id or len(gw_id) > 64 or len(local_key.encode("utf-8")) != 16:
        raise Problem("tuya_commission_failed", 400)
    version = str(data.get("version") or (meta.get("version") if meta else "3.5") or "3.5").strip()
    if version not in _TUYA_VERSIONS:
        raise Problem("invalid_command")
    verify = data.get("verify", True)
    if not isinstance(verify, bool):
        raise Problem("invalid_command")

    forward: dict[str, Any] = {
        "device_id": device_id,
        "ip": ip,
        "gw_id": gw_id,
        "local_key": local_key,
        "version": version,
        "verify": verify,
    }
    if meta:
        for key in (
            "label", "room", "room_label", "kind", "control", "poll_interval_s", "product_key",
            "switch_dp", "current_dp", "power_dp", "voltage_dp", "energy_dp",
            "current_scale", "power_scale", "voltage_scale", "energy_scale",
            "expected_min_watts", "expected_max_watts",
        ):
            if key in meta and meta[key] is not None:
                forward[key] = meta[key]

    # Never log or echo local_key or gw_id; forward strictly over loopback.
    answer = _helper_post(_helper_port(adapter.contract), "/power/commission", forward, timeout=15.0)
    audit(actor, "power.tuya_commission", f"{device_id}:{'verified' if answer.get('verified') else 'saved'}", request=request)
    power_hub.notify_changed(adapter)
    return JsonResponse({
        "ok": True,
        "verified": bool(answer.get("verified")),
        "device": answer.get("device"),
    })


@api("power.manage", methods=("POST",), admin=True)
def tuya_sync_view(request):
    """Sync non-secret house power specs into 0600 contracts while preserving keys (admin-only)."""
    adapter = get_adapter()
    actor = admin_actor(request.identity_user)
    data = body(request) if request.body else {}
    if set(data) - {"read_only", "poll"}:
        raise Problem("invalid_command")
    read_only = bool(data.get("read_only", False))
    poll = bool(data.get("poll", True))
    specs = _tuya_sync_specs(adapter, read_only=read_only)
    if not specs:
        raise Problem("power_not_configured", 404)
    answer = _helper_post(
        _helper_port(adapter.contract),
        "/power/sync",
        {"devices": specs, "poll": poll},
        timeout=20.0,
    )
    synced = ",".join(answer.get("synced") or ()) or "none"
    audit(actor, "power.tuya_sync", synced, request=request)
    power_hub.notify_changed(adapter)
    return JsonResponse(answer)


def _close_if_idle() -> None:
    if not connection.in_atomic_block:
        close_old_connections()
