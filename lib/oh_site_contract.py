"""Compile server authority from inventory/providers, never browser presentation.

This module is pure: rendering and compilation make no network requests and
import no identity framework. Only factory() lazily imports RuntimeContract.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import oh_integrations as integrations
from oh_conf import Conf, House, is_guarded, parse_options
from oh_features import remote, remote_activity, remote_cameras, remote_diagnostics, remote_model, remote_system, routing

PRIVATE = re.compile(r"(?:^|_)(?:password|passwd|secret|token|psk|credential|authorization|auth)(?:_|$)", re.I)
TEXT = {"kind": "text", "max_length": 192, "pattern": r"[^\x00-\x1f\x7f-\x9f]{1,192}"}
#: The remote() points a room or device route commands.
POINTS = ("power", "input", "key", "volume", "mute")
PAIR_FIELDS = {"device", "integration", "label", "model", "room", "order", "status", "length", "chars", "again", "hint", "confirm", "result"}
#: Bounded raw setpoint range accepted by the gateway contract; the localhost
#: climate helper enforces each thermostat's verified private DeviceContract limits.
CLIMATE_SETPOINT_MIN = -5000
CLIMATE_SETPOINT_MAX = 10000


def readable(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)) and not PRIVATE.search(name) and (
        "_pairing" not in name or name.endswith(("_pairing_status", "_pairing_result")))


def capabilities(device: dict):
    """remote_model.provider(), with a copy of its control Items ({} without one)."""
    module, control = remote_model.provider(device)
    return module, copy.deepcopy(control or {})


def keys(module, device):
    provider = module.command_keys or module.keys
    values = provider(device) if provider else module.KEYS
    return sorted(key for key in values if isinstance(key, str)) if isinstance(values, (dict, tuple, list, set)) else []


def _state(name, item):
    if not readable(name):
        return None
    if name.endswith("_pairing_status"):
        return {"kind": "pairing_status"}
    if name.endswith("_pairing_result"):
        return {"kind": "pairing_result"}
    description = (item.get("metadata", {}).get("stateDescription", {}).get("config") or {})
    command = item.get("metadata", {}).get("commandDescription", {}).get("config") or {}
    options = [value for value, _ in parse_options(description.get("options") or command.get("options") or "") if value]
    if options:
        return {"kind": "enum", "values": options}
    kind = item.get("type", "")
    if kind == "Switch":
        return {"kind": "switch", "values": ["ON", "OFF"]}
    if kind == "Contact":
        return {"kind": "enum", "values": ["OPEN", "CLOSED"]}
    if kind == "Dimmer":
        # Its declared scale, else openHAB's own Dimmer range; never rescaled.
        return {"kind": "number", "min": description.get("min", 0), "max": description.get("max", 100)}
    if kind.startswith("Number"):
        return {"kind": "number", "min": description.get("min", -1e13), "max": description.get("max", 1e13)}
    if kind == "DateTime":
        return {"kind": "datetime"}
    if kind == "String" and "Status" in item.get("tags", ()) and {"Info", "App"} & set(item.get("tags", ())):
        # A title, an artist, an app: free text a Guest sees unless an Admin
        # turned that off (oh_identity.security.guests_see_text).
        return {**copy.deepcopy(TEXT), "free_text": True}
    # A declared String without a finite recipe is deliberately unreadable.
    return None


def _json_leaf(states, item, path, leaf):
    spec = states.setdefault(item, {"kind": "json", "fields": {
        "version": {"kind": "number", "min": 1, "max": 1},
        "observedAt": {"kind": "number", "min": 0, "max": 1e13}}})
    fields = spec["fields"]
    for key in path[:-1]:
        fields = fields.setdefault(str(key), {"kind": "object", "fields": {}})["fields"]
    fields[str(path[-1])] = copy.deepcopy(leaf)


def history(house: House, conf: Conf, rooms: dict, metrics_port: int | None = None) -> dict:
    """The room history the gateway serves (oh_identity.history): the House
    board's Rooms through the day timeline (oh_metrics.dashboards
    room_history), each zone named by its routing room, and the loopback
    port of the house's Prometheus, which the gateway asks."""
    import oh_metrics
    import oh_ports
    from oh_metrics import dashboards

    spec = dashboards.room_history(oh_metrics.exporter_map(house, conf))
    by_item = {room["source_item"]: ident for ident, room in rooms.items()}
    zones = [{"room": by_item[zone["item"]], **zone} for zone in spec["zones"] if zone["item"] in by_item]
    return {"port": oh_ports.checked("prometheus", metrics_port or oh_ports.DEFAULTS["prometheus"]),
            "zones": zones, "values": spec["values"], "labels": spec["labels"]}


def music(house: House, guards: dict, host: dict) -> dict:
    """The music the gateway serves (oh_identity.music): Music Assistant's
    loopback API port, the host's library names (oh_music.settings) and the
    house's speakers. A speaker is every device an integration says Music
    Assistant plays on (oh_integrations music(), the first in its
    order): its label, its room, its Music Assistant provider and what
    matches it to its player, its address, which Music Assistant's discovery
    is also given, and the routed rooms that command it, with its role in
    each (routing.guard_rooms), which lock it as they lock its audio page."""
    speakers = {}
    for device in house.devices:
        player = next((spec for module in integrations.defining("music") if (spec := module.music(device))), None)
        if player is None:
            continue
        speakers[device["id"]] = {"label": house.label(device), "room": device["room"],
                                  "room_label": house.room_label(device["room"]), **player,
                                  **({"ip": device["ip"]} if device.get("ip") else {}),
                                  "rooms": dict(guards.get(device["id"], {}))}
    return {"port": host["port"], "libraries": sorted(host["libraries"]), "speakers": speakers}


def climate(house: House, conf: Conf, metrics_port: int | None = None) -> dict | None:
    """The compiled climate contract (oh_identity.climate_api): loopback helper
    port, buildings, climate zones (from the climate() integration hook) and
    Prometheus port for climate history. None when the house has no climate devices."""
    import oh_ports

    buildings: dict[str, dict] = {}
    zones: dict[str, dict] = {}
    units = "F"
    by_id = {d["id"]: d for d in house.devices}
    for device in house.devices:
        desc = remote_model.climate_device(device)
        if not desc and device.get("kind") not in ("climate_gateway", "boiler", "climate_plant"):
            continue
        room_id = device["room"]
        via_dev = by_id.get(device.get("via")) if isinstance(device.get("via"), str) else None
        provider = (desc or {}).get("provider") or next(
            (name for phase in ("control", "observe") for name in ((device.get("controls") or {}).get(phase) or ())),
            "climate",
        )
        explicit_bldg = (
            (desc or {}).get("building")
            or ((device.get("config") or {}).get(provider) or {}).get("building")
            or (((via_dev.get("config") or {}).get(provider) or {}).get("building") if via_dev else None)
        )
        b_id = explicit_bldg or house.building_of(room_id) or "house"
        b_label = house.room_label(b_id) if b_id in house.rooms else b_id.replace("_", " ").title()
        b_entry = buildings.setdefault(b_id, {"id": b_id, "label": b_label, "provider": provider})
        if device.get("kind") == "climate_gateway":
            controls = device.get("controls") or {}
            if provider in (controls.get("control") or ()):
                b_entry["gateway_control"] = True
            if device.get("name") and not b_entry.get("gateway_name"):
                b_entry["gateway_name"] = str(device["name"])
        if not desc:
            continue
        scale = str(desc.get("scale") or "F").upper()
        if scale in ("F", "C"):
            units = scale
        zone_addr = desc.get("address") or ((device.get("config") or {}).get(provider) or {}).get("address")
        zones[device["id"]] = {
            "id": device["id"],
            "building": b_id,
            "room": room_id,
            "room_label": house.room_label(room_id),
            "label": str(device.get("name") or house.room_label(room_id) or device["id"]),
            "provider": provider,
            "model": str(device.get("model") or ""),
            **({"address": str(zone_addr).strip()} if isinstance(zone_addr, str) and zone_addr.strip() else {}),
            "scale": scale,
            "step": desc.get("step") or (1 if scale == "F" else 0.5),
            "emitter": str(desc["emitter"]) if desc.get("emitter") else None,
            "flooring": str(desc["flooring"]) if desc.get("flooring") else None,
            "modes": list(desc.get("modes") or ()),
            "hard_min": desc.get("hard_min", 45.0 if scale == "F" else 7.0),
            "hard_max": desc.get("hard_max", 85.0 if scale == "F" else 29.5),
            "hard_floor_max": desc.get("hard_floor_max"),
            "control": bool(desc.get("control", False)),
            "items": dict(desc.get("items") or {}),
        }
    if not zones and not buildings:
        return None
    return {
        "port": oh_ports.CLIMATE_PORT,
        "units": units,
        "buildings": buildings,
        "zones": zones,
        "history": {"port": oh_ports.checked("prometheus", metrics_port or oh_ports.DEFAULTS["prometheus"])},
    }


def appliances(house: House, conf: Conf, metrics_port: int | None = None) -> dict | None:
    """The compiled appliances contract (oh_identity.appliances_api): loopback
    helper port, appliance devices (from the appliance() integration hook) and
    Prometheus port for temperature history. None when the house has none."""
    import oh_ports

    devices: dict[str, dict] = {}
    units = "F"
    for device in house.devices:
        desc = remote_model.appliance_device(device)
        if not desc:
            continue
        room_id = device["room"]
        provider = str(desc.get("provider") or "appliance")
        scale = str(desc.get("scale") or "F").upper()
        if scale in ("F", "C"):
            units = scale
        devices[device["id"]] = {
            "id": device["id"],
            "room": room_id,
            "room_label": house.room_label(room_id),
            "label": str(device.get("name") or house.room_label(room_id) or device["id"]),
            "kind": str(device.get("kind") or "refrigerator"),
            "model": str(device.get("model") or ""),
            "provider": provider,
            "scale": scale if scale in ("F", "C") else "F",
            **({"nickname": str(desc["nickname"])} if desc.get("nickname") else {}),
            "poll_interval_s": int(desc.get("poll_interval_s") or 90),
            "control": bool(desc.get("control", False)),
            "items": dict(desc.get("items") or {}),
        }
    if not devices:
        return None
    return {
        "port": oh_ports.APPLIANCES_PORT,
        "units": units,
        "devices": devices,
        "history": {"port": oh_ports.checked("prometheus", metrics_port or oh_ports.DEFAULTS["prometheus"])},
    }


def power(house: House, conf: Conf, metrics_port: int | None = None) -> dict | None:
    """The compiled power contract (oh_identity.power_api): loopback helper
    port, smart plug devices (from the power() integration hook), and
    Prometheus port for switch/power history. None when the house has none."""
    import oh_ports

    devices: dict[str, dict] = {}
    for device in house.devices:
        desc = remote_model.power_device(device)
        if not desc:
            continue
        room_id = device["room"]
        provider = str(desc.get("provider") or "power")
        entry: dict = {
            "id": device["id"],
            "room": room_id,
            "room_label": house.room_label(room_id),
            "label": str(device.get("name") or house.room_label(room_id) or device["id"]),
            "kind": str(device.get("kind") or "smart_plug"),
            "model": str(device.get("model") or ""),
            "provider": provider,
            "version": str(desc.get("version") or "3.5"),
            "poll_interval_s": int(desc.get("poll_interval_s") or 30),
            "control": bool(desc.get("control", False)),
            "items": dict(desc.get("items") or {}),
        }
        if device.get("ip"):
            entry["ip"] = str(device["ip"])
        if desc.get("product_key"):
            entry["product_key"] = str(desc["product_key"])
        for opt in (
            "switch_dp", "current_dp", "power_dp", "voltage_dp", "energy_dp",
            "current_scale", "power_scale", "voltage_scale", "energy_scale",
            "expected_min_watts", "expected_max_watts",
        ):
            if opt in desc and desc[opt] is not None:
                entry[opt] = desc[opt]
        devices[device["id"]] = entry
    if not devices:
        return None
    return {
        "port": oh_ports.POWER_PORT,
        "devices": devices,
        "history": {"port": oh_ports.checked("prometheus", metrics_port or oh_ports.DEFAULTS["prometheus"])},
    }


def compile(house: House, conf: Conf, *, asset_root: Path | None = None, metrics_port: int | None = None,
            music_host: dict | None = None) -> dict:
    """Serializable RuntimeContract kwargs, derived only from server-side facts.
    metrics_port is the house's Prometheus port (host.yaml), else its default.
    music_host is a music host's {"port": Music Assistant's API port,
    "libraries": oh_music.settings' libraries}; the contract has music only
    with it."""
    devices = house.by_id
    route = house.data.get("routing") or {}
    room_specs = route.get("rooms") or {}
    table = routing.table(house) if room_specs else {"rooms": {}, "edid": None, "off": "off"}
    all_items = {name: item for file in conf.yaml.values() for name, item in file.items.items()}

    def commandable(name):
        item = all_items.get(name)
        if item is None:
            return False
        readonly = ((item.get("metadata") or {}).get("stateDescription") or {}).get("config", {}).get("readOnly") is True
        return (not is_guarded(item) or name in conf.executor_controls) and not readonly
    owner = {name: next((ident for ident in item.get("groups", ()) if ident in devices), None)
             for name, item in all_items.items()}
    states = {name: spec for name, item in all_items.items() if (spec := _state(name, item)) is not None}
    native = {ident: capabilities(device) for ident, device in devices.items()}
    # A known provider's keys may be observed without granting them in any room.
    for ident, (module, control) in native.items():
        item = control.get("key")
        if module and item in all_items and (allowed := keys(module, devices[ident])):
            states[item] = {"kind": "enum", "values": allowed}
    consumers = {ident: {room for room, spec in room_specs.items() if ident in spec["sources"]}
                 for ident in devices}
    plans, item_rooms = {}, {}
    for room, spec in table["rooms"].items():
        plans[room] = {}
        for choice in spec["choices"]:
            steps = [step for field in ("power", "choices", "inputs", "after") for step in spec[field][choice]]
            plans[room][choice] = steps
            for name, _ in steps:
                item_rooms.setdefault(name, set()).add(room)

    def resources(names):
        return sorted({"device:" + owner[name] for name in names if owner.get(name)})

    def affected_device(ident):
        result = set(consumers.get(ident, ()))
        for room, spec in room_specs.items():
            if any(stage.get("device") == ident for _, stage in routing.room_stage_specs(spec)):
                result.add(room)
        return result

    def control_spec(module, device, point, descriptor):
        """A remote() control point's typed action, its Item's state recorded
        as commanded; None for a point nobody may command."""
        if point not in POINTS:
            return None
        item = descriptor.get("item") if isinstance(descriptor, dict) else descriptor
        if not commandable(item) or not readable(item):
            return None
        if point in {"power", "mute"}:
            spec = {"kind": "switch", "values": ["ON", "OFF"]}
        elif point == "input":
            spec = {"kind": "enum", "values": [pair[0] for pair in descriptor["options"]]}
        elif point == "key":
            allowed = keys(module, device)
            if not allowed:
                return None
            spec = {"kind": "key", "values": allowed}
        else:
            # The device's own scale, as its integration declares it
            # (VOLUME): commands and readback alike, never capped or rescaled.
            spec = {"kind": "number", "min": descriptor["min"], "max": descriptor["max"], "step": descriptor["step"]}
            states[item] = {"kind": "number", "min": descriptor["min"], "max": descriptor["max"]}
        if point != "volume":
            states[item] = {"kind": "enum" if point == "key" else spec["kind"], "values": spec.get("values", [])}
        states[item]["commands"] = True
        if point == "volume" and (mode := descriptor.get("displayMode", {}).get("item")) and mode in all_items:
            states[mode] = {"kind": "enum", "values": ["absolute", "relative"]}
        return {**spec, "item": item, "resources": ["device:" + device["id"]]}

    def setting_spec(device, setting):
        """An audio() setting's typed action, its Item's state recorded as
        commanded (a choice reads its `reads` too); None for one nobody may
        command."""
        item = setting["item"]
        if not commandable(item) or not readable(item):
            return None
        kind = setting["kind"]
        if kind == "number":
            spec = {"kind": "number", "min": setting["min"], "max": setting["max"], "step": setting["step"]}
            states[item] = {"kind": "number", "min": setting["min"], "max": setting["max"]}
        else:
            spec = ({"kind": "switch", "values": ["ON", "OFF"]} if kind == "switch"
                    else {"kind": "enum", "values": [value for value, _ in setting["options"]]})
            states[item] = {**spec, "values": [*spec["values"], *(value for value, _ in setting.get("reads", ()))]}
        states[item]["commands"] = True
        return {**spec, "item": item, "resources": ["device:" + device["id"]]}

    guards = {ident: routing.guard_rooms(house, ident) for ident in devices} if room_specs else {}
    rooms = {}
    for room, entry in room_specs.items():
        actions = {}
        for ident in sorted(routing.targets(house, room)):
            device = devices[ident]
            module, control = native[ident]
            if not module:
                continue
            zone = next((stage.get("zone") for _, stage in routing.room_stage_specs(entry)
                         if stage.get("device") == ident), None)
            if zone is not None:
                # A zone stage supplies exact power/input; main-zone remote controls do not.
                staged = module.stage(device, zone) if module.stage else None
                control = {point: staged[point] for point in ("power", "input") if staged and staged.get(point)}
                if staged:
                    control["input"] = {"item": staged["input"], "options": [[value, value] for value in staged["inputs"]]}
            for point, descriptor in control.items():
                spec = control_spec(module, device, point, descriptor)
                if spec is None:
                    continue
                affected = item_rooms.get(spec["item"], set()) | consumers.get(ident, set())
                if point == "key":
                    affected |= affected_device(ident)
                spec["affected_rooms"] = sorted(affected | {room})
                # Another room that owns the device, locked, refuses it outright.
                if owners := sorted(r for r, role in guards[ident].items() if role == "own" and r != room):
                    spec["own_rooms"] = owners
                actions[ident + "." + point] = spec
        # Extra actions must exist as generated Items and carry finite generated options.
        for ident in set((entry.get("on_actions") or {})) | set(entry.get("off_actions") or {}):
            item = routing.action_item(devices, ident)
            descriptor = states.get(item)
            if not commandable(item) or not descriptor or descriptor.get("kind") != "enum":
                continue
            actions["control." + ident] = {**descriptor, "item": item, "affected_rooms": sorted(item_rooms.get(item, {room})),
                                           "resources": ["device:" + ident]}
        affected_by_value = {}
        for choice, steps in plans[room].items():
            affected = {room}
            for item, _ in steps:
                affected |= item_rooms.get(item, set())
            if choice != "off" and table.get("edid"):
                affected |= consumers.get(choice, set())
            affected_by_value[choice] = sorted(affected)
        actions["source"] = {"item": routing.item_name(room), "kind": "enum", "values": ["off", *entry["sources"]],
                             "resources": resources(name for steps in plans[room].values() for name, _ in steps),
                             "affected_by_value": affected_by_value}
        rooms[room] = {"sources": list(entry["sources"]), "source_item": routing.item_name(room), "actions": actions}
        diagnosis = table["rooms"][room].get("diagnosis")
        if diagnosis and diagnosis.get("item") in all_items:
            checks = diagnosis.get("checks", {})
            states[diagnosis["item"]] = {"kind": "json", "fields": {
                "version": {"kind": "number", "min": 1, "max": 1},
                "device": {"kind": "enum", "values": sorted({row["device"] for row in checks.values()})},
                "label": {"kind": "enum", "values": sorted({row.get("label", "") for row in checks.values()})},
                "model": {"kind": "enum", "values": sorted({row.get("model", "") for row in checks.values()})},
                "item": {"kind": "enum", "values": list(checks)},
                "action": {"kind": "enum", "values": list(routing.ACTIONS)},
                "reason": {"kind": "enum", "values": list(routing.REASONS)},
                "reported": {"kind": "enum", "nullable": True, "values": [None, *diagnosis["reported"]]}}}
            # The output a room's display was looked for on (no_display).
            outputs = sorted({row["output"] for row in checks.values() if "output" in row})
            if outputs:
                states[diagnosis["item"]]["fields"]["output"] = {"kind": "enum", "values": outputs}

    # Each audio page's and climate device's route (oh_identity.runtime):
    # audio pages take remote controls by point and settings by Item with
    # room guards; climate devices take climate_mode and climate_setpoint.
    contract_devices = {}
    for ident, device in devices.items():
        module, control = native[ident]
        page = remote_model.audio_page(device)
        if not module or not page:
            continue
        actions = {point: spec for point, descriptor in control.items()
                   if (spec := control_spec(module, device, point, descriptor))}
        actions.update({setting["item"]: spec for setting in page.get("settings", ())
                        if (spec := setting_spec(device, setting))})
        if actions:
            contract_devices[ident] = {"actions": actions, "rooms": guards.get(ident, {})}

    for ident, device in devices.items():
        desc = remote_model.climate_device(device)
        if not desc:
            continue
        items_map = desc.get("items") or {}
        actions = dict((contract_devices.get(ident) or {}).get("actions") or {})
        mode_item = items_map.get("mode")
        modes = [mode for mode in (desc.get("modes") or ()) if isinstance(mode, str)]
        if mode_item and modes and commandable(mode_item) and readable(mode_item):
            states[mode_item] = {"kind": "enum", "values": list(modes), "commands": True}
            actions["climate_mode"] = {"kind": "enum", "values": list(modes), "item": mode_item,
                                       "resources": ["device:" + ident]}
        setpoint_item = items_map.get("setpoint")
        if setpoint_item and commandable(setpoint_item) and readable(setpoint_item):
            states[setpoint_item] = {"kind": "number", "min": CLIMATE_SETPOINT_MIN,
                                     "max": CLIMATE_SETPOINT_MAX, "commands": True}
            actions["climate_setpoint"] = {"kind": "number", "min": CLIMATE_SETPOINT_MIN,
                                           "max": CLIMATE_SETPOINT_MAX, "step": 1,
                                           "item": setpoint_item, "resources": ["device:" + ident]}
        for sp_key, action_name in (
            ("heat_setpoint", "climate_heat_setpoint"),
            ("cool_setpoint", "climate_cool_setpoint"),
            ("floor_setpoint", "climate_floor_setpoint"),
        ):
            sp_item = items_map.get(sp_key)
            if sp_item and commandable(sp_item) and readable(sp_item):
                states[sp_item] = {"kind": "number", "min": CLIMATE_SETPOINT_MIN,
                                   "max": CLIMATE_SETPOINT_MAX, "commands": True}
                actions[action_name] = {"kind": "number", "min": CLIMATE_SETPOINT_MIN,
                                        "max": CLIMATE_SETPOINT_MAX, "step": 0.5,
                                        "item": sp_item, "resources": ["device:" + ident]}
        if actions:
            existing_rooms = dict((contract_devices.get(ident) or {}).get("rooms") or {})
            contract_devices[ident] = {"actions": actions, "rooms": existing_rooms}

    for description in remote_diagnostics.providers(house).values():
        for reading in description.get("readings", ()):
            item, path = reading.get("item"), reading.get("path")
            if item in all_items and isinstance(path, list) and path:
                _json_leaf(states, item, path, TEXT)
    pairings = {}
    for name, item in all_items.items():
        metadata = item.get("metadata", {}).get("pairing")
        if metadata:
            config = {key: copy.deepcopy(value) for key, value in metadata.get("config", {}).items() if key in PAIR_FIELDS}
            pairings[name] = {"value": metadata.get("value"), "config": config}
    cameras = remote_cameras.manifest(house, conf)
    camera_items, media = set(), remote_cameras.media(cameras)
    for camera in cameras["cameras"]:
        camera_items.update(name for name in camera.get("items", {}).values() if name in states)
    groups = {cameras["statusGroup"]: sorted(camera_items)} if cameras["cameras"] else {}
    # Subscription approval is not write authority. Derived controller commands
    # remain observable while only the typed room action catalogue can write.
    activity = remote_activity.manifest(house, conf)["items"]
    for name, description in activity.items():
        if not readable(name):
            continue
        if name not in states:
            options = list(description.get("options", {}))
            states[name] = {"kind": "enum", "values": options} if options else dict(TEXT)
        if states[name]["kind"] == "text":
            # Free text (a playback state, a transport's reply) is free text
            # whichever recipe it came by.
            states[name]["free_text"] = True
        if description.get("commands") and "_pairing" not in name:
            states[name]["commands"] = True
    # The build of the pages the gateway serves is the one they carry. An
    # install rewrites some of the assets it stages (oh_install.access), so
    # rendering them again here would not name the same bytes.
    if asset_root:
        page = Path(asset_root) / "index.html"
        build = remote.built(page.read_bytes()) if page.is_file() else None
    else:
        build = remote.built(conf.files[f"{remote.TARGET}/index.html"])
    assets = {name: {"private": name == "house.js" or name.endswith(".json")
                    or name.endswith(".html") and name != "access.html",
                    **({"admin": True} if name in remote_system.ADMIN_ASSETS else {})} for name in remote.FILES}
    compiled_climate = climate(house, conf, metrics_port)
    compiled_appliances = appliances(house, conf, metrics_port)
    compiled_power = power(house, conf, metrics_port)
    return {"rooms": rooms, "devices": contract_devices, "states": states, "routing": table,
            "house": copy.deepcopy(house.data), "assets": assets, "build": build,
            "asset_root": str(Path(asset_root).resolve()) if asset_root else None, "pairings": pairings, "groups": groups, "media": media,
            "views": views(house, rooms, activity, pairings), "history": history(house, conf, rooms, metrics_port),
            **({"music": music(house, guards, music_host)} if music_host is not None else {}),
            **({"climate": compiled_climate} if compiled_climate is not None else {}),
            **({"appliances": compiled_appliances} if compiled_appliances is not None else {}),
            **({"power": compiled_power} if compiled_power is not None else {})}


def views(house: House, rooms: dict, activity: dict, pairings: dict) -> dict:
    """The Items each client event stream view carries, by verb (oh_identity
    topics.VIEWS). The remote takes its rooms' Sources as stateupdated, since
    a choice ends at the next read-back even when it repeats the value, and
    every other Item it reads (house.js controls, problems, route problems,
    what each device plays and its audio page's Items) and the activity
    feed's Items as statechanged,
    with the feed's commands.
    Home and Topology take only the rooms' Sources; Pairing its status and
    result Items, whose repeated updates answer a code. The gateway keeps only
    public topics of these."""
    model = remote_model.build(house)
    sources = sorted(room["source_item"] for room in rooms.values())
    read = {room["routeProblem"] for room in model["rooms"]}
    for device in model["devices"].values():
        control = device.get("control") or {}
        read.update(control[field] for field in ("power", "mute") if isinstance(control.get(field), str))
        read.update(control[field]["item"] for field in ("volume", "input", "playback") if isinstance(control.get(field), dict))
        read.add(((control.get("volume") or {}).get("displayMode") or {}).get("item"))
        read.add(device.get("problem"))
        read.update((device.get("playing") or {}).values())
        page = device.get("audio") or {}
        read.add((page.get("state") or {}).get("item"))
        read.add(((page.get("state") or {}).get("silent") or {}).get("item"))
        for route in (page.get("state") or {}).get("route") or ():
            read.update((route["item"], (route.get("input") or {}).get("item")))
        read.update((page.get("track") or {}).values())
        for entry in (*page.get("settings", ()), *page.get("facts", ())):
            read.update((entry["item"], (entry.get("when") or {}).get("item")))
        climate = device.get("climate") or {}
        read.update((climate.get("items") or {}).values())
    read.update(name for name, description in activity.items() if description.get("states"))
    read.discard(None)
    status = {config[field] for spec in pairings.values() for config in (spec["config"],)
              for field in ("status", "result") if isinstance(config.get(field), str)}
    return {"remote": {"stateupdated": sources, "statechanged": sorted(read - set(sources)),
                       "command": sorted(name for name, description in activity.items() if description.get("commands"))},
            "home": {"statechanged": sources},
            "pair": {"stateupdated": sorted(status)}}


def factory(house: House, conf: Conf, **kwargs):
    """Lazy framework import: pure inventory/export tooling never needs Django."""
    from oh_identity.runtime import RuntimeContract
    return RuntimeContract(**compile(house, conf, **kwargs))
