"""Run the appliances helper daemon, set up Liebherr appliances from LAN + Cloud,
configure Liebherr SmartDevice API keys, discover cloud appliances read-only,
sync devices.yaml contracts, or inspect status.

    thermite appliances setup [--house FILE] [--room ROOM] [--read-only | --writable] [--api-key-file PATH | --api-key-stdin | --from-env] [--reauth] [--no-lan | --lan-only] [--network CIDR] [--yes] [--dry-run] [--print-yaml] [--url URL] [--secrets DIR] [--json]
    thermite appliances liebherr-auth [--api-key-file PATH | --api-key-stdin | --from-env] [--verify] [--secrets DIR] [--json]
    thermite appliances liebherr-discover [--secrets DIR] [--url URL] [--lan] [--yaml] [--show-ids] [--raw] [--json]
    thermite appliances sync [--house FILE] [--device ID ...] [--map DEVICE=CLOUD_ID ...] [--read-only] [--discover] [--dry-run] [--url URL] [--secrets DIR] [--json]
    thermite appliances status [DEVICE] [--url http://127.0.0.1:13630] [--json]
    thermite appliances serve [--listen 127.0.0.1:13630] [--secrets DIR] [--allow-remote]
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING, Any
import urllib.error
import urllib.request

import oh_cli
from oh_appliances import daemon, liebherr_api

if TYPE_CHECKING:
    from oh_appliances import setup as appliances_setup

_ENV_API_KEY = "LIEBHERR_" + "API_" + "KEY"
_KEY_API = "api_" + "key"
_REDACTED_FIELD_RE = re.compile(r"(?i)(api[_-]?key|token|secret|password|authorization|cookie)")

DESCRIPTION = """\
Manage the localhost appliances helper (lib/oh_appliances/daemon.py):
run guided Liebherr LAN + Cloud setup into instance/devices.yaml, store
Liebherr SmartDevice HomeAPI keys in private 0600 service custody, discover
cloud appliances read-only, sync liebherr_cloud devices from
instance/devices.yaml, serve the loopback HTTP API and Prometheus /metrics
endpoint, or inspect appliance status.
"""

SETUP = """\
`setup` discovers Liebherr SmartDeviceBox modules on the local LAN (by OUI
00:11:b8 and LH-CM* hostnames) and queries Liebherr SmartDevice HomeAPI
read-only to determine each appliance's exact model, nickname (such as left/right
fridge or freezer), kind, temperature scale, zones, and capabilities. It updates
instance/devices.yaml cleanly while preserving comments and formatting, validates
the house file, and stores the HomeAPI key and per-device cloud ID contracts in
private 0600 service custody so the appliances go live immediately on upgrade.
"""

SERVE = """\
`serve` runs the localhost appliances helper daemon on 127.0.0.1:13630 until
SIGTERM or Ctrl-C, refusing non-loopback addresses without --allow-remote.
"""

LIEBHERR_AUTH = """\
`liebherr-auth` stores a Liebherr SmartDevice HomeAPI key in private 0600 state
(`liebherr.json`). On a host with an installed appliances helper, omitting
`--secrets` installs atomically into service custody via oh_install.secrets
(`--appliances`). Supply the key via `--api-key-file`, `--api-key-stdin`,
`--from-env` (`LIEBHERR_API_KEY`), or an interactive prompt. The key is never
printed.
"""

LIEBHERR_DISCOVER = """\
`liebherr-discover` performs read-only discovery against the Liebherr
SmartDevice HomeAPI and lists every appliance, compartment zone, temperature,
setpoint, mode, capability, and alarm without modifying any device or writing
any contract. Pass `--show-ids` to include full cloud device IDs or `--raw`
to include redacted wire payloads for debugging.
"""

SYNC = """\
`sync` reads every `liebherr_cloud` appliance in instance/devices.yaml,
preserves existing commissioned cloud device IDs, matches uncommissioned
appliances automatically (or via `--map DEVICE=CLOUD_ID`), writes updated 0600
contracts, and hot-refreshes the running helper with no restart.
"""

STATUS = """\
`status` queries the localhost appliances helper daemon over loopback HTTP and
reports appliance zones, temperatures, targets, active modes, alarms,
freshness, and write state.
"""

NOTES = """\
private state:
  Liebherr SmartDevice API keys and per-device cloud ID contracts are stored in
  private 0700/0600 service state (or --secrets DIR for local staging) and are
  never written to devices.yaml, Git, logs, or normal HTTP responses.
"""

EXAMPLES = (
    ("thermite appliances setup", "detect Liebherr appliances (LAN + Cloud), update devices.yaml, and store 0600 secrets"),
    ("thermite appliances setup --lan-only", "scan the local LAN read-only for Liebherr SmartDeviceBox modules"),
    ("thermite appliances liebherr-auth", "prompt for a Liebherr API key and install into 0600 service state"),
    ("thermite appliances liebherr-discover", "list Liebherr appliances, zones, modes, and capabilities read-only"),
    ("thermite appliances sync", "sync all liebherr_cloud appliances from devices.yaml and hot-refresh"),
    ("thermite appliances sync --dry-run", "preview what appliance sync would change without writing"),
    ("thermite appliances status", "query health and every commissioned Liebherr appliance"),
    ("thermite appliances serve", f"run the localhost helper on {daemon.LISTEN}"),
)

SETUP_EXAMPLES = (
    ("thermite appliances setup", "interactive LAN + Cloud discovery, devices.yaml update, and 0600 custody"),
    ("thermite appliances setup --dry-run", "preview discovered models, nicknames, and YAML changes without writing"),
    ("thermite appliances setup --yes --room kitchen", "non-interactive setup placing discovered appliances in kitchen"),
    ("thermite appliances setup --lan-only", "list Liebherr SmartDeviceBox modules visible on the local LAN"),
)

SERVE_EXAMPLES = (
    ("thermite appliances serve", f"serve on {daemon.LISTEN} until Ctrl-C"),
    ("thermite appliances serve --secrets /secrets", "as thermite-appliances.service runs it"),
)

LIEBHERR_AUTH_EXAMPLES = (
    ("thermite appliances liebherr-auth", "prompt for a Liebherr API key and install directly into service state"),
    ("thermite appliances liebherr-auth --from-env --verify", "store and verify LIEBHERR_API_KEY from environment"),
    ("thermite appliances liebherr-auth --api-key-file /run/cred/liebherr",
     "store a Liebherr API key from a file without echoing it"),
)

LIEBHERR_DISCOVER_EXAMPLES = (
    ("thermite appliances liebherr-discover", "list appliances and zones read-only (cloud IDs masked)"),
    ("thermite appliances liebherr-discover --show-ids", "include full cloud device IDs for --map"),
    ("thermite appliances liebherr-discover --raw --json", "print redacted raw wire payloads as JSON"),
)

SYNC_EXAMPLES = (
    ("thermite appliances sync", "sync all liebherr_cloud appliances from devices.yaml via the running helper"),
    ("thermite appliances sync --dry-run", "preview created/updated/unchanged/unmatched appliances without writing"),
    ("thermite appliances sync --map kitchen_fridge=CLOUD_DEVICE_ID", "pin one appliance to a specific cloud device ID"),
    ("thermite appliances sync --house instance/devices.yaml --secrets var/secrets/appliances",
     "sync directly into a local secrets directory"),
)

STATUS_EXAMPLES = (
    ("thermite appliances status", "query health and every commissioned Liebherr appliance"),
    ("thermite appliances status kitchen_fridge --json", "print one appliance's status as JSON"),
)


_CLOUD_ID_FIELD_RE = re.compile(r"^(?:deviceId|device_id|cloud_device_id)$", re.IGNORECASE)


def _redact_raw(obj: Any, *, mask_device_ids: bool = False) -> Any:
    """Recursively scrub secret-looking keys (and optionally cloud device IDs)
    from raw wire payloads before display."""
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _REDACTED_FIELD_RE.search(ks):
                cleaned[ks] = "***"
            elif mask_device_ids and _CLOUD_ID_FIELD_RE.fullmatch(ks) and isinstance(v, str):
                cleaned[ks] = liebherr_api.mask_cloud_id(v) or "••••"
            else:
                cleaned[ks] = _redact_raw(v, mask_device_ids=mask_device_ids)
        return cleaned
    if isinstance(obj, list):
        return [_redact_raw(item, mask_device_ids=mask_device_ids) for item in obj]
    return obj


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


def _liebherr_transport() -> liebherr_api.LiebherrTransport:
    return liebherr_api.LiebherrHTTPS()


def _production_target(house_path: Path | None = None) -> tuple[Path, int, int] | None:
    """Resolve (<runtime>, uid, gid) on a host with an installed appliances runtime."""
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
            if (runtime / "appliances").is_dir() or runtime.is_dir():
                return runtime, int(host["uid"]), int(host["gid"])
            return None
    default_runtime = Path(oh_host.DEFAULT_ROOT) / oh_deploy.RUNTIME
    if (default_runtime / "appliances").is_dir():
        return default_runtime, oh_service.UID, oh_service.GID
    return None


def _run_secrets_helper(
    runtime: Path,
    uid: int,
    gid: int,
    *,
    source: Path | None = None,
    appliances_status: bool = False,
) -> dict[str, Any]:
    """Invoke oh_install/secrets.py directly if privileged, otherwise via one sudo call."""
    import oh_paths

    if os.geteuid() == 0 or (os.geteuid() == uid and os.getegid() == gid):
        from oh_install import secrets as secrets_mod

        if appliances_status:
            fn_status = getattr(secrets_mod, "appliances_status", None)
            if fn_status is None:
                raise RuntimeError("oh_install.secrets does not expose appliances_status")
            return fn_status(runtime, uid=uid, gid=gid)
        if source is None:
            raise ValueError("source staging directory is required")
        fn_install = getattr(secrets_mod, "install_appliances", None)
        if fn_install is None:
            raise RuntimeError("oh_install.secrets does not expose install_appliances")
        return fn_install(runtime, source=source, uid=uid, gid=gid)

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
    if appliances_status:
        argv.append("--appliances-status")
    else:
        if source is None:
            raise ValueError("source staging directory is required")
        argv.extend(["--appliances", "--source", str(source)])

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


def _resolve_house_path(explicit: Path | None) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise ValueError(f"house inventory not found at {explicit}")
        return explicit
    import oh_paths

    installed = (oh_paths.PROGRAM / oh_paths.RELEASE_FILE).is_file()
    if installed and oh_paths.SITE == oh_paths.PROGRAM:
        raise ValueError("select a private configuration with --config DIR or pass --house FILE")
    candidate = oh_paths.SITE / "instance/devices.yaml"
    if not candidate.is_file():
        raise ValueError(f"house inventory not found at {candidate}; pass --config DIR or --house FILE")
    return candidate


def _parse_device_maps(entries: list[str] | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for entry in entries or ():
        dev_id, sep, cloud_id = entry.partition("=")
        dev_id = dev_id.strip()
        cloud_id = cloud_id.strip()
        if not sep or not dev_id or not cloud_id:
            raise ValueError(f"invalid --map {entry!r}; use DEVICE=CLOUD_ID")
        liebherr_api._validate_ident(dev_id, "device_id")
        liebherr_api._validate_cloud_device_id(cloud_id)
        mapping[dev_id] = cloud_id
    return mapping


def _house_liebherr_devices(
    house_path: Path,
    *,
    read_only: bool = False,
    explicit_map: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Extract all liebherr_cloud appliance specs from devices.yaml."""
    import oh_conf

    house = oh_conf.House.load(house_path)
    specs: list[dict[str, Any]] = []
    overrides = explicit_map or {}
    for device in house.devices:
        controls = device.get("controls") or {}
        uses_liebherr = (
            "liebherr_cloud" in (controls.get("observe") or ())
            or "liebherr_cloud" in (controls.get("control") or ())
        )
        if not uses_liebherr:
            continue
        dev_id = str(device["id"])
        is_writable = (not read_only) and ("liebherr_cloud" in (controls.get("control") or ()))
        cfg = (device.get("config") or {}).get("liebherr_cloud") or {}
        nickname = cfg.get("nickname") or device.get("name")
        scale = str(cfg.get("scale") or "F").upper()
        spec: dict[str, Any] = {
            "device_id": dev_id,
            "nickname": str(nickname).strip() if isinstance(nickname, str) and nickname.strip() else None,
            "kind": str(device.get("kind") or "").strip() or None,
            "scale": scale,
            "writes_enabled": is_writable,
        }
        if dev_id in overrides:
            spec["cloud_device_id"] = overrides[dev_id]
        specs.append(spec)
    return specs


# ---------------------------------------------------------------- formatting


def _format_zones_inline(zones: list[dict[str, Any]]) -> list[str]:
    parts: list[str] = []
    for z in zones:
        label = z.get("label") or f"zone{z.get('zone_id', '?')}"
        unit = z.get("unit") or ""
        val = z.get("value")
        tgt = z.get("target")
        v_str = f"{val}{unit}" if val is not None else "?"
        t_str = f"{tgt}{unit}" if tgt is not None else "?"
        parts.append(f"{label}={v_str} (target {t_str})")
    return parts


def _format_active_modes(entry: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    if entry.get("supercool") is True:
        parts.append("SuperCool")
    if entry.get("superfrost") is True:
        parts.append("SuperFrost")
    if entry.get("partymode") is True:
        parts.append("PartyMode")
    if entry.get("nightmode") is True:
        parts.append("NightMode")
    if entry.get("icemaker") and entry["icemaker"] != "OFF":
        parts.append(f"IceMaker={entry['icemaker']}")
    if entry.get("hydrobreeze") and entry["hydrobreeze"] != "OFF":
        parts.append(f"HydroBreeze={entry['hydrobreeze']}")
    if entry.get("biofreshplus") and entry["biofreshplus"] != "OFF":
        parts.append(f"BioFreshPlus={entry['biofreshplus']}")
    if entry.get("presentationlight") not in (None, 0):
        parts.append(f"Light={entry['presentationlight']}")
    if entry.get("autodoor") is True:
        parts.append("AutoDoor=OPEN")
    return parts


def _format_appliance(entry: dict[str, Any]) -> str:
    ident = entry.get("id", "?")
    if not entry.get("commissioned"):
        return f"{ident}: not commissioned"
    if entry.get("online") is True:
        state = "online"
    elif entry.get("online") is False:
        state = "offline"
    else:
        state = "initializing"
    parts = [f"{ident}: {state}"]
    if entry.get("nickname"):
        parts.append(f"({entry['nickname']})")
    zones = entry.get("zones")
    if isinstance(zones, list) and zones:
        parts.extend(_format_zones_inline(zones))
    modes = _format_active_modes(entry)
    if modes:
        parts.append("modes=[" + ",".join(modes) + "]")
    if entry.get("door_alarm") is True:
        parts.append("DOOR_ALARM")
    if entry.get("temp_alarm") is True:
        parts.append("TEMP_ALARM")
    if entry.get("writes_enabled") is True:
        parts.append("writable")
    if entry.get("stale") is True:
        parts.append("STALE")
    write_state = entry.get("last_write_state")
    if write_state and write_state != "idle":
        parts.append(f"write={write_state}")
    if entry.get("error"):
        parts.append(f"error={entry['error']}")
    return "  ".join(parts)


# ---------------------------------------------------------------- subcommands


def cmd_serve(arguments: argparse.Namespace) -> int:
    argv = ["--listen", arguments.listen, "--secrets", str(arguments.secrets)]
    if arguments.allow_remote:
        argv.append("--allow-remote")
    return daemon.main(argv)


def _verify_liebherr_key(key_value: str, *, transport: liebherr_api.LiebherrTransport | None = None) -> dict[str, Any]:
    active_transport = transport or _liebherr_transport()
    cleaned = liebherr_api._validate_api_key(key_value)
    client = liebherr_api.LiebherrClient(active_transport, lambda: cleaned, writes_enabled=False)
    found = client.list_devices()
    return {"devices_discovered": len(found)}


def cmd_liebherr_auth(arguments: argparse.Namespace) -> int:
    key_value: str | None = None
    verified_info: dict[str, Any] | None = None
    try:
        if arguments.from_env:
            env_val = os.environ.get(_ENV_API_KEY, "").strip()
            if env_val:
                key_value = env_val
        if arguments.api_key_file is not None:
            key_value = Path(arguments.api_key_file).read_text(encoding="utf-8").strip()
        elif arguments.api_key_stdin:
            key_value = sys.stdin.readline().strip()

        if key_value is None:
            if not sys.stdin.isatty():
                raise ValueError(
                    "provide --api-key-file PATH, --api-key-stdin, or --from-env (LIEBHERR_API_KEY)"
                )
            key_value = getpass.getpass("Liebherr SmartDevice API key: ").strip()

        cleaned_key = liebherr_api._validate_api_key(key_value)
        key_hint = liebherr_api.mask_api_key(cleaned_key)

        target = _production_target() if arguments.secrets is None else None
        if target is not None:
            runtime, uid, gid = target
            tmp_dir = Path(tempfile.mkdtemp(prefix="thermite-liebherr-auth-"))
            try:
                os.chmod(tmp_dir, 0o700)
                daemon.write_liebherr_auth(tmp_dir, cleaned_key)
                if arguments.verify:
                    verified_info = _verify_liebherr_key(cleaned_key)
                _run_secrets_helper(runtime, uid, gid, source=tmp_dir)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            path = runtime / "appliances/secrets/liebherr.json"
            installed_service = True
        else:
            secrets_dir = arguments.secrets if arguments.secrets is not None else daemon.SECRETS
            if arguments.verify:
                verified_info = _verify_liebherr_key(cleaned_key)
            path = daemon.write_liebherr_auth(secrets_dir, cleaned_key)
            installed_service = False
    except (ValueError, OSError, RuntimeError, liebherr_api.LiebherrError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite appliances liebherr-auth: {exc}", file=sys.stderr)
        return 2

    summary: dict[str, Any] = {
        "ok": True,
        "provider": daemon.LIEBHERR_PROVIDER,
        "path": str(path),
        "installed_service": installed_service,
        "key_hint": key_hint,
    }
    if verified_info is not None:
        summary["verified"] = verified_info
    if arguments.json:
        oh_cli.emit(summary)
    else:
        note = " (installed to service custody; hot-reloaded with no restart)" if installed_service else ""
        ver = f" — verified ({verified_info['devices_discovered']} devices)" if verified_info is not None else ""
        print(f"stored Liebherr API key {key_hint} (0600) at {path}{note}{ver}")
    return 0


def _scan_liebherr_lan(
    *,
    network: ipaddress.IPv4Network | None = None,
    ping: bool = True,
) -> dict[str, Any]:
    """Read-only LAN scan for Liebherr SmartDeviceBox modules (OUI 00:11:b8 / LH-CM*)."""
    import oh_discover

    return oh_discover.discover_by_ouis(
        liebherr_api.LIEBHERR_OUIS,
        liebherr_api.LIEBHERR_HOSTNAMES,
        network=network,
        ping=ping,
        max_ping_prefix=21,
        ping_count=3,
    )


def _discover_with_key(
    api_key: str,
    *,
    show_ids: bool = True,
    raw: bool = False,
    transport: liebherr_api.LiebherrTransport | None = None,
) -> list[dict[str, Any]]:
    """Run read-only Liebherr Cloud discovery in-memory using a validated API key."""
    cleaned = liebherr_api._validate_api_key(api_key)
    active_transport = transport or _liebherr_transport()
    tmp_dir = Path(tempfile.mkdtemp(prefix="thermite-liebherr-disc-"))
    try:
        os.chmod(tmp_dir, 0o700)
        daemon.write_liebherr_auth(tmp_dir, cleaned)
        service = daemon.AppliancesService(tmp_dir, transport=active_transport, auto_poll=False)
        devices = service._discover_cloud_sync(include_ids=show_ids, include_raw=raw)
        if raw:
            mask_ids = not show_ids
            for dev in devices:
                if "raw_device" in dev:
                    dev["raw_device"] = _redact_raw(dev["raw_device"], mask_device_ids=mask_ids)
                if "raw_controls" in dev:
                    dev["raw_controls"] = _redact_raw(dev["raw_controls"], mask_device_ids=mask_ids)
        return devices
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _print_lan_summary(lan_info: Mapping[str, Any] | None, *, lan_error: str | None = None) -> None:
    if lan_error:
        print(f"LAN scan skipped ({lan_error})")
        return
    if not lan_info:
        return
    hosts = lan_info.get("hosts") or []
    net = lan_info.get("network") or "local network"
    if not hosts:
        print(f"LAN ({net}): no Liebherr SmartDeviceBox modules answered (OUI 00:11:b8 / LH-CM*).")
        return
    print(f"LAN ({net}): found {len(hosts)} Liebherr SmartDeviceBox module(s):")
    for host in hosts:
        hname = f"  hostname={host['hostname']}" if host.get("hostname") else ""
        vend = f"  ({host['vendor']})" if host.get("vendor") else ""
        print(f"  {host.get('ip', '?'):15s}  {host.get('mac', '?')}{hname}{vend}")


def _print_proposals(proposals: list[appliances_setup.ApplianceProposal]) -> None:
    print(f"\nLiebherr appliances discovered ({len(proposals)}):")
    for idx, prop in enumerate(proposals, start=1):
        mode = "control" if prop.writes_enabled else "read-only"
        model_s = f"  model={prop.model}" if prop.model else ""
        print(
            f"  {idx}. [{prop.action}] {prop.device_id}  room={prop.room}  kind={prop.kind}"
            f"{model_s}  name={prop.name!r}  scale={prop.scale}  {mode}  cloud={prop.cloud_id_hint}"
        )
        if prop.zones:
            print("     zones: " + ", ".join(_format_zones_inline(list(prop.zones))))
        if prop.ip or prop.mac:
            print(f"     lan:   ip={prop.ip or '?'}  mac={prop.mac or '?'}")


def _interactive_review_proposals(
    proposals: list[appliances_setup.ApplianceProposal],
    rooms: Mapping[str, Any],
    existing_all_ids: set[str],
) -> list[appliances_setup.ApplianceProposal] | None:
    """Prompt an interactive user to accept, edit, or cancel proposed appliance entries."""
    from oh_appliances import setup as appliances_setup

    _print_proposals(proposals)
    try:
        choice = input("\nApply these appliances? [Y/e(dit)/n]: ").strip().lower()
    except EOFError:
        return proposals
    if choice in ("n", "no"):
        return None
    if choice not in ("e", "edit"):
        return proposals

    room_names = ", ".join(sorted(rooms))
    edited: list[appliances_setup.ApplianceProposal] = []
    used_ids: set[str] = set(existing_all_ids) - {p.device_id for p in proposals}
    for idx, prop in enumerate(proposals, start=1):
        print(f"\nAppliance {idx} (cloud {prop.cloud_id_hint}, model {prop.model or 'unknown'}):")
        # Room
        while True:
            raw_room = input(f"  room [{prop.room}] (available: {room_names}): ").strip()
            chosen_room = raw_room or prop.room
            if chosen_room in rooms:
                break
            print(f"  unknown room {chosen_room!r}; pick one of: {room_names}")
        # Name
        raw_name = input(f"  name [{prop.name}]: ").strip()
        chosen_name = raw_name or prop.name
        # Device ID (only editable for new entries)
        if prop.action == "create":
            while True:
                raw_id = input(f"  id [{prop.device_id}]: ").strip()
                chosen_id = raw_id or prop.device_id
                try:
                    liebherr_api._validate_ident(chosen_id, "device_id")
                except ValueError as err:
                    print(f"  invalid id: {err}")
                    continue
                if chosen_id in used_ids:
                    print(f"  id {chosen_id!r} is already used; choose another")
                    continue
                break
        else:
            chosen_id = prop.device_id
        used_ids.add(chosen_id)
        # Control enabled?
        default_ctl = "Y/n" if prop.writes_enabled else "y/N"
        raw_ctl = input(f"  allow control [{default_ctl}]: ").strip().lower()
        if raw_ctl in ("y", "yes"):
            writes_enabled = True
        elif raw_ctl in ("n", "no"):
            writes_enabled = False
        else:
            writes_enabled = prop.writes_enabled

        action = prop.action
        if action == "unchanged" and (
            chosen_room != prop.room or chosen_name != prop.name or writes_enabled != prop.writes_enabled
        ):
            action = "update"
        edited.append(
            appliances_setup.ApplianceProposal(
                action=action,
                device_id=chosen_id,
                room=chosen_room,
                kind=prop.kind,
                name=chosen_name,
                model=prop.model,
                scale=prop.scale,
                nickname=prop.nickname,
                writes_enabled=writes_enabled,
                cloud_device_id=prop.cloud_device_id,
                cloud_id_hint=prop.cloud_id_hint,
                device_type=prop.device_type,
                zones=prop.zones,
                capabilities=prop.capabilities,
                ip=prop.ip,
                mac=prop.mac,
                poll_interval_s=prop.poll_interval_s,
            )
        )
    return edited


def _install_setup_secrets(
    proposals: list[appliances_setup.ApplianceProposal],
    *,
    api_key: str | None,
    house_path: Path,
    secrets_dir: Path | None,
    helper_url: str,
) -> dict[str, Any]:
    """Persist Liebherr API key (if supplied) and all per-device 0600 contracts."""
    contracts = [
        liebherr_api.LiebherrDeviceContract(
            device_id=p.device_id,
            cloud_device_id=p.cloud_device_id,
            writes_enabled=p.writes_enabled,
            nickname=p.nickname or p.name,
            scale=p.scale,
        )
        for p in proposals
    ]
    installed_service = False
    hot_refreshed = False
    target_path: Path

    if secrets_dir is not None:
        if api_key:
            daemon.write_liebherr_auth(secrets_dir, api_key)
        for contract in contracts:
            daemon.write_device_contract(secrets_dir, contract)
        target_path = secrets_dir
    else:
        target = _production_target(house_path)
        if target is not None:
            runtime, uid, gid = target
            tmp_dir = Path(tempfile.mkdtemp(prefix="thermite-liebherr-setup-"))
            try:
                os.chmod(tmp_dir, 0o700)
                if api_key:
                    daemon.write_liebherr_auth(tmp_dir, api_key)
                for contract in contracts:
                    daemon.write_device_contract(tmp_dir, contract)
                if api_key or contracts:
                    _run_secrets_helper(runtime, uid, gid, source=tmp_dir)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            installed_service = True
            target_path = runtime / "appliances/secrets"
        else:
            if api_key:
                daemon.write_liebherr_auth(daemon.SECRETS, api_key)
            for contract in contracts:
                daemon.write_device_contract(daemon.SECRETS, contract)
            target_path = daemon.SECRETS

    # Best-effort hot-refresh if the localhost helper is already running.
    if secrets_dir is None and contracts:
        base = helper_url.rstrip("/")
        specs = [
            {
                "device_id": c.device_id,
                "cloud_device_id": c.cloud_device_id,
                "nickname": c.nickname,
                "scale": c.scale,
                "writes_enabled": c.writes_enabled,
            }
            for c in contracts
        ]
        try:
            code, data = _post_json(
                f"{base}/liebherr/sync",
                {"devices": specs, "discover": False, "dry_run": False},
                timeout=10.0,
            )
            if code == 200 and isinstance(data, dict) and data.get("ok") is True:
                hot_refreshed = True
        except OSError:
            pass

    return {
        "secrets_path": str(target_path),
        "installed_service": installed_service,
        "hot_refreshed": hot_refreshed,
        "contracts_written": [c.device_id for c in contracts],
    }


def cmd_setup(arguments: argparse.Namespace) -> int:
    lan_info: dict[str, Any] | None = None
    lan_error: str | None = None
    if not arguments.no_lan:
        try:
            lan_info = _scan_liebherr_lan(network=arguments.network)
        except Exception as exc:  # noqa: BLE001 -- LAN scan is advisory
            lan_error = str(exc)

    if arguments.lan_only:
        hosts = list(lan_info.get("hosts") or ()) if isinstance(lan_info, dict) else []
        payload: dict[str, Any] = {
            "ok": lan_error is None,
            "mode": "lan_only",
            "network": lan_info.get("network") if isinstance(lan_info, dict) else None,
            "hosts": hosts,
        }
        if lan_error:
            payload["error"] = lan_error
        if arguments.json:
            oh_cli.emit(payload)
        else:
            _print_lan_summary(lan_info, lan_error=lan_error)
            if hosts:
                print(
                    "\nNote: consumer Liebherr SmartDeviceBox modules (LH-CM*) do not expose model names "
                    "or left/right nicknames over the LAN. Run `thermite appliances setup` with your "
                    "Liebherr SmartDevice HomeAPI key to auto-populate devices.yaml."
                )
        return 0 if lan_error is None else 2

    if not arguments.json and not arguments.print_yaml:
        _print_lan_summary(lan_info, lan_error=lan_error)

    try:
        from oh_appliances import setup as appliances_setup
        import oh_inventory

        house_path = _resolve_house_path(arguments.house)
        raw_house = oh_inventory.load(house_path)
        if not isinstance(raw_house, Mapping):
            raise ValueError(f"{house_path}: expected a YAML mapping at top level")
        house_data: Mapping[str, Any] = raw_house

        # Resolve Liebherr HomeAPI key (flag, existing local secrets, running helper, or prompt)
        key_value: str | None = None
        if arguments.from_env:
            env_val = os.environ.get(_ENV_API_KEY, "").strip()
            if env_val:
                key_value = env_val
        if arguments.api_key_file is not None:
            key_value = Path(arguments.api_key_file).read_text(encoding="utf-8").strip()
        elif arguments.api_key_stdin:
            key_value = sys.stdin.readline().strip()

        existing_contracts: dict[str, liebherr_api.LiebherrDeviceContract] = {}
        if arguments.secrets is not None and arguments.secrets.is_dir():
            existing_contracts = daemon.load_device_contracts(arguments.secrets)
        elif daemon.SECRETS.is_dir():
            existing_contracts = daemon.load_device_contracts(daemon.SECRETS)

        discovered_cloud: list[dict[str, Any]] | None = None
        cleaned_key: str | None = None

        if key_value is None and not arguments.reauth:
            # Reuse stored key from --secrets or local var/secrets/appliances if readable
            for candidate_dir in ([arguments.secrets] if arguments.secrets is not None else [daemon.SECRETS]):
                if candidate_dir is not None and daemon.liebherr_auth_path(candidate_dir).is_file():
                    rep = _discover_local(candidate_dir, show_ids=True, raw=False)
                    discovered_cloud = list(rep.get("devices") or ())
                    break
            # Or reuse running helper if already authenticated
            if discovered_cloud is None and arguments.secrets is None:
                base = arguments.url.rstrip("/")
                try:
                    code, auth_info = _get_json(f"{base}/liebherr/auth", timeout=5.0)
                    if code == 200 and isinstance(auth_info, dict) and auth_info.get("configured"):
                        dcode, ddata = _post_json(
                            f"{base}/liebherr/discover",
                            {"include_ids": True, "include_raw": False},
                            timeout=30.0,
                        )
                        if dcode == 200 and isinstance(ddata, dict) and ddata.get("ok") is True:
                            discovered_cloud = list(ddata.get("devices") or ())
                except OSError:
                    pass

        if discovered_cloud is None:
            if key_value is None:
                if not sys.stdin.isatty() or arguments.json:
                    raise ValueError(
                        "Liebherr HomeAPI key required; provide --api-key-file PATH, --api-key-stdin, "
                        "or --from-env (LIEBHERR_API_KEY), or run interactively on a TTY"
                    )
                print(
                    "\nLiebherr SmartDevice app: Settings -> Become a beta tester -> HomeAPI -> Generate new key"
                )
                key_value = getpass.getpass("Liebherr SmartDevice API key: ").strip()
            cleaned_key = liebherr_api._validate_api_key(key_value)
            discovered_cloud = _discover_with_key(cleaned_key, show_ids=True, raw=False)

        lan_hosts = list(lan_info.get("hosts") or ()) if isinstance(lan_info, dict) else []
        read_only_override: bool | None = (
            True if arguments.read_only else (False if arguments.writable else None)
        )
        proposals = appliances_setup.build_proposals(
            house_data,
            discovered_cloud,
            existing_contracts=existing_contracts,
            lan_hosts=lan_hosts,
            explicit_room=arguments.room,
            read_only=read_only_override,
        )

        if not proposals:
            empty_out: dict[str, Any] = {
                "ok": True,
                "house": str(house_path),
                "lan_hosts": lan_hosts,
                "proposals": [],
                "devices_yaml_changed": False,
            }
            if cleaned_key and not arguments.dry_run and not arguments.print_yaml:
                empty_out["secrets"] = _install_setup_secrets(
                    [],
                    api_key=cleaned_key,
                    house_path=house_path,
                    secrets_dir=arguments.secrets,
                    helper_url=arguments.url,
                )
            if arguments.json:
                oh_cli.emit(empty_out)
            else:
                print("No Liebherr appliances returned for this SmartDevice account.")
            return 0

        if (
            not arguments.json
            and not arguments.print_yaml
            and lan_hosts
            and len(lan_hosts) != len(proposals)
        ):
            print(
                f"\nNote: found {len(lan_hosts)} Liebherr module(s) on LAN and "
                f"{len(proposals)} appliance(s) in Liebherr Cloud; check that every unit is linked in the SmartDevice app."
            )

        if arguments.print_yaml:
            print("\n\n".join(appliances_setup.format_device_yaml(p) for p in proposals))
            return 0

        interactive = (
            sys.stdin.isatty()
            and not arguments.yes
            and not arguments.dry_run
            and not arguments.json
        )
        if interactive:
            existing_all_ids = {str(d["id"]) for d in (house_data.get("devices") or ()) if d.get("id")}
            reviewed = _interactive_review_proposals(proposals, house_data.get("rooms") or {}, existing_all_ids)
            if reviewed is None:
                print("Setup cancelled; no files modified.")
                return 0
            proposals = reviewed
        elif not arguments.json:
            _print_proposals(proposals)

        changed_yaml, _updated_text = appliances_setup.apply_devices_yaml(
            house_path,
            proposals,
            dry_run=bool(arguments.dry_run),
        )

        secrets_summary: dict[str, Any] | None = None
        if not arguments.dry_run:
            secrets_summary = _install_setup_secrets(
                proposals,
                api_key=cleaned_key,
                house_path=house_path,
                secrets_dir=arguments.secrets,
                helper_url=arguments.url,
            )
    except (FileNotFoundError, ValueError, OSError, RuntimeError, liebherr_api.LiebherrError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite appliances setup: {exc}", file=sys.stderr)
        return 2

    report: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(arguments.dry_run),
        "house": str(house_path),
        "devices_yaml_changed": changed_yaml,
        "lan_hosts": lan_hosts,
        "proposals": [p.to_public_dict() for p in proposals],
    }
    if secrets_summary is not None:
        report["secrets"] = secrets_summary

    if arguments.json:
        oh_cli.emit(report)
        return 0

    if arguments.dry_run:
        print("\nDry run: no files were modified. Proposed YAML entries:\n")
        print("\n\n".join(appliances_setup.format_device_yaml(p) for p in proposals))
        return 0

    yaml_state = "updated" if changed_yaml else "already up to date"
    print(f"\nInventory {house_path}: {yaml_state}.")
    if secrets_summary is not None:
        custody = "service custody (0600)" if secrets_summary.get("installed_service") else secrets_summary.get("secrets_path")
        hot = " and hot-refreshed" if secrets_summary.get("hot_refreshed") else ""
        print(f"Private secrets & cloud contracts: saved to {custody}{hot}.")
    if changed_yaml:
        site_dir = house_path.parent.parent if house_path.parent.name == "instance" else house_path.parent
        rel_house = house_path.relative_to(site_dir)
        print("\nNext steps to deploy:")
        print(f"  git -C {site_dir} add {rel_house} && git -C {site_dir} commit -m \"Configure Liebherr appliances\"")
        print(f"  thermite upgrade --config {site_dir}")
    else:
        print("\nAll set — Liebherr appliances are configured and commissioned.")
    return 0


def _discover_local(
    secrets: Path,
    *,
    show_ids: bool = False,
    raw: bool = False,
    transport: liebherr_api.LiebherrTransport | None = None,
) -> dict[str, Any]:
    auth_path = daemon.liebherr_auth_path(secrets)
    if not auth_path.is_file():
        raise FileNotFoundError(
            f"no Liebherr API key at {auth_path}; run `thermite appliances liebherr-auth --secrets {secrets}` first"
        )
    active_transport = transport or _liebherr_transport()
    service = daemon.AppliancesService(secrets, transport=active_transport, auto_poll=False)
    devices = service._discover_cloud_sync(include_ids=show_ids, include_raw=raw)
    if raw:
        mask_ids = not show_ids
        for dev in devices:
            if "raw_device" in dev:
                dev["raw_device"] = _redact_raw(dev["raw_device"], mask_device_ids=mask_ids)
            if "raw_controls" in dev:
                dev["raw_controls"] = _redact_raw(dev["raw_controls"], mask_device_ids=mask_ids)
    return {
        "ok": True,
        "provider": daemon.LIEBHERR_PROVIDER,
        "devices": devices,
    }


def cmd_liebherr_discover(arguments: argparse.Namespace) -> int:
    lan_info: dict[str, Any] | None = None
    lan_error: str | None = None
    if arguments.lan:
        try:
            lan_info = _scan_liebherr_lan()
        except Exception as exc:  # noqa: BLE001 -- advisory LAN scan
            lan_error = str(exc)

    try:
        show_ids = bool(arguments.show_ids) or bool(arguments.yaml)
        include_raw = bool(arguments.raw)
        if arguments.secrets is not None:
            report = _discover_local(arguments.secrets, show_ids=show_ids, raw=include_raw)
        elif arguments.url is None and daemon.liebherr_auth_path(daemon.SECRETS).is_file():
            report = _discover_local(daemon.SECRETS, show_ids=show_ids, raw=include_raw)
        else:
            base = (arguments.url or f"http://{daemon.LISTEN}").rstrip("/")
            code, data = _post_json(
                f"{base}/liebherr/discover",
                {"include_ids": show_ids, "include_raw": include_raw},
                timeout=30.0,
            )
            if code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
                detail = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
                raise RuntimeError(f"discovery failed ({detail})")
            if include_raw and isinstance(data.get("devices"), list):
                mask_ids = not show_ids
                for dev in data["devices"]:
                    if isinstance(dev, dict):
                        if "raw_device" in dev:
                            dev["raw_device"] = _redact_raw(dev["raw_device"], mask_device_ids=mask_ids)
                        if "raw_controls" in dev:
                            dev["raw_controls"] = _redact_raw(dev["raw_controls"], mask_device_ids=mask_ids)
            report = data
        if arguments.lan:
            report["lan"] = lan_info if lan_info is not None else {"error": lan_error, "hosts": []}
    except (FileNotFoundError, ValueError, OSError, RuntimeError, liebherr_api.LiebherrError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite appliances liebherr-discover: {exc}", file=sys.stderr)
        return 2

    if arguments.json:
        oh_cli.emit(report)
        return 0

    devices = report.get("devices") or []
    if arguments.yaml:
        from oh_appliances import setup as appliances_setup

        stub_house = {"rooms": {"kitchen": {"label": "Kitchen", "tag": "Kitchen"}}, "devices": []}
        props = appliances_setup.build_proposals(stub_house, devices)
        if props:
            print("\n\n".join(appliances_setup.format_device_yaml(p) for p in props))
        return 0

    if arguments.lan:
        _print_lan_summary(lan_info, lan_error=lan_error)
        print()
    print(f"Liebherr SmartDevice discovery (read-only): devices={len(devices)}")
    if not devices:
        print("  No appliances returned for this account.")
        return 0
    for dev in devices:
        cid_label = dev.get("cloud_device_id") if "cloud_device_id" in dev else (dev.get("cloud_id_hint") or "••••")
        title = dev.get("nickname") or dev.get("suggested_id") or "appliance"
        model = dev.get("device_name") or dev.get("device_type") or "unknown"
        print(f"\nAppliance: {title} (suggested_id={dev.get('suggested_id')}, model={model}, type={dev.get('device_type')}, id={cid_label})")
        zones = dev.get("zones") or []
        if zones:
            print(f"  Zones ({len(zones)}):")
            for z in zones:
                unit = z.get("unit") or ""
                val_s = f"{z['value']}{unit}" if z.get("value") is not None else "?"
                tgt_s = f"{z['target']}{unit}" if z.get("target") is not None else "?"
                bounds = f"[{z.get('min')}..{z.get('max')}{z.get('raw_unit') or unit}]"
                print(
                    f"    zone_id={z.get('zone_id')}  label={z.get('label')} ({z.get('kind')})  "
                    f"temp={val_s}  target={tgt_s}  range={bounds}"
                )
        caps = dev.get("capabilities") or []
        if caps:
            print("  Capabilities: " + ", ".join(str(c) for c in caps))
        active_modes = _format_active_modes(dev)
        if active_modes:
            print("  Active modes: " + ", ".join(active_modes))
        if arguments.raw:
            print("  Raw device: " + json.dumps(dev.get("raw_device"), sort_keys=True))
            print("  Raw controls: " + json.dumps(dev.get("raw_controls"), sort_keys=True))
    return 0


def _sync_local(
    secrets: Path,
    specs: list[dict[str, Any]],
    *,
    discover: bool,
    dry_run: bool,
    transport: liebherr_api.LiebherrTransport | None = None,
) -> dict[str, Any]:
    existing = daemon.load_device_contracts(secrets)
    need_discover = discover or any(
        spec.get("cloud_device_id") is None and spec["device_id"] not in existing
        for spec in specs
    )
    cloud_infos: tuple[liebherr_api.LiebherrDeviceInfo, ...] = ()
    if need_discover:
        auth_path = daemon.liebherr_auth_path(secrets)
        if not auth_path.is_file():
            raise ValueError(
                f"Liebherr API key not configured at {auth_path}; run `thermite appliances liebherr-auth` "
                "or pass --map DEVICE=CLOUD_ID"
            )
        auth = liebherr_api.LiebherrAuthSession(auth_path)
        client = liebherr_api.LiebherrClient(transport or _liebherr_transport(), auth, writes_enabled=False)
        cloud_infos = client.list_devices()

    seen_ids = {spec["device_id"] for spec in specs}
    taken_ids: set[str] = {
        str(spec["cloud_device_id"]) for spec in specs if spec.get("cloud_device_id")
    }
    for dev_id, contract in existing.items():
        if dev_id not in seen_ids:
            taken_ids.add(contract.cloud_device_id)
        elif not discover:
            spec_match = next((s for s in specs if s["device_id"] == dev_id), None)
            if spec_match is not None and spec_match.get("cloud_device_id") is None:
                taken_ids.add(contract.cloud_device_id)

    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    unmatched: list[str] = []
    warnings: list[str] = []
    planned: list[dict[str, Any]] = []
    to_write: list[liebherr_api.LiebherrDeviceContract] = []

    for spec in specs:
        dev_id = spec["device_id"]
        ex = existing.get(dev_id)
        matched_nick = spec.get("nickname")
        if spec.get("cloud_device_id"):
            chosen_cid = str(spec["cloud_device_id"])
            id_source = "override"
        elif ex is not None and not discover:
            chosen_cid = ex.cloud_device_id
            id_source = "preserved"
        else:
            try:
                matched = liebherr_api.match_cloud_device(
                    cloud_infos,
                    device_id=dev_id,
                    nickname=spec.get("nickname"),
                    kind=spec.get("kind"),
                    taken_ids=taken_ids,
                )
            except ValueError as err:
                unmatched.append(dev_id)
                warnings.append(str(err))
                planned.append({
                    "device_id": dev_id,
                    "action": "unmatched",
                    "id_source": "none",
                    "writes_enabled": bool(spec.get("writes_enabled")),
                    "scale": spec.get("scale", "F"),
                })
                continue
            assert isinstance(matched, liebherr_api.LiebherrDeviceInfo)
            chosen_cid = matched.cloud_device_id
            taken_ids.add(chosen_cid)
            id_source = "discovered"
            if not matched_nick and matched.nickname:
                matched_nick = matched.nickname

        desired = liebherr_api.LiebherrDeviceContract(
            device_id=dev_id,
            cloud_device_id=chosen_cid,
            writes_enabled=bool(spec.get("writes_enabled")),
            nickname=matched_nick,
            scale=str(spec.get("scale") or "F"),
        )
        if ex is None:
            action = "create"
            created.append(dev_id)
            to_write.append(desired)
        elif ex.to_dict() != desired.to_dict():
            action = "update"
            updated.append(dev_id)
            to_write.append(desired)
        else:
            action = "unchanged"
            unchanged.append(dev_id)

        planned.append({
            "device_id": dev_id,
            "action": action,
            "id_source": id_source,
            "cloud_id_hint": liebherr_api.mask_cloud_id(chosen_cid),
            "nickname": desired.nickname,
            "writes_enabled": desired.writes_enabled,
            "scale": desired.scale,
        })

    if not dry_run:
        for contract in to_write:
            daemon.write_device_contract(secrets, contract)

    return {
        "ok": True,
        "dry_run": dry_run,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "unmatched": unmatched,
        "warnings": warnings,
        "devices": planned,
    }


def cmd_sync(arguments: argparse.Namespace) -> int:
    try:
        house_path = _resolve_house_path(arguments.house)
        explicit_map = _parse_device_maps(arguments.map)
        specs = _house_liebherr_devices(
            house_path,
            read_only=bool(arguments.read_only),
            explicit_map=explicit_map,
        )
        if arguments.device:
            wanted = set(arguments.device)
            known = {s["device_id"] for s in specs}
            unknown = sorted(wanted - known)
            if unknown:
                avail = ", ".join(sorted(known)) or "none"
                raise ValueError(f"unknown liebherr_cloud device(s): {', '.join(unknown)} (available: {avail})")
            specs = [s for s in specs if s["device_id"] in wanted]

        if not specs:
            empty_report = {
                "ok": True,
                "house": str(house_path),
                "dry_run": bool(arguments.dry_run),
                "created": [],
                "updated": [],
                "unchanged": [],
                "unmatched": [],
                "warnings": [],
                "devices": [],
            }
            if arguments.json:
                oh_cli.emit(empty_report)
            else:
                print(f"no liebherr_cloud appliances found in {house_path}")
            return 0

        if arguments.secrets is not None:
            result = _sync_local(
                arguments.secrets,
                specs,
                discover=bool(arguments.discover),
                dry_run=bool(arguments.dry_run),
            )
            result["house"] = str(house_path)
            result["target"] = str(arguments.secrets)
        else:
            base = arguments.url.rstrip("/")
            code, data = _post_json(
                f"{base}/liebherr/sync",
                {
                    "devices": specs,
                    "discover": bool(arguments.discover),
                    "dry_run": bool(arguments.dry_run),
                },
                timeout=30.0,
            )
            if code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
                detail = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
                raise RuntimeError(f"sync failed at {base} ({detail})")
            result = dict(data)
            result["house"] = str(house_path)
            result["target"] = base
    except (ValueError, OSError, RuntimeError, liebherr_api.LiebherrError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite appliances sync: {exc}", file=sys.stderr)
        return 2

    if arguments.json:
        oh_cli.emit(result)
        return 0

    prefix = "dry-run " if result.get("dry_run") else ""
    print(f"appliances sync ({prefix}{result['target']}):")
    for item in result.get("devices") or ():
        mode_str = "writes-enabled" if item.get("writes_enabled") else "read-only"
        ref_note = "  [hot-refreshed]" if item.get("refreshed") else ""
        print(
            f"  {item['device_id']}: {item['action']} ({mode_str}, scale={item.get('scale', 'F')}, "
            f"id={item.get('id_source')}){ref_note}"
        )
    for warn in result.get("warnings") or ():
        print(f"  warning: {warn}")
    return 0


def cmd_status(arguments: argparse.Namespace) -> int:
    base = arguments.url.rstrip("/")
    try:
        if arguments.device:
            code, data = _get_json(f"{base}/liebherr/devices/{arguments.device}")
            if arguments.json:
                oh_cli.emit(data)
            else:
                print(_format_appliance(data))
            return 0 if code == 200 and data.get("ok") is True else 1

        code, health = _get_json(f"{base}/health")
        if code != 200 or not isinstance(health, dict) or not health.get("ok"):
            report: dict[str, Any] = {"ok": False, "health": health, "devices": {}}
            if arguments.json:
                oh_cli.emit(report)
            else:
                print(f"appliances helper at {base}: unhealthy (HTTP {code})", file=sys.stderr)
            return 1

        ocode, overview = _get_json(f"{base}/liebherr/overview")
        ok = ocode == 200 and isinstance(overview, dict) and overview.get("ok") is True
        raw_devices_map = overview.get("devices") if isinstance(overview, dict) else None
        devices_map: dict[str, Any] = raw_devices_map if isinstance(raw_devices_map, dict) else {}
        if isinstance(overview, dict) and overview.get("auth_circuit_open") is True:
            ok = False
        for ddata in devices_map.values():
            if not isinstance(ddata, dict) or ddata.get("ok") is not True or ddata.get("online") is not True:
                ok = False

        report = {"ok": ok, "health": health, "liebherr": overview}
        if arguments.json:
            oh_cli.emit(report)
        else:
            extra = ", AUTH_CIRCUIT_OPEN" if health.get("auth_circuit_open") else ""
            print(
                f"appliances helper {base}: ok "
                f"(commissioned={health.get('commissioned', 0)}, liebherr_devices={health.get('liebherr_devices', 0)}{extra})"
            )
            for _dev_id, entry in sorted(devices_map.items()):
                if isinstance(entry, dict):
                    print("  " + _format_appliance(entry))
        return 0 if ok else 1
    except (OSError, ValueError) as exc:
        if arguments.json:
            oh_cli.emit({"ok": False, "error": str(exc)})
        else:
            print(f"thermite appliances status: cannot reach {base}: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------- CLI registration


def build(commands: argparse._SubParsersAction) -> None:
    """Register appliances subcommands (`setup`, `serve`, `liebherr-auth`, `liebherr-discover`, `sync`, `status`)."""
    setup_parser = oh_cli.action(
        commands,
        "setup",
        "discover Liebherr appliances (LAN + Cloud), update devices.yaml, and install 0600 secrets",
        description=SETUP,
        examples=SETUP_EXAMPLES,
        notes=NOTES,
    )
    setup_parser.add_argument(
        "--house",
        type=Path,
        default=None,
        metavar="FILE",
        help="path to devices.yaml (default: <config>/instance/devices.yaml)",
    )
    setup_parser.add_argument(
        "--room",
        default=None,
        metavar="ROOM",
        help="default room id for newly discovered appliances (default: matched from nickname or kitchen)",
    )
    mode_group = setup_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--read-only",
        action="store_true",
        help="configure appliances observe-only (no control writes)",
    )
    mode_group.add_argument(
        "--writable",
        action="store_true",
        help="enable appliance control writes on existing and new entries",
    )
    setup_parser.add_argument(
        "--api-key-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="file containing the Liebherr SmartDevice API key (whitespace stripped)",
    )
    setup_parser.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="read the Liebherr SmartDevice API key from one line of stdin",
    )
    setup_parser.add_argument(
        "--from-env",
        action="store_true",
        help="read LIEBHERR_API_KEY from the environment",
    )
    setup_parser.add_argument(
        "--reauth",
        action="store_true",
        help="prompt for a new Liebherr HomeAPI key even if one is already stored",
    )
    lan_group = setup_parser.add_mutually_exclusive_group()
    lan_group.add_argument(
        "--no-lan",
        action="store_true",
        help="skip the read-only local LAN scan",
    )
    lan_group.add_argument(
        "--lan-only",
        action="store_true",
        help="scan the local LAN for Liebherr SmartDeviceBox modules and exit without cloud auth",
    )
    setup_parser.add_argument(
        "--network",
        type=ipaddress.IPv4Network,
        default=None,
        metavar="CIDR",
        help="network CIDR for LAN discovery (default: this host's local subnet)",
    )
    setup_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="accept inferred models, rooms, ids, and names without interactive confirmation",
    )
    setup_parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="preview discovered appliances and YAML output without modifying devices.yaml or secrets",
    )
    setup_parser.add_argument(
        "--print-yaml",
        action="store_true",
        help="print only the proposed devices.yaml blocks and write nothing",
    )
    setup_parser.add_argument(
        "--url",
        default=f"http://{daemon.LISTEN}",
        metavar="URL",
        help=f"appliances helper base URL for discovery/hot-refresh (default http://{daemon.LISTEN})",
    )
    setup_parser.add_argument(
        "--secrets",
        type=Path,
        default=None,
        metavar="DIR",
        help="direct local secrets directory (omit to install into production service custody)",
    )
    oh_cli.add_json(setup_parser)

    serve_parser = oh_cli.action(
        commands,
        "serve",
        "run the localhost appliances helper daemon",
        description=SERVE,
        examples=SERVE_EXAMPLES,
        notes=NOTES,
    )
    serve_parser.add_argument(
        "--listen",
        default=daemon.LISTEN,
        metavar="HOST:PORT",
        help=f"address to serve on (default {daemon.LISTEN})",
    )
    serve_parser.add_argument(
        "--secrets",
        type=Path,
        default=daemon.SECRETS,
        metavar="DIR",
        help="where commissioning contracts and Liebherr API keys are stored (default var/secrets/appliances)",
    )
    serve_parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback --listen address (no authentication)",
    )

    auth_parser = oh_cli.action(
        commands,
        "liebherr-auth",
        "store a Liebherr SmartDevice HomeAPI key privately (0600)",
        description=LIEBHERR_AUTH,
        examples=LIEBHERR_AUTH_EXAMPLES,
        notes=NOTES,
    )
    auth_parser.add_argument(
        "--api-key-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="file containing the Liebherr SmartDevice API key (whitespace stripped)",
    )
    auth_parser.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="read the Liebherr SmartDevice API key from one line of stdin",
    )
    auth_parser.add_argument(
        "--from-env",
        action="store_true",
        help="read LIEBHERR_API_KEY from the environment",
    )
    auth_parser.add_argument(
        "--verify",
        action="store_true",
        help="verify read-only GET /v1/devices against Liebherr HomeAPI before finishing",
    )
    auth_parser.add_argument(
        "--secrets",
        type=Path,
        default=None,
        metavar="DIR",
        help="direct local secrets directory (omit to install into production service state)",
    )
    oh_cli.add_json(auth_parser)

    disc_parser = oh_cli.action(
        commands,
        "liebherr-discover",
        "discover Liebherr appliances, zones, modes, and capabilities read-only",
        description=LIEBHERR_DISCOVER,
        examples=LIEBHERR_DISCOVER_EXAMPLES,
        notes=NOTES,
    )
    disc_parser.add_argument(
        "--secrets",
        type=Path,
        default=None,
        metavar="DIR",
        help="private secrets directory holding liebherr.json (omit to query the running helper)",
    )
    disc_parser.add_argument(
        "--url",
        default=None,
        metavar="URL",
        help=f"appliances helper base URL when querying over HTTP (default http://{daemon.LISTEN})",
    )
    disc_parser.add_argument(
        "--lan",
        action="store_true",
        help="also scan the local LAN read-only for Liebherr SmartDeviceBox modules (OUI 00:11:b8 / LH-CM*)",
    )
    disc_parser.add_argument(
        "--yaml",
        action="store_true",
        help="print ready-to-use devices.yaml blocks for each discovered appliance",
    )
    disc_parser.add_argument(
        "--show-ids",
        action="store_true",
        help="include full cloud device IDs in output (masked by default)",
    )
    disc_parser.add_argument(
        "--raw",
        action="store_true",
        help="include redacted raw JSON responses for live wire debugging",
    )
    oh_cli.add_json(disc_parser)

    sync_parser = oh_cli.action(
        commands,
        "sync",
        "sync liebherr_cloud appliance contracts from devices.yaml and hot-refresh",
        description=SYNC,
        examples=SYNC_EXAMPLES,
        notes=NOTES,
    )
    sync_parser.add_argument(
        "--house",
        type=Path,
        default=None,
        metavar="FILE",
        help="path to devices.yaml (default: <config>/instance/devices.yaml)",
    )
    sync_parser.add_argument(
        "--device",
        action="append",
        default=[],
        metavar="ID",
        help="sync only this appliance device id (repeatable; default: all liebherr_cloud devices)",
    )
    sync_parser.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="DEVICE=CLOUD_ID",
        help="explicit private cloud device ID mapping override (repeatable)",
    )
    sync_parser.add_argument(
        "--read-only",
        action="store_true",
        help="force all synced appliances read-only regardless of devices.yaml",
    )
    sync_parser.add_argument(
        "--discover",
        action="store_true",
        help="force read-only cloud discovery even for already-commissioned appliances",
    )
    sync_parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="preview created/updated/unchanged/unmatched appliances without writing",
    )
    sync_parser.add_argument(
        "--url",
        default=f"http://{daemon.LISTEN}",
        metavar="URL",
        help=f"appliances helper base URL for /liebherr/sync (default http://{daemon.LISTEN})",
    )
    sync_parser.add_argument(
        "--secrets",
        type=Path,
        default=None,
        metavar="DIR",
        help="direct local secrets directory (omit to sync through the running helper)",
    )
    oh_cli.add_json(sync_parser)

    status_parser = oh_cli.action(
        commands,
        "status",
        "query appliance status from the localhost appliances helper",
        description=STATUS,
        examples=STATUS_EXAMPLES,
    )
    status_parser.add_argument("device", nargs="?", metavar="DEVICE", help="optional appliance device id")
    status_parser.add_argument(
        "--url",
        default=f"http://{daemon.LISTEN}",
        metavar="URL",
        help=f"appliances helper base URL (default http://{daemon.LISTEN})",
    )
    oh_cli.add_json(status_parser)


def run(arguments: argparse.Namespace) -> int:
    """Dispatch parsed appliances subcommand arguments."""
    if arguments.command == "setup":
        return cmd_setup(arguments)
    if arguments.command == "serve":
        return cmd_serve(arguments)
    if arguments.command == "liebherr-auth":
        return cmd_liebherr_auth(arguments)
    if arguments.command == "liebherr-discover":
        return cmd_liebherr_discover(arguments)
    if arguments.command == "sync":
        return cmd_sync(arguments)
    return cmd_status(arguments)


def _verb_parser() -> argparse.ArgumentParser:
    description = "\n".join((DESCRIPTION, SETUP, LIEBHERR_AUTH, LIEBHERR_DISCOVER, SYNC, STATUS, SERVE))
    if "appliances" in oh_cli.VERBS or "appliances" in oh_cli.RETIRED:
        return oh_cli.command("appliances", description, EXAMPLES, NOTES)
    parser = oh_cli.Parser(
        prog=f"{oh_cli.PROGRAM} appliances",
        description=description.rstrip("\n"),
        epilog=oh_cli.epilog(EXAMPLES, NOTES),
        formatter_class=oh_cli.Help,
    )
    parser.add_argument("--config", metavar="DIR", help="use this private configuration directory")
    oh_cli.add_global(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _verb_parser()
    build(oh_cli.actions(parser))
    arguments = parser.parse_args(argv)
    return run(arguments)
