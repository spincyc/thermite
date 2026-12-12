"""Denon and Marantz receivers over their HTTP API (denonmarantz binding).

Items, per receiver:

- `<id>_main_power` (Switch), `<id>_main_volume` (Dimmer: the receiver's own
  0-98 scale, 80 being 0 dB), `<id>_main_input` (String: an SI source code,
  INPUTS), `<id>_zone2_power` (Switch) and `<id>_zone2_input` (String: the
  same codes, or SOURCE while zone 2 plays the main zone's input).
- Under control, `<id>_main_mute` (Switch) and `<id>_key` (String: a remote
  button id, KEYS) too.
- On a verified SIGNAL_MODELS model, read-only `<id>_audio_signal` and
  `<id>_video_signal` String snapshots poll the advertised GetAudioInfo and
  GetVideoInfo methods separately from the control binding, every 30 s.
  They describe the main zone only, with controller acquisition timestamps.

Under observe only, every Item is display-only (oh_conf.guard). Under control
the Items command the receiver, and four links run a transform:JS profile:
the volume's sends only a value on the receiver's own scale (VOLUME) and
drops INCREASE and DECREASE, which the binding would send as MVUP and
MVDOWN; the two inputs' send only an INPUTS value; the key's turns a button
id into its receiver command on the general#command channel and drops any
other. A room's receiver in the routing is one zone of it (stage()):
routing.js powers it and sets its input. Under the routing lifecycle the
zones' power and input are the routing executor's fields (fields()), which
a rule of the receiver's own, denonmarantz_http.js, writes and reads back
over the HTTP API (rule_path()). A volume limit set on the receiver itself
is the receiver's to apply; thermite sets none.
"""

from __future__ import annotations

from pathlib import Path

from oh_conf import Addon, House, YamlFile, config as device_config, options_text, point, retarget, uses, volume_js
from oh_shape import LIST, NUMBER, TEXT, TRUTH, Key

from . import _diagnostics as diag
from . import _io, _items, _script

NAME = "denonmarantz_http"
PHASE = "observe"
CONTROL = True
FILE = "yaml/marantz.yaml"
HEADER = (
    "Marantz receivers over the HTTP API only. Each accepts one telnet",
    "client at a time and Control4 may hold it, so telnetEnabled is false;",
    "set explicitly, because an unset value makes the binding auto-detect and",
    "fall back to telnet. Models from 2016 on serve the API on port 8080.",
    "A receiver under control has its main zone commanded: its volume through",
    "a profile that sends only values on the receiver's own 0-98 scale, its",
    "input and remote keys through profiles that send only known values.",
)
ADDONS = (Addon("binding", "denonmarantz"), Addon("binding", "http"),
          Addon("automation", "jsscripting", "receiver signal snapshots and the routing actor"))
ASSETS: dict[str, str] = {}
DEVICE_KEYS = {
    "zones": Key(NUMBER, "how many zones the receiver has, the main zone included: 1 to 4, and 2 when left out"),
    "inputs": Key(LIST, "SI input codes the receiver offers; overrides model defaults",
                  each=Key(TEXT, "a receiver SI input code such as BD or MPLAY")),
    "has_diagnostics": Key(TRUTH, "whether the receiver supports read-only AppCommand0300 signal diagnostics; "
                                  "overrides model detection"),
}
#: Seconds between the binding's polls of the HTTP API. The receiver closes
#: every connection, and each poll opens one for each of its requests, so it
#: polls three times less often than the binding allows (5 s). It reads
#: nothing after a command, so a command is read back at the next poll:
#: READ_BACK, which the remote waits for (remote()'s readBack), as routing.js
#: does for a choice (routing.hold_ms()). The routing lifecycle reads power
#: and input back itself after switching them (denonmarantz_http.js).
#: Telnet would report at once, but Control4 may hold the receiver's one
#: telnet connection.
POLL = 15
#: Standard polling interval hook (seconds) for routing missed-read holds.
POLL_S = POLL
#: Power transition settle windows (ms): waking from eco standby or entering
#: standby can lag past the executor's 6 s immediate readback window.
POWER_SETTLE_MS = {"ON": 12000, "OFF": 10000}
#: The binding's next poll starts POLL s after the last one ended, and its
#: requests, each a new connection, take a few seconds more.
READ_BACK = POLL + 3
#: The binding's zoneCount: the main zone plus up to three more.
ZONES = range(1, 5)
DEFAULT_ZONES = 2
#: The main zone's volume as the binding's mainZone#volume channel reports
#: and takes it: the receiver's own absolute scale, 0-98 in steps of 0.5
#: (MV00-MV98, MV695 for 69.5), 80 being 0 dB. openHAB denonmarantz 5.2.3:
#: DenonMarantzConfiguration.MAX_VOLUME = 98, which the HTTP connector sets
#: as mainVolumeMax because MVMAX is only read over telnet; DenonMarantzState
#: setMainVolume() reports the scale unchanged; DenonMarantzConnector
#: percentToDenonValue() rounds to 0.5 and toDenonValue() writes MVnn[5]. A
#: CINEMA 60 and CINEMA 30 report <Max>980</Max> (tenths) for MainZone in
#: get_config?type=12 (read 2026-11-04).
VOLUME = {"min": 0, "max": 98, "step": 0.5}
#: The relative (dB) display: the absolute value plus DB_OFFSET.
DB_OFFSET = -80
#: (SI source code, label) of every input the remote offers, as the
#: CINEMA 60 and CINEMA 30 name them (Deviceinfo.xml).
INPUTS = (
    ("SAT/CBL", "CBL/SAT"), ("MPLAY", "Media Player"), ("BD", "Blu-ray"), ("GAME1", "Game"),
    ("AUX1", "AUX1"), ("AUX2", "AUX2"), ("TV", "TV Audio"), ("CD", "CD"), ("PHONO", "Phono"),
    ("TUNER", "Tuner"), ("NET", "HEOS Music"), ("BT", "Bluetooth"),
)
#: Models with more than INPUTS' one game input, by devices.yaml model.
GAME_INPUTS = {"CINEMA 30": (("GAME1", "Game 1"), ("GAME2", "Game 2"))}
#: A source the receiver may report under another name than the one sent.
INPUT_ALIASES = {"GAME": "GAME1"}
#: The input of a zone other than the main one that plays whatever the main
#: zone plays: such a zone reports it, and takes it as a command (Z2SOURCE).
#: stage() declares it as the zone's `follows` input.
ZONE_SOURCE = ("SOURCE", "Main Zone Source")
#: The routing actor of one receiver (rule_path()), rendered for each one
#: under control; its markers are filled in by files() and by the routing
#: lifecycle (oh_features.routing.lifecycle_io).
RULE = "automation/js/denonmarantz_http.js"
SOURCE = Path(__file__).with_suffix(".js")
#: Every SI code a zone may report as its selected input (room diagnostics).
READBACK_INPUTS = tuple(dict.fromkeys([code for code, _ in INPUTS] + [code for pairs in GAME_INPUTS.values() for code, _ in pairs]
                                      + [ZONE_SOURCE[0]]))
#: Remote button id (web/remote/remotes.js) -> receiver command (Denon AVR
#: control protocol). power and input are Items of their own, never keys;
#: any other id, previous, play_pause and next among them, is dropped (from
#: 2022 the receivers take network transport over the HEOS CLI only).
#: sound_pure is Direct, what the receiver's own PURE button selects first:
#: Pure Direct (MSPURE DIRECT) also darkens the display, and the binding
#: sends a command's space as '+', which no one has shown these models take.
KEYS = {
    "back": "MNRTN",
    "settings": "MNMEN ON",
    "up": "MNCUP",
    "down": "MNCDN",
    "left": "MNCLT",
    "right": "MNCRT",
    "ok": "MNENT",
    "info": "MNINF",
    "options": "MNOPT",
    "sound_movie": "MSMOVIE",
    "sound_music": "MSMUSIC",
    "sound_game": "MSGAME",
    "sound_pure": "MSDIRECT",
}

# Only models whose advertised AppCommand0300 methods and response fields
# have been checked. Older receivers may not implement these read APIs.
SIGNAL_MODELS = frozenset({"CINEMA 60", "CINEMA 30"})
SIGNAL_POLL = 30
SIGNAL_PATH = "/goform/AppCommand0300.xml"
VOLUME_DISPLAY_PATH = "/ajax/globals/get_config?type=12"
SIGNAL_FIELDS = {
    "audio": ("GetAudioInfo", {"inputmode": ("audio", "Audio input mode"),
                              "output": ("audio", "Audio destination"),
                              "signal": ("audio", "Input audio format"),
                              "sound": ("processing", "Sound mode"),
                              "fs": ("audio", "Sample rate")}),
    "video": ("GetVideoInfo", {"videooutput": ("processing", "HDMI output selection"),
                              "hdmisigin": ("video", "Input video"),
                              "hdmisigout": ("video", "Output video")}),
}


def signal_body(kind: str) -> str:
    """Exactly the advertised read-only request's known parameters."""
    method, fields = SIGNAL_FIELDS[kind]
    params = "\n".join(f'   <param name="{name}"></param>' for name in fields)
    return ('<?xml version="1.0" encoding="utf-8"?>\n<tx>\n <cmd id="3">\n'
            f'  <name>{method}</name>\n  <list>\n{params}\n  </list>\n </cmd>\n</tx>\n')


def signal_js(kind: str) -> str:
    method, fields = SIGNAL_FIELDS[kind]
    return diag.xml_snapshot(method, list(fields))


def rule_path(device: dict) -> str:
    """The receiver's routing actor: one script context per receiver."""
    return _io.script_path(RULE, device)


def rule() -> str:
    """The routing actor's source, its input aliases filled in."""
    return _script.rule(SOURCE, NAME, {"INPUT_ALIASES": INPUT_ALIASES}, connects=False)


def files(devices: list[dict], house: House) -> dict[str, str]:
    out = {rule_path(device): rule() for device in devices if uses(device, "control", NAME)}
    if any(diagnostics(device) for device in devices):
        out.update({f"transform/marantz-{kind}-signal.js": diag.script_file(signal_js(kind)) for kind in SIGNAL_FIELDS})
        out["transform/marantz-volume-display.js"] = diag.script_file(volume_display_js())
    return out


def volume_display_uid(device: dict) -> str:
    return f"http:url:volume_display:{device['id']}"


def volume_display_js() -> str:
    """Select only the main zone's verified display enum, never a zone-2 fallback."""
    return r'''|(function () {
  if (typeof input !== 'string' || input.length > 65536 || /<!/i.test(input)) return 'UNDEF';
  var root = /^\s*(?:<\?xml[^?]*\?>\s*)?<listGlobals\b[^>]*>([\s\S]*)<\/listGlobals>\s*$/.exec(input);
  if (!root) return 'UNDEF';
  var main = root[1].match(/<MainZone\b[^>]*>[\s\S]*?<\/MainZone>/g);
  if (!main || main.length !== 1 || (root[1].match(/<MainZone\b/g) || []).length !== 1) return 'UNDEF';
  var scales = main[0].match(/<VolumeScale\b[^>]*>\s*[12]\s*<\/VolumeScale>/g);
  if (!scales || scales.length !== 1 || (main[0].match(/<VolumeScale\b/g) || []).length !== 1) return 'UNDEF';
  return />\s*1\s*</.test(scales[0]) ? 'absolute' : 'relative';
})()'''


def _has_diagnostics(device: dict) -> bool:
    override = device_config(device, NAME).get("has_diagnostics")
    if isinstance(override, bool):
        return override
    return device.get("model") in SIGNAL_MODELS


def zone_count(device: dict) -> int:
    """Number of zones on the receiver (main zone included)."""
    zones = device_config(device, NAME).get("zones", DEFAULT_ZONES)
    return zones if type(zones) is int and zones in ZONES else DEFAULT_ZONES


def diagnostics(device: dict) -> dict | None:
    """Main-zone measured formats and processing settings; no zone-2 claim."""
    if not _has_diagnostics(device):
        return None
    items = [f"{device['id']}_{kind}_signal" for kind in SIGNAL_FIELDS]
    readings = [{"category": category, "label": label, "item": f"{device['id']}_{kind}_signal",
                 "path": ["values", field], "zone": "main", "media": kind,
                 "kind": "format" if field in {"signal", "fs", "hdmisigin", "hdmisigout"} else "setting",
                 "unknown": ["---", "Unknown"],
                 # AppCommand0300 does not report the selected source. Never
                 # attach its main-zone format to a particular logical input.
                 **({"selector": {"path": ["values", "input"], "node": "input"}}
                    if field in {"signal", "fs", "hdmisigin", "hdmisigout"} else {})}
                for kind, (_, fields) in SIGNAL_FIELDS.items() for field, (category, label) in fields.items()]
    return {"kind": NAME, "items": items, "maxAgeSeconds": SIGNAL_POLL + 5, "readings": readings}


def _render_signal(device: dict, house: House, out: YamlFile) -> None:
    if diagnostics(device) is None:
        return
    uid = f"http:url:{device['id']}"
    out.things[uid] = {
        "label": f"{house.label(device)} read-only signal API",
        "location": house.room_label(device["room"]),
        "config": {"baseURL": f"http://{device['ip']}:8080{SIGNAL_PATH}", "refresh": SIGNAL_POLL,
                   "timeout": 3000, "delay": 100, "stateMethod": "POST", "contentType": "application/xml",
                   "strictErrorHandling": True},
        "channels": {kind: diag.channel(f"Main-zone {kind} snapshot", f"marantz-{kind}-signal.js",
                                       stateContent=signal_body(kind))
                     for kind in SIGNAL_FIELDS},
    }
    for kind in SIGNAL_FIELDS:
        out.items[f"{device['id']}_{kind}_signal"] = diag.snapshot_item(
            device, uid, kind, f"Main-zone {kind} signal snapshot")
    display_uid = volume_display_uid(device)
    out.things[display_uid] = {
        "label": f"{house.label(device)} read-only volume display",
        "location": house.room_label(device["room"]),
        "config": {"baseURL": f"http://{device['ip']}:11080{VOLUME_DISPLAY_PATH}", "refresh": SIGNAL_POLL,
                   "timeout": 3000, "delay": 0, "stateMethod": "GET", "strictErrorHandling": True},
        "channels": {"scale": diag.channel("Main-zone volume display", "marantz-volume-display.js")},
    }
    out.items[f"{device['id']}_volume_scale"] = point(device["id"], "String", "Volume display",
        ["Status", "SoundVolume"], f"{display_uid}:scale", guarded=True)


def thing_uid(device: dict) -> str:
    return f"denonmarantz:avr:{device['id']}"


_INPUT_LABELS = {code: label for code, label in INPUTS} | {
    code: label for pairs in GAME_INPUTS.values() for code, label in pairs
}


def inputs(device: dict, zone: int | None = None) -> list[tuple[str, str]]:
    """(value, label) of the inputs the receiver's remote offers for the
    main zone (zone None), or for zone `zone`: those and ZONE_SOURCE."""
    custom = device_config(device, NAME).get("inputs")
    if isinstance(custom, list) and custom:
        out = [(code, _INPUT_LABELS.get(code, code)) for code in custom]
        return out if zone is None else [*out, ZONE_SOURCE]
    games = GAME_INPUTS.get(device.get("model"))
    out = []
    for value, label in INPUTS:
        out += list(games) if games and value == "GAME1" else [(value, label)]
    return out if zone is None else [*out, ZONE_SOURCE]


def validate(device: dict) -> list[str]:
    problems = []
    where = device.get("id") or "a device"
    cfg = device_config(device, NAME)
    if "zones" in cfg:
        zones = cfg["zones"]
        if not isinstance(zones, int) or isinstance(zones, bool) or zones not in ZONES:
            problems.append(f"{where}.config.{NAME}.zones: {zones!r} is not {ZONES.start}-{ZONES.stop - 1}")
    if "inputs" in cfg:
        custom = cfg["inputs"]
        if (not isinstance(custom, list) or not custom
                or any(not isinstance(v, str) or not v.strip() or v != v.strip() or "," in v or '"="' in v
                       or v == ZONE_SOURCE[0] for v in custom)):
            problems.append(f"{where}.config.{NAME}.inputs: must be a non-empty list of SI input codes")
        elif len(set(custom)) != len(custom):
            problems.append(f"{where}.config.{NAME}.inputs: must not repeat an input")
    if "has_diagnostics" in cfg and not isinstance(cfg["has_diagnostics"], bool):
        problems.append(f"{where}.config.{NAME}.has_diagnostics: must be true or false")
    return problems


def input_js(device: dict, zone: int | None = None) -> str:
    """Inline JS: an input command passed on only when it is one of the
    zone's inputs()."""
    return _items.enum_guard_js([value for value, _ in inputs(device, zone)])


def input_state_js() -> str:
    """Inline JS: the reported source, named as inputs() names it."""
    return _items.enum_guard_js(INPUT_ALIASES, otherwise="input")


def key_js() -> str:
    """Inline JS: a remote button id -> its receiver command; null for any other."""
    return _items.enum_guard_js(KEYS)


def render(device: dict, house: House, out: YamlFile) -> None:
    ident = device["id"]
    uid = thing_uid(device)
    zones = zone_count(device)
    http_port = (device.get("timing") or {}).get("port", 8080)
    out.things[uid] = {
        "label": house.label(device),
        "location": house.room_label(device["room"]),
        "config": {
            "host": device["ip"],
            "telnetEnabled": False,
            "httpPort": http_port,
            "httpPollingInterval": POLL,
            "zoneCount": zones,
        },
    }
    items = out.items
    _render_signal(device, house, out)
    if not uses(device, "control", NAME):
        items[f"{ident}_main_power"] = point(ident, "Switch", "Main Zone Power", ["Status", "Power"],
                                             f"{uid}:mainZone#power", guarded=True, icon="receiver")
        items[f"{ident}_main_volume"] = point(ident, "Dimmer", "Main Zone Volume", ["Status", "SoundVolume"],
                                              f"{uid}:mainZone#volume", guarded=True, icon="soundvolume")
        items[f"{ident}_main_input"] = point(ident, "String", "Main Zone Input", ["Status", "Channel"],
                                             f"{uid}:mainZone#input", guarded=True)
        for zone in range(2, zones + 1):
            items[f"{ident}_zone{zone}_power"] = point(ident, "Switch", f"Zone {zone} Power", ["Status", "Power"],
                                                       f"{uid}:zone{zone}#power", guarded=True, icon="receiver")
            items[f"{ident}_zone{zone}_input"] = point(ident, "String", f"Zone {zone} Input", ["Status", "Channel"],
                                                       f"{uid}:zone{zone}#input", guarded=True)
        return
    items[f"{ident}_main_power"] = _items.control_point(
        ident, "Switch", "Main Zone Power", ["Control", "Power"], f"{uid}:mainZone#power", icon="receiver")
    items[f"{ident}_main_volume"] = _items.control_point(
        ident, "Dimmer", "Main Zone Volume", ["Control", "SoundVolume"], f"{uid}:mainZone#volume",
        link={"toItemScript": "|input", "commandFromItemScript": volume_js(VOLUME)}, icon="soundvolume",
        state=dict(VOLUME))
    items[f"{ident}_main_mute"] = _items.control_point(
        ident, "Switch", "Main Zone Mute", ["Control", "SoundVolume"], f"{uid}:mainZone#mute", icon="soundvolume_mute")
    items[f"{ident}_main_input"] = _items.control_point(
        ident, "String", "Main Zone Input", ["Control", "Channel"], f"{uid}:mainZone#input",
        link={"toItemScript": input_state_js(), "commandFromItemScript": input_js(device)},
        options=options_text(inputs(device)))
    for zone in range(2, zones + 1):
        items[f"{ident}_zone{zone}_power"] = _items.control_point(
            ident, "Switch", f"Zone {zone} Power", ["Control", "Power"], f"{uid}:zone{zone}#power", icon="receiver")
        items[f"{ident}_zone{zone}_input"] = _items.control_point(
            ident, "String", f"Zone {zone} Input", ["Control", "Channel"], f"{uid}:zone{zone}#input",
            link={"toItemScript": input_state_js(), "commandFromItemScript": input_js(device, zone)},
            options=options_text(inputs(device, zone)))
    # No toItemScript: the command channel's state never reaches the Item.
    items[f"{ident}_key"] = _items.control_point(
        ident, "String", "Remote Key", ["Control"], f"{uid}:general#command",
        link={"commandFromItemScript": key_js()})


def powered_by(device: dict) -> dict[str, str]:
    """Each zone's readings and the power Item of their own zone: a secondary
    zone's input has no value while that zone is off, whatever the main zone does."""
    ident = device["id"]
    main = f"{ident}_main_power"
    out = {f"{ident}_main_volume": main, f"{ident}_main_mute": main, f"{ident}_main_input": main}
    for zone in range(2, zone_count(device) + 1):
        out[f"{ident}_zone{zone}_input"] = f"{ident}_zone{zone}_power"
    return out


def stage(device: dict, zone: int | None) -> dict | None:
    """The power and input Items of one zone (None: the main zone) and the
    inputs it takes, for a room whose receiver it is (oh_features.routing);
    None for a zone the receiver lacks. Secondary zones `follow` the main
    zone's input on ZONE_SOURCE."""
    ident = device["id"]
    if zone is None:
        return {"power": f"{ident}_main_power", "input": f"{ident}_main_input",
                "inputs": [value for value, _ in inputs(device)]}
    zones = zone_count(device)
    if isinstance(zone, int) and not isinstance(zone, bool) and 2 <= zone <= zones:
        return {"power": f"{ident}_zone{zone}_power", "input": f"{ident}_zone{zone}_input",
                "inputs": [value for value, _ in inputs(device, zone)], "follows": ZONE_SOURCE[0]}
    return None


def fields(device: dict) -> dict[str, dict]:
    """The routing executor's fields (oh_integrations): each zone's power
    and input (stage()), which the receiver's own rule (rule_path()) writes
    and reads back over the HTTP API at the Thing's current address."""
    out = {}
    feedback = {"kind": "poll", "interval_s": POLL}
    input_reports = {raw: {"value": target, "transition": False} for raw, target in INPUT_ALIASES.items()}
    for zone in (None, *range(2, zone_count(device) + 1)):
        staged = stage(device, zone)
        if staged:
            out[staged["power"]] = {"kind": "denon", "thing": thing_uid(device), "zone": zone or 1,
                                    "point": "power", "values": ["ON", "OFF"], "power": "absolute",
                                    "settle": dict(POWER_SETTLE_MS), "feedback": feedback}
            out[staged["input"]] = {"kind": "denon", "thing": thing_uid(device), "zone": zone or 1,
                                    "point": "input", "values": list(staged["inputs"]),
                                    "feedback": feedback, "reports": dict(input_reports)}
    return out


def remote(device: dict) -> dict | None:
    """What the remote page drives (av-contract): None unless controlled."""
    if not uses(device, "control", NAME):
        return None
    ident = device["id"]
    control = {
        "key": f"{ident}_key",
        "power": f"{ident}_main_power",
        "mute": f"{ident}_main_mute",
        # The number the receiver shows: its absolute scale, or dB when its
        # own display is set to relative (the volume_scale Item says which).
        "volume": {"item": f"{ident}_main_volume", **VOLUME,
                   "displayMode": {"item": f"{ident}_volume_scale" if diagnostics(device) else None,
                       "modes": {"absolute": {},
                                 "relative": {"unit": "dB", "offset": DB_OFFSET, "precision": 1,
                                              "minimum": "---.- dB"}}}},
        "input": {"item": f"{ident}_main_input", "options": [list(pair) for pair in inputs(device)]},
        "readBack": READ_BACK,
    }
    return control


def command_keys(device: dict) -> dict[str, str]:
    """Composed remote capabilities; KEYS remains the receiver's wire map.

    HEOS consumes its own finite transport keys on the shared command Item.
    Site authority must include those keys when that provider is configured.
    """
    from . import heos
    return {**KEYS, **(heos.KEYS if heos.enabled(device) else {})}


def remote_of(device: dict) -> str:
    """Keep legacy receivers' controls unchanged when HEOS is not commissioned."""
    from . import heos
    return "marantz_heos" if heos.enabled(device) else "marantz_avr"


def remote_layouts(device: dict | None = None) -> dict[str, dict]:
    """Button layout definitions for Denon/Marantz receivers (with or without HEOS)."""
    def groups() -> list[dict]:
        return [
            {"label": "Sound modes", "keys": ["sound_movie", "sound_music", "sound_game", "sound_pure"], "columns": 2},
            {"label": "Information", "keys": ["info", "options"], "columns": 2},
        ]
    return {
        "marantz_avr": {
            "label": "Marantz remote",
            "corners": ["power", "input", "back", "settings"],
            "keyGroups": groups(),
        },
        "marantz_heos": {
            "label": "Marantz remote \u00b7 HEOS transport",
            "corners": ["power", "input", "back", "settings"],
            "playback": ["previous", "play", "pause", "next"],
            "keyGroups": groups(),
        },
    }


def aim(files: dict[str, str], device: dict, address: str) -> dict[str, str]:
    """`files` with the receiver's Thing talking to HOST:PORT instead."""
    host, _, port = address.rpartition(":")

    def change(thing: dict) -> None:
        thing["config"].update(host=host, httpPort=int(port))
    text = retarget(files[FILE], FILE, thing_uid(device), change)
    if diagnostics(device) is not None:
        text = retarget(text, FILE, f"http:url:{device['id']}", lambda thing: thing["config"].update(
            baseURL=f"http://{address}{SIGNAL_PATH}"))
        text = retarget(text, FILE, volume_display_uid(device), lambda thing: thing["config"].update(
            baseURL=f"http://{address}{VOLUME_DISPLAY_PATH}"))
    return {**files, FILE: text}
