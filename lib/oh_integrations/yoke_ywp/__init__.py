"""Yoke USB-over-Ethernet endpoints over YWP/1 UDP multicast (239.121.111.107:9753).

Speaks the open YWP/1 control protocol directly from openHAB's GraalJS runtime
over the host network, using the site PSK stored in ``$OPENHAB_SECRETS/yoke-psk``
(mounted read-only at ``/secrets`` inside ``thermite-openhab.service``). No extra
container, port, or helper daemon is required.

Roles:
- **Producer** (device-side box, ``controls: {observe: [yoke_ywp]}``): announces
  its exported peripheral state (``idle``, ``pending``, ``active``, ``error``)
  and detail over YWP/1. Observed only; pairing intents are sent to consumers.
- **Consumer** (computer-side box, ``controls: {observe: [yoke_ywp], control: [yoke_ywp]}``):
  announces its state and current paired producer, and accepts authenticated
  YWP/1 ``pair`` / ``unpair`` intents via its ``<id>_producer`` Item (commanded
  with a producer's YWP/1 ``node_id`` or ``"none"`` to unpair).

Items, per endpoint:
- ``<id>_state`` (String, Status): announced YWP/1 state (``idle``, ``pending``,
  ``active``, ``error``), or ``UNDEF`` when announcements go stale.
- ``<id>_detail`` (String, Status): last announced driver status detail or error.
- ``<id>_ywp_signal`` (String, Status): read-only diagnostics snapshot.
- ``<id>_producer`` (String, Control, controlled consumers only): paired producer
  ``node_id``, or ``"none"`` when unpaired; commanded with a producer ``node_id``
  or ``"none"``.
- ``<id>_problem`` and ``<id>_yoke_ywp_commands`` (``oh_integrations._commands``):
  problem code and command/read outcome tally.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from oh_conf import Addon, House, YamlFile, config as device_config, options_text, uses
from oh_shape import LIST, MAPPING, NUMBER, TEXT, TRUTH, Key, unknown

from .. import _commands, _io, _script

NAME = "yoke_ywp"
PHASE = "observe"
CONTROL = True
NEEDS_IP = False
FILE = "yaml/yoke.yaml"
HEADER = (
    "Yoke USB-over-Ethernet endpoints over YWP/1 multicast (239.121.111.107:9753).",
    "The per-device rule conf/automation/js/yoke_ywp_<device>.js observes YWP/1",
    "announcements and, for controlled consumers, sends HMAC-authenticated pair",
    "and unpair intents using the site PSK under $OPENHAB_SECRETS. Items are",
    "autoupdate off: they show only what the endpoint announces.",
)
ADDONS = (Addon("automation", "jsscripting", "the Yoke YWP/1 endpoint rule (yoke_ywp.js)"),)
ASSETS: dict[str, str] = {}
PROBED = False
READS = True
MONITORED = True
POLL_S = 5
RULE = "automation/js/yoke_ywp.js"

_SOURCE = Path(__file__).resolve().parent / "yoke_ywp.js"
_KINDS = frozenset({"usb_endpoint"})
_ROLES = ("consumer", "producer")
_MEDIA_KINDS = ("usb", "hdmi")
_UNPAIR = "none"
_DEFAULT_GROUP = "239.121.111.107"
_DEFAULT_PORT = 9753
_DEFAULT_INTERFACE = "0.0.0.0"
_DEFAULT_PSK_FILE = "yoke-psk"
_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STATES = (
    ("idle", "Idle"),
    ("pending", "Pending"),
    ("active", "Active"),
    ("error", "Error"),
)

DEVICE_KEYS = {
    "node_id": Key(TEXT, "YWP/1 endpoint node_id matching [a-z0-9][a-z0-9-]{0,31}", required=True),
    "role": Key(TEXT, "YWP/1 endpoint role: consumer (computer side) or producer (device side)",
                required=True, choices=_ROLES),
    "kind": Key(TEXT, "YWP/1 media kind (default: usb)", choices=_MEDIA_KINDS),
    "producers": Key(LIST, "allowed producer node_ids for a controlled consumer; derived from matching-kind "
                           "producers in the house when omitted",
                     each=Key(TEXT, "a YWP/1 producer node_id")),
}

_YOKE_KEYS = {
    "group": Key(TEXT, "IPv4 multicast group for YWP/1 control frames (default: 239.121.111.107)"),
    "port": Key(NUMBER, "UDP port for YWP/1 control frames (default: 9753)"),
    "interface": Key(TEXT, "local IPv4 address of the host interface on the control VLAN (default: 0.0.0.0)"),
    "psk_file": Key(TEXT, "basename of the Yoke site PSK file inside $OPENHAB_SECRETS (default: yoke-psk)"),
    "open_mode": Key(TRUTH, "allow unauthenticated open-mode YWP/1 frames (isolated labs only; default: false)"),
}

HOUSE_KEYS = {
    "yoke": Key(MAPPING, "YWP/1 multicast control-plane settings for yoke_ywp endpoints", keys=_YOKE_KEYS),
}


def _cfg(device: Mapping[str, Any]) -> dict:
    return device_config(cast(dict, device), NAME)


def _node_id(device: Mapping[str, Any]) -> str | None:
    value = _cfg(device).get("node_id")
    return value if isinstance(value, str) and _NODE_ID_RE.fullmatch(value) else None


def _role(device: Mapping[str, Any]) -> str | None:
    value = _cfg(device).get("role")
    return value if isinstance(value, str) and value in _ROLES else None


def _media_kind(device: Mapping[str, Any]) -> str:
    value = _cfg(device).get("kind")
    return value if isinstance(value, str) and value in _MEDIA_KINDS else "usb"


def _producers(device: Mapping[str, Any]) -> list[str]:
    raw = _cfg(device).get("producers")
    if not isinstance(raw, list):
        return []
    return [value for value in raw if isinstance(value, str) and _NODE_ID_RE.fullmatch(value)]


def _house_producers(data: dict, media_kind: str) -> list[str]:
    found: list[str] = []
    for candidate in data.get("devices") or []:
        if not isinstance(candidate, dict) or not uses(candidate, PHASE, NAME):
            continue
        if _role(candidate) != "producer" or _media_kind(candidate) != media_kind:
            continue
        nid = _node_id(candidate)
        if nid and nid not in found:
            found.append(nid)
    return sorted(found)


def _origin_id(device_id: str, forbidden: set[str]) -> str:
    """Deterministic valid YWP/1 origin id for Thermite intents targeting `device_id`."""
    sanitized = "".join(ch if ch.isascii() and (ch.islower() or ch.isdigit()) else "-" for ch in device_id.lower())
    sanitized = re.sub(r"-+", "-", sanitized).strip("-") or "node"
    base = f"th-{sanitized}"[:32].rstrip("-")
    if not _NODE_ID_RE.fullmatch(base):
        base = "th-ctrl"
    if base not in forbidden:
        return base
    for suffix in range(1, 100):
        tag = f"-{suffix}"
        candidate = base[: 32 - len(tag)].rstrip("-") + tag
        if _NODE_ID_RE.fullmatch(candidate) and candidate not in forbidden:
            return candidate
    return "th-ctrl"


def _yoke_settings(house: House) -> dict:
    raw = house.data.get("yoke")
    cfg = raw if isinstance(raw, dict) else {}
    return {
        "group": cfg.get("group", _DEFAULT_GROUP),
        "port": cfg.get("port", _DEFAULT_PORT),
        "interface": cfg.get("interface", _DEFAULT_INTERFACE),
        "pskFile": cfg.get("psk_file", _DEFAULT_PSK_FILE),
        "openMode": bool(cfg.get("open_mode", False)),
    }


def validate(device: dict) -> list[str]:
    problems: list[str] = []
    ident = device.get("id") or "a device"
    listed_obs = uses(device, PHASE, NAME)
    listed_ctl = uses(device, "control", NAME)
    cfg = _cfg(device)
    if not (listed_obs or listed_ctl):
        if cfg:
            problems.append(f"{ident}.config.{NAME}: device does not list {NAME} under controls")
        return problems
    if device.get("kind") not in _KINDS:
        problems.append(f"{ident}: {NAME} drives a usb_endpoint, not a {device.get('kind')}")
    node_id = cfg.get("node_id")
    if not isinstance(node_id, str) or not _NODE_ID_RE.fullmatch(node_id):
        problems.append(f"{ident}.config.{NAME}.node_id: must match [a-z0-9][a-z0-9-]{{0,31}}")
    role = cfg.get("role")
    if role not in _ROLES:
        problems.append(f"{ident}.config.{NAME}.role: must be consumer or producer")
    elif role == "producer" and listed_ctl:
        problems.append(f"{ident}: {NAME} producer endpoints are observe-only; remove {NAME} from controls.control")
    if "kind" in cfg and cfg["kind"] not in _MEDIA_KINDS:
        problems.append(f"{ident}.config.{NAME}.kind: must be usb or hdmi")
    if "producers" in cfg:
        raw_producers = cfg["producers"]
        if role == "producer":
            problems.append(f"{ident}.config.{NAME}.producers: applies only to consumer endpoints")
        elif not isinstance(raw_producers, list) or not raw_producers:
            problems.append(f"{ident}.config.{NAME}.producers: must list YWP/1 producer node_ids")
        else:
            seen: set[str] = set()
            for entry in raw_producers:
                if not isinstance(entry, str) or not _NODE_ID_RE.fullmatch(entry):
                    problems.append(f"{ident}.config.{NAME}.producers: invalid producer node_id {entry!r}")
                elif entry == node_id:
                    problems.append(f"{ident}.config.{NAME}.producers: cannot include own node_id {entry!r}")
                elif entry in seen:
                    problems.append(f"{ident}.config.{NAME}.producers: duplicate producer {entry!r}")
                else:
                    seen.add(entry)
    return problems


def validate_house(data: dict) -> list[str]:
    problems: list[str] = []
    raw_yoke = data.get("yoke")
    if raw_yoke is not None:
        if not isinstance(raw_yoke, dict):
            problems.append("yoke: must be a mapping")
        else:
            for key in sorted(unknown(_YOKE_KEYS, raw_yoke)):
                problems.append(f"yoke: unknown key '{key}'")
            if "group" in raw_yoke:
                grp = raw_yoke["group"]
                try:
                    addr = ipaddress.IPv4Address(grp) if isinstance(grp, str) else None
                except ValueError:
                    addr = None
                if addr is None or not addr.is_multicast:
                    problems.append(f"yoke.group: {grp!r} must be an IPv4 multicast address")
            if "port" in raw_yoke:
                port = raw_yoke["port"]
                if type(port) is not int or not 1 <= port <= 65535:
                    problems.append(f"yoke.port: {port!r} must be 1..65535")
            if "interface" in raw_yoke:
                iface = raw_yoke["interface"]
                try:
                    iface_addr = ipaddress.IPv4Address(iface) if isinstance(iface, str) else None
                except ValueError:
                    iface_addr = None
                if iface_addr is None or iface_addr.is_multicast:
                    problems.append(f"yoke.interface: {iface!r} must be a non-multicast IPv4 address")
            if "psk_file" in raw_yoke:
                psk_file = raw_yoke["psk_file"]
                if not isinstance(psk_file, str) or not _SAFE_FILENAME_RE.fullmatch(psk_file):
                    problems.append(f"yoke.psk_file: {psk_file!r} must be a plain filename inside $OPENHAB_SECRETS")
            if "open_mode" in raw_yoke and type(raw_yoke["open_mode"]) is not bool:
                problems.append("yoke.open_mode: must be true or false")
            if raw_yoke.get("open_mode") is True and "psk_file" in raw_yoke:
                problems.append("yoke: psk_file and open_mode: true are contradictory")

    seen_nodes: dict[str, str] = {}
    for device in data.get("devices") or []:
        if not isinstance(device, dict) or not uses(device, PHASE, NAME):
            continue
        nid = _node_id(device)
        if nid is None:
            continue
        other = seen_nodes.setdefault(nid, str(device["id"]))
        if other != device["id"]:
            problems.append(f"{device['id']}.config.{NAME}.node_id: {nid!r} already used by {other}")
    return problems


def resolve(device: dict, data: dict) -> dict | None:
    """Populate `config.yoke_ywp.producers` for controlled consumers from the house's producers."""
    if not (uses(device, PHASE, NAME) and uses(device, "control", NAME)):
        return None
    if _role(device) != "consumer":
        return None
    cfg = _cfg(device)
    if "producers" in cfg:
        return None
    producers = _house_producers(data, _media_kind(device))
    merged = {**cfg, "producers": producers}
    return {**device, "config": {**(device.get("config") or {}), NAME: merged}}


def usb_endpoint(device: dict) -> dict | None:
    """Expose YWP/1 consumer/producer metadata to generic routing without naming yoke_ywp."""
    if not uses(device, PHASE, NAME):
        return None
    nid = _node_id(device)
    role = _role(device)
    if nid is None or role is None:
        return None
    media_kind = _media_kind(device)
    if role == "producer":
        return {"role": "producer", "id": nid, "kind": media_kind, "poll_s": POLL_S}
    if uses(device, "control", NAME):
        info: dict = {
            "role": "consumer",
            "id": nid,
            "kind": media_kind,
            "item": f"{device['id']}_producer",
            "unpair": _UNPAIR,
            "poll_s": POLL_S,
        }
        if "producers" in _cfg(device):
            info["producers"] = _producers(device)
        return info
    return None


def fields(device: dict) -> dict[str, dict]:
    """Routing lifecycle field for a controlled YWP/1 consumer's paired producer."""
    if not (uses(device, PHASE, NAME) and uses(device, "control", NAME)) or _role(device) != "consumer":
        return {}
    values = [_UNPAIR, *_producers(device)]
    return {
        f"{device['id']}_producer": {
            "kind": "yoke_ywp",
            "values": values,
            "feedback": {"kind": "poll", "interval_s": POLL_S},
        }
    }


def problem(device: dict) -> str | None:
    """The device's problem Item (oh_integrations._commands)."""
    return _commands.problem_item(device["id"]) if uses(device, PHASE, NAME) else None


def diagnostics(device: dict) -> dict | None:
    """Read-only YWP/1 endpoint status snapshot for the diagnostics page."""
    if not uses(device, PHASE, NAME):
        return None
    ident = device["id"]
    item = f"{ident}_ywp_signal"
    readings: list[dict] = [
        {"category": "link", "label": "Endpoint state", "item": item, "path": ["values", "state"], "kind": "link"},
        {"category": "processing", "label": "Driver detail", "item": item, "path": ["values", "detail"], "kind": "metadata"},
    ]
    if _role(device) == "consumer":
        readings.append({
            "category": "link", "label": "Paired producer", "item": item,
            "path": ["values", "producer"], "kind": "setting",
        })
    return {"kind": NAME, "items": [item], "maxAgeSeconds": 30, "readings": readings}


def render(device: dict, house: House, out: YamlFile) -> None:
    ident = device["id"]
    role = _role(device)
    control = role == "consumer" and uses(device, "control", NAME)
    state_opts = options_text(_STATES)
    out.items[f"{ident}_state"] = {
        "type": "String", "label": "Yoke state", "icon": "network",
        "groups": [ident], "tags": ["Status"], "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True, "options": state_opts}}},
    }
    out.items[f"{ident}_detail"] = {
        "type": "String", "label": "Yoke detail",
        "groups": [ident], "tags": ["Status"], "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True}}},
    }
    out.items[f"{ident}_ywp_signal"] = {
        "type": "String", "label": "YWP/1 endpoint snapshot",
        "groups": [ident], "tags": ["Status"], "autoupdate": False,
        "metadata": {"stateDescription": {"config": {"readOnly": True}}},
    }
    if control:
        producer_labels: dict[str, str] = {}
        for other in house.devices:
            if uses(cast(dict, other), PHASE, NAME) and _role(other) == "producer":
                other_nid = _node_id(other)
                if other_nid:
                    producer_labels[other_nid] = house.label(other)
        opts = [(_UNPAIR, "Unpaired"), *((pid, producer_labels.get(pid, pid)) for pid in _producers(device))]
        opt_text = options_text(opts)
        out.items[f"{ident}_producer"] = {
            "type": "String", "label": "Paired USB producer", "icon": "switch",
            "groups": [ident], "tags": ["Control"], "autoupdate": False,
            "metadata": {
                "stateDescription": {"config": {"options": opt_text}},
                "commandDescription": {"config": {"options": opt_text}},
            },
        }
    _commands.render(device, out, NAME)


def rule_path(device: dict) -> str:
    return _io.script_path(RULE, device)


def files(devices: list[dict], house: House) -> dict[str, str]:
    yoke_cfg = _yoke_settings(house)
    all_node_ids = {nid for d in house.devices if uses(cast(dict, d), PHASE, NAME) and (nid := _node_id(d))}
    rendered: dict[str, str] = {}
    for device in devices:
        nid = _node_id(device)
        role = _role(device)
        assert nid is not None and role is not None
        control = role == "consumer" and uses(device, "control", NAME)
        entry = {
            "id": device["id"],
            "nodeId": nid,
            "role": role,
            "mediaKind": _media_kind(device),
            "control": control,
            "producers": _producers(device) if control else [],
            "origin": _origin_id(device["id"], all_node_ids),
            "unpair": _UNPAIR,
        }
        rendered[rule_path(device)] = _script.rule(
            _SOURCE, NAME, {"DEVICES": [entry], "YOKE": yoke_cfg}, connects=False
        )
    return rendered
