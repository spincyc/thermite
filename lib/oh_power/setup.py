"""Guided setup and comment-preserving devices.yaml updates for Tuya Local smart plugs.

Secrets (Tuya local_key and raw gw_id) never enter devices.yaml or Git; they
stay strictly in memory and in private 0600 helper custody.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import oh_conf
from oh_power import tuya_local as tuya

_TOP_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")
_SAFE_PLAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+/()-]*$")
_YAML_RESERVED = frozenset({"true", "false", "yes", "no", "on", "off", "null", "none", "~", "y", "n"})


@dataclass(frozen=True)
class PlugProposal:
    """One discovered smart plug mapped to a devices.yaml entry."""

    action: str  # "create" | "update" | "unchanged"
    device_id: str
    room: str
    name: str
    ip: str
    mac: str | None
    version: str
    product_key: str | None
    gw_id: str
    writes_enabled: bool = True

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "action": self.action,
            "id": self.device_id,
            "room": self.room,
            "kind": "smart_plug",
            "name": self.name,
            "make": "Tuya",
            "ip": self.ip,
            "version": self.version,
            "gw_id_hint": tuya.redact_id(self.gw_id),
            "writes_enabled": self.writes_enabled,
        }
        if self.mac:
            out["mac"] = self.mac
        if self.product_key:
            out["product_key"] = self.product_key
        return out


def _yaml_scalar(value: str) -> str:
    if not value or value.lower() in _YAML_RESERVED or not _SAFE_PLAIN_RE.fullmatch(value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug[:48].rstrip("_") or "smart_plug"


def render_yaml_entry(proposal: PlugProposal) -> str:
    """Render one canonical devices.yaml entry for a Tuya smart plug (no secrets)."""
    lines = [
        f"  - id: {proposal.device_id}",
        f"    room: {proposal.room}",
        "    kind: smart_plug",
        "    make: Tuya",
        "    model: Smart Plug",
        f"    name: {_yaml_scalar(proposal.name)}",
        f"    ip: {proposal.ip}",
    ]
    if proposal.mac:
        lines.append(f"    mac: {proposal.mac.lower()}")
    if proposal.writes_enabled:
        lines.append("    controls: {observe: [network_ping, tuya_local], control: [tuya_local]}")
    else:
        lines.append("    controls: {observe: [network_ping, tuya_local]}")
    cfg_parts = [f'version: "{proposal.version}"']
    if proposal.product_key:
        cfg_parts.append(f"product_key: {_yaml_scalar(proposal.product_key)}")
    cfg_parts.append("switch_dp: 1")
    lines.append("    config:")
    lines.append(f"      tuya_local: {{{', '.join(cfg_parts)}}}")
    return "\n".join(lines) + "\n"


def build_proposals(
    house_data: Mapping[str, Any],
    discovered: Sequence[tuya.DiscoveredPlug],
    *,
    room: str = "exterior",
    device_id: str | None = None,
    name: str | None = None,
    writes_enabled: bool = True,
) -> list[PlugProposal]:
    """Map discovered LAN plugs onto existing or new devices.yaml entries."""
    existing_devices = [d for d in (house_data.get("devices") or []) if isinstance(d, dict)]
    by_ip = {str(d.get("ip") or ""): d for d in existing_devices if d.get("ip")}
    by_id = {str(d.get("id") or ""): d for d in existing_devices if d.get("id")}
    rooms = house_data.get("rooms") or {}
    default_room = room if room in rooms else ("exterior" if "exterior" in rooms else next(iter(rooms), "unassigned"))

    proposals: list[PlugProposal] = []
    used_ids = set(by_id)
    for idx, plug in enumerate(discovered, start=1):
        match = by_ip.get(plug.ip)
        if match is not None:
            ident = str(match["id"])
            proposals.append(PlugProposal(
                action="unchanged",
                device_id=ident,
                room=str(match.get("room") or default_room),
                name=str(match.get("name") or name or ident.replace("_", " ").title()),
                ip=plug.ip,
                mac=str(match.get("mac") or plug.mac or "") or None,
                version=plug.version if plug.version in tuya.SUPPORTED_VERSIONS else "3.5",
                product_key=plug.product_key,
                gw_id=plug.gw_id,
                writes_enabled=writes_enabled,
            ))
            continue

        chosen_name = name if (name and len(discovered) == 1) else f"Smart Plug {idx}"
        base_id = device_id if (device_id and len(discovered) == 1) else _slugify(chosen_name)
        candidate = base_id
        suffix = 2
        while candidate in used_ids:
            candidate = f"{base_id}_{suffix}"
            suffix += 1
        used_ids.add(candidate)
        proposals.append(PlugProposal(
            action="create",
            device_id=candidate,
            room=default_room,
            name=chosen_name,
            ip=plug.ip,
            mac=plug.mac,
            version=plug.version if plug.version in tuya.SUPPORTED_VERSIONS else "3.5",
            product_key=plug.product_key,
            gw_id=plug.gw_id,
            writes_enabled=writes_enabled,
        ))
    return proposals


def insert_devices_yaml(original_text: str, proposals: Sequence[PlugProposal]) -> str:
    """Append new plug entries cleanly at the end of `devices:` while preserving comments."""
    to_add = [p for p in proposals if p.action == "create"]
    if not to_add:
        return original_text

    lines = original_text.splitlines(keepends=True)
    devices_start: int | None = None
    insert_at = len(lines)
    for idx, line in enumerate(lines):
        m = _TOP_KEY_RE.match(line)
        if not m:
            continue
        key = m.group(1)
        if key == "devices":
            devices_start = idx
        elif devices_start is not None:
            insert_at = idx
            break
    if devices_start is None:
        raise ValueError("house file has no top-level 'devices:' section")

    while insert_at > devices_start + 1 and lines[insert_at - 1].strip() == "":
        insert_at -= 1

    block_lines = ["\n", "  # Smart plugs (Tuya Local)\n"]
    for prop in to_add:
        block_lines.append(render_yaml_entry(prop))
        block_lines.append("\n")
    updated = "".join(lines[:insert_at]) + "".join(block_lines) + "".join(lines[insert_at:])
    return updated


def apply_house_update(house_path: Path, proposals: Sequence[PlugProposal]) -> tuple[bool, str]:
    """Validate via oh_conf.House.load and atomically write updated devices.yaml."""
    original = house_path.read_text(encoding="utf-8")
    updated = insert_devices_yaml(original, proposals)
    if updated == original:
        return False, updated
    fd, tmp = tempfile.mkstemp(prefix=f".{house_path.name}.", dir=str(house_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        oh_conf.House.load(Path(tmp))
        os.replace(tmp, house_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True, updated
