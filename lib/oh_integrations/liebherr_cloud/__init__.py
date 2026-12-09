"""Liebherr SmartDeviceBox cloud appliances through the localhost appliances
helper (bin/thermite appliances, lib/oh_appliances/).

Cloud credentials, session tokens, and private commissioning contracts stay
strictly inside private 0600 helper state, never in devices.yaml or conf/.
One generated rule per appliance (conf/automation/js/liebherr_cloud_<id>.js)
polls GET http://127.0.0.1:13630/liebherr/devices/<id> once every 60 s and
posts mode and target temperature commands for devices listed under
controls.control.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from oh_appliances import liebherr_api
from oh_conf import Addon, House, YamlFile, uses
from oh_ports import APPLIANCES_PORT
from oh_shape import NUMBER, TEXT, Key, unknown
import oh_units

from .. import _commands, _io, _script

NAME = "liebherr_cloud"
PHASE = "observe"
CONTROL = True
NEEDS_IP = False
FILE = "yaml/appliances.yaml"
HELPER_SERVICE = oh_units.APPLIANCES
HEADER = (
    "Liebherr SmartDeviceBox cloud appliances through the localhost appliances",
    "helper (bin/thermite appliances), which holds cloud credentials and private",
    "commissioning contracts in 0600 service state: one rule per appliance",
    "(conf/automation/js/liebherr_cloud_<device>.js) polls state every 60 s and",
    "sends commands for devices listed under controls.control. Items are",
    "autoupdate off.",
)
ADDONS = (Addon("automation", "jsscripting", "the Liebherr cloud appliance rule (liebherr_cloud.js)"),)
ASSETS: dict[str, str] = {}
PROBED = False
READS = True
ROUTE_OPTIONAL = True
MONITORED = True
DISCOVER_OUIS = liebherr_api.LIEBHERR_OUIS
DISCOVER_HOSTNAMES = liebherr_api.LIEBHERR_HOSTNAMES
POLL_S = 60
READ_BACK = 0
HELPER = f"http://127.0.0.1:{APPLIANCES_PORT}"
RULE = "automation/js/liebherr_cloud.js"
SOURCE = Path(__file__).resolve().parent / "liebherr_cloud.js"

_SUPPORTED_KINDS = frozenset({"refrigerator", "freezer", "wine_cooler"})
_SCALES = ("F", "C")
_POLL_MIN_S = 60
_POLL_MAX_S = 900
_NICKNAME_MAX_LEN = 80
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_MODE_SWITCHES = (
    ("supercool", "SuperCool", "snow"),
    ("superfrost", "SuperFrost", "snow"),
    ("partymode", "Party Mode", "switch"),
    ("nightmode", "Night Mode", "moon"),
)
_WRITE_STATE_OPTIONS = (
    "idle=Idle,acknowledged=Acknowledged,confirmed=Confirmed,"
    "different=Different,indeterminate=Indeterminate"
)
_STATUS_OPTIONS = (
    "ok=OK,uncommissioned=Uncommissioned,offline=Offline,"
    "stale=Stale,error=Fault,unavailable=Unavailable"
)

DEVICE_KEYS = {
    "scale": Key(TEXT, "display temperature unit ('F' or 'C')", choices=_SCALES),
    "nickname": Key(TEXT, "optional non-secret appliance nickname hint for automatic cloud matching"),
    "poll_interval_s": Key(NUMBER, "optional cloud poll interval override in seconds (60..900)"),
}


def _config(device: Mapping[str, Any]) -> dict[str, Any]:
    section = device.get("config")
    cfg = section.get(NAME) if isinstance(section, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def _is_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(cast(float, value))


def _valid_nickname(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= _NICKNAME_MAX_LEN
        and _CONTROL_CHARS_RE.search(value) is None
    )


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
        problems.append(
            f"{ident}: {NAME} drives a refrigerator, freezer, or wine_cooler, not a {kind}"
        )
    for key in sorted(unknown(DEVICE_KEYS, cfg)):
        problems.append(f"{ident}.config.{NAME}: unknown key '{key}'")
    if "scale" in cfg and cfg["scale"] not in _SCALES:
        problems.append(f"{ident}.config.{NAME}.scale: must be 'F' or 'C'")
    if "nickname" in cfg and not _valid_nickname(cfg["nickname"]):
        problems.append(
            f"{ident}.config.{NAME}.nickname: must be a non-empty string of at most "
            f"{_NICKNAME_MAX_LEN} characters with no control characters"
        )
    if "poll_interval_s" in cfg:
        poll_s = cfg["poll_interval_s"]
        if not _is_number(poll_s) or not (_POLL_MIN_S <= cast(float, poll_s) <= _POLL_MAX_S):
            problems.append(
                f"{ident}.config.{NAME}.poll_interval_s: must be a finite number between "
                f"{_POLL_MIN_S} and {_POLL_MAX_S}"
            )
    return problems


def validate_house(data: dict) -> list[str]:
    problems: list[str] = []
    raw_devices = data.get("devices") or []
    seen_nicknames: dict[str, str] = {}
    for device in raw_devices:
        if not isinstance(device, dict) or not (uses(device, PHASE, NAME) or uses(device, "control", NAME)):
            continue
        ident = str(device.get("id") or "a device")
        nick = _config(device).get("nickname")
        if _valid_nickname(nick):
            key = cast(str, nick).strip().casefold()
            other = seen_nicknames.setdefault(key, ident)
            if other != ident:
                problems.append(
                    f"{ident}.config.{NAME}.nickname: {nick!r} already used by {other}"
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

    out.items[f"{ident}_primary_temp"] = {
        "type": "Number", "label": "Primary Temperature", "icon": "temperature",
        "groups": [ident], "tags": ["Measurement", "Temperature"],
        "autoupdate": False, "metadata": readonly,
    }
    primary_target: dict[str, Any] = {
        "type": "Number", "label": "Primary Target", "icon": "temperature",
        "groups": [ident], "tags": ["Setpoint", "Temperature"],
        "autoupdate": False,
    }
    if not control:
        primary_target["metadata"] = readonly
    out.items[f"{ident}_primary_target"] = primary_target

    out.items[f"{ident}_secondary_temp"] = {
        "type": "Number", "label": "Secondary Temperature", "icon": "temperature",
        "groups": [ident], "tags": ["Measurement", "Temperature"],
        "autoupdate": False, "metadata": readonly,
    }
    secondary_target: dict[str, Any] = {
        "type": "Number", "label": "Secondary Target", "icon": "temperature",
        "groups": [ident], "tags": ["Setpoint", "Temperature"],
        "autoupdate": False,
    }
    if not control:
        secondary_target["metadata"] = readonly
    out.items[f"{ident}_secondary_target"] = secondary_target

    for suffix, label, icon in _MODE_SWITCHES:
        mode_item: dict[str, Any] = {
            "type": "Switch", "label": label, "icon": icon,
            "groups": [ident], "tags": ["Control"] if control else ["Status"],
            "autoupdate": False,
        }
        if not control:
            mode_item["metadata"] = readonly
        out.items[f"{ident}_{suffix}"] = mode_item

    out.items[f"{ident}_door_alarm"] = {
        "type": "Switch", "label": "Door Alarm", "icon": "door",
        "groups": [ident], "tags": ["Alarm"],
        "autoupdate": False, "metadata": readonly,
    }
    out.items[f"{ident}_temp_alarm"] = {
        "type": "Switch", "label": "Temperature Alarm", "icon": "alarm",
        "groups": [ident], "tags": ["Alarm"],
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
    out.items[f"{ident}_appliance_status"] = {
        "type": "String", "label": "Appliance Status",
        "groups": [ident], "tags": ["Status"],
        "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": _STATUS_OPTIONS}}},
    }
    _commands.render(device, out, NAME)


def fields(device: dict) -> dict[str, dict]:
    """Declare mode switch fields with 60 s poll feedback for controlled
    appliances; numeric target temperatures are accounted for via
    manual_items(device)."""
    if not (uses(device, PHASE, NAME) and uses(device, "control", NAME)):
        return {}
    if device.get("kind") not in _SUPPORTED_KINDS:
        return {}
    ident = device["id"]
    return {
        f"{ident}_{suffix}": {
            "kind": NAME,
            "values": ["ON", "OFF"],
            "feedback": {"kind": "poll", "interval_s": POLL_S},
        }
        for suffix, _, _ in _MODE_SWITCHES
    }


def manual_items(device: dict) -> int:
    """Command Items per controlled appliance: 4 mode switches (supercool,
    superfrost, partymode, nightmode) plus 2 target numbers (primary_target,
    secondary_target)."""
    del device
    return 6


def problem(device: dict) -> str | None:
    return _commands.problem_item(device["id"]) if uses(device, PHASE, NAME) else None


def appliance(device: dict) -> dict | None:
    """Sanitized appliance descriptor for the Appliances UI and gateway contract."""
    if not uses(device, PHASE, NAME) or device.get("kind") not in _SUPPORTED_KINDS:
        return None
    ident = device["id"]
    cfg = _config(device)
    scale = cfg.get("scale")
    nick = cfg.get("nickname")
    poll_s = cfg.get("poll_interval_s")
    valid_poll = poll_s if (_is_number(poll_s) and _POLL_MIN_S <= cast(float, poll_s) <= _POLL_MAX_S) else None
    return {
        "device": ident,
        "provider": NAME,
        "kind": device.get("kind"),
        "label": device.get("name") or device.get("model") or ident,
        "control": uses(device, "control", NAME),
        "scale": scale if scale in _SCALES else None,
        "nickname": cast(str, nick).strip() if _valid_nickname(nick) else None,
        "poll_interval_s": valid_poll,
        "items": {
            "primary_temp": f"{ident}_primary_temp",
            "primary_target": f"{ident}_primary_target",
            "secondary_temp": f"{ident}_secondary_temp",
            "secondary_target": f"{ident}_secondary_target",
            "supercool": f"{ident}_supercool",
            "superfrost": f"{ident}_superfrost",
            "partymode": f"{ident}_partymode",
            "nightmode": f"{ident}_nightmode",
            "door_alarm": f"{ident}_door_alarm",
            "temp_alarm": f"{ident}_temp_alarm",
            "online": f"{ident}_online",
            "error": f"{ident}_has_error",
            "stale": f"{ident}_stale",
            "write_state": f"{ident}_write_state",
            "status": f"{ident}_appliance_status",
            "problem": _commands.problem_item(ident),
        },
    }


def _device_entry(device: dict) -> dict[str, Any]:
    cfg = _config(device)
    scale = cfg.get("scale")
    return {
        "id": device["id"],
        "kind": device.get("kind"),
        "helper": HELPER,
        "control": uses(device, "control", NAME),
        "scale": scale if scale in _SCALES else None,
    }


def table(devices: list[dict], house: House | None = None) -> list[dict[str, Any]]:
    """The rule's per-appliance polling table."""
    del house
    return [
        _device_entry(device)
        for device in devices
        if uses(device, PHASE, NAME) and device.get("kind") in _SUPPORTED_KINDS
    ]


def rule(devices: list[dict], house: House | None = None) -> str:
    """liebherr_cloud.js with its appliance table filled in."""
    return _script.rule(SOURCE, NAME, {"DEVICES": table(devices, house)})


def rule_path(device: dict) -> str:
    """Per-appliance script path under conf/automation/js/."""
    return _io.script_path(RULE, device)


def files(devices: list[dict], house: House) -> dict[str, str]:
    """One script context per appliance so each device's 60 s poll and
    commands stay serialized and isolated."""
    rendered: dict[str, str] = {}
    for device in devices:
        if not uses(device, PHASE, NAME) or device.get("kind") not in _SUPPORTED_KINDS:
            continue
        rendered[rule_path(device)] = rule([device], house)
    return rendered


def aim(files: dict[str, str], device: dict, address: str) -> dict[str, str]:
    """Point the appliance rule at a stand-in helper at HOST:PORT."""
    return _script.aimed(
        files,
        (rule_path(device), RULE),
        device,
        lambda entry: entry.update(helper=f"http://{address}"),
    )
