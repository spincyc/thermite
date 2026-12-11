"""The remote page's model (house.js), derived from the house file alone.

Labels, ordering and room members come from the house file; control Items
and limits from the integration contracts. literal() reads a generated
house.js back as data, never evaluating it.
"""
from __future__ import annotations

import json
import re

import oh_integrations as integrations
from oh_conf import House
from oh_integrations import _commands
from . import playing, routing

GENERATED = "// Generated remote model; edit the house file, not this preview."
_TOKEN = re.compile(r'\s+|//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|[A-Za-z_$][\w$]*|-?\d+(?:\.\d+)?|[{}\[\]:,;=.]')
_FORBIDDEN = {"__proto__", "prototype", "constructor"}


def literal(text: str) -> dict:
    """Read exactly one assignment of JSON-like data, never evaluate JavaScript."""
    tokens = []
    cursor = 0
    for match in _TOKEN.finditer(text):
        if match.start() != cursor:
            raise ValueError("remote presentation contains executable or unsupported syntax")
        cursor = match.end()
        token = match.group()
        if not token.isspace() and not token.startswith(("//", "/*")):
            tokens.append(token)
    if cursor != len(text):
        raise ValueError("remote presentation contains unsupported syntax")
    if tokens[:4] != ["globalThis", ".", "REMOTE_HOUSE", "="]:
        raise ValueError("remote presentation must assign only REMOTE_HOUSE")
    pos = 4

    def take():
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError("incomplete remote presentation")
        item = tokens[pos]
        pos += 1
        return item

    def value():
        token = take()
        if token == "{":
            out = {}
            while tokens[pos] != "}":
                key = take()
                key = json.loads(key) if key.startswith('"') else key
                if not re.fullmatch(r"[\w$-]+", key) or key in _FORBIDDEN or key in out:
                    raise ValueError("unsafe or duplicate remote presentation key")
                if take() != ":":
                    raise ValueError("remote presentation accepts data properties only")
                out[key] = value()
                if tokens[pos] == "}":
                    break
                if take() != ",":
                    raise ValueError("invalid remote presentation object")
            take()
            return out
        if token == "[":
            out = []
            while tokens[pos] != "]":
                out.append(value())
                if tokens[pos] == "]":
                    break
                if take() != ",":
                    raise ValueError("invalid remote presentation array")
            take()
            return out
        if token.startswith('"') or token in {"null", "true", "false"} or re.fullmatch(r"-?\d+(?:\.\d+)?", token):
            return json.loads(token)
        raise ValueError("remote presentation accepts literal data only")

    try:
        result = value()
        if pos < len(tokens) and tokens[pos] == ";":
            pos += 1
        if pos != len(tokens) or not isinstance(result, dict):
            raise ValueError("remote presentation has extra statements")
        return result
    except (IndexError, json.JSONDecodeError) as exc:
        raise ValueError("invalid remote presentation data") from exc


BUILTIN_LAYOUTS: dict[str, dict] = {
    "pc": {
        "label": "Keyboard and mouse",
        "note": "{device} is a PC: use its own keyboard and mouse",
    },
    "ps5": {
        "label": "DualSense controller",
        "note": "thermite cannot drive {device}: use its own controller",
    },
}


def all_remote_layouts(device: dict | None = None) -> dict[str, dict]:
    """All remote button layout definitions declared by integrations plus built-ins."""
    collected: dict[str, dict] = {name: dict(spec) for name, spec in BUILTIN_LAYOUTS.items()}
    for module in integrations.defining("remote_layouts"):
        declared = module.remote_layouts(device)
        if declared:
            for name, spec in declared.items():
                collected[name] = spec
    return collected


def provider(device: dict) -> tuple[object | None, dict | None]:
    """Compose non-overlapping remote() control keys across all matching
    integrations in remote()'s hook order; the first matching integration
    provides the primary layout, and later integrations add any missing
    control keys without overriding higher-priority ones."""
    primary = None
    merged: dict = {}
    for module in integrations.defining("remote"):
        control = module.remote(device)
        if not control:
            continue
        if primary is None:
            primary = module
        for key, value in control.items():
            if key not in merged:
                merged[key] = value
    return (primary, merged) if primary is not None else (None, None)


def audio_page(device: dict) -> dict | None:
    """The first integration's (in audio()'s order) audio page for the
    device (oh_integrations audio()), beside its remote; None without one."""
    return next((page for module in integrations.defining("audio") if (page := module.audio(device))), None)


def climate_device(device: dict) -> dict | None:
    """The first integration's (in climate()'s order) room climate descriptor
    for the device (oh_integrations climate()); None without one."""
    return next((desc for module in integrations.defining("climate") if (desc := module.climate(device))), None)


def appliance_device(device: dict) -> dict | None:
    """The first integration's (in appliance()'s order) appliance descriptor
    for the device (oh_integrations appliance()); None without one."""
    return next((desc for module in integrations.defining("appliance") if (desc := module.appliance(device))), None)


def power_device(device: dict) -> dict | None:
    """The first integration's (in power()'s order) power descriptor
    for the device (oh_integrations power()); None without one."""
    return next((desc for module in integrations.defining("power") if (desc := module.power(device))), None)


def quiet_routes(house: House, ident: str) -> list[dict]:
    """The routes that feed a device and can carry it no sound: for each
    routed room whose `audio` it is and whose sources include some that
    carry a picture alone (routing's carries: display), {"room", "item": the
    room's Source Item, "is": those sources}, and "input": {"item": the
    device's input Item, "is": [the room's audio_input]} where the room
    names the input its route feeds. While a room reads one of those
    sources (and the device is on that input), whatever the device plays
    with no track named is no sound: an amplifier on the optical out of an
    HDMI switch that shows a computer."""
    device = house.by_id[ident]
    out = []
    for room, entry in ((house.data.get("routing") or {}).get("rooms") or {}).items():
        quiet = [source for source in entry.get("sources") or [] if routing.carried(entry, source) == "display"]
        if entry.get("audio") != ident or not quiet:
            continue
        found = {"room": room, "item": routing.item_name(room), "is": quiet}
        selector = (provider(device)[1] or {}).get("input") or {}
        if entry.get("audio_input") is not None and selector.get("item"):
            found["input"] = {"item": selector["item"], "is": [str(entry["audio_input"])]}
        out.append(found)
    return out


def capabilities(device: dict) -> tuple[dict | None, str | None, str | None]:
    module, control = provider(device)
    if module is not None:
        layout = module.remote_of(device) if module.remote_of else module.REMOTE_LAYOUT
        # Whichever script commands it keeps its problem Item, which need not
        # be the integration that gives it its remote (a receiver's HEOS rule).
        return control, layout, _commands.problem(device)
    for module in integrations.defining("remote_availability"):
        if module.remote_availability(device) is not None:
            return None, module.remote_of(device), None
    return None, "pc" if device["kind"] == "computer" else None, None


def build(house: House) -> dict:
    data = house.data
    route = data.get("routing") or {}
    devices = house.by_id
    passive = {disp.get("device") for room in (route.get("rooms") or {}).values()
               for disp in routing.room_displays(room) if disp.get("passive") is True}
    out = {"version": 1, "rooms": [], "sources": {}, "devices": {}, "initial": {}, "holdMs": routing.hold_ms(house)}
    for ident, device in devices.items():
        row = {"label": device.get("name") or device.get("model") or ident,
               "short": device.get("model") or device.get("name") or ident,
               "kind": device["kind"], "model": device.get("model") or ""}
        control, layout, problem = (None, None, None) if ident in passive else capabilities(device)
        if ident not in passive and layout:
            row["remote"] = layout
        if control:
            row["control"] = control
        if problem:
            row["problem"] = problem
        # What it plays (oh_features.playing): {"app", "title"} Items.
        if shown := playing.items(device):
            row["playing"] = shown
        # Its audio page: what audio() declares, where it is, and the routed
        # rooms that command it, each "own" (locked, it locks the page) or
        # "shared" (oh_features.routing.targets).
        if (page := audio_page(device)) and control:
            row["audio"] = {**page, "place": house.room_label(device["room"]),
                            "rooms": routing.guard_rooms(house, ident)}
            if page.get("state") and (quiet := quiet_routes(house, ident)):
                row["audio"]["state"] = {**page["state"], "route": quiet}
        if cdesc := climate_device(device):
            row["climate"] = cdesc
            if "problem" not in row and (cprob := (cdesc.get("items") or {}).get("problem")):
                row["problem"] = cprob
        availability = next((entry for module in integrations.defining("remote_availability")
                             if (entry := module.remote_availability(device)) is not None), None)
        if availability is not None:
            row["availability"] = availability
        out["devices"][ident] = row
    for ident, spec in (route.get("sources") or {}).items():
        if ident not in devices:
            continue
        device = out["devices"][ident]
        row = {"label": spec["label"], "kind": device["kind"], "model": device["model"]}
        if device.get("remote"):
            row["remote"] = device["remote"]
        out["sources"][ident] = row
    entries = route.get("rooms") or {}
    speakers = speaker_rooms(house, out["devices"])
    climate = climate_rooms(house, out["devices"])
    for ident, entry in entries.items():
        physical = entry.get("room", ident)
        sources = list(entry["sources"])
        displays = routing.room_displays(entry)
        display = displays[0].get("device") if displays else None
        # The room's own `audio`, else its receiver unless on a zone (whose
        # volume is the main zone's), else its soundbar, else its display (routing's docstring).
        receiver = entry.get("receiver") or {}
        soundbar = entry.get("soundbar") or {}
        candidates = [entry.get("audio"), None if receiver.get("zone") else receiver.get("device"),
                      None if soundbar.get("zone") else soundbar.get("device"), display]
        audio = next((d for d in candidates if d and "volume" in out["devices"][d].get("control", {})), None)
        covered = routing.covered_rooms(house, ident)
        members = [d for d, spec in devices.items() if spec["room"] in covered]
        row = {"id": ident, "label": routing.room_label(house, ident), "sources": sources,
               "display": display, "audio": audio, "devices": members,
               "speakers": speakers.pop(ident, []),
               "climate": climate.pop(ident, []),
               "holdMs": routing.room_hold_ms(house, ident),
               "routeProblem": routing.problem_item_name(ident)}
        if entry.get("audio_link") and entry.get("audio_input") and audio == entry.get("audio"):
            row["audioFeed"] = {"input": entry["audio_input"], "sources": [
                source for source in sources if routing.carried(entry, source) != "display"]}
        if physical != ident:
            row["room"] = physical
        out["rooms"].append(row)
    out["speakerRooms"] = [{"id": ident, "label": house.room_label(ident), "speakers": members}
                           for ident, members in speakers.items()]
    out["climateRooms"] = [{"id": ident, "label": house.room_label(ident), "climate": members}
                           for ident, members in climate.items() if members]
    used_layouts: dict[str, dict] = {}
    fallback_layouts = all_remote_layouts()
    for ident, row in out["devices"].items():
        layout_id = row.get("remote")
        if not layout_id or layout_id in used_layouts:
            continue
        device = devices.get(ident)
        declared = all_remote_layouts(device) if device is not None else fallback_layouts
        if layout_id in declared:
            used_layouts[layout_id] = declared[layout_id]
    for row in out["sources"].values():
        layout_id = row.get("remote")
        if layout_id and layout_id not in used_layouts and layout_id in fallback_layouts:
            used_layouts[layout_id] = fallback_layouts[layout_id]
    out["layouts"] = {"remotes": {rid: used_layouts[rid] for rid in sorted(used_layouts)}}
    return out


def speaker_rooms(house: House, rows: dict) -> dict[str, list[str]]:
    """The speakers each room listens to, by room ID: a routed room's are
    the audio-page devices it owns (routing.targets); a speaker no routed
    room owns is its own inventory room's, which is a room of speakers
    alone unless a routed room has its ID. In the house's order: routed
    rooms as routing lists them, then the others as `rooms` does."""
    data = house.data
    routed = list(((data.get("routing") or {}).get("rooms") or {}))
    rooms = {ident: [] for ident in routed}
    loose = {}
    for ident, row in rows.items():
        if "audio" not in row:
            continue
        owners = [room for room, role in routing.guard_rooms(house, ident).items() if role == "own"]
        for room in owners:
            rooms[room].append(ident)
        if not owners:
            home = next(d["room"] for d in house.devices if d["id"] == ident)
            (rooms[home] if home in rooms else loose.setdefault(home, [])).append(ident)
    order = list(data.get("rooms") or {})
    rooms.update(sorted(loose.items(), key=lambda entry: order.index(entry[0]) if entry[0] in order else len(order)))
    return rooms


def climate_rooms(house: House, rows: dict) -> dict[str, list[str]]:
    """The climate devices each room owns, by room ID: routed rooms collect
    climate devices in the rooms they cover, and any remaining climate device
    stays under its inventory room (forming climateRooms). Ordered as routed
    rooms first, then remaining rooms in inventory order."""
    data = house.data
    routed = list(((data.get("routing") or {}).get("rooms") or {}))
    rooms: dict[str, list[str]] = {ident: [] for ident in routed}
    covered_by = {ident: routing.covered_rooms(house, ident) for ident in routed}
    loose: dict[str, list[str]] = {}
    for ident, row in rows.items():
        if "climate" not in row:
            continue
        home = house.by_id[ident]["room"]
        owners = [room for room in routed if home == room] or [room for room in routed if home in covered_by[room]]
        if owners:
            for room in owners:
                rooms[room].append(ident)
        else:
            loose.setdefault(home, []).append(ident)
    order = list(data.get("rooms") or {})
    rooms.update(sorted(loose.items(), key=lambda entry: order.index(entry[0]) if entry[0] in order else len(order)))
    return rooms


def script(house: House) -> str:
    return GENERATED + "\nglobalThis.REMOTE_HOUSE = " + json.dumps(build(house), ensure_ascii=True, indent=2) + ";\n"
