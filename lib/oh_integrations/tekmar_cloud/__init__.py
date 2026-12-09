"""Tekmar / Watts OnSite cloud thermostats and hydronic gateways through the
localhost climate helper (bin/thermite climate, lib/oh_climate/).

Cloud credentials, session tokens, and private commissioning contracts stay
strictly inside private 0600 helper state, never in devices.yaml or conf/.
One generated rule per gateway (conf/automation/js/tekmar_cloud_<gw>.js)
polls GET http://127.0.0.1:13629/tekmar/buildings/<building> once every 60 s and
updates both gateway plant Items and all child thermostat Items atomically.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from oh_conf import Addon, House, YamlFile, constant, options_text, uses
from oh_ports import CLIMATE_PORT
from oh_shape import NUMBER, TEXT, Key, unknown
import oh_units

from .. import _commands, _io, _script

NAME = "tekmar_cloud"
PHASE = "observe"
CONTROL = True
NEEDS_IP = False
FILE = "yaml/climate.yaml"
HELPER_SERVICE = oh_units.CLIMATE
HEADER = (
    "Tekmar / Watts OnSite hydronic gateways and thermostats through the",
    "localhost climate helper (bin/thermite climate), which holds cloud",
    "credentials and private commissioning contracts in 0600 service state:",
    "one rule per gateway (conf/automation/js/tekmar_cloud_<gateway>.js) polls",
    "building plant and child thermostat state every 60 s and sends commands",
    "for devices listed under controls.control. Items are autoupdate off.",
)
ADDONS = (Addon("automation", "jsscripting", "the tekmar cloud climate rule (tekmar_cloud.js)"),)
ASSETS: dict[str, str] = {}
PROBED = False
READS = True
ROUTE_OPTIONAL = True
MONITORED = True
POLL_S = 60
READ_BACK = 0
HELPER = f"http://127.0.0.1:{CLIMATE_PORT}"
RULE = "automation/js/tekmar_cloud.js"
SOURCE = Path(__file__).resolve().parent / "tekmar_cloud.js"

MODES = ("Off", "Heat", "Cool", "Auto", "Vent")
DEMANDS = ("Off", "Heating", "Cooling")
SCENES = ("Normal", "Away", "Perm UnOcc", "Temp Occ")

_SUPPORTED_KINDS = frozenset({"climate_gateway", "thermostat"})
_SCALES = ("F", "C")
_EMITTERS = ("heavy_slab", "light_radiant", "baseboard", "fan_coil", "forced_air")
_FLOORINGS = ("hardwood", "tile", "carpet", "none")
_SCHEDULE_OWNERS = ("observe_only", "native", "thermite")
_DEFAULT_STEP = 1
_VALID_STEPS = (0.5, 1)
_FLOOR_BOUNDS_F = (50.0, 110.0)
_FLOOR_BOUNDS_C = (10.0, 45.0)
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,31}$")
_BUILDING_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_MODE_OPTIONS = options_text([(mode, mode) for mode in MODES])
_DEMAND_OPTIONS = options_text([(demand, demand) for demand in DEMANDS])
_SCENE_OPTIONS = options_text([(scene, scene) for scene in SCENES])
_WRITE_STATE_OPTIONS = (
    "idle=Idle,acknowledged=Acknowledged,confirmed=Confirmed,"
    "different=Different,indeterminate=Indeterminate"
)
_STATUS_OPTIONS = (
    "ok=OK,uncommissioned=Uncommissioned,offline=Offline,"
    "stale=Stale,error=Fault,unavailable=Unavailable"
)

DEVICE_KEYS = {
    "address": Key(TEXT, "tekmarNet bus address of a thermostat (e.g. 'b01')"),
    "scale": Key(TEXT, "display temperature unit for UI and safety bounds", choices=_SCALES),
    "step": Key(NUMBER, "setpoint step size in display degrees for UI +/- buttons (0.5 or 1; default 1)"),
    "emitter": Key(TEXT, "hydronic or HVAC emitter thermal class", choices=_EMITTERS),
    "flooring": Key(TEXT, "finished floor surface over a radiant emitter", choices=_FLOORINGS),
    "schedule_owner": Key(TEXT, "which system owns setpoint schedules", choices=_SCHEDULE_OWNERS),
    "hard_min": Key(NUMBER, "freeze protection floor setpoint clamp in display degrees"),
    "hard_max": Key(NUMBER, "upper setpoint clamp in display degrees"),
    "hard_floor_max": Key(NUMBER, "maximum floor surface temperature clamp in display degrees (e.g. 80 for hardwood)"),
    "building": Key(TEXT, "optional building key override; normally derived from the room's Building ancestor or gateway id"),
}


def _config(device: Mapping[str, Any]) -> dict[str, Any]:
    section = device.get("config")
    cfg = section.get(NAME) if isinstance(section, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def _is_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(cast(float, value))


def _valid_step(value: object) -> bool:
    return _is_number(value) and value in _VALID_STEPS


def _building_for_room(room_id: object, rooms: Mapping[str, Any]) -> str | None:
    current = room_id if isinstance(room_id, str) else None
    visited: set[str] = set()
    while current and current not in visited:
        visited.add(current)
        entry = rooms.get(current)
        if not isinstance(entry, Mapping):
            break
        if entry.get("tag") == "Building":
            return current
        parent = entry.get("in")
        current = parent if isinstance(parent, str) else None
    return None


def _building_key(device: Mapping[str, Any], rooms: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]]) -> str:
    cfg = _config(device)
    override = cfg.get("building")
    if isinstance(override, str) and override:
        return override
    from_room = _building_for_room(device.get("room"), rooms)
    if from_room:
        return from_room
    if device.get("kind") == "thermostat":
        via = device.get("via")
        if isinstance(via, str) and via in by_id:
            gw = by_id[via]
            gw_override = _config(gw).get("building")
            if isinstance(gw_override, str) and gw_override:
                return gw_override
            gw_room = _building_for_room(gw.get("room"), rooms)
            if gw_room:
                return gw_room
            return via
    return str(device["id"])


def validate(device: dict) -> list[str]:
    problems: list[str] = []
    ident = device.get("id") or "a device"
    listed_obs = uses(device, PHASE, NAME)
    listed_ctl = uses(device, "control", NAME)
    cfg = _config(device)
    if not (listed_obs or listed_ctl):
        if cfg:
            problems.append(f"{ident}.config.{NAME}: device does not list {NAME} under controls")
        return problems
    kind = device.get("kind")
    if kind not in _SUPPORTED_KINDS:
        problems.append(f"{ident}: {NAME} drives a climate_gateway or thermostat, not a {kind}")
    for key in sorted(unknown(DEVICE_KEYS, cfg)):
        problems.append(f"{ident}.config.{NAME}: unknown key '{key}'")
    if "address" in cfg:
        addr = cfg["address"]
        if not isinstance(addr, str) or not _ADDRESS_RE.fullmatch(addr):
            problems.append(f"{ident}.config.{NAME}.address: must be a non-empty tekmarNet address (e.g. 'b01')")
    if "scale" in cfg and cfg["scale"] not in _SCALES:
        problems.append(f"{ident}.config.{NAME}.scale: must be 'F' or 'C'")
    if "step" in cfg and not _valid_step(cfg["step"]):
        problems.append(f"{ident}.config.{NAME}.step: must be 0.5 or 1")
    if "emitter" in cfg and cfg["emitter"] not in _EMITTERS:
        problems.append(f"{ident}.config.{NAME}.emitter: must be one of {', '.join(_EMITTERS)}")
    if "flooring" in cfg and cfg["flooring"] not in _FLOORINGS:
        problems.append(f"{ident}.config.{NAME}.flooring: must be one of {', '.join(_FLOORINGS)}")
    if "schedule_owner" in cfg and cfg["schedule_owner"] not in _SCHEDULE_OWNERS:
        problems.append(f"{ident}.config.{NAME}.schedule_owner: must be one of {', '.join(_SCHEDULE_OWNERS)}")
    if "building" in cfg:
        bldg = cfg["building"]
        if not isinstance(bldg, str) or not _BUILDING_RE.fullmatch(bldg):
            problems.append(f"{ident}.config.{NAME}.building: must be a snake_case identifier")

    scale = cfg.get("scale") if cfg.get("scale") in _SCALES else "F"
    hard_min_ok = False
    hard_max_ok = False
    if "hard_min" in cfg:
        if _is_number(cfg["hard_min"]):
            hard_min_ok = True
        else:
            problems.append(f"{ident}.config.{NAME}.hard_min: must be a finite number")
    if "hard_max" in cfg:
        if _is_number(cfg["hard_max"]):
            hard_max_ok = True
        else:
            problems.append(f"{ident}.config.{NAME}.hard_max: must be a finite number")
    if hard_min_ok and hard_max_ok and not (cfg["hard_min"] < cfg["hard_max"]):
        problems.append(
            f"{ident}.config.{NAME}: hard_min ({cfg['hard_min']}) must be less than hard_max ({cfg['hard_max']})"
        )
    if "hard_floor_max" in cfg:
        fmax = cfg["hard_floor_max"]
        if not _is_number(fmax):
            problems.append(f"{ident}.config.{NAME}.hard_floor_max: must be a finite number")
        else:
            lo, hi = _FLOOR_BOUNDS_C if scale == "C" else _FLOOR_BOUNDS_F
            if not (lo <= fmax <= hi):
                problems.append(
                    f"{ident}.config.{NAME}.hard_floor_max: must be {lo:g}..{hi:g} for scale {scale}"
                )
    return problems


def validate_house(data: dict) -> list[str]:
    problems: list[str] = []
    raw_devices = data.get("devices") or []
    raw_rooms = data.get("rooms")
    rooms: dict[str, Any] = raw_rooms if isinstance(raw_rooms, dict) else {}
    by_id: dict[str, dict] = {
        d["id"]: d for d in raw_devices if isinstance(d, dict) and isinstance(d.get("id"), str) and d["id"]
    }
    gateway_buildings: dict[str, str] = {}
    for device in raw_devices:
        if not isinstance(device, dict) or not uses(device, PHASE, NAME):
            continue
        if device.get("kind") == "climate_gateway":
            gw_bldg = _building_key(device, rooms, by_id)
            gateway_buildings.setdefault(gw_bldg, str(device["id"]))

    seen_addresses: dict[tuple[str, str], str] = {}
    for device in raw_devices:
        if not isinstance(device, dict) or not uses(device, PHASE, NAME):
            continue
        if device.get("kind") != "thermostat":
            continue
        ident = str(device.get("id") or "a device")
        cfg = _config(device)
        via = device.get("via")
        group_key: str | None = None
        if via:
            gw = by_id.get(via) if isinstance(via, str) else None
            if gw is None or gw.get("kind") != "climate_gateway" or not uses(gw, PHASE, NAME):
                problems.append(
                    f"{ident}: via {via!r} must reference a climate_gateway device using {NAME}"
                )
            else:
                group_key = str(via)
        else:
            standalone_building = cfg.get("building")
            if not isinstance(standalone_building, str) or not standalone_building:
                problems.append(
                    f"{ident}: {NAME} thermostat must specify via referencing a {NAME} climate_gateway"
                )
            elif standalone_building in gateway_buildings:
                problems.append(
                    f"{ident}: {NAME} thermostat in building {standalone_building!r} must specify via referencing "
                    f"climate_gateway {gateway_buildings[standalone_building]!r}"
                )
            else:
                group_key = standalone_building
        addr = cfg.get("address")
        if group_key and isinstance(addr, str) and addr:
            pair = (group_key, addr)
            other = seen_addresses.setdefault(pair, ident)
            if other != ident:
                problems.append(
                    f"{ident}.config.{NAME}.address: {addr!r} already used by {other} on {group_key}"
                )
    return problems


def _render_gateway(device: dict, out: YamlFile) -> None:
    ident = device["id"]
    control = uses(device, "control", NAME)
    readonly = {"stateDescription": {"config": {"readOnly": True}}}

    def number(suffix: str, label: str, icon: str, tags: list[str]) -> None:
        out.items[f"{ident}_{suffix}"] = {
            "type": "Number", "label": label, "icon": icon,
            "groups": [ident], "tags": tags,
            "autoupdate": False, "metadata": readonly,
        }

    def switch(suffix: str, label: str, icon: str, tags: list[str] | None = None) -> None:
        out.items[f"{ident}_{suffix}"] = {
            "type": "Switch", "label": label, "icon": icon,
            "groups": [ident], "tags": tags or ["Status"],
            "autoupdate": False, "metadata": readonly,
        }

    number("outdoor_temp", "Outdoor Temperature", "temperature", ["Measurement", "Temperature"])
    number("boiler_supply", "Boiler Supply", "temperature", ["Measurement", "Temperature"])
    number("boiler_return", "Boiler Return", "temperature", ["Measurement", "Temperature"])
    number("boiler_target", "Boiler Target", "temperature", ["Setpoint", "Temperature"])
    number("boiler_output", "Boiler Output", "fire", ["Measurement"])
    number("boiler_runtime", "Boiler Runtime", "time", ["Measurement", "Duration"])
    switch("boiler_pump", "Boiler Pump", "pump")

    number("mix_supply", "Mix Supply", "temperature", ["Measurement", "Temperature"])
    number("mix_target", "Mix Target", "temperature", ["Setpoint", "Temperature"])
    number("mix_output", "Mix Output", "heating", ["Measurement"])
    switch("mix_pump", "Mix Pump", "pump")

    number("dhw_temp", "DHW Temperature", "temperature", ["Measurement", "Temperature"])
    number("dhw_target", "DHW Target", "temperature", ["Setpoint", "Temperature"])
    switch("dhw_active", "DHW Active", "fire")
    switch("dhw_pump", "DHW Pump", "pump")

    scene_item: dict[str, Any] = {
        "type": "String", "label": "Building Scene", "icon": "house",
        "groups": [ident], "tags": ["Control"] if control else ["Status"],
        "autoupdate": False,
        "metadata": (
            {
                "stateDescription": {"config": {"options": _SCENE_OPTIONS}},
                "commandDescription": {"config": {"options": _SCENE_OPTIONS}},
            }
            if control
            else {"stateDescription": {"config": {"readOnly": True, "options": _SCENE_OPTIONS}}}
        ),
    }
    out.items[f"{ident}_scene"] = scene_item

    switch("online", "Online", "network")
    switch("has_error", "Fault", "error", ["Alarm"])
    switch("stale", "Stale Reading", "time")
    out.items[f"{ident}_climate_status"] = {
        "type": "String", "label": "Climate Status",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": _STATUS_OPTIONS}}},
    }
    _commands.render(device, out, NAME)


def _render_thermostat(device: dict, out: YamlFile) -> None:
    ident = device["id"]
    control = uses(device, "control", NAME)
    readonly = {"stateDescription": {"config": {"readOnly": True}}}

    out.items[f"{ident}_temperature"] = {
        "type": "Number", "label": "Temperature", "icon": "temperature",
        "groups": [ident], "tags": ["Measurement", "Temperature"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_floor_temperature"] = {
        "type": "Number", "label": "Floor Temperature", "icon": "temperature",
        "groups": [ident], "tags": ["Measurement", "Temperature"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_humidity"] = {
        "type": "Number", "label": "Humidity", "icon": "humidity",
        "groups": [ident], "tags": ["Measurement", "Humidity"],
        "autoupdate": False, "metadata": readonly,
    }

    for suffix, label in (
        ("climate_setpoint", "Heat Setpoint"),
        ("cool_setpoint", "Cool Setpoint"),
        ("floor_setpoint", "Floor Setpoint"),
    ):
        sp_item: dict[str, Any] = {
            "type": "Number", "label": label, "icon": "temperature",
            "groups": [ident], "tags": ["Setpoint", "Temperature"],
            "autoupdate": False,
        }
        if not control:
            sp_item["metadata"] = readonly
        out.items[f"{ident}_{suffix}"] = sp_item

    out.items[f"{ident}_climate_mode"] = {
        "type": "String", "label": "Climate Mode", "icon": "heating",
        "groups": [ident], "tags": ["Control"] if control else ["Status"],
        "autoupdate": False,
        "metadata": (
            {
                "stateDescription": {"config": {"options": _MODE_OPTIONS}},
                "commandDescription": {"config": {"options": _MODE_OPTIONS}},
            }
            if control
            else {"stateDescription": {"config": {"readOnly": True, "options": _MODE_OPTIONS}}}
        ),
    }
    out.items[f"{ident}_climate_demand"] = {
        "type": "String", "label": "Climate Demand", "icon": "heating",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": _DEMAND_OPTIONS}}},
    }
    out.items[f"{ident}_heating_call"] = {
        "type": "Switch", "label": "Heating", "icon": "fire",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_cooling_call"] = {
        "type": "Switch", "label": "Cooling", "icon": "snow",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_hold_until"] = {
        "type": "DateTime", "label": "Hold Until", "icon": "time",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_online"] = {
        "type": "Switch", "label": "Online", "icon": "network",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_has_error"] = {
        "type": "Switch", "label": "Fault", "icon": "error",
        "groups": [ident], "tags": ["Alarm"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_stale"] = {
        "type": "Switch", "label": "Stale Reading", "icon": "time",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_write_state"] = {
        "type": "String", "label": "Write State",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": _WRITE_STATE_OPTIONS}}},
    }
    out.items[f"{ident}_climate_status"] = {
        "type": "String", "label": "Climate Status",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": _STATUS_OPTIONS}}},
    }
    _commands.render(device, out, NAME)


def render(device: dict, house: House, out: YamlFile) -> None:
    if not uses(device, PHASE, NAME):
        return
    kind = device.get("kind")
    if kind == "climate_gateway":
        _render_gateway(device, out)
    elif kind == "thermostat":
        _render_thermostat(device, out)


def fields(device: dict) -> dict[str, dict]:
    """Declare enum control field with 60 s poll feedback for controlled devices;
    numeric setpoints are accounted for via manual_items(device)."""
    if not (uses(device, PHASE, NAME) and uses(device, "control", NAME)):
        return {}
    ident = device["id"]
    if device.get("kind") == "climate_gateway":
        return {
            f"{ident}_scene": {
                "kind": NAME,
                "values": list(SCENES),
                "feedback": {"kind": "poll", "interval_s": POLL_S},
            },
        }
    if device.get("kind") == "thermostat":
        return {
            f"{ident}_climate_mode": {
                "kind": NAME,
                "values": list(MODES),
                "feedback": {"kind": "poll", "interval_s": POLL_S},
            },
        }
    return {}


def manual_items(device: dict) -> int:
    """Command Items per controlled device: 1 for climate_gateway (scene),
    4 for thermostat (climate_mode, climate_setpoint, cool_setpoint, floor_setpoint)."""
    if device.get("kind") == "climate_gateway":
        return 1
    return 4


def problem(device: dict) -> str | None:
    return _commands.problem_item(device["id"]) if uses(device, PHASE, NAME) else None


def climate(device: dict) -> dict | None:
    """Room climate descriptor for a tekmar_cloud thermostat."""
    if not uses(device, PHASE, NAME) or device.get("kind") != "thermostat":
        return None
    ident = device["id"]
    cfg = _config(device)
    scale = cfg.get("scale")
    step = cfg.get("step", _DEFAULT_STEP)
    hard_min = cfg.get("hard_min")
    hard_max = cfg.get("hard_max")
    hard_floor_max = cfg.get("hard_floor_max")
    return {
        "device": ident,
        "provider": NAME,
        "label": device.get("name") or device.get("model") or ident,
        "gateway": device.get("via"),
        "building": cfg.get("building") if isinstance(cfg.get("building"), str) else None,
        "address": cfg.get("address") if isinstance(cfg.get("address"), str) else None,
        "control": uses(device, "control", NAME),
        "scale": scale if scale in _SCALES else None,
        "step": step if _valid_step(step) else _DEFAULT_STEP,
        "emitter": cfg.get("emitter") if cfg.get("emitter") in _EMITTERS else None,
        "flooring": cfg.get("flooring") if cfg.get("flooring") in _FLOORINGS else None,
        "schedule_owner": cfg.get("schedule_owner") if cfg.get("schedule_owner") in _SCHEDULE_OWNERS else None,
        "hard_min": hard_min if _is_number(hard_min) else None,
        "hard_max": hard_max if _is_number(hard_max) else None,
        "hard_floor_max": hard_floor_max if _is_number(hard_floor_max) else None,
        "items": {
            "temperature": f"{ident}_temperature",
            "floor_temperature": f"{ident}_floor_temperature",
            "humidity": f"{ident}_humidity",
            "setpoint": f"{ident}_climate_setpoint",
            "cool_setpoint": f"{ident}_cool_setpoint",
            "floor_setpoint": f"{ident}_floor_setpoint",
            "mode": f"{ident}_climate_mode",
            "demand": f"{ident}_climate_demand",
            "heating": f"{ident}_heating_call",
            "cooling": f"{ident}_cooling_call",
            "hold_until": f"{ident}_hold_until",
            "online": f"{ident}_online",
            "error": f"{ident}_has_error",
            "stale": f"{ident}_stale",
            "write_state": f"{ident}_write_state",
            "status": f"{ident}_climate_status",
            "problem": _commands.problem_item(ident),
        },
        "modes": list(MODES),
    }


def climate_gateway(device: dict) -> dict | None:
    """Hydronic plant and gateway descriptor for a tekmar_cloud climate_gateway."""
    if not uses(device, PHASE, NAME) or device.get("kind") != "climate_gateway":
        return None
    ident = device["id"]
    cfg = _config(device)
    scale = cfg.get("scale")
    return {
        "device": ident,
        "provider": NAME,
        "label": device.get("name") or device.get("model") or ident,
        "building": cfg.get("building") if isinstance(cfg.get("building"), str) else None,
        "control": uses(device, "control", NAME),
        "scale": scale if scale in _SCALES else None,
        "scenes": list(SCENES),
        "items": {
            "outdoor_temp": f"{ident}_outdoor_temp",
            "boiler_supply": f"{ident}_boiler_supply",
            "boiler_return": f"{ident}_boiler_return",
            "boiler_target": f"{ident}_boiler_target",
            "boiler_output": f"{ident}_boiler_output",
            "boiler_runtime": f"{ident}_boiler_runtime",
            "boiler_pump": f"{ident}_boiler_pump",
            "mix_supply": f"{ident}_mix_supply",
            "mix_target": f"{ident}_mix_target",
            "mix_output": f"{ident}_mix_output",
            "mix_pump": f"{ident}_mix_pump",
            "dhw_temp": f"{ident}_dhw_temp",
            "dhw_target": f"{ident}_dhw_target",
            "dhw_active": f"{ident}_dhw_active",
            "dhw_pump": f"{ident}_dhw_pump",
            "scene": f"{ident}_scene",
            "online": f"{ident}_online",
            "error": f"{ident}_has_error",
            "stale": f"{ident}_stale",
            "status": f"{ident}_climate_status",
            "problem": _commands.problem_item(ident),
        },
    }


def _thermostat_entry(device: dict, gw_scale: str | None) -> dict[str, Any]:
    cfg = _config(device)
    scale = cfg.get("scale")
    step = cfg.get("step", _DEFAULT_STEP)
    hard_min = cfg.get("hard_min")
    hard_max = cfg.get("hard_max")
    hard_floor_max = cfg.get("hard_floor_max")
    return {
        "id": device["id"],
        "address": cfg.get("address") if isinstance(cfg.get("address"), str) else None,
        "control": uses(device, "control", NAME),
        "scale": scale if scale in _SCALES else gw_scale,
        "step": step if _valid_step(step) else _DEFAULT_STEP,
        "hardMin": hard_min if _is_number(hard_min) else None,
        "hardMax": hard_max if _is_number(hard_max) else None,
        "hardFloorMax": hard_floor_max if _is_number(hard_floor_max) else None,
    }


def table(devices: list[dict], house: House | None = None) -> list[dict[str, Any]]:
    """The rule's per-gateway polling table: one gateway entry per building/gateway,
    holding its plant settings and every child thermostat polled with it."""
    rooms: Mapping[str, Any] = house.rooms if house is not None else {}
    by_id: dict[str, Mapping[str, Any]] = {}
    if house is not None:
        by_id.update({ident: cast(Mapping[str, Any], d) for ident, d in house.by_id.items()})
    for d in devices:
        if isinstance(d.get("id"), str):
            by_id[d["id"]] = d

    groups: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def ensure_gateway(gw_id: str, gw_device: Mapping[str, Any] | None, *, has_gateway: bool) -> dict[str, Any]:
        if gw_id in groups:
            return groups[gw_id]
        gw_cfg = _config(gw_device) if gw_device is not None else {}
        scale = gw_cfg.get("scale")
        building = (
            _building_key(gw_device, rooms, by_id)
            if gw_device is not None
            else gw_id
        )
        entry: dict[str, Any] = {
            "id": gw_id,
            "hasGateway": has_gateway,
            "building": building,
            "helper": HELPER,
            "control": bool(gw_device is not None and has_gateway and uses(cast(dict, gw_device), "control", NAME)),
            "scale": scale if scale in _SCALES else None,
            "thermostats": [],
        }
        groups[gw_id] = entry
        order.append(gw_id)
        return entry

    for device in devices:
        if device.get("kind") == "climate_gateway":
            ensure_gateway(device["id"], device, has_gateway=True)

    for device in devices:
        if device.get("kind") != "thermostat":
            continue
        via = device.get("via")
        if isinstance(via, str) and via:
            gw_dev = by_id.get(via)
            group = ensure_gateway(via, gw_dev, has_gateway=via in groups)
        else:
            bldg = _building_key(device, rooms, by_id)
            group = ensure_gateway(bldg, None, has_gateway=False)
        group["thermostats"].append(_thermostat_entry(device, group["scale"]))

    return [groups[gw_id] for gw_id in order]


def rule(devices: list[dict], house: House | None = None) -> str:
    """tekmar_cloud.js with its gateway/thermostat table filled in."""
    return _script.rule(SOURCE, NAME, {"DEVICES": table(devices, house)})


def rule_path(device: dict) -> str:
    """Script path for a gateway or child thermostat: thermostats share their
    gateway's per-building poll script."""
    if device.get("kind") == "thermostat":
        via = device.get("via")
        if isinstance(via, str) and via:
            return _io.script_path(RULE, {"id": via})
        bldg = _config(device).get("building")
        if isinstance(bldg, str) and bldg:
            return _io.script_path(RULE, {"id": bldg})
    return _io.script_path(RULE, device)


def files(devices: list[dict], house: House) -> dict[str, str]:
    """One script context per gateway/building so each gateway polls once every
    60 s and updates plant and child thermostat Items atomically."""
    rendered: dict[str, str] = {}
    for group in table(devices, house):
        path = _io.script_path(RULE, {"id": group["id"]})
        rendered[path] = _script.rule(SOURCE, NAME, {"DEVICES": [group]})
    return rendered


def aim(files: dict[str, str], device: dict, address: str) -> dict[str, str]:
    """Point the gateway rule (for a gateway or any of its thermostats) at a
    stand-in helper at HOST:PORT."""
    paths = (rule_path(device), RULE)
    path = next((candidate for candidate in paths if candidate in files), None)
    if path is None:
        raise ValueError(f"{paths[0]} has no device {device['id']}")
    lines = files[path].split("\n")
    index = next(i for i, line in enumerate(lines) if line.startswith(_script.DEVICES))
    entries = json.loads(lines[index][len(_script.DEVICES):-1])
    ident = device["id"]
    matching = [
        entry for entry in entries
        if entry.get("id") == ident
        or any(stat.get("id") == ident for stat in (entry.get("thermostats") or ()))
    ]
    if not matching:
        raise ValueError(f"{path} has no device {ident}")
    for entry in matching:
        entry["helper"] = f"http://{address}"
    lines[index] = constant("DEVICES", entries)
    return {**files, path: "\n".join(lines)}
