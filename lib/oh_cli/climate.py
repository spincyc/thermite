"""Run the climate helper daemon, sync Tekmar 486 house contracts, configure
Tekmar 486 Cloud credentials, commission NuHeat devices, or inspect status.

    thermite climate sync [--house FILE] [--building ID ...] [--building-uuid ID=UUID ...] [--read-only] [--discover] [--dry-run] [--url URL] [--secrets DIR] [--json]
    thermite climate tekmar-auth [--email EMAIL] [--password-file PATH | --password-stdin | --from-env] [--verify] [--secrets DIR] [--json]
    thermite climate tekmar-discover [--secrets DIR] [--show-uuids] [--json]
    thermite climate tekmar-commission <BUILDING> [--uuid <UUID>] [--from-house FILE] [--writes-enabled | --read-only] [--writable-scenes Home,Away] [--zone SPEC ...] [--zones-file PATH] [--secrets DIR] [--json]
    thermite climate status [DEVICE] [--url http://127.0.0.1:13629] [--json]
    thermite climate serve [--listen 127.0.0.1:13629] [--secrets DIR] [--allow-remote]
    thermite climate commission <DEVICE> --serial <SERIAL> --encoding <ENC> --min-raw <N> --max-raw <N> [--modes Auto,Hold,Manual] [--mode-code Auto=1 ...] [--secrets DIR]
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import oh_cli
from oh_climate import daemon, nuheat_api, tekmar_api

DEFAULT_TEKMAR_MODES: tuple[str, ...] = ("Off", "Heat", "Cool", "Auto", "Vent")
DEFAULT_TEKMAR_SCENES: tuple[str, ...] = ("Normal", "Away", "Perm UnOcc", "Temp Occ")
_KEEP_EXISTING_UUID = "__KEEP_EXISTING__"

DESCRIPTION = """\
Manage the localhost multi-provider climate helper (lib/oh_climate/daemon.py):
sync Tekmar 486 building contracts directly from instance/devices.yaml, store
Tekmar 486 Cloud credentials into 0600 service custody, serve the loopback HTTP
API and Prometheus /metrics endpoint, commission NuHeat contracts, or inspect
thermostat and plant status.
"""

SYNC = """\
`sync` reads every tekmar_cloud gateway and thermostat in instance/devices.yaml,
preserves existing commissioned building UUIDs (auto-discovering and matching
any uncommissioned building by bus address), writes updated 0600 contracts into
service state in one step, and hot-refreshes the running helper with no restart.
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
(`tekmar_486.json`). On a host with an installed climate helper, omitting
`--secrets` installs atomically into service custody with zero manual `install`
commands. Supply credentials via `--from-env` (`TEKMAR_EMAIL` /
`TEKMAR_PASSWORD`), `--email` + `--password-file`, `--password-stdin`, or an
interactive prompt. Credentials are never printed.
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
Omit `--uuid` to preserve an already-commissioned building's UUID. Building
UUIDs are never stored in devices.yaml or printed back.
"""

STATUS = """\
`status` queries the localhost climate helper daemon over loopback HTTP and
reports NuHeat and Tekmar 486 readings, plant summaries, cloud-receipt
freshness, commissioning state, and last write state.
"""

NOTES = """\
private state:
  Commissioning contracts, OAuth tokens, and Tekmar 486 credentials are stored
  in private 0700/0600 service state (or --secrets DIR for local staging) and
  are never written to devices.yaml, Git, logs, or HTTP responses.
"""

EXAMPLES = (
    ("thermite climate tekmar-auth", "prompt for Tekmar 486 Cloud credentials and install into 0600 service state"),
    ("thermite climate sync", "sync all tekmar_cloud buildings and zones from devices.yaml and hot-refresh"),
    ("thermite climate sync --dry-run", "preview what house sync would change without writing"),
    ("thermite climate status", "query health and every commissioned NuHeat and Tekmar thermostat"),
    ("thermite climate tekmar-discover", "list buildings, 403 plant summaries, and thermostat addresses read-only"),
    ("thermite climate serve", f"run the localhost helper on {daemon.LISTEN}"),
    ("thermite climate status bath_floor --json", "query one thermostat's status as JSON"),
)

SYNC_EXAMPLES = (
    ("thermite climate sync", "sync all tekmar_cloud buildings from the active site and hot-refresh"),
    ("thermite climate sync --dry-run", "show create/update/unchanged buildings without touching service state"),
    ("thermite climate sync --read-only", "force every synced building and zone read-only"),
    ("thermite climate sync --house instance/devices.yaml --secrets var/secrets/climate",
     "sync a local secrets directory without elevated privileges"),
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
    ("thermite climate tekmar-auth", "prompt for Tekmar credentials and install directly into service state"),
    ("thermite climate tekmar-auth --from-env --verify", "store and verify Tekmar credentials from environment"),
    ("thermite climate tekmar-auth --email user@example.invalid --password-file /run/cred/tekmar",
     "store Tekmar credentials from a file without echoing secrets"),
)

TEKMAR_DISCOVER_EXAMPLES = (
    ("thermite climate tekmar-discover", "list buildings and thermostats read-only (UUIDs redacted)"),
    ("thermite climate tekmar-discover --show-uuids", "include full building UUIDs"),
)

TEKMAR_COMMISSION_EXAMPLES = (
    ("thermite climate tekmar-commission main_house --uuid 00000000-0000-4000-8000-000000000101 --from-house instance/devices.yaml",
     "commission a Tekmar building from all tekmar_cloud thermostats in devices.yaml"),
    ("thermite climate tekmar-commission main_house --from-house instance/devices.yaml",
     "re-sync an existing building while preserving its private UUID"),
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


def _post_json(url: str, payload: dict[str, Any] | None = None, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
    encoded = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=encoded,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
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
    if bdata.get("online") is True:
        state = "online"
    elif bdata.get("online") is None and bdata.get("status") == "initializing":
        state = "connecting"
    else:
        state = "offline"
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


def _production_target(house_path: Path | None = None) -> tuple[Path, int, int] | None:
    """Resolve (<runtime>, uid, gid) on a host with an installed climate runtime.

    Host-only modules are imported lazily so CLIMATE_APP stays stdlib-only.
    """
    try:
        import oh_deploy
        import oh_host
        import oh_paths
        import oh_service
    except ImportError:
        return None
    candidates: list[Path] = []
    if house_path is not None:
        candidates.append(house_path.parent / "host.yaml")
    if oh_paths.SITE != oh_paths.PROGRAM:
        candidates.append(oh_paths.SITE / "instance/host.yaml")
    for candidate in candidates:
        if candidate.is_file():
            host = oh_host.load(candidate)
            runtime = oh_deploy.state(host).root
            if (runtime / "climate").is_dir() or runtime.is_dir():
                return runtime, int(host["uid"]), int(host["gid"])
            return None
    default_runtime = Path(oh_host.DEFAULT_ROOT) / oh_deploy.RUNTIME
    if (default_runtime / "climate").is_dir():
        return default_runtime, oh_service.UID, oh_service.GID
    return None


def _run_secrets_helper(
    runtime: Path,
    uid: int,
    gid: int,
    *,
    source: Path | None = None,
    climate_status: bool = False,
) -> dict[str, Any]:
    """Invoke oh_install/secrets.py directly if privileged, otherwise via one sudo call."""
    import oh_paths

    if os.geteuid() == 0 or (os.geteuid() == uid and os.getegid() == gid):
        from oh_install import secrets as secrets_mod
        if climate_status:
            return secrets_mod.climate_status(runtime, uid=uid, gid=gid)
        if source is None:
            raise ValueError("source staging directory is required")
        return secrets_mod.install_climate(runtime, source=source, uid=uid, gid=gid)

    helper = oh_paths.PROGRAM / "lib/oh_install/secrets.py"
    argv = [
        "sudo",
        "/usr/bin/python3",
        "-I",
        "-B",
        str(helper),
        str(runtime),
        "--uid",
        str(uid),
        "--gid",
        str(gid),
    ]
    if climate_status:
        argv.append("--climate-status")
    else:
        if source is None:
            raise ValueError("source staging directory is required")
        argv.extend(["--climate", "--source", str(source)])

    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"secrets helper exited {proc.returncode}").strip()
        raise RuntimeError(detail)
    try:
        parsed = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"unexpected secrets helper output: {exc}") from None
    if not isinstance(parsed, dict):
        raise RuntimeError("unexpected secrets helper response")
    return parsed


def _discover_via_container(*, show_uuids: bool = False) -> dict[str, Any]:
    """Run read-only tekmar-discover inside the running thermite-climate container."""
    import oh_units

    container = oh_units.CONTAINERS[oh_units.CLIMATE]
    argv = [
        "podman",
        "exec",
        container,
        "python3",
        "/app/bin/thermite",
        "climate",
        "tekmar-discover",
        "--secrets",
        "/secrets",
        "--json",
    ]
    if show_uuids:
        argv.append("--show-uuids")
    if os.geteuid() != 0:
        argv = ["sudo", *argv]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    raw_out = (proc.stdout or "").strip()
    if raw_out:
        try:
            data = json.loads(raw_out)
        except ValueError:
            data = None
        if isinstance(data, dict):
            if data.get("ok") is True:
                return data
            raise RuntimeError(str(data.get("error") or f"discovery failed inside {container}"))
    detail = (proc.stderr or raw_out or f"podman exec {container} exited {proc.returncode}").strip()
    raise RuntimeError(
        f"cannot discover Tekmar buildings via {container} ({detail}); "
        "ensure thermite-climate.service is running or pass --building-uuid BUILDING=UUID"
    )


def _verify_tekmar_auth(secrets: Path, *, transport: tekmar_api.TekmarTransport | None = None) -> dict[str, Any]:
    active_transport = transport or _tekmar_transport()
    auth = tekmar_api.TekmarAuthSession(daemon.tekmar_auth_path(secrets), transport=active_transport)
    client = tekmar_api.TekmarClient(active_transport, auth, writes_enabled=False)
    acct = client.account()
    buildings = client.buildings()
    return {"units": acct.units, "country": acct.country, "buildings": len(buildings)}


def cmd_tekmar_auth(arguments: argparse.Namespace) -> int:
    email: str | None = arguments.email
    credential: str | None = None
    access_val: str | None = None
    verified_info: dict[str, Any] | None = None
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

        target = _production_target() if arguments.secrets is None else None
        if target is not None:
            runtime, uid, gid = target
            tmp_dir = Path(tempfile.mkdtemp(prefix="thermite-tekmar-auth-"))
            try:
                os.chmod(tmp_dir, 0o700)
                daemon.write_tekmar_auth(
                    tmp_dir,
                    email=email,
                    password=credential,
                    access_value=access_val,
                )
                if arguments.verify:
                    verified_info = _verify_tekmar_auth(tmp_dir)
                _run_secrets_helper(runtime, uid, gid, source=tmp_dir)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            path = runtime / "climate/secrets/tekmar_486.json"
            installed_service = True
        else:
            secrets_dir = arguments.secrets if arguments.secrets is not None else daemon.SECRETS
            path = daemon.write_tekmar_auth(
                secrets_dir,
                email=email,
                password=credential,
                access_value=access_val,
            )
            if arguments.verify:
                verified_info = _verify_tekmar_auth(secrets_dir)
            installed_service = False
    except (ValueError, OSError, RuntimeError, tekmar_api.TekmarError) as exc:
        print(f"thermite climate tekmar-auth: {exc}", file=sys.stderr)
        return 2

    summary: dict[str, Any] = {
        "ok": True,
        "provider": daemon.TEKMAR_PROVIDER,
        "path": str(path),
        "installed_service": installed_service,
        "has_credentials": bool(email and credential),
        "has_access_token": bool(access_val),
    }
    if verified_info is not None:
        summary["verified"] = verified_info
    if arguments.json:
        oh_cli.emit(summary)
    else:
        note = " (installed to service custody; hot-reloaded with no restart)" if installed_service else ""
        ver = f" — verified ({verified_info['buildings']} buildings)" if verified_info is not None else ""
        print(f"stored Tekmar 486 auth state (0600) at {path}{note}{ver}")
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
        if arguments.secrets is not None:
            report = _discover_tekmar(arguments.secrets, show_uuids=bool(arguments.show_uuids))
        elif daemon.tekmar_auth_path(daemon.SECRETS).is_file():
            report = _discover_tekmar(daemon.SECRETS, show_uuids=bool(arguments.show_uuids))
        elif _production_target() is not None:
            report = _discover_via_container(show_uuids=bool(arguments.show_uuids))
        else:
            report = _discover_tekmar(daemon.SECRETS, show_uuids=bool(arguments.show_uuids))
    except (FileNotFoundError, ValueError, OSError, RuntimeError, tekmar_api.TekmarError) as exc:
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


def _house_tekmar_buildings(
    house_path: Path,
    *,
    read_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Group tekmar_cloud gateways and thermostats in devices.yaml by building id."""
    import oh_conf
    import oh_inventory

    data = oh_inventory.load(house_path)
    house = oh_conf.House(data)
    by_id = {d["id"]: d for d in house.devices}
    buildings: dict[str, dict[str, Any]] = {}

    def _bucket(b_id: str) -> dict[str, Any]:
        return buildings.setdefault(
            b_id,
            {"building_id": b_id, "gateway_writes": False, "gateway_name": None, "zones": []},
        )

    for device in house.devices:
        kind = device.get("kind")
        controls = device.get("controls") or {}
        uses_tekmar = (
            "tekmar_cloud" in (controls.get("observe") or ())
            or "tekmar_cloud" in (controls.get("control") or ())
        )
        if not uses_tekmar:
            continue
        is_writable = (not read_only) and ("tekmar_cloud" in (controls.get("control") or ()))
        cfg = (device.get("config") or {}).get("tekmar_cloud") or {}
        if kind == "climate_gateway":
            b_id = str(cfg.get("building") or house.building_of(device["room"]) or "house")
            entry = _bucket(b_id)
            entry["gateway_writes"] = entry["gateway_writes"] or is_writable
            if not entry["gateway_name"] and device.get("name"):
                entry["gateway_name"] = str(device["name"])
            continue
        if kind != "thermostat":
            continue
        via = device.get("via")
        via_dev = by_id.get(via) if isinstance(via, str) else None
        via_cfg = (via_dev.get("config") or {}).get("tekmar_cloud") or {} if via_dev else {}
        dev_bldg = str(
            cfg.get("building")
            or via_cfg.get("building")
            or house.building_of(device["room"])
            or "house"
        )
        addr = cfg.get("address")
        if not isinstance(addr, str) or not addr.strip():
            raise ValueError(f"thermostat {device['id']} in {house_path} is missing config.tekmar_cloud.address")
        entry = _bucket(dev_bldg)
        entry["zones"].append(
            tekmar_api.TekmarZoneContract(
                device_id=device["id"],
                addr=addr.strip(),
                writes_enabled=is_writable,
                hard_min=float(cfg["hard_min"]) if cfg.get("hard_min") is not None else None,
                hard_max=float(cfg["hard_max"]) if cfg.get("hard_max") is not None else None,
                hard_floor_min=None,
                hard_floor_max=float(cfg["hard_floor_max"]) if cfg.get("hard_floor_max") is not None else None,
                writable_modes=DEFAULT_TEKMAR_MODES,
            )
        )

    for entry in buildings.values():
        zones = entry["zones"]
        entry["writes_enabled"] = (not read_only) and (
            bool(entry["gateway_writes"]) or any(z.writes_enabled for z in zones)
        )
        entry["writable_scenes"] = DEFAULT_TEKMAR_SCENES if (not read_only and entry["gateway_writes"]) else ()
    return buildings


def _zones_from_house(house_path: Path, building_id: str) -> list[tekmar_api.TekmarZoneContract]:
    buildings = _house_tekmar_buildings(house_path)
    entry = buildings.get(building_id)
    if entry is None or not entry["zones"]:
        raise ValueError(f"no tekmar_cloud thermostats found for building {building_id!r} in {house_path}")
    return list(entry["zones"])


def _contract_meta(contract: tekmar_api.TekmarBuildingContract) -> dict[str, Any]:
    """Non-secret structural projection matching oh_install.secrets.climate_status."""
    return {
        "has_uuid": bool(contract.building_uuid.strip()),
        "writes_enabled": bool(contract.writes_enabled),
        "writable_scenes": list(contract.writable_scenes),
        "zones": [
            {
                "device_id": z.device_id,
                "addr": z.addr,
                "writes_enabled": bool(z.writes_enabled),
                "hard_min": z.hard_min,
                "hard_max": z.hard_max,
                "hard_floor_min": z.hard_floor_min,
                "hard_floor_max": z.hard_floor_max,
                "writable_modes": list(z.writable_modes),
            }
            for z in contract.zones
        ],
    }


def _meta_matches(existing: dict[str, Any] | None, desired: dict[str, Any]) -> bool:
    if not isinstance(existing, dict) or not existing.get("has_uuid"):
        return False
    if bool(existing.get("writes_enabled")) != bool(desired["writes_enabled"]):
        return False
    if list(existing.get("writable_scenes") or ()) != list(desired["writable_scenes"]):
        return False
    ex_zones = existing.get("zones")
    de_zones = desired["zones"]
    if not isinstance(ex_zones, list) or len(ex_zones) != len(de_zones):
        return False
    for ez, dz in zip(ex_zones, de_zones, strict=True):
        if not isinstance(ez, dict):
            return False
        for key in ("device_id", "addr", "writes_enabled", "hard_min", "hard_max", "hard_floor_min", "hard_floor_max"):
            if ez.get(key) != dz.get(key):
                return False
        if list(ez.get("writable_modes") or ()) != list(dz.get("writable_modes") or ()):
            return False
    return True


def _parse_building_uuids(entries: list[str] | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for entry in entries or ():
        b_id, sep, uid = entry.partition("=")
        b_id = b_id.strip()
        uid = uid.strip()
        if not sep or not b_id or not uid:
            raise ValueError(f"invalid --building-uuid {entry!r}; use BUILDING=UUID")
        mapping[b_id] = uid
    return mapping


def _match_cloud_building(
    b_id: str,
    zones: list[tekmar_api.TekmarZoneContract],
    gateway_name: str | None,
    cloud_buildings: list[dict[str, Any]],
    taken_uuids: set[str],
) -> tuple[dict[str, Any], list[str]]:
    matched, missing = tekmar_api.match_cloud_building(
        b_id, [z.addr for z in zones], gateway_name, cloud_buildings, taken_uuids
    )
    return dict(matched), missing


def _resolve_house_path(explicit: Path | None) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise ValueError(f"house inventory not found at {explicit}")
        return explicit
    import oh_paths

    installed = (oh_paths.PROGRAM / oh_paths.RELEASE_FILE).is_file()
    if installed and oh_paths.SITE == oh_paths.PROGRAM:
        raise ValueError("select a private site with --config DIR or pass --house FILE")
    candidate = oh_paths.SITE / "instance/devices.yaml"
    if not candidate.is_file():
        raise ValueError(f"house inventory not found at {candidate}; pass --config DIR or --house FILE")
    return candidate


def cmd_sync(arguments: argparse.Namespace) -> int:
    try:
        house_path = _resolve_house_path(arguments.house)
        uuid_overrides = _parse_building_uuids(arguments.building_uuid)
        house_buildings = _house_tekmar_buildings(house_path, read_only=bool(arguments.read_only))

        if arguments.building:
            wanted = list(dict.fromkeys(arguments.building))
            unknown = [b for b in wanted if b not in house_buildings]
            if unknown:
                avail = ", ".join(sorted(house_buildings)) or "none"
                raise ValueError(f"unknown tekmar_cloud building(s): {', '.join(unknown)} (available: {avail})")
            selected_ids = wanted
        else:
            selected_ids = sorted(house_buildings)

        if not selected_ids:
            empty_report = {"ok": True, "house": str(house_path), "dry_run": bool(arguments.dry_run), "buildings": []}
            if arguments.json:
                oh_cli.emit(empty_report)
            else:
                print(f"no tekmar_cloud buildings found in {house_path}")
            return 0

        # Resolve target mode: explicit --secrets (direct), production runtime, or local daemon.SECRETS.
        if arguments.secrets is not None:
            prod_target: tuple[Path, int, int] | None = None
            direct_secrets: Path | None = arguments.secrets
        else:
            prod_target = _production_target(house_path=house_path)
            direct_secrets = None if prod_target is not None else daemon.SECRETS

        existing_meta: dict[str, dict[str, Any]] = {}
        existing_contracts: dict[str, tekmar_api.TekmarBuildingContract] = {}
        has_tekmar_auth = False
        if prod_target is not None:
            runtime, uid, gid = prod_target
            status_info = _run_secrets_helper(runtime, uid, gid, climate_status=True)
            has_tekmar_auth = bool(status_info.get("has_tekmar_auth"))
            if isinstance(status_info.get("buildings"), dict):
                existing_meta = status_info["buildings"]
        else:
            assert direct_secrets is not None
            has_tekmar_auth = daemon.tekmar_auth_path(direct_secrets).is_file()
            for b_id, contract in daemon.load_tekmar_buildings(direct_secrets).items():
                existing_contracts[b_id] = contract
                existing_meta[b_id] = _contract_meta(contract)

        need_discover = bool(arguments.discover) or any(
            b_id not in uuid_overrides and not bool((existing_meta.get(b_id) or {}).get("has_uuid"))
            for b_id in selected_ids
        )

        cloud_buildings: list[dict[str, Any]] = []
        if need_discover:
            if not has_tekmar_auth:
                raise ValueError(
                    "Tekmar credentials are not configured yet; run `thermite climate tekmar-auth` first "
                    "or pass --building-uuid BUILDING=UUID"
                )
            if prod_target is not None:
                disc = _discover_via_container(show_uuids=True)
            else:
                assert direct_secrets is not None
                disc = _discover_tekmar(direct_secrets, show_uuids=True)
            cloud_buildings = [b for b in (disc.get("buildings") or ()) if isinstance(b, dict)]

        taken_uuids: set[str] = set(uuid_overrides.values())
        for b_id, c in existing_contracts.items():
            if b_id not in selected_ids:
                taken_uuids.add(c.building_uuid)

        planned: list[dict[str, Any]] = []
        staged_contracts: list[tuple[tekmar_api.TekmarBuildingContract, bool]] = []
        placeholder_uuid = "00000000-0000-4000-8000-000000000000"
        for b_id in selected_ids:
            entry = house_buildings[b_id]
            zones: list[tekmar_api.TekmarZoneContract] = list(entry["zones"])
            ex_meta = existing_meta.get(b_id)
            had_existing = bool(ex_meta and ex_meta.get("has_uuid"))
            warnings: list[str] = []
            matched_cloud_name: str | None = None
            keep_existing = False

            if b_id in uuid_overrides:
                chosen_uuid = uuid_overrides[b_id]
                uuid_source = "override"
            elif had_existing and not arguments.discover:
                if direct_secrets is not None and b_id in existing_contracts:
                    chosen_uuid = existing_contracts[b_id].building_uuid
                else:
                    chosen_uuid = placeholder_uuid
                    keep_existing = True
                uuid_source = "preserved"
            else:
                matched_cb, missing_addrs = _match_cloud_building(
                    b_id, zones, entry.get("gateway_name"), cloud_buildings, taken_uuids
                )
                matched_cloud_name = str(matched_cb.get("name") or matched_cb.get("suggested_id") or "")
                if missing_addrs:
                    warnings.append(f"addresses not seen on cloud: {', '.join(missing_addrs)}")
                chosen_uuid = str(matched_cb["uuid"])
                taken_uuids.add(chosen_uuid)
                uuid_source = "discovered"

            contract = tekmar_api.TekmarBuildingContract(
                building_id=b_id,
                building_uuid=chosen_uuid,
                writes_enabled=bool(entry["writes_enabled"]),
                writable_scenes=tuple(entry["writable_scenes"]),
                zones=tuple(zones),
            )
            desired_meta = _contract_meta(contract)
            if not had_existing:
                action = "create"
            elif uuid_source == "override" or not _meta_matches(ex_meta, desired_meta):
                action = "update"
            else:
                action = "unchanged"

            if action != "unchanged":
                staged_contracts.append((contract, keep_existing))

            planned.append({
                "building": b_id,
                "action": action,
                "uuid_source": uuid_source,
                "matched_cloud": matched_cloud_name,
                "writes_enabled": contract.writes_enabled,
                "writable_scenes": list(contract.writable_scenes),
                "zone_count": len(contract.zones),
                "writable_zones": [z.device_id for z in contract.zones if z.writes_enabled],
                "warnings": warnings,
                "refreshed": False,
            })

        changed_buildings = [item["building"] for item in planned if item["action"] != "unchanged"]
        if not arguments.dry_run and staged_contracts:
            if prod_target is not None:
                runtime, uid, gid = prod_target
                tmp_dir = Path(tempfile.mkdtemp(prefix="thermite-climate-sync-"))
                try:
                    os.chmod(tmp_dir, 0o700)
                    for contract, keep_existing in staged_contracts:
                        if keep_existing:
                            staged_dict = contract.to_dict()
                            staged_dict["building_uuid"] = _KEEP_EXISTING_UUID
                            daemon._write_private_json(
                                daemon.tekmar_building_path(tmp_dir, contract.building_id),
                                staged_dict,
                            )
                        else:
                            daemon.write_tekmar_building(tmp_dir, contract)
                    _run_secrets_helper(runtime, uid, gid, source=tmp_dir)
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                assert direct_secrets is not None
                for contract, _keep in staged_contracts:
                    daemon.write_tekmar_building(direct_secrets, contract)

            if not arguments.no_refresh and arguments.url:
                base = arguments.url.rstrip("/")
                for item in planned:
                    if item["action"] == "unchanged":
                        continue
                    try:
                        rcode, rdata = _post_json(f"{base}/tekmar/buildings/{item['building']}/refresh", timeout=15.0)
                        if rcode == 200 and rdata.get("ok") is True:
                            item["refreshed"] = True
                        else:
                            item["refresh_note"] = str(rdata.get("error") or f"HTTP {rcode}")
                    except (OSError, ValueError) as exc:
                        item["refresh_note"] = f"helper not reachable ({exc})"

        report: dict[str, Any] = {
            "ok": True,
            "house": str(house_path),
            "target": f"{prod_target[0]}/climate/secrets" if prod_target is not None else str(direct_secrets),
            "dry_run": bool(arguments.dry_run),
            "changed": changed_buildings,
            "buildings": planned,
        }
    except (ValueError, OSError, RuntimeError, tekmar_api.TekmarError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite climate sync: {exc}", file=sys.stderr)
        return 2

    if arguments.json:
        oh_cli.emit(report)
        return 0

    prefix = "dry-run " if report["dry_run"] else ""
    print(f"climate sync ({prefix}{report['target']}):")
    for item in report["buildings"]:
        mode_str = "writes-enabled" if item["writes_enabled"] else "read-only"
        w_zones = item["writable_zones"]
        w_note = f", writable={','.join(w_zones)}" if item["writes_enabled"] and w_zones else ""
        s_note = f", scenes={','.join(item['writable_scenes'])}" if item["writable_scenes"] else ""
        ref_note = ""
        if not report["dry_run"] and item["action"] != "unchanged":
            if item["refreshed"]:
                ref_note = "  [hot-refreshed]"
            elif item.get("refresh_note"):
                ref_note = f"  [refresh skipped: {item['refresh_note']}]"
        print(
            f"  {item['building']}: {item['action']} ({mode_str}, zones={item['zone_count']}{w_note}{s_note}, "
            f"uuid={item['uuid_source']}){ref_note}"
        )
        for warn in item["warnings"]:
            print(f"    warning: {warn}")
    return 0


def cmd_tekmar_commission(arguments: argparse.Namespace) -> int:
    try:
        zones: list[tekmar_api.TekmarZoneContract] = []
        house_writes_enabled = False
        house_scenes: tuple[str, ...] = ()
        if arguments.from_house is not None:
            house_map = _house_tekmar_buildings(arguments.from_house, read_only=bool(arguments.read_only))
            entry = house_map.get(arguments.building)
            if entry is None or not entry["zones"]:
                raise ValueError(
                    f"no tekmar_cloud thermostats found for building {arguments.building!r} in {arguments.from_house}"
                )
            zones.extend(entry["zones"])
            house_writes_enabled = bool(entry["writes_enabled"])
            house_scenes = tuple(entry["writable_scenes"])
        if arguments.zones_file is not None:
            raw = json.loads(Path(arguments.zones_file).read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("--zones-file must contain a JSON array of zone objects")
            zones.extend(tekmar_api.TekmarZoneContract.from_dict(item) for item in raw)
        for spec in arguments.zone or ():
            zones.append(_parse_zone_spec(spec))

        uid = arguments.uuid
        if not uid:
            existing = daemon.read_tekmar_building(arguments.secrets, arguments.building)
            if existing is None or not existing.building_uuid:
                raise ValueError("--uuid is required when commissioning a new building")
            uid = existing.building_uuid

        if arguments.read_only:
            writes_enabled = False
            writable_scenes: tuple[str, ...] = ()
        else:
            writes_enabled = bool(arguments.writes_enabled) or house_writes_enabled
            writable_scenes = (
                _parse_modes(arguments.writable_scenes)
                if arguments.writable_scenes
                else house_scenes
            )

        contract = tekmar_api.TekmarBuildingContract(
            building_id=arguments.building,
            building_uuid=uid,
            writes_enabled=writes_enabled,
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
        list_code, list_data = _get_json(f"{base}/devices")
        nuheat_ids: list[str] = []
        if list_code == 200 and isinstance(list_data, dict) and isinstance(list_data.get("devices"), list):
            nuheat_ids = [str(ident) for ident in list_data["devices"] if isinstance(ident, str)]
        for ident in sorted(nuheat_ids):
            dcode, ddata = _get_json(f"{base}/devices/{ident}")
            devices[ident] = ddata
            if dcode != 200 or ddata.get("ok") is not True or ddata.get("has_error") is True:
                ok = False

        has_tekmar = bool(health.get("tekmar_buildings", 0))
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
        "\n".join((DESCRIPTION, SYNC, SERVE, COMMISSION, TEKMAR_AUTH, TEKMAR_DISCOVER, TEKMAR_COMMISSION, STATUS)),
        EXAMPLES,
        NOTES,
    )
    commands = oh_cli.actions(parser)

    sync_parser = oh_cli.action(
        commands,
        "sync",
        "sync Tekmar 486 building contracts from devices.yaml and hot-refresh the helper",
        description=SYNC,
        examples=SYNC_EXAMPLES,
        notes=NOTES,
    )
    sync_parser.add_argument("--house", type=Path, default=None, metavar="FILE",
                             help="path to devices.yaml (default: <site>/instance/devices.yaml)")
    sync_parser.add_argument("--building", action="append", default=[], metavar="ID",
                             help="sync only this building id (repeatable; default: all tekmar_cloud buildings)")
    sync_parser.add_argument("--building-uuid", action="append", default=[], metavar="ID=UUID",
                             help="explicit private Tekmar building UUID override (repeatable)")
    sync_parser.add_argument("--read-only", action="store_true",
                             help="force all synced buildings and zones read-only regardless of devices.yaml")
    sync_parser.add_argument("--discover", action="store_true",
                             help="force read-only cloud discovery to verify zone addresses even when already commissioned")
    sync_parser.add_argument("-n", "--dry-run", action="store_true",
                             help="preview create/update/unchanged buildings without writing or refreshing")
    sync_parser.add_argument("--url", default=f"http://{daemon.LISTEN}", metavar="URL",
                             help=f"climate helper base URL for hot-refresh (default http://{daemon.LISTEN})")
    sync_parser.add_argument("--no-refresh", action="store_true",
                             help="do not call POST /tekmar/buildings/<id>/refresh after writing")
    sync_parser.add_argument("--secrets", type=Path, default=None, metavar="DIR",
                             help="direct local secrets directory (omit to install into production service state)")
    oh_cli.add_json(sync_parser)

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
    t_auth_parser.add_argument("--verify", action="store_true",
                               help="verify read-only Tekmar Cloud sign-in before finishing")
    t_auth_parser.add_argument("--secrets", type=Path, default=None, metavar="DIR",
                               help="direct local secrets directory (omit to install into production service state)")
    oh_cli.add_json(t_auth_parser)

    t_disc_parser = oh_cli.action(commands, "tekmar-discover", "discover Tekmar 486 buildings, plant, and thermostats read-only",
                                  description=TEKMAR_DISCOVER, examples=TEKMAR_DISCOVER_EXAMPLES, notes=NOTES)
    t_disc_parser.add_argument("--secrets", type=Path, default=None, metavar="DIR",
                               help="private secrets directory holding tekmar_486.json (omit to query the service container)")
    t_disc_parser.add_argument("--show-uuids", action="store_true",
                               help="include full building UUIDs in output (redacted by default)")
    oh_cli.add_json(t_disc_parser)

    t_comm_parser = oh_cli.action(commands, "tekmar-commission", "validate and store a private 0600 Tekmar building contract",
                                  description=TEKMAR_COMMISSION, examples=TEKMAR_COMMISSION_EXAMPLES, notes=NOTES)
    t_comm_parser.add_argument("building", metavar="BUILDING", help="building id (snake_case, e.g. main_house)")
    t_comm_parser.add_argument("--uuid", default=None, metavar="UUID",
                               help="Tekmar building UUID (stored privately in 0600 state; omit to keep existing)")
    t_comm_parser.add_argument("--writes-enabled", action="store_true",
                               help="allow commands/scene writes for this building (default: derived from --from-house or read-only)")
    t_comm_parser.add_argument("--read-only", action="store_true",
                               help="force read-only even when --from-house lists controlled zones")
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
    status_parser.add_argument("--secrets", type=Path, default=None, metavar="DIR",
                               help="deprecated no-op; status queries the helper over loopback HTTP only")
    oh_cli.add_json(status_parser)

    arguments = parser.parse_args(argv)
    if arguments.command == "sync":
        return cmd_sync(arguments)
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
