"""Sony BRAVIA TVs over Sony's IP control, with its "Normal" authentication:
power, HDMI input, volume, mute, the remote's keys and pairing.

sony_rest reads a TV's power, which needs no authentication. A TV that also
lists sony_ip_control under control is commanded by a rule:
conf/automation/js/sony_ip_control_<device>.js, sony_ip_control.js beside this file
with its tables filled in. It turns commands to the TV's Items into the
TV's own requests (system setPowerStatus, avContent setPlayContent, audio
setAudioVolume and setAudioMute, and IRCC for the remote's keys) and reads
them back at once, and every 15 seconds it reads the input, volume and mute
of each TV that is on and posts them, changed or not, since the room policy
worker counts a reading not updated for 30 seconds as unknown.

The TV takes those requests only from a client it has registered. Pairing
(the Pairing page, web/remote/pair.html, or bin/thermite pair <id>) asks it
to register openHAB (accessControl actRegister, without a PIN): the TV shows
four digits. The same request with those digits as HTTP Basic credentials
registers openHAB, and the TV answers with an `auth` cookie, good for about
two weeks, that every later request carries. The rule keeps the client id,
the PIN and the cookie with its expiry in openHAB's userdata
(USERDATA_DIR/<id>.json, mode 0600, in a 0700 directory), never in Items,
conf/, Git or the log, so an instance with a new userdata pairs again.
Before the cookie runs out, or when the TV stops taking it, the rule
registers again with the stored PIN, as pybravia does, for a new cookie
without a new PIN on screen; a TV that refuses that is unpaired until it is
paired again. On the TV: Settings, Network (and Internet), Home network, IP
control: Authentication "Normal", and Remote Start on so that it answers,
and turns on, from standby (the menu path varies by model).

Items, per TV under control:

- `<id>_power` (sony_rest's Switch): commanded ON and OFF; read by
  sony_rest's HTTP Thing, and by the rule after a command.
- `<id>_input` (String): hdmi1 to hdmi4 while the TV shows that HDMI input,
  tv while it shows its own apps, home screen or tuner, UNDEF in standby or
  unread; commanded with hdmi1 to hdmi4.
- `<id>_volume` (Dimmer, 0-100) and `<id>_mute` (Switch): the TV speaker's
  volume and mute as it reports them, UNDEF in standby; a volume command is
  sent only when it is on the TV's own scale (VOLUME), else dropped.
  `sony_speaker_audio: false` omits these Items and their commands and
  readback when a TV's speaker API is unavailable. It defaults to true and
  does not affect a room's separate audio device, input, power or IRCC keys.
- `<id>_key` (String): a remote button id of the sony_tv remote
  (web/remote/remotes.js); the rule sends its IRCC code (KEYS); any other
  id is dropped.
- `<id>_pairing` and `<id>_pairing_status` (oh_integrations._pairing):
  REQUEST makes the TV show four digits, the digits sent back pair it.
- `<id>_pairing_result` (String): a fresh result id, final status and safe
  registration failure detail for each pairing command, without its PIN.
  Clients wait for this acknowledgement so a queued command cannot be
  mistaken for an earlier attempt. HTTP 200 with a Sony API error fails;
  error 1 is shown as Internal Server Error. Raw TV messages are never copied.
  Clients keep the last failure visible after its transient failed status
  expires; starting another attempt or a successful pairing clears it.
- `<id>_problem` (String): why openHAB cannot command or read the TV, as
  one code of oh_integrations._commands.CODES (not paired or a registration
  it refuses: auth; no answer; a request it refused), whose words the
  remotes show after the TV's label; UNDEF while nothing is wrong
  (problem()).
- `<id>_sony_ip_control_commands` (String): the rule's tally of this TV's
  commands by outcome, for the metrics exporter (oh_integrations._commands).

A room whose display the TV is (oh_features.routing) powers and switches it
through these (stage()). The rule holds oh_conf.RULE_SENDS, so
oh_render.read_only() makes it read the TVs and send them nothing, pairing
and renewing included.
"""

from __future__ import annotations

from pathlib import Path
import re

from oh_conf import Addon, House, YamlFile, config as device_config, options_text, retarget, uses
from oh_shape import LIST, TEXT, TRUTH, Key
from .. import _commands, _items, _pairing, _script, sony_rest

NAME = sony_rest.CONTROLLER
PHASE = "control"
FILE = "yaml/sony_ip_control.yaml"
HEADER = (
    "Sony BRAVIA TVs over Sony's IP control, paired from the Pairing page: the",
    "rule conf/automation/js/sony_ip_control_<device>.js turns the power, input, volume,",
    "mute, key and pairing commands into the TV's requests, with the cookie the",
    "TV gave it, which it keeps in userdata, never in conf/. autoupdate is off:",
    "the Items show only what the TV reports.",
)
ADDONS = (Addon("automation", "jsscripting", "the Sony TV rule (sony_ip_control.js)"),)
ASSETS: dict[str, str] = {}
DEVICE_KEYS = {
    "speaker_audio": Key(TRUTH, "whether the TV's own speakers are used: false gives it no volume or mute "
                                "of its own, and true is the same as leaving it out"),
    "inputs": Key(LIST, "HDMI inputs the TV offers (e.g. hdmi1..hdmi4); defaults to hdmi1 through hdmi4",
                  each=Key(TEXT, "an HDMI input name such as hdmi1")),
}
_HDMI_INPUT = re.compile(r"^hdmi([1-9][0-9]*)$")
REMOTE_LAYOUT = "sony_tv"
#: The rule talks to the TV's REST API and IRCC on plain HTTP.
PROBE_PORTS = (80,)
#: The rule's own reads say whether the TV is paired and, while it is on,
#: whether it answers them; in standby it is asked nothing, and its port
#: says that.
READS = True
#: BRAVIA Simple IP control, open on a TV with IP control enabled.
DISCOVER_PORTS = (20060,)
#: The modules whose files the rule needs beside its own: sony_rest's Thing
#: reads the power Item the rule commands.
NEEDS = (sony_rest,)
#: Seconds between polls of a TV that is on (sony_ip_control.js POLL).
POLL_S = 15
#: Seconds from a command to its read-back: none, the rule reads it back at once.
READ_BACK = 0
RULE = "automation/js/sony_ip_control.js"
SOURCE = Path(__file__).resolve().parent / "sony_ip_control.js"
#: Where below openHAB's userdata the rule keeps each TV's registration:
#: USERDATA_DIR/<id>.json.
USERDATA_DIR = "sony_ip_control"
#: The HDMI inputs every one of these TVs has.
HDMI = (1, 2, 3, 4)
#: (value, label) of every input a command may name.
INPUTS = tuple((f"hdmi{n}", f"HDMI {n}") for n in HDMI)
#: The input state while the TV shows something of its own.
OWN = ("tv", "TV (apps, home, tuner)")
#: Every input state the rule reports.
READBACK_INPUTS = (OWN[0], *(value for value, _ in INPUTS))
#: The TV speaker's volume as audio getVolumeInformation reports it and
#: setAudioVolume takes it: whole steps from minVolume 0 to maxVolume 100
#: (Sony BRAVIA REST API, audio service v1.0, getVolumeInformation and
#: setAudioVolume; pro-bravia.sony.net/develop/integrate/rest-api/spec/).
VOLUME = {"min": 0, "max": 100, "step": 1}
#: Remote button id -> the IRCC command it sends, by the name the TV's
#: system getRemoteControllerInfo gives it. power is an Item of its own,
#: never a key; volume and mute are Items too.
IRCC_NAMES = {
    "home": "Home",
    "settings": "AndroidMenu",
    "input": "TvInput",
    "guide": "GGuide",
    "info": "Display",
    "action_menu": "ActionMenu",
    "back": "Return",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "ok": "Confirm",
    "rewind": "Rewind",
    "play": "Play",
    "pause": "Pause",
    "fast_forward": "Forward",
    "previous": "Prev",
    "next": "Next",
    "stop": "Stop",
    "channel_up": "ChannelUp",
    "channel_down": "ChannelDown",
    "tv": "Tv",
    "exit": "Exit",
    "options": "Options",
    "audio": "MediaAudioTrack",
    "subtitle": "SubTitle",
    "netflix": "Netflix",
    "youtube": "YouTube",
    **{f"digit_{n}": f"Num{n}" for n in range(10)},
    "digit_dot": "DOT",
    "digit_enter": "Enter",
    "red": "Red",
    "green": "Green",
    "yellow": "Yellow",
    "blue": "Blue",
    "help": "Help",
}
#: The IRCC codes of those commands, the same on all six of the house's
#: TVs (XBR-43X800E, XR-75X95J, XBR-85X900F, XR-77A80L, K-85XR90 and
#: XBR-75X950G, read with getRemoteControllerInfo on 2026-10-30).
IRCC_CODES = {
    "Home": "AAAAAQAAAAEAAABgAw==",
    "AndroidMenu": "AAAAAgAAAMQAAABPAw==",
    "TvInput": "AAAAAQAAAAEAAAAlAw==",
    "GGuide": "AAAAAQAAAAEAAAAOAw==",
    "Display": "AAAAAQAAAAEAAAA6Aw==",
    "ActionMenu": "AAAAAgAAAMQAAABLAw==",
    "Return": "AAAAAgAAAJcAAAAjAw==",
    "Up": "AAAAAQAAAAEAAAB0Aw==",
    "Down": "AAAAAQAAAAEAAAB1Aw==",
    "Left": "AAAAAQAAAAEAAAA0Aw==",
    "Right": "AAAAAQAAAAEAAAAzAw==",
    "Confirm": "AAAAAQAAAAEAAABlAw==",
    "Rewind": "AAAAAgAAAJcAAAAbAw==",
    "Play": "AAAAAgAAAJcAAAAaAw==",
    "Pause": "AAAAAgAAAJcAAAAZAw==",
    "Forward": "AAAAAgAAAJcAAAAcAw==",
    "Prev": "AAAAAgAAAJcAAAA8Aw==",
    "Next": "AAAAAgAAAJcAAAA9Aw==",
    "Stop": "AAAAAgAAAJcAAAAYAw==",
    "ChannelUp": "AAAAAQAAAAEAAAAQAw==",
    "ChannelDown": "AAAAAQAAAAEAAAARAw==",
    "Tv": "AAAAAQAAAAEAAAAkAw==",
    "Exit": "AAAAAQAAAAEAAABjAw==",
    "Options": "AAAAAgAAAJcAAAA2Aw==",
    "MediaAudioTrack": "AAAAAQAAAAEAAAAXAw==",
    "SubTitle": "AAAAAgAAAJcAAAAoAw==",
    "Netflix": "AAAAAgAAABoAAAB8Aw==",
    "YouTube": "AAAAAgAAAMQAAABHAw==",
    "Num0": "AAAAAQAAAAEAAAAJAw==",
    "Num1": "AAAAAQAAAAEAAAAAAw==",
    "Num2": "AAAAAQAAAAEAAAABAw==",
    "Num3": "AAAAAQAAAAEAAAACAw==",
    "Num4": "AAAAAQAAAAEAAAADAw==",
    "Num5": "AAAAAQAAAAEAAAAEAw==",
    "Num6": "AAAAAQAAAAEAAAAFAw==",
    "Num7": "AAAAAQAAAAEAAAAGAw==",
    "Num8": "AAAAAQAAAAEAAAAHAw==",
    "Num9": "AAAAAQAAAAEAAAAIAw==",
    "DOT": "AAAAAgAAAJcAAAAdAw==",
    "Enter": "AAAAAQAAAAEAAAALAw==",
    "Red": "AAAAAgAAAJcAAAAlAw==",
    "Green": "AAAAAgAAAJcAAAAmAw==",
    "Yellow": "AAAAAgAAAJcAAAAnAw==",
    "Blue": "AAAAAgAAAJcAAAAkAw==",
    "Help": "AAAAAgAAAMQAAABNAw==",
}
#: Remote button id -> the IRCC code the rule sends.
KEYS = {button: IRCC_CODES[name] for button, name in IRCC_NAMES.items()}
#: The Pairing page's description of a Sony TV (oh_integrations._pairing),
#: but its label (pairing_label()). Registering again is safe: a paired TV
#: keeps its cookie until the new one comes.
PAIRING = {
    "length": 4,
    "chars": "digits",
    "again": True,
    "hint": ("No code? Turn the TV on. Check Control remotely is on (Settings, Network & Internet, "
             "Remote device settings) and IP control Authentication is Normal (Home network, IP control). "
             "If already enabled, restart the TV and ask again. Menu names vary by model."),
}


def speaker_audio(device: dict) -> bool:
    """Whether this TV exposes its own speaker volume/mute controls and reads."""
    return device_config(device, NAME).get("speaker_audio", True)


def _hdmi_ports(device: dict) -> list[int]:
    """HDMI port numbers configured on the TV, or default HDMI."""
    custom = device_config(device, NAME).get("inputs")
    if isinstance(custom, list) and custom:
        ports = []
        for name in custom:
            match = _HDMI_INPUT.fullmatch(name) if isinstance(name, str) else None
            if match:
                ports.append(int(match.group(1)))
        if len(ports) == len(custom):
            return ports
    return list(HDMI)


def _device_inputs(device: dict) -> tuple[tuple[str, str], ...]:
    """(value, label) of every HDMI input this TV accepts."""
    return tuple((f"hdmi{n}", f"HDMI {n}") for n in _hdmi_ports(device))


def pairing_label(device: dict) -> str:
    """What the Pairing page calls the TV."""
    return f"{device['make']} TV" if device.get("make") else "TV"


def validate(device: dict) -> list[str]:
    if not uses(device, PHASE, NAME):
        return []
    ident = device.get("id")
    problems = []
    if device.get("kind") != "tv":
        problems.append(f"{ident}: {NAME} drives a TV, not a {device.get('kind')}")
    if not uses(device, sony_rest.PHASE, sony_rest.NAME):
        problems.append(f"{ident}: {NAME} under control needs {sony_rest.NAME} under {sony_rest.PHASE}, "
                        "which reads its power")
    if uses(device, "control", "androidtv_googletv"):
        problems.append(f"{ident}: {NAME} drives its power, volume, mute and keys; androidtv_googletv would too")
    cfg = device_config(device, NAME)
    if "speaker_audio" in cfg and not isinstance(cfg["speaker_audio"], bool):
        problems.append(f"{ident}: config.sony_ip_control.speaker_audio must be true or false")
    if "inputs" in cfg:
        custom = cfg["inputs"]
        if (not isinstance(custom, list) or not custom
                or any(not isinstance(name, str) or not _HDMI_INPUT.fullmatch(name) for name in custom)):
            problems.append(f"{ident}: config.sony_ip_control.inputs must be a non-empty list of hdmi<N> names")
        elif len(set(custom)) != len(custom):
            problems.append(f"{ident}: config.sony_ip_control.inputs must not repeat an input")
    return problems


def render(device: dict, house: House, out: YamlFile) -> None:
    ident = device["id"]
    items = out.items
    device_inputs = _device_inputs(device)
    items[f"{ident}_input"] = _items.control_point(
        ident, "String", "Input", ["Control", "Channel"], icon="video",
        options=options_text((*device_inputs, OWN)), command_options=options_text(device_inputs))
    if speaker_audio(device):
        items[f"{ident}_volume"] = _items.control_point(
            ident, "Dimmer", "Volume", ["Control", "SoundVolume"], icon="soundvolume", state=dict(VOLUME))
        items[f"{ident}_mute"] = _items.control_point(
            ident, "Switch", "Mute", ["Control", "SoundVolume"], icon="soundvolume_mute")
    items[f"{ident}_key"] = _items.control_point(ident, "String", "Remote Key", ["Control"])
    _pairing.render(device, house, out, NAME, label=pairing_label(device), result=pairing_result(device), **PAIRING)
    items[pairing_result(device)] = {"type": "String", "label": "Pairing result", "groups": [ident],
                                     "tags": ["Status"], "autoupdate": False,
                                     "metadata": {"stateDescription": {"config": {"readOnly": True}}}}
    _commands.render(device, out, NAME)


def pairing_result(device: dict) -> str:
    """A unique, credential-free acknowledgement of each completed pairing command."""
    return f"{device['id']}_pairing_result"


def pairing(device: dict) -> dict | None:
    """Pairing contract (oh_integrations._pairing) when controlled, else None."""
    if not uses(device, PHASE, NAME):
        return None
    return {
        **PAIRING,
        "integration": NAME,
        "label": pairing_label(device),
        "item": _pairing.item(device),
        "status": _pairing.status_item(device),
        "result": pairing_result(device),
        "problem": problem(device),
    }


def problem(device: dict) -> str | None:
    """The Item that says why openHAB cannot command the TV, for the remote
    page (web/remote/house.js devices.<id>.problem); None for a TV this
    does not command."""
    return _commands.problem_item(device["id"]) if uses(device, PHASE, NAME) else None


def table(devices: list[dict]) -> list[dict]:
    """The rule's device table: address, inputs, the speaker's own volume
    scale and whether the TV has speaker controls."""
    return [{"id": d["id"], "address": d["ip"], "inputs": _hdmi_ports(d), "volume": dict(VOLUME),
             "speakerAudio": speaker_audio(d)} for d in devices]


def rule(devices: list[dict]) -> str:
    """sony_ip_control.js with its tables filled in."""
    return _script.rule(SOURCE, NAME, {"DEVICES": table(devices), "PRESSES": KEYS})


#: One script context per device; its polls and commands stay ordered.
rule_path, files = _script.per_device(RULE, rule)


#: The longest the TV's content API is taken to boot after it comes on
#: (fields()).
BOOT_MS = 30000
#: The longest standby shutdown can lag before getPowerStatus reports standby.
OFF_SETTLE_MS = 15000


def manual_items(device: dict) -> int:
    """Number of manual command Items handled by the TV's actor (power, input,
    volume, mute, key, pairing)."""
    return 6


def fields(device: dict) -> dict[str, dict]:
    """The routing executor's fields (oh_integrations): power and the HDMI
    input, driven by this integration's own rule. Its actor also takes
    manual commands to the volume, mute, key and pairing Items.

    Power's settle toward ON, in ms, is how long after it comes on the TV's
    content API may still be booting: a power read of ON while it answers
    a Sony error is a transition, and an input it declines then is busy
    (sony_ip_control.js routingProvider). Not yet timed on hardware."""
    feedback = {"kind": "poll", "interval_s": POLL_S}
    return {
        sony_rest.power_item(device): {
            "kind": "sony", "values": ["ON", "OFF"], "power": "absolute",
            "settle": {"ON": BOOT_MS, "OFF": OFF_SETTLE_MS}, "feedback": feedback,
            "reports": {"active": {"value": "ON", "transition": False},
                        "standby": {"value": "OFF", "transition": False}},
        },
        f"{device['id']}_input": {
            "kind": "sony", "values": [value for value, _ in _device_inputs(device)], "feedback": feedback,
            "reports": {OWN[0]: {"value": OWN[0], "transition": False}},
        },
    }


def stage(device: dict, zone: int | None) -> dict | None:
    """The TV's power and input Items and its inputs, for a room whose
    display it is (oh_features.routing); it has no zones."""
    if zone is not None:
        return None
    return {"power": sony_rest.power_item(device), "input": f"{device['id']}_input",
            "inputs": [value for value, _ in _device_inputs(device)]}


def remote(device: dict) -> dict | None:
    """What the remote page drives (av-contract): None unless controlled."""
    if not uses(device, PHASE, NAME):
        return None
    ident = device["id"]
    control = {"key": f"{ident}_key", "power": sony_rest.power_item(device)}
    if speaker_audio(device):
        control.update(mute=f"{ident}_mute",
                       volume={"item": f"{ident}_volume", **VOLUME})
    return control


def remote_layouts(device: dict | None = None) -> dict[str, dict]:
    """Button layout definition for Sony IP-controlled TVs."""
    return {
        "sony_tv": {
            "label": "Sony TV remote",
            "wide": True,
            "corners": ["power", "settings", "back", "home"],
            "top": ["input", "guide", "info", "action_menu"],
            "playback": ["previous", "rewind", "play", "pause", "stop", "fast_forward", "next"],
            "channel": True,
            "keyGroups": [
                {"label": "Apps", "keys": ["netflix", "youtube"], "columns": 2, "primary": True},
                {"label": "TV", "keys": ["tv", "exit", "options", "help"], "columns": 2},
                {"label": "Audio", "keys": ["audio", "subtitle"], "columns": 2},
                {"label": "Channels", "keys": [
                    "digit_1", "digit_2", "digit_3", "digit_4", "digit_5", "digit_6",
                    "digit_7", "digit_8", "digit_9", "digit_dot", "digit_0", "digit_enter",
                ], "columns": 3},
                {"label": "Color keys", "keys": ["red", "green", "yellow", "blue"], "columns": 4},
            ],
        },
    }


def aim(files: dict[str, str], device: dict, address: str) -> dict[str, str]:
    """`files` with the rule and sony_rest's Thing talking to the TV at
    HOST:PORT instead."""
    out = _script.aimed(files, (rule_path(device), RULE), device, lambda entry: entry.update(address=address))

    def change(thing: dict) -> None:
        thing["config"]["baseURL"] = sony_rest.base_url(address)
    if sony_rest.FILE in out:
        out[sony_rest.FILE] = retarget(out[sony_rest.FILE], sony_rest.FILE, sony_rest.thing_uid(device), change)
    return out
