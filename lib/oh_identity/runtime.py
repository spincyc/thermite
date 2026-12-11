"""Finite runtime contract and typed dispatcher. No caller chooses an upstream URL."""

import copy
import json
import math
import re
from pathlib import Path
from types import MappingProxyType
from contextlib import contextmanager, nullcontext

from . import trail
from .addresses import ROOM_ID
from .services import Problem

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
BUILD = re.compile(r"[0-9a-f]{16}")
# One list of credential words. Item-name segments and text words also
# refuse the short "auth" and "pin", which are only safe as whole words;
# JSON keys match any listed word as a substring (accessToken, pincode).
SENSITIVE_WORDS = ("authorization", "bearer", "cookie", "credential", "passwd", "password", "pincode", "psk", "secret", "token")
SECRET = re.compile(r"(?:^|_)(?:" + "|".join((*SENSITIVE_WORDS, "auth")) + r")(?:_|$)", re.I)
PAIR_STATES = {"unpaired", "paired", "checking", "code_shown", "repairing", "failed", "unavailable", "closed", "unreachable"}
UUID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
SENSITIVE_TEXT = re.compile(r"\b(?:" + "|".join((*SENSITIVE_WORDS, "pin")) + r")\b", re.I)
_adapter = None


def frozen(value):
    if isinstance(value, dict):
        return MappingProxyType({key: frozen(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(frozen(item) for item in value)
    return value


def plain(value):
    if isinstance(value, MappingProxyType):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [plain(item) for item in value]
    return value


def safe_item(name):
    return isinstance(name, str) and bool(NAME.fullmatch(name)) and not SECRET.search(name) and (
        "_pairing" not in name or name.endswith(("_pairing_status", "_pairing_result")))


def json_value(raw, schema, depth=0):
    """Projection recipes contain finite provider fields, never arbitrary key copies."""
    if depth > 8 or not hasattr(schema, "get"):
        return None
    kind = schema.get("kind")
    if kind == "object" and isinstance(raw, dict):
        result = {}
        for key, child in schema.get("fields", {}).items():
            if not isinstance(key, str) or any(word in key.lower() for word in SENSITIVE_WORDS) or key not in raw:
                continue
            if raw[key] is None and child.get("nullable") is True:
                result[key] = None
                continue
            value = json_value(raw[key], child, depth + 1)
            if value is not None:
                result[key] = value
        return result
    if kind == "number" and type(raw) in (float, int) and math.isfinite(raw) and schema.get("min", -1e13) <= raw <= schema.get("max", 1e13):
        return raw
    if kind == "boolean" and type(raw) is bool:
        return raw
    if kind == "enum" and type(raw) in (str, int) and raw in schema.get("values", ()):
        return raw
    if kind == "text" and isinstance(raw, str) and len(raw) <= min(schema.get("max_length", 200), 1000):
        pattern = schema.get("pattern")
        if pattern and raw.isprintable() and not SENSITIVE_TEXT.search(raw) and re.fullmatch(pattern, raw):
            return raw
    return None


def valid_history(history, rooms):
    """The compiled room history, refused unless every zone is a room of the
    contract with its own source Item, every value a number's word and every
    label plain text."""
    def text(value, size):
        return isinstance(value, str) and 0 < len(value) <= size and value.isprintable()
    try:
        zones, values, labels, port = history["zones"], history["values"], history["labels"], history["port"]
        ok = (set(history) == {"port", "zones", "values", "labels"} and type(port) is int and 1024 <= port <= 65535
              and isinstance(zones, list) and isinstance(values, dict) and isinstance(labels, dict)
              and all(isinstance(zone, dict) and set(zone) == {"room", "item", "label", "query"}
                      and zone["room"] in rooms and zone["item"] == rooms[zone["room"]]["source_item"]
                      and text(zone["label"], 200) and text(zone["query"], 20000) for zone in zones)
              and len({zone["room"] for zone in zones}) == len(zones)
              and all(re.fullmatch(r"-?[0-9]{1,6}", number) and (value is None or value in labels)
                      for number, value in values.items())
              and all(NAME.fullmatch(value) and text(label, 200) for value, label in labels.items()))
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError("Invalid runtime history contract")
    return history


#: A speaker's match keys (oh_site_contract.music): a Sonos UDN as Music
#: Assistant names the player, a MAC and an IPv4 or IPv6 address.
UDN = re.compile(r"RINCON_[0-9A-F]{12}01400")
MAC = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")


def valid_music(music, rooms):
    """The compiled music, refused unless its port is a listener's, every
    library a library name and every speaker a contract name with plain-text
    labels, a known provider, the keys that match it and only rooms of the
    contract."""
    import ipaddress

    from oh_music import LIBRARY

    def text(value):
        return isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable()

    def address(value):
        try:
            ipaddress.ip_address(value)
            return True
        except (TypeError, ValueError):
            return False

    def speaker(ident, spec):
        keys = set(spec) - {"label", "room", "room_label", "provider", "rooms"}
        return (NAME.fullmatch(ident) and text(spec["label"]) and ROOM_ID.fullmatch(spec["room"])
                and text(spec["room_label"]) and isinstance(spec["rooms"], dict)
                and all(room in rooms and role in ("own", "shared") for room, role in spec["rooms"].items())
                and ("ip" not in spec or address(spec["ip"]))
                and (spec["provider"] == "sonos" and keys - {"ip"} == {"udn"} and UDN.fullmatch(spec["udn"])
                     or spec["provider"] == "wiim" and keys and keys <= {"mac", "ip"}
                     and ("mac" not in spec or MAC.fullmatch(spec["mac"]))))
    try:
        port, libraries, speakers = music["port"], music["libraries"], music["speakers"]
        ok = (set(music) == {"port", "libraries", "speakers"} and type(port) is int and 1024 <= port <= 65535
              and isinstance(libraries, list) and all(isinstance(name, str) and LIBRARY.fullmatch(name) for name in libraries)
              and len(set(libraries)) == len(libraries) and isinstance(speakers, dict)
              and all(isinstance(spec, dict) and speaker(ident, spec) for ident, spec in speakers.items()))
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError("Invalid runtime music contract")
    return music


def valid_climate(climate):
    """The compiled climate contract: climate helper loopback port, known
    buildings, known climate zones and optional Prometheus climate history."""
    def text(value, limit=200):
        return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()

    try:
        port = climate["port"]
        buildings = climate["buildings"]
        zones = climate["zones"]
        history = climate.get("history")
        ok = (set(climate) <= {"port", "buildings", "zones", "history", "units"}
              and type(port) is int and 1024 <= port <= 65535
              and isinstance(buildings, dict) and isinstance(zones, dict)
              and all(NAME.fullmatch(ident) and isinstance(spec, dict) and text(spec.get("label"))
                      for ident, spec in buildings.items())
              and all(NAME.fullmatch(ident) and isinstance(spec, dict) and text(spec.get("label"))
                      and isinstance(spec.get("room"), str) and ROOM_ID.fullmatch(spec["room"])
                      for ident, spec in zones.items())
              and (history is None or (isinstance(history, dict)
                                       and type(history.get("port")) is int
                                       and 1024 <= history["port"] <= 65535)))
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError("Invalid runtime climate contract")
    return climate


def valid_appliances(appliances):
    """The compiled appliances contract: appliances helper loopback port, known
    appliance devices and optional Prometheus appliance history."""
    def text(value, limit=200):
        return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()

    try:
        port = appliances["port"]
        devices = appliances["devices"]
        history = appliances.get("history")
        ok = (set(appliances) <= {"port", "devices", "history", "units"}
              and type(port) is int and 1024 <= port <= 65535
              and isinstance(devices, dict)
              and all(NAME.fullmatch(ident) and isinstance(spec, dict) and text(spec.get("label"))
                      and isinstance(spec.get("room"), str) and ROOM_ID.fullmatch(spec["room"])
                      for ident, spec in devices.items())
              and (history is None or (isinstance(history, dict)
                                       and type(history.get("port")) is int
                                       and 1024 <= history["port"] <= 65535)))
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError("Invalid runtime appliances contract")
    return appliances


def valid_power(power):
    """The compiled power contract: power helper loopback port, known smart
    plug devices and optional Prometheus power history."""
    def text(value, limit=200):
        return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()

    try:
        port = power["port"]
        devices = power["devices"]
        history = power.get("history")
        ok = (set(power) <= {"port", "devices", "history"}
              and type(port) is int and 1024 <= port <= 65535
              and isinstance(devices, dict)
              and all(NAME.fullmatch(ident) and isinstance(spec, dict) and text(spec.get("label"))
                      and isinstance(spec.get("room"), str) and ROOM_ID.fullmatch(spec["room"])
                      for ident, spec in devices.items())
              and (history is None or (isinstance(history, dict)
                                       and type(history.get("port")) is int
                                       and 1024 <= history["port"] <= 65535)))
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError("Invalid runtime power contract")
    return power


class RuntimeContract:
    """Compiled server-side facts, independent of browser-provided manifests.

    rooms: id -> {sources, source_item, actions: action -> typed Item spec}.
    devices: an audio page's device id -> {actions: action -> typed Item
    spec, rooms: {routed room: "own" | "shared"}} (oh_site_contract).
    states: Item -> {kind, values/fields}; assets: basename -> {private}.
    build: the build the served pages carry (oh_features.remote.build_id),
    which each stream's snapshot repeats, or None for assets without one.
    views: client stream view -> {verb: [Item, ...]}; topics.views() keeps
    only public topics, and derives views for a contract without them.
    history: the room history's Prometheus port, zones, values and labels
    (oh_site_contract.history, served by oh_identity.history), or None for
    a contract compiled without it.
    music: Music Assistant's port, the library names and the speakers
    (oh_site_contract.music, served by oh_identity.music), or None for a
    host without music.
    Source action is derived from source_item; other actions are explicit.
    """

    def __init__(self, rooms, states=None, routing=None, house=None, assets=None, asset_root=None,
                 pairings=None, groups=None, media=None, views=None, history=None, devices=None, music=None,
                 climate=None, appliances=None, power=None, build=None):
        data = copy.deepcopy(dict(rooms))
        reads = copy.deepcopy(states or {})
        for ident, room in data.items():
            if not isinstance(ident, str) or not ROOM_ID.fullmatch(ident) or not NAME.fullmatch(room["source_item"]):
                raise ValueError("Invalid runtime room contract")
            source_action = room.setdefault("actions", {}).setdefault("source", {})
            source_action.update(item=room["source_item"], kind="enum", values=["off", *room["sources"]])
            source_action.setdefault("resources", room.get("resources", [room["source_item"]]))
            reads.setdefault(room["source_item"], {"kind": "enum", "values": ["off", *room["sources"]]})
        self.rooms = frozen(data)
        machines = copy.deepcopy(dict(devices or {}))
        for ident, device in machines.items():
            guards = device.get("rooms", {}) if isinstance(device, dict) else None
            if (not isinstance(ident, str) or not NAME.fullmatch(ident) or not isinstance(guards, dict)
                    or not isinstance(device.get("actions"), dict)
                    or any(room not in data or role not in ("own", "shared") for room, role in guards.items())):
                raise ValueError("Invalid runtime device contract")
        self.devices = frozen(machines)
        self.states = frozen({name: spec for name, spec in reads.items() if safe_item(name)})
        self.routing = frozen(copy.deepcopy(routing or {}))
        self.house = frozen(copy.deepcopy(house or {}))
        self.assets = frozen(copy.deepcopy(assets or {}))
        self.asset_root = Path(asset_root).resolve() if asset_root else None
        if build is not None and not (isinstance(build, str) and BUILD.fullmatch(build)):
            raise ValueError("Invalid runtime build contract")
        self.build = build
        self.pairings = frozen(copy.deepcopy(pairings or {}))
        self.groups = frozen(copy.deepcopy(groups or {}))
        self.media = frozen(copy.deepcopy(media or {}))
        views = copy.deepcopy(views or {})
        if not isinstance(views, dict) or any(not isinstance(spec, dict) or any(
                not isinstance(items, list) or not all(isinstance(item, str) for item in items) for items in spec.values())
                for spec in views.values()):
            raise ValueError("Invalid runtime view contract")
        self.views = frozen(views)
        self.history = frozen(valid_history(copy.deepcopy(history), data)) if history is not None else None
        self.music = frozen(valid_music(copy.deepcopy(music), data)) if music is not None else None
        self.climate = frozen(valid_climate(copy.deepcopy(climate))) if climate is not None else None
        self.appliances = frozen(valid_appliances(copy.deepcopy(appliances))) if appliances is not None else None
        self.power = frozen(valid_power(copy.deepcopy(power))) if power is not None else None
        # Pre-compute plain views once at contract construction instead of
        # recursively deep-copying the whole house on every command or poll.
        self._plain_routing = plain(self.routing)
        self._plain_house = plain(self.house)
        self._policy_contract = {
            "rooms": {key: {"sources": list(value["sources"])} for key, value in self.rooms.items()},
            "routing": self._plain_routing,
            "house": self._plain_house,
        }

    def policy_contract(self):
        return dict(self._policy_contract)

    def command(self, room_id, action, value):
        room = self.rooms.get(room_id)
        spec = room and room["actions"].get(action)
        self.checked(spec, value)
        affected = tuple(spec.get("affected_by_value", {}).get(str(value), spec.get("affected_rooms", (room_id,))))
        if any(ident not in self.rooms for ident in (*affected, *spec.get("own_rooms", ()))):
            raise Problem("invalid_contract", 503)
        return spec["item"], str(value), affected

    def device_command(self, device_id, action, value):
        """(Item, value, {routed room: role}) of a command on a device's own
        route (audio page or climate device), checked as a room's is."""
        device = self.devices.get(device_id)
        spec = device and device["actions"].get(action)
        self.checked(spec, value)
        return spec["item"], str(value), dict(device["rooms"])

    @staticmethod
    def checked(spec, value):
        """Refuse an action no spec names or a value its spec does not take."""
        if not spec or not safe_item(spec.get("item")):
            raise Problem("unknown_action", 404)
        kind = spec.get("kind")
        if kind in {"enum", "switch", "key"}:
            if not isinstance(value, str) or value not in spec.get("values", ()):
                raise Problem("invalid_command")
        elif kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise Problem("invalid_command")
            low, high, step = spec.get("min", 0), spec["max"], spec.get("step", 1)
            if not low <= value <= high or abs((value - low) / step - round((value - low) / step)) > 1e-7:
                raise Problem("invalid_command")
        else:
            raise Problem("unknown_action", 404)


def project(name, value, spec):
    """Bound free text (TEXT) and fail closed for credential-bearing
    snapshots/results."""
    if not safe_item(name):
        raise Problem("not_found", 404)
    if not isinstance(value, str):
        return "UNDEF"
    if len(value) > 65536:
        return "UNDEF"
    if value in ("NULL", "UNDEF"):
        return value
    kind = spec.get("kind")
    if kind == "json":
        try:
            raw = json.loads(value, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
            result = json_value(raw, {"kind": "object", "fields": spec.get("fields", {})})
        except (ValueError, RecursionError):
            result = None
        return json.dumps(result, separators=(",", ":"), allow_nan=False) if result else "UNDEF"
    if kind == "text":
        return json_value(value, spec) or "UNDEF"
    if kind in {"enum", "switch"}:
        return value if value in spec.get("values", ("ON", "OFF")) else "UNDEF"
    if kind == "number":
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "UNDEF"
        return str(value) if math.isfinite(number) and spec.get("min", 0) <= number <= spec.get("max", 100) else "UNDEF"
    if kind == "datetime":
        from django.utils.dateparse import parse_datetime
        try:
            date = parse_datetime(value)
        except ValueError:
            date = None
        return date.isoformat() if date and date.tzinfo else "UNDEF"
    if kind == "pairing_status":
        return value if value in PAIR_STATES else "UNDEF"
    if kind == "pairing_result":
        try:
            raw = json.loads(value)
        except (TypeError, ValueError):
            return "UNDEF"
        if not isinstance(raw, dict) or not isinstance(raw.get("state"), str) or raw["state"] not in PAIR_STATES:
            return "UNDEF"
        result = {"state": raw["state"]}
        if isinstance(raw.get("id"), str) and UUID.fullmatch(raw["id"]):
            result["id"] = raw["id"]
        error = raw.get("error")
        if isinstance(error, dict) and type(error.get("code")) is int and error["code"] in {1, 2, 3, 5, 7, 12, 15, 400, 401, 403, 404, 408, 500, 503}:
            result["error"] = {"code": error["code"]}
            for field in ("api",):
                if type(error.get(field)) is bool:
                    result["error"][field] = error[field]
            if type(error.get("http")) is int and 100 <= error["http"] <= 599:
                result["error"]["http"] = error["http"]
        return json.dumps(result, separators=(",", ":"))
    # Arbitrary String Items must never become a plaintext data/log proxy.
    return "UNDEF"


class RuntimeAdapter:
    def __init__(self, contract, transport, policy=None, command_lock=None):
        self.contract, self.transport = contract, transport
        self.policy = policy
        # Root composition supplies the same room/resource lock authority as the worker.
        self.command_lock = command_lock or (lambda rooms, resources: nullcontext())
        self._plans = {}

    def allowed(self, room_id, command=None, code="room_locked"):
        """Every principal controls unlocked rooms; only a room's policy refuses."""
        if room_id not in self.contract.rooms:
            raise Problem("unknown_room", 404)
        self.check_policy(room_id, command, code)

    def _plan(self, room, choice):
        key = (id(self.contract), room, choice)
        if key not in self._plans:
            self._plans[key] = self.policy.expected_plan(self.contract._plain_house, room, choice)
        return self._plans[key]

    def _disturbs(self, command, held_room, desired):
        """Whether a command made elsewhere would change what a locked room
        holds: a source route setting a field the held route needs to
        another value, or any command to a device the held route uses."""
        room, action, value, resources = command
        if desired is None or not hasattr(self.policy, "expected_plan"):
            return True  # without a route to compare, a lock protects every room the contract names
        try:
            held = self._plan(held_room, desired)
            if room is not None and action == "source":
                return bool(self.policy.conflicts(self._plan(room, value), [held]))
            return bool(set(resources) & set(held.resources))
        except Exception:
            return True

    def check_policy(self, room_id, command=None, code="room_locked"):
        """`command` (room, action, value, resources) names a command made
        elsewhere (room None: on a device's page); the lock then refuses only
        what would disturb it (device_locked). Without one, the lock refuses
        outright with `code`: room_locked for the room's own command,
        device_locked for a device it owns, commanded from elsewhere."""
        from django.utils import timezone
        from oh_room_policy import active
        from .models import RoomPolicy
        saved = RoomPolicy.objects.filter(room_id=room_id).first()
        if not saved or not active(saved.config):
            return
        # A persisted enabled policy cannot silently become unenforced if engine missing.
        if not self.policy:
            trail.policy_unavailable("command", room_id, None)
            raise Problem("policy_unavailable", 503)
        try:
            config = self.policy.validate(saved.config, room_id, self.contract.policy_contract())
            answer = self.policy.authorize(config, timezone.now())
        except Exception as error:
            trail.policy_unavailable("command", room_id, error)
            raise Problem("policy_unavailable", 503) from None
        if not answer.get("allowed"):
            if command is None:
                refusal = Problem(code, 423)
            elif self._disturbs(command, room_id, answer.get("desired")):
                refusal = Problem("device_locked", 423)
            else:
                return
            # For the command's trail only; the response is unchanged.
            refusal.lock = ("manual" if answer.get("reason") == "manual_lock" else "schedule", room_id)
            raise refusal

    def dispatch(self, user, room_id, action, value, *, origin=None):
        """origin (trail.Origin) says where the command came from; a valid
        command gets one journal line however it ends."""
        item, command, affected = self.contract.command(room_id, action, value)
        spec = self.contract.rooms[room_id]["actions"][action]
        resources = tuple(spec.get("resources", (item,)))
        # Other rooms that own the device: locked, each refuses it outright.
        own = tuple(spec.get("own_rooms", ()))
        with trail.Command(origin, user, room=room_id, action=action, item=item, value=command) as record:
            with self.command_lock(tuple(sorted({room_id, *affected, *own})), resources):
                return self._dispatch(user, room_id, action, item, command, affected, own, resources, record)

    def _dispatch(self, user, room_id, action, item, command, affected, own, resources, record):
        from .auth import revalidate
        # After the lock wait and before I/O: a queued stale principal is insufficient.
        revalidate(user)
        self.allowed(room_id)
        for ident in own:
            self.allowed(ident, code="device_locked")
        for ident in dict.fromkeys(affected):
            if ident != room_id and ident not in own:
                self.allowed(ident, (room_id, action, command, resources))
        self._send(item, command, record)
        return {"accepted": True, "room": room_id, "action": action}

    def dispatch_device(self, user, device_id, action, value, *, origin=None):
        """A command on a device's audio page or climate control. Audio pages
        follow each routed room's lock; climate commands require climate.control
        (an authenticated Member or Admin, never a LAN Guest)."""
        if isinstance(action, str) and action.startswith("climate_"):
            from .security import permissions
            if "climate.control" not in permissions(user):
                raise Problem("login_required", 401) if getattr(user, "is_guest", False) else Problem("climate_forbidden", 403)
        item, command, rooms = self.contract.device_command(device_id, action, value)
        spec = self.contract.devices[device_id]["actions"][action]
        resources = tuple(spec.get("resources", (item,)))
        record = trail.Command(origin, user, room=None, device=device_id, action=action, item=item, value=command)
        with record, self.device_guard(user, rooms, action, command, resources):
            self._send(item, command, record)
        return {"accepted": True, "device": device_id, "action": action}

    @contextmanager
    def device_guard(self, user, rooms, action, command, resources):
        """The block of a command on a device, for dispatch_device and a
        speaker's music (oh_identity.music): it runs holding the locks of
        the routed rooms that command the device ({room: "own" | "shared"})
        and of its resources, once the principal is still valid and each
        room allows it. A room that owns the device refuses it while
        locked; one that shares it refuses only what would disturb its held
        route. Either refusal is device_locked."""
        with self.command_lock(tuple(sorted(rooms)), resources):
            from .auth import revalidate
            # After the lock wait and before I/O, as a room's command.
            revalidate(user)
            for room, role in sorted(rooms.items()):
                self.allowed(room, None if role == "own" else (None, action, command, resources), "device_locked")
            yield

    def _send(self, item, command, record):
        try:
            self.transport.command(item, command, source=record.source)
        except Exception as error:
            record.cause = trail.cause(error)
            raise Problem("runtime_unavailable", 502) from None

    def read(self, item):
        spec = self.contract.states.get(item)
        if spec is None:
            raise Problem("not_found", 404)
        try:
            value = self.transport.read(item)
        except Exception:
            raise Problem("runtime_unavailable", 502) from None
        return project(item, value, spec)

    def pairing_list(self):
        entries = []
        wanted = []
        for item, metadata in self.contract.pairings.items():
            spec = plain(metadata)
            config = spec.get("config", {})
            names = [name for field in ("status", "result")
                     if (name := config.get(field)) in self.contract.states]
            entries.append((item, spec, names))
            wanted.extend(names)
        projected = {}
        if wanted:
            unique = list(dict.fromkeys(wanted))
            bulk = getattr(self.transport, "states", None)
            if callable(bulk):
                try:
                    raw = bulk(unique)
                except Exception:
                    raise Problem("runtime_unavailable", 502) from None
                for name in unique:
                    projected[name] = project(name, raw.get(name, "NULL"), self.contract.states[name])
            else:
                for name in unique:
                    projected[name] = self.read(name)
        result = []
        for item, spec, names in entries:
            # The command Item's state is deliberately never read or forwarded.
            result.append({"name": item, "state": "NULL", "metadata": {"pairing": spec}})
            for name in names:
                result.append({"name": name, "state": projected[name]})
        return result

    def pairing_command(self, item, value):
        """REQUEST/AGAIN/CANCEL or a code matching the Item's pairing metadata."""
        spec = self.contract.pairings.get(item)
        if not spec or not isinstance(value, str):
            raise Problem("not_found", 404)
        config = spec.get("config", {})
        length, chars = config.get("length"), config.get("chars")
        character_class = {"digits": "0-9", "hex": "0-9A-Fa-f"}.get(chars)
        code = type(length) is int and 1 <= length <= 16 and character_class and re.fullmatch("[" + character_class + "]{" + str(length) + "}", value)
        if value not in {"REQUEST", "AGAIN", "CANCEL"} and not code:
            raise Problem("invalid_pairing_command")

    def pair(self, user, item, value, *, origin=None):
        # Pairing has effects outside ordinary room commands, so it holds
        # every room's lock while it runs.
        # Callers validate first; nothing unauthorized waits on every room lock.
        self.pairing_command(item, value)
        # The trail never names the value: it may be a pairing code.
        with trail.Command(origin, user, room=None, action="pair", item=item, value=value, private=True) as record:
            with self.command_lock(tuple(sorted(self.contract.rooms)), ()):
                return self._pair(user, item, value, record)

    def _pair(self, user, item, value, record):
        from .models import User
        from .services import is_admin
        from .auth import revalidate
        revalidate(user)
        fresh = User.objects.filter(pk=user.pk).first()
        if fresh is None or fresh.auth_revision != user.auth_revision or not is_admin(fresh):
            raise Problem("forbidden", 403)
        try:
            self.transport.command(item, value, source=record.source)
        except Exception as error:
            record.cause = trail.cause(error)
            raise Problem("runtime_unavailable", 502) from None
        # Neither acknowledgement nor audit echoes the submitted code.
        return {"accepted": True}

    def group(self, name):
        names = self.contract.groups.get(name)
        if names is None:
            raise Problem("not_found", 404)
        try:
            raw = self.transport.group(name)
        except Exception:
            raise Problem("runtime_unavailable", 502) from None
        members = raw.get("members", []) if isinstance(raw, dict) else []
        states = {row.get("name"): row.get("state") for row in members[:1000]
                  if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"] in names}
        return {"name": name, "members": [{"name": item, "state": project(item, states.get(item, "NULL"), self.contract.states[item])}
                                          for item in names if item in self.contract.states]}

    def media(self, resource, method, body=b""):
        spec = self.contract.media.get(resource)
        if not spec or resource.startswith("//") or "?" in resource or "#" in resource:
            raise Problem("not_found", 404)
        kind = spec.get("kind")
        if kind == "snapshot" and method == "GET":
            expected, maximum = {"image/jpeg", "image/png"}, 4 * 1024 * 1024
        elif kind == "sdp" and method == "POST":
            try:
                offer = body.decode("ascii")
            except UnicodeError:
                raise Problem("invalid_sdp") from None
            lines = offer.replace("\r\n", "\n").split("\n")
            media = [line for line in lines if line.startswith("m=")]
            if len(body) > 65536 or not offer.startswith("v=0") or len(media) != 1 or not media[0].startswith("m=video ") or not any(line == "a=recvonly" for line in lines) or any(line in {"a=sendrecv", "a=sendonly"} for line in lines):
                raise Problem("invalid_sdp")
            expected, maximum = {"application/sdp"}, 65536
        else:
            raise Problem("method_not_allowed", 405)
        try:
            content_type, data = self.transport.media(resource, method, body, maximum)
        except Exception:
            raise Problem("media_unavailable", 502) from None
        if content_type not in expected or not isinstance(data, bytes) or len(data) > maximum:
            raise Problem("media_unavailable", 502)
        return content_type, data


def policy_problem(error):
    """invalid_policy, plus the engine's fixed reason and field path, if any."""
    from oh_room_policy import public_error
    return Problem("invalid_policy", detail=public_error(error))


def install_adapter(adapter):
    """Service composition/test seam; never exposed by an HTTP endpoint."""
    global _adapter
    _adapter = adapter


def get_adapter():
    if _adapter is None:
        raise Problem("runtime_not_configured", 503)
    return _adapter
