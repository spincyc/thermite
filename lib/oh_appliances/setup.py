"""Guided setup, model/room inference, and comment-preserving devices.yaml
updates for Liebherr SmartDevice HomeAPI appliances.

Nothing here stores secrets in devices.yaml: cloud device IDs and API keys stay
strictly in memory and in private 0600 helper custody.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import oh_inventory
from oh_appliances import liebherr_api

_TOP_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")
_LIST_ID_RE = re.compile(r"^(\s*)-\s+id:\s*(\S+)\s*(?:#.*)?$")
_SAFE_PLAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+/()-]*$")
_YAML_RESERVED = frozenset({
    "true", "false", "yes", "no", "on", "off", "null", "none", "~", "y", "n",
})
_KIND_LABELS = {
    "refrigerator": "Refrigerator",
    "freezer": "Freezer",
    "wine_cooler": "Wine Cooler",
}


@dataclass(frozen=True)
class ApplianceProposal:
    """One discovered Liebherr appliance mapped to a devices.yaml entry."""

    action: str  # "create", "update", "unchanged"
    device_id: str
    room: str
    kind: str
    name: str
    model: str | None
    scale: str
    nickname: str | None
    writes_enabled: bool
    cloud_device_id: str
    cloud_id_hint: str
    device_type: str | None
    zones: tuple[dict[str, Any], ...]
    capabilities: tuple[str, ...]
    ip: str | None = None
    mac: str | None = None
    poll_interval_s: int | float | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize non-secret proposal summary for CLI JSON output."""
        out: dict[str, Any] = {
            "action": self.action,
            "id": self.device_id,
            "room": self.room,
            "kind": self.kind,
            "name": self.name,
            "make": "Liebherr",
            "scale": self.scale,
            "writes_enabled": self.writes_enabled,
            "cloud_id_hint": self.cloud_id_hint,
            "device_type": self.device_type,
            "zones": list(self.zones),
            "capabilities": list(self.capabilities),
        }
        if self.model:
            out["model"] = self.model
        if self.nickname:
            out["nickname"] = self.nickname
        if self.ip:
            out["ip"] = self.ip
        if self.mac:
            out["mac"] = self.mac
        return out


def _slugify(text: str | None) -> str:
    if not text:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug[:48].rstrip("_")


def _norm_words(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", text.strip().lower()).strip()


def infer_kind(device_type: str | None, zones: Sequence[Mapping[str, Any]]) -> str:
    """Infer Thermite appliance kind ('refrigerator' | 'freezer' | 'wine_cooler')."""
    dtype = (device_type or "").strip().upper()
    zone_kinds = {str(z.get("kind") or "").strip().lower() for z in zones if z.get("kind")}
    if "WINE" in dtype or (zone_kinds and zone_kinds == {"wine"}):
        return "wine_cooler"
    if "FREEZER" in dtype and "COMBINED" not in dtype and not (zone_kinds & {"fridge", "biofresh", "wine"}):
        return "freezer"
    if zone_kinds and zone_kinds == {"freezer"}:
        return "freezer"
    return "refrigerator"


def infer_scale(zones: Sequence[Mapping[str, Any]], fallback: str = "F") -> str:
    """Infer 'F' or 'C' from discovered zone temperature units."""
    for zone in zones:
        unit = str(zone.get("unit") or zone.get("raw_unit") or "").replace("°", "").strip().upper()
        if unit.startswith("C"):
            return "C"
        if unit.startswith("F"):
            return "F"
    return "C" if str(fallback).strip().upper() == "C" else "F"


def choose_room(
    rooms: Mapping[str, Mapping[str, Any]],
    *,
    nickname: str | None = None,
    explicit_room: str | None = None,
    existing_room: str | None = None,
) -> str:
    """Select the best matching room id from `devices.yaml`'s rooms map."""
    if explicit_room:
        if explicit_room not in rooms:
            avail = ", ".join(sorted(rooms))
            raise ValueError(f"unknown room {explicit_room!r} (available: {avail})")
        return explicit_room
    if existing_room and existing_room in rooms:
        return existing_room

    nick_words = _norm_words(nickname)
    if nick_words:
        padded = f" {nick_words} "
        candidates: list[tuple[int, str]] = []
        for room_id, meta in rooms.items():
            if room_id == "unassigned":
                continue
            phrases = {_norm_words(room_id.replace("_", " "))}
            label = meta.get("label") if isinstance(meta, Mapping) else None
            if isinstance(label, str) and label.strip():
                phrases.add(_norm_words(label))
            for phrase in phrases:
                if phrase and f" {phrase} " in padded:
                    candidates.append((len(phrase), room_id))
        if candidates:
            candidates.sort(key=lambda pair: (-pair[0], pair[1]))
            return candidates[0][1]

    if "kitchen" in rooms:
        return "kitchen"
    for room_id, meta in rooms.items():
        if isinstance(meta, Mapping) and str(meta.get("tag") or "").strip().lower() == "kitchen":
            return room_id
    if "unassigned" in rooms:
        return "unassigned"
    if rooms:
        return next(iter(rooms))
    return "unassigned"


def derive_device_id(
    room: str,
    *,
    nickname: str | None,
    kind: str,
    model: str | None,
    used_ids: set[str],
) -> str:
    """Derive a valid, non-redundant openHAB snake_case device id."""
    nick_slug = _slugify(nickname)
    room_slug = _slugify(room)
    if nick_slug:
        if room_slug and room_slug != "unassigned" and room_slug not in nick_slug:
            base = f"{room_slug}_{nick_slug}"
        else:
            base = nick_slug
    else:
        kind_slug = _slugify(kind) or "appliance"
        base = f"{room_slug}_{kind_slug}" if room_slug and room_slug != "unassigned" else kind_slug
        if model and base in used_ids:
            model_slug = _slugify(model)
            if model_slug:
                base = f"{base}_{model_slug}"

    if not base or not base[0].isalpha():
        base = f"liebherr_{base}" if base else "liebherr_appliance"
    base = base[:48].rstrip("_")

    candidate = base
    suffix = 2
    while candidate in used_ids:
        trim = base[: max(1, 48 - len(str(suffix)) - 1)].rstrip("_")
        candidate = f"{trim}_{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


def derive_display_name(
    *,
    nickname: str | None,
    kind: str,
    model: str | None,
    room_label: str | None,
) -> str:
    """Derive a clean human-friendly appliance display name."""
    if isinstance(nickname, str) and nickname.strip():
        return nickname.strip()
    kind_label = _KIND_LABELS.get(kind, "Appliance")
    if isinstance(room_label, str) and room_label.strip() and room_label.strip().lower() != "unassigned":
        return f"{room_label.strip()} {kind_label}"
    if isinstance(model, str) and model.strip():
        return f"Liebherr {model.strip()}"
    return f"Liebherr {kind_label}"


def _uses_liebherr(device: Mapping[str, Any]) -> bool:
    controls = device.get("controls")
    if not isinstance(controls, Mapping):
        return False
    return (
        "liebherr_cloud" in (controls.get("observe") or ())
        or "liebherr_cloud" in (controls.get("control") or ())
    )


def _match_existing_inventory_device(
    cloud_dev: Mapping[str, Any],
    existing_liebherr: Sequence[Mapping[str, Any]],
    existing_contracts: Mapping[str, liebherr_api.LiebherrDeviceContract],
    claimed_ids: set[str],
    total_cloud: int,
) -> Mapping[str, Any] | None:
    cid = str(cloud_dev.get("cloud_device_id") or "").strip()
    unclaimed = [d for d in existing_liebherr if str(d.get("id") or "") not in claimed_ids]
    if not unclaimed:
        return None

    # 1. Exact private contract cloud_device_id match.
    if cid:
        for dev in unclaimed:
            dev_id = str(dev["id"])
            contract = existing_contracts.get(dev_id)
            if contract is not None and contract.cloud_device_id == cid:
                return dev

    # 2. Exact normalized nickname match.
    cloud_nick = _norm_words(cloud_dev.get("nickname"))
    if cloud_nick:
        nick_hits = []
        for dev in unclaimed:
            cfg = (dev.get("config") or {}).get("liebherr_cloud") or {}
            cand_nicks = {_norm_words(cfg.get("nickname")), _norm_words(dev.get("name"))}
            if cloud_nick in cand_nicks:
                nick_hits.append(dev)
        if len(nick_hits) == 1:
            return nick_hits[0]

    # 3. Exact suggested_id match.
    suggested = str(cloud_dev.get("suggested_id") or "").strip()
    if suggested:
        for dev in unclaimed:
            if str(dev["id"]) == suggested:
                return dev

    # 4. Unambiguous 1-to-1 singleton fallback.
    if total_cloud == 1 and len(existing_liebherr) == 1 and len(unclaimed) == 1:
        return unclaimed[0]

    return None


def build_proposals(
    house_data: Mapping[str, Any],
    discovered_cloud: Sequence[Mapping[str, Any]],
    *,
    existing_contracts: Mapping[str, liebherr_api.LiebherrDeviceContract] | None = None,
    lan_hosts: Sequence[Mapping[str, Any]] = (),
    explicit_room: str | None = None,
    read_only: bool | None = None,
) -> list[ApplianceProposal]:
    """Map discovered Liebherr Cloud appliances to concrete devices.yaml proposals."""
    rooms = house_data.get("rooms") or {}
    all_devices = list(house_data.get("devices") or ())
    existing_liebherr = [d for d in all_devices if _uses_liebherr(d)]
    contracts = existing_contracts or {}

    used_ids: set[str] = {str(d["id"]) for d in all_devices if d.get("id")}
    used_macs: set[str] = {str(d["mac"]).lower() for d in all_devices if d.get("mac")}
    claimed_existing: set[str] = set()

    # Only assign LAN ip/mac automatically when there is an unambiguous 1-to-1 match.
    singleton_lan: Mapping[str, Any] | None = None
    if len(lan_hosts) == 1 and len(discovered_cloud) == 1:
        cand_mac = str(lan_hosts[0].get("mac") or "").lower()
        if cand_mac and cand_mac not in used_macs:
            singleton_lan = lan_hosts[0]

    proposals: list[ApplianceProposal] = []
    for dev in discovered_cloud:
        cid = str(dev.get("cloud_device_id") or "").strip()
        if not cid:
            raise ValueError("discovered appliance is missing cloud_device_id")
        zones = tuple(dict(z) for z in (dev.get("zones") or ()) if isinstance(z, Mapping))
        caps = tuple(str(c) for c in (dev.get("capabilities") or ()))
        device_type = str(dev.get("device_type") or "").strip() or None
        raw_model = str(dev.get("device_name") or "").strip() or None
        raw_nick = str(dev.get("nickname") or "").strip() or None
        inferred_kind = infer_kind(device_type, zones)
        inferred_scale = infer_scale(zones)
        hint = str(dev.get("cloud_id_hint") or liebherr_api.mask_cloud_id(cid) or "••••")

        existing = _match_existing_inventory_device(
            dev,
            existing_liebherr,
            contracts,
            claimed_existing,
            total_cloud=len(discovered_cloud),
        )

        if existing is not None:
            dev_id = str(existing["id"])
            claimed_existing.add(dev_id)
            room = choose_room(
                rooms,
                nickname=raw_nick,
                explicit_room=explicit_room,
                existing_room=str(existing.get("room") or ""),
            )
            kind = str(existing.get("kind") or inferred_kind)
            name = str(existing.get("name") or derive_display_name(
                nickname=raw_nick,
                kind=kind,
                model=raw_model,
                room_label=(rooms.get(room) or {}).get("label") if isinstance(rooms.get(room), Mapping) else None,
            ))
            model = raw_model or (str(existing.get("model") or "").strip() or None)
            existing_controls = existing.get("controls") or {}
            existing_writable = "liebherr_cloud" in (existing_controls.get("control") or ())
            writes_enabled = (not read_only) if read_only is not None else existing_writable
            existing_cfg = (existing.get("config") or {}).get("liebherr_cloud") or {}
            existing_scale = str(existing_cfg.get("scale") or "").strip().upper() or None
            existing_nick = str(existing_cfg.get("nickname") or "").strip() or None
            desired_nick = raw_nick or existing_nick
            desired_scale = inferred_scale if zones else (existing_scale or inferred_scale)

            changed = (
                room != str(existing.get("room") or "")
                or (model and model != existing.get("model"))
                or desired_scale != existing_scale
                or desired_nick != existing_nick
                or writes_enabled != existing_writable
            )
            existing_poll = existing_cfg.get("poll_interval_s")
            poll_interval_s = existing_poll if type(existing_poll) in (int, float) else None
            proposals.append(
                ApplianceProposal(
                    action="update" if changed else "unchanged",
                    device_id=dev_id,
                    room=room,
                    kind=kind,
                    name=name,
                    model=model,
                    scale=desired_scale,
                    nickname=desired_nick,
                    writes_enabled=writes_enabled,
                    cloud_device_id=cid,
                    cloud_id_hint=hint,
                    device_type=device_type,
                    zones=zones,
                    capabilities=caps,
                    ip=str(existing.get("ip") or "").strip() or None,
                    mac=str(existing.get("mac") or "").strip() or None,
                    poll_interval_s=poll_interval_s,
                )
            )
            continue

        room = choose_room(rooms, nickname=raw_nick, explicit_room=explicit_room)
        room_meta = rooms.get(room)
        room_label = room_meta.get("label") if isinstance(room_meta, Mapping) else None
        dev_id = derive_device_id(
            room,
            nickname=raw_nick,
            kind=inferred_kind,
            model=raw_model,
            used_ids=used_ids,
        )
        name = derive_display_name(
            nickname=raw_nick,
            kind=inferred_kind,
            model=raw_model,
            room_label=room_label if isinstance(room_label, str) else None,
        )
        writes_enabled = not bool(read_only)
        ip = str(singleton_lan.get("ip") or "").strip() or None if singleton_lan else None
        mac = str(singleton_lan.get("mac") or "").strip().lower() or None if singleton_lan else None
        proposals.append(
            ApplianceProposal(
                action="create",
                device_id=dev_id,
                room=room,
                kind=inferred_kind,
                name=name,
                model=raw_model,
                scale=inferred_scale,
                nickname=raw_nick,
                writes_enabled=writes_enabled,
                cloud_device_id=cid,
                cloud_id_hint=hint,
                device_type=device_type,
                zones=zones,
                capabilities=caps,
                ip=ip,
                mac=mac,
            )
        )

    return proposals


def _yaml_scalar(value: str) -> str:
    """Format a YAML scalar cleanly, quoting whenever needed to prevent ambiguity."""
    if not value or value != value.strip():
        return json.dumps(value, ensure_ascii=False)
    if value.lower() in _YAML_RESERVED:
        return json.dumps(value, ensure_ascii=False)
    if not _SAFE_PLAIN_RE.fullmatch(value):
        return json.dumps(value, ensure_ascii=False)
    try:
        float(value)
        return json.dumps(value, ensure_ascii=False)
    except ValueError:
        pass
    return value


def format_device_yaml(proposal: ApplianceProposal, *, indent: str = "  ") -> str:
    """Format one Liebherr appliance entry matching devices.yaml style."""
    field_indent = indent + "  "
    lines = [
        f"{indent}- id: {proposal.device_id}",
        f"{field_indent}room: {proposal.room}",
        f"{field_indent}kind: {proposal.kind}",
        f"{field_indent}make: Liebherr",
    ]
    if proposal.model:
        lines.append(f"{field_indent}model: {_yaml_scalar(proposal.model)}")
    lines.append(f"{field_indent}name: {_yaml_scalar(proposal.name)}")
    if proposal.ip:
        lines.append(f"{field_indent}ip: {proposal.ip}")
    if proposal.mac:
        lines.append(f"{field_indent}mac: {proposal.mac}")
    if proposal.writes_enabled:
        lines.append(f"{field_indent}controls: {{observe: [liebherr_cloud], control: [liebherr_cloud]}}")
    else:
        lines.append(f"{field_indent}controls: {{observe: [liebherr_cloud]}}")
    cfg_parts = [f"scale: {proposal.scale}"]
    if proposal.nickname:
        cfg_parts.append(f"nickname: {_yaml_scalar(proposal.nickname)}")
    if proposal.poll_interval_s is not None:
        cfg_parts.append(f"poll_interval_s: {proposal.poll_interval_s}")
    lines.append(f"{field_indent}config:")
    lines.append(f"{field_indent}  liebherr_cloud: {{{', '.join(cfg_parts)}}}")
    return "\n".join(lines)


def _find_devices_section_bounds(lines: list[str]) -> tuple[int, int, str]:
    """Return (devices_header_idx, insert_idx, list_item_indent)."""
    dev_start: int | None = None
    for idx, line in enumerate(lines):
        m = _TOP_KEY_RE.match(line)
        if m and m.group(1) == "devices":
            dev_start = idx
            break
    if dev_start is None:
        raise ValueError("devices.yaml has no top-level 'devices:' section")

    next_top = len(lines)
    for idx in range(dev_start + 1, len(lines)):
        if _TOP_KEY_RE.match(lines[idx]):
            next_top = idx
            break

    # Detect existing list item indent inside devices:
    item_indent = "  "
    for idx in range(dev_start + 1, next_top):
        m = _LIST_ID_RE.match(lines[idx])
        if m:
            item_indent = m.group(1)
            break

    # Walk backwards from next_top past blank lines and comments attached to the next section
    insert_at = next_top
    while insert_at > dev_start + 1:
        prev = lines[insert_at - 1]
        if prev.strip() == "" or prev.lstrip().startswith("#"):
            insert_at -= 1
        else:
            break
    return dev_start, insert_at, item_indent


def _update_existing_block(lines: list[str], dev_start: int, section_end: int, proposal: ApplianceProposal) -> list[str]:
    """Surgically update room, model, controls, and config.liebherr_cloud in one existing device block."""
    block_start: int | None = None
    item_indent = "  "
    for idx in range(dev_start + 1, section_end):
        m = _LIST_ID_RE.match(lines[idx])
        if m and m.group(2) == proposal.device_id:
            block_start = idx
            item_indent = m.group(1)
            break
    if block_start is None:
        raise ValueError(f"could not locate existing device block {proposal.device_id!r} in devices.yaml")

    block_end = section_end
    for idx in range(block_start + 1, section_end):
        m = _LIST_ID_RE.match(lines[idx])
        if m and len(m.group(1)) == len(item_indent):
            block_end = idx
            break
        if _TOP_KEY_RE.match(lines[idx]):
            block_end = idx
            break
    while block_end > block_start + 1 and (
        lines[block_end - 1].strip() == "" or lines[block_end - 1].lstrip().startswith("#")
    ):
        block_end -= 1

    block = list(lines[block_start:block_end])
    field_indent = item_indent + "  "
    for line in block[1:]:
        stripped = line.lstrip()
        if stripped and not stripped.startswith("#"):
            leading = line[: len(line) - len(stripped)]
            if len(leading) > len(item_indent):
                field_indent = leading
                break

    def _replace_or_insert_simple(key: str, formatted_val: str, after_keys: tuple[str, ...]) -> None:
        key_re = re.compile(rf"^{re.escape(field_indent)}{re.escape(key)}:")
        for i, line in enumerate(block):
            if key_re.match(line):
                block[i] = f"{field_indent}{key}: {formatted_val}"
                return
        # Insert after the first matching anchor key
        for anchor in after_keys:
            anc_re = re.compile(rf"^{re.escape(field_indent)}{re.escape(anchor)}:")
            for i, line in enumerate(block):
                if anc_re.match(line):
                    block.insert(i + 1, f"{field_indent}{key}: {formatted_val}")
                    return
        block.insert(1, f"{field_indent}{key}: {formatted_val}")

    _replace_or_insert_simple("room", proposal.room, ("id",))
    if proposal.model:
        _replace_or_insert_simple("model", _yaml_scalar(proposal.model), ("make", "kind", "room"))
    if proposal.name:
        _replace_or_insert_simple("name", _yaml_scalar(proposal.name), ("model", "make", "kind", "room"))

    # Replace controls: block (inline or multiline)
    ctrl_line = (
        f"{field_indent}controls: {{observe: [liebherr_cloud], control: [liebherr_cloud]}}"
        if proposal.writes_enabled
        else f"{field_indent}controls: {{observe: [liebherr_cloud]}}"
    )
    ctrl_re = re.compile(rf"^{re.escape(field_indent)}controls:")
    ctrl_idx = next((i for i, line in enumerate(block) if ctrl_re.match(line)), None)
    if ctrl_idx is not None:
        end_ctrl = ctrl_idx + 1
        while end_ctrl < len(block):
            nxt = block[end_ctrl]
            if nxt.strip() == "" or nxt.lstrip().startswith("#"):
                break
            if len(nxt) - len(nxt.lstrip()) > len(field_indent):
                end_ctrl += 1
            else:
                break
        block[ctrl_idx:end_ctrl] = [ctrl_line]
    else:
        block.append(ctrl_line)

    # Replace or insert config -> liebherr_cloud entry
    cfg_parts = [f"scale: {proposal.scale}"]
    if proposal.nickname:
        cfg_parts.append(f"nickname: {_yaml_scalar(proposal.nickname)}")
    if proposal.poll_interval_s is not None:
        cfg_parts.append(f"poll_interval_s: {proposal.poll_interval_s}")
    lh_cfg_line = f"{field_indent}  liebherr_cloud: {{{', '.join(cfg_parts)}}}"

    cfg_re = re.compile(rf"^{re.escape(field_indent)}config:")
    cfg_idx = next((i for i, line in enumerate(block) if cfg_re.match(line)), None)
    if cfg_idx is None:
        block.append(f"{field_indent}config:")
        block.append(lh_cfg_line)
    else:
        sub_indent_len = len(field_indent)
        lh_re = re.compile(rf"^{re.escape(field_indent)}\s+liebherr_cloud:")
        lh_idx: int | None = None
        cfg_end = cfg_idx + 1
        while cfg_end < len(block):
            nxt = block[cfg_end]
            if nxt.strip() == "" or nxt.lstrip().startswith("#"):
                break
            if len(nxt) - len(nxt.lstrip()) > sub_indent_len:
                if lh_idx is None and lh_re.match(nxt):
                    lh_idx = cfg_end
                cfg_end += 1
            else:
                break
        if lh_idx is not None:
            lh_lead = len(block[lh_idx]) - len(block[lh_idx].lstrip())
            lh_end = lh_idx + 1
            while lh_end < cfg_end:
                nxt = block[lh_end]
                if len(nxt) - len(nxt.lstrip()) > lh_lead:
                    lh_end += 1
                else:
                    break
            block[lh_idx:lh_end] = [f"{' ' * lh_lead}liebherr_cloud: {{{', '.join(cfg_parts)}}}"]
        else:
            block.insert(cfg_end, lh_cfg_line)

    return lines[:block_start] + block + lines[block_end:]


def render_updated_devices_yaml(
    original_text: str,
    proposals: Sequence[ApplianceProposal],
    *,
    has_existing_liebherr: bool = False,
) -> str:
    """Return updated devices.yaml text preserving all unrelated lines and comments."""
    eol = "\r\n" if "\r\n" in original_text else "\n"
    trailing_nl = original_text.endswith("\n")
    lines = original_text.splitlines()

    updates = [p for p in proposals if p.action == "update"]
    creates = [p for p in proposals if p.action == "create"]
    if not updates and not creates:
        return original_text

    for prop in updates:
        dev_start, section_end, _ = _find_devices_section_bounds(lines)
        lines = _update_existing_block(lines, dev_start, section_end, prop)

    if creates:
        dev_start, insert_at, item_indent = _find_devices_section_bounds(lines)
        # Handle empty `devices: []` cleanly
        if re.match(r"^devices:\s*\[\s*\]\s*(?:#.*)?$", lines[dev_start]):
            lines[dev_start] = "devices:"
        add_lines: list[str] = []
        if insert_at > dev_start + 1 and lines[insert_at - 1].strip() != "":
            add_lines.append("")
        if not has_existing_liebherr:
            add_lines.append(f"{item_indent}# Liebherr appliances (SmartDevice HomeAPI)")
        for idx, prop in enumerate(creates):
            if idx > 0:
                add_lines.append("")
            add_lines.extend(format_device_yaml(prop, indent=item_indent).splitlines())
        lines = lines[:insert_at] + add_lines + lines[insert_at:]

    rendered = eol.join(lines)
    if trailing_nl or rendered:
        rendered += eol
    return rendered


def apply_devices_yaml(
    house_path: Path,
    proposals: Sequence[ApplianceProposal],
    *,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Validate and atomically apply Liebherr appliance proposals to devices.yaml.

    Returns (changed, rendered_text). Raises ValueError without touching house_path
    if oh_inventory.validate() reports any problem.
    """
    original_text = house_path.read_text(encoding="utf-8")
    raw_house = oh_inventory.load(house_path)
    house_data = raw_house if isinstance(raw_house, Mapping) else {}
    has_existing = any(_uses_liebherr(d) for d in (house_data.get("devices") or ()))

    updated_text = render_updated_devices_yaml(
        original_text,
        proposals,
        has_existing_liebherr=has_existing,
    )
    changed = updated_text != original_text
    if not changed:
        return False, original_text

    # Mandatory validation gate on a temp copy before ever replacing devices.yaml.
    fd, tmp_name = tempfile.mkstemp(prefix=".devices-setup-", suffix=".yaml", dir=str(house_path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            mode = house_path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(updated_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        parsed = oh_inventory.load(tmp_path)
        problems = oh_inventory.validate(parsed)
        if problems:
            raise ValueError("updated devices.yaml failed validation:\n  - " + "\n  - ".join(problems))
        if dry_run:
            tmp_path.unlink(missing_ok=True)
            return True, updated_text
        os.replace(tmp_path, house_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return True, updated_text
