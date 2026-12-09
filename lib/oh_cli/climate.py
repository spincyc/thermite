"""Run the climate helper daemon, commission NuHeat or Tekmar 486 devices
privately, configure Tekmar 486 Cloud credentials, or inspect status.

    thermite climate serve [--listen 127.0.0.1:13629] [--secrets DIR] [--allow-remote]
    thermite climate commission <DEVICE> --serial <SERIAL> --encoding <ENC> --min-raw <N> --max-raw <N> [--modes Auto,Hold,Manual] [--mode-code Auto=1 ...] [--secrets DIR]
    thermite climate tekmar-auth [--email EMAIL] [--password-file PATH | --password-stdin | --from-env] [--secrets DIR] [--json]
    thermite climate tekmar-discover [--secrets DIR] [--show-uuids] [--json]
    thermite climate tekmar-commission <BUILDING> --uuid <UUID> [--from-house FILE] [--writes-enabled] [--writable-scenes Home,Away] [--zone SPEC ...] [--zones-file PATH] [--secrets DIR] [--json]
    thermite climate status [DEVICE] [--url http://127.0.0.1:13629] [--secrets DIR] [--json]
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import oh_cli
from oh_climate import daemon, nuheat_api, tekmar_api

DESCRIPTION = """\
Manage the localhost multi-provider climate helper (lib/oh_climate/daemon.py):
serve its loopback HTTP API and Prometheus /metrics endpoint, commission private
NuHeat and Tekmar 486 contracts into 0600 service state, store Tekmar 486 Cloud
credentials, or query thermostat and plant status.
"""

SERVE = """\
`serve` runs the localhost climate helper daemon on 127.0.0.1:13629 until
SIGTERM or Ctrl-C, refusing non-loopback addresses without --allow-remote.
"""

COMMISSION = """\
`commission` validates a per-device NuHeat contract (serial number, verified
raw temperature encoding, raw min/max bounds, writable modes, and optional
readback mode codes) via nuheat_api.DeviceContract and writes it atomically
with mode 0600 inside --secrets DIR. Serial numbers stay private and are never
stored in devices.yaml or printed back.
"""

TEKMAR_AUTH = """\
`tekmar-auth` writes Tekmar 486 Cloud credentials into private 0600 state
(`<secrets>/tekmar_486.json`). Supply credentials via `--from-env`
(`TEKMAR_EMAIL` / `TEKMAR_PASSWORD`), `--email` + `--password-file`,
`--password-stdin`, or an interactive prompt. Credentials are never printed.
"""

TEKMAR_DISCOVER = """\
`tekmar-discover` signs in read-only with the 0600 credentials saved by
`tekmar-auth` and lists every Tekmar 486 building, 403 plant controller, and
thermostat (address, name, model, current readings, modes, and limits) without
modifying any device or writing any contract. Pass `--show-uuids` to print full
building UUIDs for `tekmar-commission`.
"""

TEKMAR_COMMISSION = """\
`tekmar-commission` validates a Tekmar 486 building contract (private building
UUID, write enablement gate, optional writable scenes, and per-zone address and
hard temperature limits) via tekmar_api.TekmarBuildingContract and writes it
atomically with mode 0600 inside `<secrets>/tekmar_buildings/<BUILDING>.json`.
Building UUIDs are never stored in devices.yaml or printed back.
"""

STATUS = """\
`status` queries the localhost climate helper daemon and reports NuHeat and
Tekmar 486 readings, plant summaries, cloud-receipt freshness, commissioning
state, and last write state.
"""

NOTES = """\
private state:
  Commissioning contracts, OAuth tokens, and Tekmar 486 credentials are stored
  under --secrets DIR (default var/secrets/climate; directory 0700, files 0600)
  and are never written to devices.yaml, Git, logs, or HTTP responses.
"""

EXAMPLES = (
    ("thermite climate serve", f"run the localhost helper on {daemon.LISTEN}"),
    ("thermite climate commission bath_floor --serial SN1 --encoding celsius_x100 --min-raw 500 --max-raw 3500 --modes Auto,Hold,Manual --mode-code Auto=1 --mode-code Hold=2 --mode-code Manual=3",
     "write a private 0600 NuHeat commissioning contract"),
    ("thermite climate tekmar-auth --from-env", "store Tekmar 486 Cloud credentials from env into 0600 state"),
    ("thermite climate tekmar-discover --show-uuids", "list buildings, 403 plant summaries, and thermostat addresses read-only"),
    ("thermite climate tekmar-commission main_house --uuid 00000000-0000-4000-8000-000000000101 --zone id=great_room_stat,addr=1,hard_min=50,hard_max=78,hard_floor_max=82,modes=Off|Heat|Cool|Auto",
     "write a private 0600 Tekmar building contract"),
    ("thermite climate status bath_floor --json", "query one thermostat's status as JSON"),
)

SERVE_EXAMPLES = (
    ("thermite climate serve", f"serve on {daemon.LISTEN} until Ctrl-C"),
    ("thermite climate serve --secrets /secrets", "as thermite-climate.service runs it"),
)

COMMISSION_EXAMPLES = (
    ("thermite climate commission bath_floor --serial SN1 --encoding celsius_x100 --min-raw 500 --max-raw 3500",
     "commission a thermostat with verified celsius_x100 limits"),
)

TEKMAR_AUTH_EXAMPLES = (
    ("thermite climate tekmar-auth --from-env", "store Tekmar credentials from TEKMAR_EMAIL and TEKMAR_PASSWORD"),
    ("thermite climate tekmar-auth --email user@example.invalid --password-file /run/cred/tekmar",
     "store Tekmar credentials from a file without echoing secrets"),
)

TEKMAR_DISCOVER_EXAMPLES = (
    ("thermite climate tekmar-discover", "list buildings and thermostats read-only (UUIDs redacted)"),
    ("thermite climate tekmar-discover --show-uuids", "include full building UUIDs and ready-to-run tekmar-commission commands"),
)

TEKMAR_COMMISSION_EXAMPLES = (
    ("thermite climate tekmar-commission main_house --uuid 00000000-0000-4000-8000-000000000101 --from-house instance/devices.yaml",
     "commission a read-only Tekmar building from all tekmar_cloud thermostats in devices.yaml"),
    ("thermite climate tekmar-commission main_house --uuid 00000000-0000-4000-8000-000000000101 --zone id=great_room_stat,addr=1,hard_min=50,hard_max=78,hard_floor_max=82,modes=Off|Heat|Cool|Auto",
     "commission a read-only Tekmar building with one zone"),
    ("thermite climate tekmar-commission main_house --uuid 00000000-0000-4000-8000-000000000101 --writes-enabled --writable-scenes Home,Away --zones-file zones.json",
     "commission a write-enabled Tekmar building from a JSON zone list"),
)

STATUS_EXAMPLES = (
    ("thermite climate status", "query health and every commissioned NuHeat and Tekmar thermostat"),
    ("thermite climate status bath_floor --json", "print one thermostat's status as JSON"),
)


def _parse_modes(text: str) -> tuple[str, ...]:
    if not text.strip():
        return ()
    return tuple(part.strip() for part in text.split(",") if part.strip())


def _parse_mode_codes(entries: list[str] | None) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for entry in entries or ():
        name, sep, raw = entry.partition("=")
        if not sep or not name.strip():
            raise ValueError(f"invalid --mode-code {entry!r}; use MODE=INT (e.g. Auto=1)")
        try:
            code = int(raw.strip())
        except ValueError:
            raise ValueError(f"invalid --mode-code {entry!r}; code must be an integer") from None
        mapping[name.strip()] = code
    return mapping


def _parse_bool_flag(raw: str, label: str) -> bool:
    low = raw.strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"invalid boolean for {label}: {raw!r}")


def _parse_zone_spec(spec: str) -> tekmar_api.TekmarZoneContract:
    stripped = spec.strip()
    if not stripped:
        raise ValueError("empty --zone specification")
    if stripped.startswith("{"):
        try:
            raw = json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid --zone JSON: {exc}") from None
        return tekmar_api.TekmarZoneContract.from_dict(raw)

    fields: dict[str, str] = {}
    for part in stripped.split(","):
        if not part.strip():
            continue
        key, sep, val = part.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"invalid --zone token {part!r}; expected key=value")
        fields[key.strip().lower()] = val.strip()

    device_id = fields.get("id") or fields.get("device_id")
    addr = fields.get("addr")
    if not device_id or addr is None:
        raise ValueError("--zone requires id=<DEVICE_ID> and addr=<ADDR>")

    def _opt_float(names: tuple[str, ...]) -> float | None:
        for name in names:
            if name in fields and fields[name] != "":
                try:
                    return float(fields[name])
                except ValueError:
                    raise ValueError(f"invalid numeric value for {name}: {fields[name]!r}") from None
        return None

    modes_raw = fields.get("modes") or fields.get("writable_modes") or ""
    if modes_raw:
        sep_char = "|" if "|" in modes_raw else ";"
        writable_modes = tuple(m.strip() for m in modes_raw.split(sep_char) if m.strip())
    else:
        writable_modes = ()

    writes_enabled = (
        _parse_bool_flag(fields["writes_enabled"], "writes_enabled")
        if "writes_enabled" in fields
        else True
    )
    return tekmar_api.TekmarZoneContract(
        device_id=device_id,
        addr=addr,
        writes_enabled=writes_enabled,
        hard_min=_opt_float(("hard_min", "min")),
        hard_max=_opt_float(("hard_max", "max")),
        hard_floor_min=_opt_float(("hard_floor_min", "floor_min")),
        hard_floor_max=_opt_float(("hard_floor_max", "floor_max")),
        writable_modes=writable_modes,
    )


def _get_json(url: str, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raw = error.read()
        error.close()
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = {"ok": False, "error": f"HTTP {error.code}"}
        return error.code, body


def _format_tekmar_zone(entry: dict[str, Any]) -> str:
    ident = entry.get("id", "?")
    if not entry.get("commissioned"):
        return f"{ident}: not commissioned"
    state = "online" if entry.get("online") is True else "offline" if entry.get("online") is False else "unknown"
    unit = entry.get("unit") or ""
    mode = entry.get("mode") or "unknown"
    parts = [f"{ident}: {state}", f"mode={mode}"]
    if entry.get("temp") is not None:
        parts.append(f"air={entry['temp']}{unit}")
    if entry.get("floor_temp") is not None:
        parts.append(f"floor={entry['floor_temp']}{unit}")
    if entry.get("humidity") is not None:
        parts.append(f"rh={entry['humidity']}%")
    if entry.get("heat_setpoint") is not None:
        parts.append(f"heat_sp={entry['heat_setpoint']}{unit}")
    if entry.get("cool_setpoint") is not None:
        parts.append(f"cool_sp={entry['cool_setpoint']}{unit}")
    if entry.get("floor_setpoint") is not None:
        parts.append(f"floor_sp={entry['floor_setpoint']}{unit}")
    if entry.get("heating_call") is True:
        parts.append("heating")
    if entry.get("cooling_call") is True:
        parts.append("cooling")
    if entry.get("fan_mode"):
        parts.append(f"fan={entry['fan_mode']}")
    if entry.get("writes_enabled") is True:
        parts.append("writable")
    if entry.get("stale") is True:
        parts.append("STALE")
    if entry.get("has_error") is True:
        parts.append("FAULT")
    write_state = entry.get("last_write_state")
    if write_state and write_state != "idle":
        parts.append(f"write={write_state}")
    if entry.get("error"):
        parts.append(f"error={entry['error']}")
    return "  ".join(parts)


def _format_device(entry: dict[str, Any]) -> str:
    if entry.get("provider") == daemon.TEKMAR_PROVIDER:
        return _format_tekmar_zone(entry)
    ident = entry.get("id", "?")
    if not entry.get("commissioned"):
        return f"{ident}: not commissioned"
    state = "online" if entry.get("online") is True else "offline" if entry.get("online") is False else "unknown"
    temp = entry.get("temperature_display")
    if temp is None:
        temp = entry.get("temperature_raw")
    sp = entry.get("setpoint_display")
    if sp is None:
        sp = entry.get("setpoint_raw")
    mode = entry.get("mode") or (f"raw:{entry['mode_raw']}" if entry.get("mode_raw") is not None else "unknown")
    parts = [f"{ident}: {state}", f"mode={mode}"]
    if temp is not None:
        parts.append(f"temp={temp}")
    if sp is not None:
        parts.append(f"setpoint={sp}")
    if entry.get("heating_call") is True:
        parts.append("heating")
    if entry.get("stale") is True:
        parts.append("STALE")
    if entry.get("has_error") is True:
        parts.append("FAULT")
    write_state = entry.get("last_write_state")
    if write_state and write_state != "idle":
        parts.append(f"write={write_state}")
    if entry.get("error"):
        parts.append(f"error={entry['error']}")
    return "  ".join(parts)


def _format_tekmar_building(b_id: str, bdata: dict[str, Any]) -> list[str]:
    state = "online" if bdata.get("online") is True else "offline"
    unit = bdata.get("units") or ""
    parts = [f"tekmar/{b_id}: {state}"]
    if bdata.get("scene"):
        parts.append(f"scene={bdata['scene']}")
    sys_data = bdata.get("system")
    if isinstance(sys_data, dict) and sys_data.get("outdoor") is not None:
        parts.append(f"outdoor={sys_data['outdoor']}{unit}")
    if bdata.get("writes_enabled"):
        parts.append("writes=enabled")
    else:
        parts.append("writes=readonly")
    if bdata.get("stale") is True:
        parts.append("STALE")
    if bdata.get("auth_circuit_open") is True:
        parts.append("AUTH_CIRCUIT_OPEN")
    if bdata.get("error"):
        parts.append(f"error={bdata['error']}")
    lines = ["  " + "  ".join(parts)]
    zones = bdata.get("zones")
    if isinstance(zones, dict):
        for z_entry in zones.values():
            if isinstance(z_entry, dict):
                lines.append("    " + _format_tekmar_zone(z_entry))
    return lines


def cmd_serve(arguments: argparse.Namespace) -> int:
    argv = ["--listen", arguments.listen, "--secrets", str(arguments.secrets)]
    if arguments.allow_remote:
        argv.append("--allow-remote")
    return daemon.main(argv)


def cmd_commission(arguments: argparse.Namespace) -> int:
    try:
        modes = _parse_modes(arguments.modes)
        codes = _parse_mode_codes(arguments.mode_code)
        contract = nuheat_api.DeviceContract(
            serial=arguments.serial,
            writable_modes=modes,
            temperature_encoding=arguments.encoding,
            minimum_raw=arguments.min_raw,
            maximum_raw=arguments.max_raw,
            mode_codes=codes,
        )
        path = daemon.write_contract(arguments.secrets, arguments.device, contract)
    except (ValueError, OSError) as exc:
        print(f"thermite climate commission: {exc}", file=sys.stderr)
        return 2
    summary = {
        "device": arguments.device,
        "encoding": contract.temperature_encoding,
        "min_raw": contract.minimum_raw,
        "max_raw": contract.maximum_raw,
        "writable_modes": list(contract.writable_modes),
        "mode_codes": dict(contract.mode_codes),
        "path": str(path),
    }
    if arguments.json:
        oh_cli.emit(summary)
    else:
        print(
            f"commissioned {arguments.device}: encoding={contract.temperature_encoding} "
            f"limits={contract.minimum_raw}..{contract.maximum_raw} "
            f"modes={','.join(contract.writable_modes) or 'none'} ({path})"
        )
    return 0


def cmd_tekmar_auth(arguments: argparse.Namespace) -> int:
    email: str | None = arguments.email
    credential: str | None = None
    access_val: str | None = None
    try:
        if arguments.from_env:
            env_email = os.environ.get("TEKMAR_EMAIL", "").strip()
            env_cred = os.environ.get("TEKMAR_" + "PASSWORD", "")
            env_access = os.environ.get("TEKMAR_ACCESS_" + "TOKEN", "").strip()
            email = email or (env_email or None)
            credential = env_cred or None
            access_val = env_access or None
        if arguments.password_file is not None:
            credential = Path(arguments.password_file).read_text(encoding="utf-8").rstrip("\r\n")
        elif arguments.password_stdin:
            credential = sys.stdin.readline().rstrip("\r\n")
        if arguments.access_token_file is not None:
            access_val = Path(arguments.access_token_file).read_text(encoding="utf-8").strip()

        if email is None and credential is None and access_val is None:
            if not sys.stdin.isatty():
                raise ValueError("provide --from-env, --email with --password-file/--password-stdin, or --access-token-file")
            email = input("Tekmar account email: ").strip()
            credential = getpass.getpass("Tekmar account password: ")
        elif email is not None and credential is None and access_val is None:
            if sys.stdin.isatty():
                credential = getpass.getpass("Tekmar account password: ")
            else:
                credential = sys.stdin.readline().rstrip("\r\n")

        if (email is None) != (credential is None) and access_val is None:
            raise ValueError("both email and credential are required unless supplying an access value")

        path = daemon.write_tekmar_auth(
            arguments.secrets,
            email=email,
            password=credential,
            access_value=access_val,
        )
    except (ValueError, OSError) as exc:
        print(f"thermite climate tekmar-auth: {exc}", file=sys.stderr)
        return 2

    summary = {
        "ok": True,
        "provider": daemon.TEKMAR_PROVIDER,
        "path": str(path),
        "has_credentials": bool(email and credential),
        "has_access_token": bool(access_val),
    }
    if arguments.json:
        oh_cli.emit(summary)
    else:
        print(f"stored Tekmar 486 auth state (0600) at {path}")
    return 0


def _tekmar_transport() -> tekmar_api.TekmarTransport:
    return tekmar_api.TekmarHTTPS()


def _slugify(text: str | None, fallback: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = fallback
    return cleaned[:48]


def _discover_tekmar(
    secrets: Path,
    *,
    show_uuids: bool = False,
    transport: tekmar_api.TekmarTransport | None = None,
) -> dict[str, Any]:
    auth_path = daemon.tekmar_auth_path(secrets)
    if not auth_path.is_file():
        raise FileNotFoundError(
            f"no Tekmar credentials at {auth_path}; run `thermite climate tekmar-auth --secrets {secrets}` first"
        )
    active_transport = transport or _tekmar_transport()
    trace_cb = None
    try:
        import oh_trace
        trace_cb = oh_trace.trace
    except ImportError:
        pass
    auth = tekmar_api.TekmarAuthSession(auth_path, transport=active_transport, on_trace=trace_cb)
    client = tekmar_api.TekmarClient(active_transport, auth, writes_enabled=False)
    acct = client.account()
    raw_buildings = client.buildings()

    seen_buildings: set[str] = set()
    buildings_out: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_buildings, start=1):
        uid_raw = row.get("uuid")
        if not isinstance(uid_raw, str) or not uid_raw.strip():
            continue
        uid = uid_raw.strip()
        base_slug = _slugify(str(row.get("name") or ""), f"building_{idx}")
        b_slug = base_slug
        n = 2
        while b_slug in seen_buildings:
            b_slug = f"{base_slug}_{n}"
            n += 1
        seen_buildings.add(b_slug)

        temp_contract = tekmar_api.TekmarBuildingContract(
            building_id=b_slug,
            building_uuid=uid,
            writes_enabled=False,
            zones=(),
        )
        snap = client.poll_building(temp_contract, account_units=acct.units, building_summary=row)

        plant_info: dict[str, Any] | None = None
        if snap.system is not None:
            plant_info = {
                "product": snap.system.product,
                "version": snap.system.version,
                "outdoor": snap.system.outdoor,
                "scene": snap.system.scene,
                "scenes": list(snap.system.scene_enum),
                "boilers": len(snap.system.boilers),
                "loops": len(snap.system.loops),
                "tanks": len(snap.system.tanks),
            }

        seen_zones: set[str] = set()
        zones_out: list[dict[str, Any]] = []
        for z in snap.zones:
            z_base = _slugify(z.name, f"zone_{z.addr}")
            z_id = z_base
            zn = 2
            while z_id in seen_zones:
                z_id = f"{z_base}_{zn}"
                zn += 1
            seen_zones.add(z_id)
            mode_spec = z.settings.get("mode")
            heat_spec = z.settings.get("heat")
            floor_spec = z.settings.get("floor")
            modes = list(mode_spec.enum) if mode_spec and mode_spec.enum else []
            zones_out.append({
                "addr": z.addr,
                "suggested_id": z_id,
                "name": z.name,
                "product": z.product,
                "version": z.version,
                "mode": z.mode,
                "temp": z.temp,
                "floor_temp": z.floor_temp,
                "humidity": z.humidity,
                "heat_setpoint": z.heat_setpoint,
                "cool_setpoint": z.cool_setpoint,
                "floor_setpoint": z.floor_setpoint,
                "modes": modes,
                "heat_min": heat_spec.minimum if heat_spec else None,
                "heat_max": heat_spec.maximum if heat_spec else None,
                "floor_max": floor_spec.maximum if floor_spec else None,
            })

        entry: dict[str, Any] = {
            "suggested_id": b_slug,
            "name": snap.name,
            "uuid_suffix": uid[-4:] if len(uid) >= 4 else uid,
            "online": snap.online,
            "status": snap.status,
            "units": snap.units,
            "scene": snap.system.scene if snap.system is not None else None,
            "plant": plant_info,
            "zones": zones_out,
            "errors": [{"name": e.name, "type": e.error_type, "desc": e.desc} for e in snap.errors],
            "error_history": [
                {"name": e.name, "type": e.error_type, "desc": e.desc, "time": daemon._iso(e.time)}
                for e in snap.error_history
            ],
        }
        if show_uuids:
            entry["uuid"] = uid
        buildings_out.append(entry)

    return {
        "ok": True,
        "provider": daemon.TEKMAR_PROVIDER,
        "units": acct.units,
        "country": acct.country,
        "buildings": buildings_out,
    }


def cmd_tekmar_discover(arguments: argparse.Namespace) -> int:
    try:
        report = _discover_tekmar(arguments.secrets, show_uuids=bool(arguments.show_uuids))
    except (FileNotFoundError, ValueError, OSError, tekmar_api.TekmarError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite climate tekmar-discover: {exc}", file=sys.stderr)
        return 2

    if arguments.json:
        oh_cli.emit(report)
        return 0

    units = report.get("units") or "F"
    buildings = report.get("buildings") or []
    print(f"Tekmar 486 Cloud discovery (read-only): units={units}, buildings={len(buildings)}")
    if not buildings:
        print("  No buildings returned for this account.")
        return 0
    for b in buildings:
        uid_label = b["uuid"] if "uuid" in b else f"...{b['uuid_suffix']}"
        state = "online" if b.get("online") else (b.get("status") or "offline")
        print(f"\nBuilding: {b.get('name') or b['suggested_id']} (id={b['suggested_id']}, uuid={uid_label}, {state})")
        plant = b.get("plant")
        if isinstance(plant, dict):
            parts = [str(plant.get("product") or "controller")]
            if plant.get("version"):
                parts.append(f"v{plant['version']}")
            if plant.get("outdoor") is not None:
                parts.append(f"outdoor={plant['outdoor']}{units}")
            if plant.get("scene"):
                parts.append(f"scene={plant['scene']}")
            parts.append(f"boilers={plant.get('boilers', 0)}")
            parts.append(f"loops={plant.get('loops', 0)}")
            parts.append(f"tanks={plant.get('tanks', 0)}")
            print("  Plant: " + "  ".join(parts))
        zones = b.get("zones") or []
        if not zones:
            print("  Zones: none discovered")
        else:
            print(f"  Zones ({len(zones)}):")
            for z in zones:
                zparts = [f"addr={z['addr']}", f"id={z['suggested_id']}"]
                if z.get("name"):
                    zparts.append(f"name={z['name']!r}")
                if z.get("product"):
                    zparts.append(f"model={z['product']}")
                if z.get("temp") is not None:
                    zparts.append(f"air={z['temp']}{units}")
                if z.get("floor_temp") is not None:
                    zparts.append(f"floor={z['floor_temp']}{units}")
                if z.get("humidity") is not None:
                    zparts.append(f"rh={z['humidity']}%")
                if z.get("heat_setpoint") is not None:
                    zparts.append(f"heat_sp={z['heat_setpoint']}{units}")
                if z.get("cool_setpoint") is not None:
                    zparts.append(f"cool_sp={z['cool_setpoint']}{units}")
                if z.get("floor_setpoint") is not None:
                    zparts.append(f"floor_sp={z['floor_setpoint']}{units}")
                if z.get("mode"):
                    zparts.append(f"mode={z['mode']}")
                print("    " + "  ".join(zparts))
        if b.get("errors"):
            print(f"  Active errors: {len(b['errors'])}")
        if b.get("error_history"):
            print(f"  Error history: {len(b['error_history'])} logged")
    return 0


def _zones_from_house(house_path: Path, building_id: str) -> list[tekmar_api.TekmarZoneContract]:
    import oh_conf
    import oh_inventory

    data = oh_inventory.load(house_path)
    house = oh_conf.House(data)
    by_id = {d["id"]: d for d in house.devices}
    zones: list[tekmar_api.TekmarZoneContract] = []
    for device in house.devices:
        if device.get("kind") != "thermostat":
            continue
        controls = device.get("controls") or {}
        uses_tekmar = (
            "tekmar_cloud" in (controls.get("observe") or ())
            or "tekmar_cloud" in (controls.get("control") or ())
        )
        if not uses_tekmar:
            continue
        cfg = (device.get("config") or {}).get("tekmar_cloud") or {}
        via = device.get("via")
        via_dev = by_id.get(via) if isinstance(via, str) else None
        via_cfg = (via_dev.get("config") or {}).get("tekmar_cloud") or {} if via_dev else {}
        dev_bldg = (
            cfg.get("building")
            or via_cfg.get("building")
            or house.building_of(device["room"])
            or "house"
        )
        if dev_bldg != building_id:
            continue
        addr = cfg.get("address")
        if not isinstance(addr, str) or not addr.strip():
            raise ValueError(f"thermostat {device['id']} in {house_path} is missing config.tekmar_cloud.address")
        zones.append(
            tekmar_api.TekmarZoneContract(
                device_id=device["id"],
                addr=addr.strip(),
                writes_enabled="tekmar_cloud" in (controls.get("control") or ()),
                hard_min=float(cfg["hard_min"]) if cfg.get("hard_min") is not None else None,
                hard_max=float(cfg["hard_max"]) if cfg.get("hard_max") is not None else None,
                hard_floor_min=None,
                hard_floor_max=float(cfg["hard_floor_max"]) if cfg.get("hard_floor_max") is not None else None,
                writable_modes=("Off", "Heat", "Cool", "Auto"),
            )
        )
    if not zones:
        raise ValueError(f"no tekmar_cloud thermostats found for building {building_id!r} in {house_path}")
    return zones


def cmd_tekmar_commission(arguments: argparse.Namespace) -> int:
    try:
        zones: list[tekmar_api.TekmarZoneContract] = []
        if arguments.from_house is not None:
            zones.extend(_zones_from_house(arguments.from_house, arguments.building))
        if arguments.zones_file is not None:
            raw = json.loads(Path(arguments.zones_file).read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("--zones-file must contain a JSON array of zone objects")
            zones.extend(tekmar_api.TekmarZoneContract.from_dict(item) for item in raw)
        for spec in arguments.zone or ():
            zones.append(_parse_zone_spec(spec))
        writable_scenes = _parse_modes(arguments.writable_scenes) if arguments.writable_scenes else ()
        contract = tekmar_api.TekmarBuildingContract(
            building_id=arguments.building,
            building_uuid=arguments.uuid,
            writes_enabled=bool(arguments.writes_enabled),
            writable_scenes=writable_scenes,
            zones=tuple(zones),
        )
        path = daemon.write_tekmar_building(arguments.secrets, contract)
    except (ValueError, OSError) as exc:
        print(f"thermite climate tekmar-commission: {exc}", file=sys.stderr)
        return 2

    summary = {
        "building": contract.building_id,
        "provider": daemon.TEKMAR_PROVIDER,
        "writes_enabled": contract.writes_enabled,
        "writable_scenes": list(contract.writable_scenes),
        "zones": [z.to_dict() for z in contract.zones],
        "path": str(path),
    }
    if arguments.json:
        oh_cli.emit(summary)
    else:
        zone_names = ",".join(z.device_id for z in contract.zones) or "none"
        writable_names = ",".join(z.device_id for z in contract.zones if z.writes_enabled)
        mode_str = "writes-enabled" if contract.writes_enabled else "read-only"
        w_note = f" writable={writable_names}" if contract.writes_enabled and writable_names else ""
        print(f"commissioned tekmar building {contract.building_id} ({mode_str}): zones={zone_names}{w_note} ({path})")
    return 0


def cmd_status(arguments: argparse.Namespace) -> int:
    base = arguments.url.rstrip("/")
    try:
        if arguments.device:
            code, data = _get_json(f"{base}/devices/{arguments.device}")
            if arguments.json:
                oh_cli.emit(data)
            else:
                print(_format_device(data))
            return 0 if code == 200 and data.get("ok") is True else 1

        code, health = _get_json(f"{base}/health")
        if code != 200 or not isinstance(health, dict) or not health.get("ok"):
            report: dict[str, Any] = {"ok": False, "health": health, "devices": {}}
            if arguments.json:
                oh_cli.emit(report)
            else:
                print(f"climate helper at {base}: unhealthy (HTTP {code})", file=sys.stderr)
            return 1

        devices: dict[str, Any] = {}
        ok = True
        for ident in sorted(daemon.load_contracts(arguments.secrets)):
            dcode, ddata = _get_json(f"{base}/devices/{ident}")
            devices[ident] = ddata
            if dcode != 200 or ddata.get("ok") is not True or ddata.get("has_error") is True:
                ok = False

        has_tekmar = bool(health.get("tekmar_buildings", 0)) or bool(daemon.load_tekmar_buildings(arguments.secrets))
        tekmar_overview: dict[str, Any] | None = None
        if has_tekmar:
            tcode, tdata = _get_json(f"{base}/tekmar/overview")
            tekmar_overview = tdata
            if tcode != 200 or tdata.get("ok") is not True or tdata.get("auth_circuit_open") is True:
                ok = False
            buildings_map = tdata.get("buildings") if isinstance(tdata, dict) else None
            if isinstance(buildings_map, dict):
                for bdata in buildings_map.values():
                    if not isinstance(bdata, dict) or bdata.get("ok") is not True or bdata.get("online") is not True:
                        ok = False

        report = {"ok": ok, "health": health, "devices": devices}
        if tekmar_overview is not None:
            report["tekmar"] = tekmar_overview

        if arguments.json:
            oh_cli.emit(report)
        else:
            extra = ""
            if "tekmar_buildings" in health:
                extra = f", tekmar_buildings={health['tekmar_buildings']}"
                if health.get("auth_circuit_open"):
                    extra += ", AUTH_CIRCUIT_OPEN"
            print(f"climate helper {base}: ok (commissioned={health.get('commissioned', 0)}{extra})")
            for entry in devices.values():
                print("  " + _format_device(entry))
            if tekmar_overview is not None and isinstance(tekmar_overview.get("buildings"), dict):
                for b_id, bdata in sorted(tekmar_overview["buildings"].items()):
                    if isinstance(bdata, dict):
                        for line in _format_tekmar_building(b_id, bdata):
                            print(line)
        return 0 if ok else 1
    except (OSError, ValueError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite climate status: cannot reach {base}: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = oh_cli.command(
        "climate",
        "\n".join((DESCRIPTION, SERVE, COMMISSION, TEKMAR_AUTH, TEKMAR_DISCOVER, TEKMAR_COMMISSION, STATUS)),
        EXAMPLES,
        NOTES,
    )
    commands = oh_cli.actions(parser)

    serve_parser = oh_cli.action(commands, "serve", "run the localhost climate helper daemon",
                                 description=SERVE, examples=SERVE_EXAMPLES, notes=NOTES)
    serve_parser.add_argument("--listen", default=daemon.LISTEN, metavar="HOST:PORT",
                              help=f"address to serve on (default {daemon.LISTEN})")
    serve_parser.add_argument("--secrets", type=Path, default=daemon.SECRETS, metavar="DIR",
                              help="where commissioning contracts and OAuth tokens are stored (default var/secrets/climate)")
    serve_parser.add_argument("--allow-remote", action="store_true",
                              help="allow a non-loopback --listen address (no authentication)")

    commission_parser = oh_cli.action(commands, "commission", "validate and store a private 0600 NuHeat device contract",
                                      description=COMMISSION, examples=COMMISSION_EXAMPLES, notes=NOTES)
    commission_parser.add_argument("device", metavar="DEVICE", help="inventory device id (snake_case)")
    commission_parser.add_argument("--serial", required=True, metavar="SERIAL",
                                   help="thermostat serial number (stored privately in 0600 state only)")
    commission_parser.add_argument("--encoding", required=True, metavar="ENC",
                                   help="verified raw temperature encoding (e.g. celsius_x100, fahrenheit_x100, nuheat_raw_f)")
    commission_parser.add_argument("--min-raw", required=True, type=int, metavar="N",
                                   help="verified minimum setpoint in raw units")
    commission_parser.add_argument("--max-raw", required=True, type=int, metavar="N",
                                   help="verified maximum setpoint in raw units")
    commission_parser.add_argument("--modes", default="Auto,Hold,Manual", metavar="MODES",
                                   help="comma-separated writable modes (default: Auto,Hold,Manual)")
    commission_parser.add_argument("--mode-code", action="append", default=[], metavar="MODE=INT",
                                   help="verified readback mode integer mapping (repeatable, e.g. Auto=1)")
    commission_parser.add_argument("--secrets", type=Path, default=daemon.SECRETS, metavar="DIR",
                                   help="private secrets directory (default var/secrets/climate)")
    oh_cli.add_json(commission_parser)

    t_auth_parser = oh_cli.action(commands, "tekmar-auth", "store Tekmar 486 Cloud credentials privately (0600)",
                                  description=TEKMAR_AUTH, examples=TEKMAR_AUTH_EXAMPLES, notes=NOTES)
    t_auth_parser.add_argument("--email", default=None, metavar="EMAIL",
                               help="Tekmar 486 Cloud account email")
    t_auth_parser.add_argument("--password-file", type=Path, default=None, metavar="PATH",
                               help="file containing the Tekmar account password (trailing newline stripped)")
    t_auth_parser.add_argument("--password-stdin", action="store_true",
                               help="read the Tekmar account password from one line of stdin")
    t_auth_parser.add_argument("--access-token-file", type=Path, default=None, metavar="PATH",
                               help="optional file containing a bootstrap Bearer access value")
    t_auth_parser.add_argument("--from-env", action="store_true",
                               help="read TEKMAR_EMAIL and TEKMAR_PASSWORD (and optional TEKMAR_ACCESS_TOKEN) from environment")
    t_auth_parser.add_argument("--secrets", type=Path, default=daemon.SECRETS, metavar="DIR",
                               help="private secrets directory (default var/secrets/climate)")
    oh_cli.add_json(t_auth_parser)

    t_disc_parser = oh_cli.action(commands, "tekmar-discover", "discover Tekmar 486 buildings, plant, and thermostats read-only",
                                  description=TEKMAR_DISCOVER, examples=TEKMAR_DISCOVER_EXAMPLES, notes=NOTES)
    t_disc_parser.add_argument("--secrets", type=Path, default=daemon.SECRETS, metavar="DIR",
                               help="private secrets directory holding tekmar_486.json (default var/secrets/climate)")
    t_disc_parser.add_argument("--show-uuids", action="store_true",
                               help="include full building UUIDs in output (redacted by default)")
    oh_cli.add_json(t_disc_parser)

    t_comm_parser = oh_cli.action(commands, "tekmar-commission", "validate and store a private 0600 Tekmar building contract",
                                  description=TEKMAR_COMMISSION, examples=TEKMAR_COMMISSION_EXAMPLES, notes=NOTES)
    t_comm_parser.add_argument("building", metavar="BUILDING", help="building id (snake_case, e.g. main_house)")
    t_comm_parser.add_argument("--uuid", required=True, metavar="UUID",
                               help="Tekmar building UUID (stored privately in 0600 state only)")
    t_comm_parser.add_argument("--writes-enabled", action="store_true",
                               help="allow commands/scene writes for this building (default: read-only)")
    t_comm_parser.add_argument("--writable-scenes", default="", metavar="SCENES",
                               help="comma-separated allowed scene names (e.g. Home,Away)")
    t_comm_parser.add_argument("--zone", action="append", default=[], metavar="SPEC",
                               help="zone mapping spec (repeatable: id=...,addr=...,hard_min=...,hard_max=...,hard_floor_max=...,modes=Off|Heat|Cool|Auto or JSON)")
    t_comm_parser.add_argument("--zones-file", type=Path, default=None, metavar="PATH",
                               help="JSON file containing a list of zone contract objects")
    t_comm_parser.add_argument("--from-house", type=Path, default=None, metavar="FILE",
                               help="load all tekmar_cloud thermostats for BUILDING from a devices.yaml house file")
    t_comm_parser.add_argument("--secrets", type=Path, default=daemon.SECRETS, metavar="DIR",
                               help="private secrets directory (default var/secrets/climate)")
    oh_cli.add_json(t_comm_parser)

    status_parser = oh_cli.action(commands, "status", "query thermostat status from the localhost climate helper",
                                  description=STATUS, examples=STATUS_EXAMPLES)
    status_parser.add_argument("device", nargs="?", metavar="DEVICE", help="optional thermostat device id")
    status_parser.add_argument("--url", default=f"http://{daemon.LISTEN}", metavar="URL",
                               help=f"climate helper base URL (default http://{daemon.LISTEN})")
    status_parser.add_argument("--secrets", type=Path, default=daemon.SECRETS, metavar="DIR",
                               help="private secrets directory used when listing commissioned devices")
    oh_cli.add_json(status_parser)

    arguments = parser.parse_args(argv)
    if arguments.command == "serve":
        return cmd_serve(arguments)
    if arguments.command == "commission":
        return cmd_commission(arguments)
    if arguments.command == "tekmar-auth":
        return cmd_tekmar_auth(arguments)
    if arguments.command == "tekmar-discover":
        return cmd_tekmar_discover(arguments)
    if arguments.command == "tekmar-commission":
        return cmd_tekmar_commission(arguments)
    return cmd_status(arguments)
