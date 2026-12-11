"""Integrations: one module per way openHAB talks to a kind of device.

Each module owns everything about its integration, and tells the generic
code about it through hooks: the names oh_integrations._hooks.HOOKS
declares, each with what it is for. Every module defines the required ones
(NAME, PHASE, FILE, HEADER, ADDONS, ASSETS, validate(), render()) and any of
the others it has something to say for. The generic code reads a hook as an
attribute of a module of REGISTRY, which answers one it does not define with
the hook's default, and finds the modules that define one with defining();
it imports no integration by name (tests/test_hooks.py holds both the
table and its readers to this).

A module renders exactly the devices that list NAME under controls.<PHASE>.
Adding an integration is one module, one line in REGISTRY, its name in the
`order` of each hook it defines that only one integration answers for a
device, and its test; one with a rule of its own adds the rule's source
and renders it through _script. Modules whose names start with an
underscore are helpers shared by integrations, not integrations.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, cast as _cast, overload

from oh_shape import Key

if TYPE_CHECKING:
    from oh_conf import House

from . import _hooks
from . import (androidtv_googletv, avpro_telnet, bk808_cec, bk808_http, cast, denonmarantz_http, drhdmi_http, globalcache_ir, heos, liebherr_cloud, network_ping, nuheat_http, pyatv_http, sonos,
               sony_adcp, sony_ip_control, sony_rest, tekmar_cloud, tuya_local, ukm404_http, unifi_protect, vrroom_http, vrroom_telnet, wiim_http, yoke_ywp)

#: Implemented integrations, in render order; a room page lists each device's
#: points in this order. Which of two a device lists is asked first for a
#: hook only one answers is that hook's `order` (_hooks.HOOKS), not this.
REGISTRY = (network_ping, sony_rest, sony_ip_control, cast, androidtv_googletv, pyatv_http, sonos, denonmarantz_http, heos,
            wiim_http, sony_adcp, bk808_http, ukm404_http, vrroom_http, vrroom_telnet, avpro_telnet, unifi_protect, drhdmi_http, globalcache_ir, bk808_cec, nuheat_http, tekmar_cloud, liebherr_cloud, tuya_local, yoke_ywp)
for _module in REGISTRY:
    _module.__getattr__ = _hooks.absent  # type: ignore[method-assign]  # a module's own __getattr__ (PEP 562)

PHASES = ("observe", "control")

#: Names devices.yaml may already use for integrations not implemented yet,
#: by phase. They validate but render nothing, which thermite check house
#: and thermite generate say of each one a device lists (planned()). A name
#: moves from here to REGISTRY when its module exists.
PLANNED = {
    "observe": frozenset(),
    "control": frozenset({
        "androidtv_shieldtv",
        "adb", "telnet",
        # A contact closure from a relay module (such as a Global Caché
        # iTach IP2CC) replacing a Control4 controller's relay port.
        "relay",
    }),
}


def planned(device: dict) -> list[tuple[str, str]]:
    """(phase, name) of each name the device lists that is PLANNED."""
    controls = device.get("controls") or {}
    return [(phase, name) for phase in PHASES for name in dict.fromkeys(controls.get(phase) or [])
            if name in PLANNED[phase]]


def planned_text(device: str, phase: str, name: str) -> str:
    """What a person is told of a planned name a device lists."""
    does = {"observe": "reads", "control": "commands"}[phase]
    return (f"{device}: {name} under controls.{phase} is an integration thermite does not have yet: the name is "
            f"accepted and renders nothing (no Thing, Item, rule, check or alert), so nothing {does} the device "
            "through it")


def allowed() -> dict[str, set[str]]:
    """Every integration name devices.yaml may use, per phase."""
    names = {phase: set(PLANNED[phase]) for phase in PHASES}
    for module in REGISTRY:
        names[module.PHASE].add(module.NAME)
        if module.CONTROL:
            names["control"].add(module.NAME)
    return names


def defining(hook: str) -> tuple:
    """The integrations that define `hook`: in the hook's `order` where one
    answers for a device, so the first that does is the one; in render
    order where each has its say."""
    order = _hooks.HOOKS[hook].order
    modules = [module for module in REGISTRY if hook in vars(module)]
    if order is not None:
        modules.sort(key=lambda module: order.index(module.NAME) if module.NAME in order else len(order))
    return tuple(modules)


def helper_services(house: House | dict) -> set[str]:
    """Systemd unit names of conditional localhost helper daemons needed by `house`."""
    from oh_conf import uses

    devices = house.devices if hasattr(house, "devices") else (house.get("devices") or ())
    return {
        module.HELPER_SERVICE
        for module in defining("HELPER_SERVICE")
        if module.HELPER_SERVICE
        and any(uses(_cast(dict, device), module.PHASE, module.NAME) for device in devices if isinstance(device, dict))
    }


def powered(device: dict, items: dict[str, dict]) -> dict[str, str]:
    """The power Item each of a device's readings needs on: what its
    integrations' powered_by() declare, else the device's only power Switch.
    items maps the device's Item names to their Items. A power Item, a power
    state and the problem text need nothing on."""
    def power(item: dict) -> bool:
        return "Power" in (item.get("tags") or [])
    switches = [name for name, item in items.items() if power(item) and str(item.get("type")).split(":")[0] == "Switch"]
    declared = {}
    for module in defining("powered_by"):
        if module.NAME in ((device.get("controls") or {}).get(module.PHASE) or []):
            declared.update(module.powered_by(device))
    needs = {}
    for name, item in items.items():
        need = declared.get(name, switches[0] if len(switches) == 1 else None)
        if need in items and not power(item) and not name.endswith("_problem"):
            needs[name] = need
    return needs


@overload
def declared(hook: Literal["DEVICE_KEYS", "HOUSE_KEYS"], modules=REGISTRY) -> dict[str, Key]: ...
@overload
def declared(hook: str, modules=REGISTRY) -> tuple | dict[str, Key]: ...
def declared(hook: str, modules=REGISTRY) -> tuple | dict[str, Key]:
    """Every value of the tuple `hook` across `modules`, in their order,
    without repeats; for a declaration of keys (DEVICE_KEYS, HOUSE_KEYS),
    {key: its oh_shape.Key}, and a key two of them declare is an error.
    The modules may be more than the integrations: a feature declares its
    house keys and Items under the same names, and answers nothing for a
    name it lacks."""
    default: Any = _hooks.HOOKS[hook].default  # of the hook's own kind: a tuple, or keys
    if _hooks.HOOKS[hook].kind != _hooks.KEYS:
        return tuple(dict.fromkeys(value for module in modules for value in getattr(module, hook, default)))
    keys: dict[str, Key] = {}
    for module in modules:
        for name, key in dict(getattr(module, hook, default)).items():
            if keys.setdefault(name, key) is not key:
                raise ValueError(f"{hook}: {module.__name__} declares {name}, which another module declares too")
    return keys
