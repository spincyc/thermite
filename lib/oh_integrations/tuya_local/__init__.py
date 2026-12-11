"""Tuya Local Wi-Fi smart plugs (protocol v3.1–v3.5) through the localhost power
helper (bin/thermite power, lib/oh_power/daemon.py).

Private 16-byte Tuya local keys and raw device IDs stay strictly inside private
0600 helper state (`power/secrets/devices/<id>.json`), never in devices.yaml or
conf/. One generated rule per plug (conf/automation/js/tuya_local_<id>.js)
polls GET http://127.0.0.1:13631/power/devices/<id> every 30 s and sends ON/OFF
switch commands for devices listed under controls.control.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from pathlib import Path
import re
from typing import Any, cast

from oh_conf import Addon, House, YamlFile, uses
from oh_ports import POWER_PORT
from oh_power import tuya_local as proto
from oh_shape import NUMBER, TEXT, Key, unknown
import oh_units

from .. import _commands, _script

NAME = "tuya_local"
PHASE = "observe"
CONTROL = True
NEEDS_IP = True
FILE = "yaml/power.yaml"
HELPER_SERVICE = oh_units.POWER
HEADER = (
    "Tuya Local Wi-Fi smart plugs through the localhost power helper",
    "(bin/thermite power), which holds per-device 16-byte local keys and raw",
    "device IDs in private 0600 service state: one rule per plug",
    "(conf/automation/js/tuya_local_<device>.js) polls state every 30 s and",
    "sends ON/OFF commands for devices listed under controls.control. Items are",
    "autoupdate off.",
)
ADDONS = (Addon("automation", "jsscripting", "the Tuya Local smart plug rule (tuya_local.js)"),)
ASSETS: dict[str, str] = {}
PORT = proto.TUYA_TCP_PORT
PROBED = True
READS = True
ROUTE_OPTIONAL = True
MONITORED = True
DISCOVER_PORTS = (proto.TUYA_TCP_PORT,)
DISCOVER_OUIS = proto.TUYA_OUIS
POLL_S = 30
READ_BACK = 0
HELPER = f"http://127.0.0.1:{POWER_PORT}"
RULE = "automation/js/tuya_local.js"
SOURCE = Path(__file__).resolve().parent / "tuya_local.js"

_SUPPORTED_KINDS = frozenset({"smart_plug", "power"})
_POLL_MIN_S = 10
_POLL_MAX_S = 300
_PRODUCT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_WRITE_STATE_OPTIONS = (
    "idle=Idle,acknowledged=Acknowledged,confirmed=Confirmed,"
    "different=Different,indeterminate=Indeterminate"
)
_STATUS_OPTIONS = (
    "ok=OK,uncommissioned=Uncommissioned,offline=Offline,"
    "stale=Stale,error=Fault,unavailable=Unavailable"
)

DEVICE_KEYS = {
    "version": Key(
        TEXT,
        "Tuya Local protocol version ('3.1', '3.3', '3.4', or '3.5')",
        choices=proto.SUPPORTED_VERSIONS,
    ),
    "product_key": Key(TEXT, "optional non-secret Tuya product key (PID) from LAN discovery"),
    "switch_dp": Key(NUMBER, "main relay Data Point (DP) id (default: 1)"),
    "current_dp": Key(NUMBER, "optional current-draw DP id (default: 18)"),
    "power_dp": Key(NUMBER, "optional active-power DP id (default: 19)"),
    "voltage_dp": Key(NUMBER, "optional line-voltage DP id (default: 20)"),
    "energy_dp": Key(NUMBER, "optional cumulative-energy DP id (default: 17)"),
    "current_scale": Key(NUMBER, "divisor converting raw current DP to amperes (default: 1000)"),
    "power_scale": Key(NUMBER, "divisor converting raw power DP to watts (default: 10)"),
    "voltage_scale": Key(NUMBER, "divisor converting raw voltage DP to volts (default: 10)"),
    "energy_scale": Key(NUMBER, "divisor converting raw energy DP to kWh (default: 100)"),
    "expected_min_watts": Key(NUMBER, "optional minimum expected load in watts while ON"),
    "expected_max_watts": Key(NUMBER, "optional maximum expected load in watts while ON"),
    "poll_interval_s": Key(NUMBER, "optional local LAN poll interval override in seconds (10..300)"),
}


def _config(device: Mapping[str, Any]) -> dict[str, Any]:
    section = device.get("config")
    cfg = section.get(NAME) if isinstance(section, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def _is_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(cast(float, value))


def _is_dp_id(value: object) -> bool:
    return type(value) is int and 1 <= value <= 255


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
        problems.append(f"{ident}: {NAME} drives a smart_plug or power device, not a {kind}")
    for key in sorted(unknown(DEVICE_KEYS, cfg)):
        problems.append(f"{ident}.config.{NAME}: unknown key '{key}'")
    if "version" in cfg and cfg["version"] not in proto.SUPPORTED_VERSIONS:
        problems.append(
            f"{ident}.config.{NAME}.version: must be one of {', '.join(proto.SUPPORTED_VERSIONS)}"
        )
    if "product_key" in cfg:
        pk = cfg["product_key"]
        if not isinstance(pk, str) or not _PRODUCT_KEY_RE.fullmatch(pk):
            problems.append(f"{ident}.config.{NAME}.product_key: must be 4..64 plain ASCII identifier characters")
    for dp_key in ("switch_dp", "current_dp", "power_dp", "voltage_dp", "energy_dp"):
        if dp_key in cfg and not _is_dp_id(cfg[dp_key]):
            problems.append(f"{ident}.config.{NAME}.{dp_key}: must be an integer between 1 and 255")
    for scale_key in ("current_scale", "power_scale", "voltage_scale", "energy_scale"):
        if scale_key in cfg and (not _is_number(cfg[scale_key]) or cast(float, cfg[scale_key]) <= 0):
            problems.append(f"{ident}.config.{NAME}.{scale_key}: must be a positive finite number")
    for bound_key in ("expected_min_watts", "expected_max_watts"):
        if bound_key in cfg and (not _is_number(cfg[bound_key]) or cast(float, cfg[bound_key]) < 0):
            problems.append(f"{ident}.config.{NAME}.{bound_key}: must be a non-negative finite number")
    if (
        "expected_min_watts" in cfg
        and "expected_max_watts" in cfg
        and _is_number(cfg["expected_min_watts"])
        and _is_number(cfg["expected_max_watts"])
        and cast(float, cfg["expected_min_watts"]) > cast(float, cfg["expected_max_watts"])
    ):
        problems.append(f"{ident}.config.{NAME}: expected_min_watts must not exceed expected_max_watts")
    if "poll_interval_s" in cfg:
        poll_s = cfg["poll_interval_s"]
        if not _is_number(poll_s) or not (_POLL_MIN_S <= cast(float, poll_s) <= _POLL_MAX_S):
            problems.append(
                f"{ident}.config.{NAME}.poll_interval_s: must be a finite number between {_POLL_MIN_S} and {_POLL_MAX_S}"
            )
    return problems


def render(device: dict, house: House, out: YamlFile) -> None:
    del house
    if not uses(device, PHASE, NAME):
        return
    if device.get("kind") not in _SUPPORTED_KINDS:
        return
    ident = device["id"]
    control = uses(device, "control", NAME)
    readonly = {"stateDescription": {"config": {"readOnly": True}}}

    power_item: dict[str, Any] = {
        "type": "Switch", "label": "Power", "icon": "poweroutlet",
        "groups": [ident], "tags": ["Switch", "Power"] if control else ["Status", "Power"],
        "autoupdate": False,
    }
    if not control:
        power_item["metadata"] = readonly
    out.items[f"{ident}_power"] = power_item

    out.items[f"{ident}_power_watts"] = {
        "type": "Number", "label": "Power Draw (W)", "icon": "energy",
        "groups": [ident], "tags": ["Measurement", "Power"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_current_amps"] = {
        "type": "Number", "label": "Current (A)", "icon": "energy",
        "groups": [ident], "tags": ["Measurement", "Current"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_voltage_volts"] = {
        "type": "Number", "label": "Voltage (V)", "icon": "energy",
        "groups": [ident], "tags": ["Measurement", "Voltage"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_energy_kwh"] = {
        "type": "Number", "label": "Energy (kWh)", "icon": "energy",
        "groups": [ident], "tags": ["Measurement", "Energy"],
        "autoupdate": False, "metadata": readonly,
    }
    # Distinct from network_ping's <id>_online so both integrations compose cleanly.
    out.items[f"{ident}_connected"] = {
        "type": "Switch", "label": "Local Control Connected", "icon": "network",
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
    out.items[f"{ident}_power_status"] = {
        "type": "String", "label": "Plug Status",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": _STATUS_OPTIONS}}},
    }
    _commands.render(device, out, NAME)


def fields(device: dict) -> dict[str, dict]:
    if not (uses(device, PHASE, NAME) and uses(device, "control", NAME)):
        return {}
    if device.get("kind") not in _SUPPORTED_KINDS:
        return {}
    return {
        f"{device['id']}_power": {
            "kind": "tuya_local",
            "values": ["ON", "OFF"],
            "power": "absolute",
            "feedback": {"kind": "poll", "interval_s": POLL_S},
        },
    }


def problem(device: dict) -> str | None:
    if not uses(device, PHASE, NAME):
        return None
    if device.get("kind") not in _SUPPORTED_KINDS:
        return None
    return _commands.problem_item(device["id"])


def power(device: dict) -> dict | None:
    """Power / smart-plug descriptor for the Power UI, gateway contract, and observability."""
    if not uses(device, PHASE, NAME):
        return None
    if device.get("kind") not in _SUPPORTED_KINDS:
        return None
    ident = device["id"]
    cfg = _config(device)
    control = uses(device, "control", NAME)
    version = str(cfg.get("version") or "3.5")
    poll_s = cfg.get("poll_interval_s")
    poll_interval = int(cast(float, poll_s)) if _is_number(poll_s) and _POLL_MIN_S <= cast(float, poll_s) <= _POLL_MAX_S else POLL_S
    desc: dict[str, Any] = {
        "device": ident,
        "provider": NAME,
        "kind": device.get("kind"),
        "label": device.get("name") or device.get("model") or ident,
        "ip": device.get("ip") or "",
        "version": version if version in proto.SUPPORTED_VERSIONS else "3.5",
        "poll_interval_s": poll_interval,
        "control": control,
        "switch_dp": int(cfg["switch_dp"]) if _is_dp_id(cfg.get("switch_dp")) else 1,
        "items": {
            "power": f"{ident}_power",
            "power_watts": f"{ident}_power_watts",
            "current_amps": f"{ident}_current_amps",
            "voltage_volts": f"{ident}_voltage_volts",
            "energy_kwh": f"{ident}_energy_kwh",
            "connected": f"{ident}_connected",
            "error": f"{ident}_has_error",
            "stale": f"{ident}_stale",
            "write_state": f"{ident}_write_state",
            "status": f"{ident}_power_status",
            "problem": _commands.problem_item(ident),
        },
    }
    if isinstance(cfg.get("product_key"), str) and cfg["product_key"]:
        desc["product_key"] = cfg["product_key"]
    for key in ("expected_min_watts", "expected_max_watts", "current_dp", "power_dp", "voltage_dp", "energy_dp",
                "current_scale", "power_scale", "voltage_scale", "energy_scale"):
        if key in cfg and cfg[key] is not None:
            desc[key] = cfg[key]
    return desc


def table(devices: list[dict]) -> list[dict]:
    return [
        {
            "id": d["id"],
            "helper": HELPER,
            "control": uses(d, "control", NAME),
        }
        for d in devices
        if uses(d, PHASE, NAME) and d.get("kind") in _SUPPORTED_KINDS
    ]


def rule(devices: list[dict]) -> str:
    return _script.rule(SOURCE, NAME, {"DEVICES": table(devices)})


#: One script context per plug; polls and commands stay serialized.
rule_path, files = _script.per_device(RULE, rule)


def aim(files: dict[str, str], device: dict, address: str) -> dict[str, str]:
    """Point the smart-plug rule at a stand-in helper at HOST:PORT."""
    return _script.aimed(files, (rule_path(device), RULE), device,
                         lambda entry: entry.update(helper=f"http://{address}"))
