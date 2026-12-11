"""Run the power helper daemon, discover Tuya Local smart plugs on the LAN,
commission private 0600 local keys, sync devices.yaml contracts, inspect plug
status/metering, or switch a plug on/off.

    thermite power setup [--house FILE] [--ip IP] [--id ID] [--name NAME] [--room ROOM] [--read-only | --writable] [--dry-run] [--yes] [--json]
    thermite power discover [--ip IP] [--timeout SECONDS] [--show-ids] [--json]
    thermite power commission DEVICE [--ip IP] [--gw-id ID] [--version 3.5] [--local-key-file PATH | --local-key-stdin | --from-env] [--verify] [--secrets DIR] [--url URL] [--json]
    thermite power fetch-key --gw-id ID [--region us] [--access-id ID] [--access-secret-file PATH | --access-secret-stdin | --from-env] [--commission DEVICE --ip IP] [--secrets DIR] [--json]
    thermite power sync [--house FILE] [--secrets DIR] [--url URL] [--dry-run] [--json]
    thermite power status [DEVICE] [--url http://127.0.0.1:13631] [--json]
    thermite power set DEVICE {on,off} [--url http://127.0.0.1:13631] [--json]
    thermite power serve [--listen 127.0.0.1:13631] [--secrets DIR] [--allow-remote]
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.request

import oh_cli
from oh_power import daemon, tuya_local as tuya

_ENV_LOCAL_KEY = "TUYA_" + "LOCAL_" + "KEY"
_ENV_ACCESS_ID = "TUYA_" + "ACCESS_" + "ID"
_ENV_ACCESS_SECRET = "TUYA_" + "ACCESS_" + "SECRET"

DESCRIPTION = """\
Manage the localhost power helper (lib/oh_power/daemon.py): discover Tuya Local
smart plugs on the LAN (UDP 6666/6667/7000), run guided setup into
instance/devices.yaml, commission per-device 16-byte local keys into private
0600 service state, sync tuya_local devices, serve the loopback HTTP API and
Prometheus /metrics endpoint, or inspect and switch plugs.
"""

SETUP = """\
`setup` discovers Tuya Local smart plugs on the local LAN (including active
v3.5 UDP 7000 solicitation), adds matching entries to instance/devices.yaml
while preserving comments and formatting, and validates the house file.
Private local keys never enter devices.yaml.
"""

DISCOVER = """\
`discover` performs read-only LAN UDP discovery on ports 6666, 6667, and 7000
(sending a Tuya v3.5 REQ_DEVINFO solicitation) and lists every answering plug's
IP, protocol version, product key, and redacted device ID hint (pass
--show-ids to print full gwId values).
"""

COMMISSION = """\
`commission` stores a smart plug's private 16-byte Tuya local_key and gwId in
0600 service custody (`power/secrets/devices/<id>.json`). On a host with an
installed power helper, omitting --secrets installs atomically via
oh_install.secrets (`--power`). Supply the key via --local-key-file,
--local-key-stdin, --from-env (TUYA_LOCAL_KEY), or an interactive prompt.
"""

FETCH_KEY = """\
`fetch-key` makes a one-time read-only call to the Tuya IoT OpenAPI v2.0 to
retrieve a device's 16-byte local_key by its discovered gwId. Cloud credentials
are never stored on disk; pass --commission DEVICE --ip IP to store only the
resulting local_key in 0600 custody so runtime control stays 100% local LAN.
"""

SYNC = """\
`sync` reads every `tuya_local` device in instance/devices.yaml, preserves
existing commissioned local keys and gwIds in private 0600 custody, updates
non-secret specs (IP, version, DP mappings, load bounds), and hot-refreshes
the running helper.
"""

STATUS = """\
`status` queries the localhost power helper over loopback HTTP and prints each
plug's switch state, real-time watts/amps/volts/kWh (when metered), online
status, freshness, and write state.
"""

SET_DESC = """\
`set` commands a commissioned, writable smart plug ON or OFF through the
localhost power helper and reports the confirmed write state.
"""

SERVE = """\
`serve` runs the localhost power helper daemon on 127.0.0.1:13631 until
SIGTERM or Ctrl-C, refusing non-loopback addresses without --allow-remote.
"""

NOTES = """\
private state:
  Tuya 16-byte local keys and raw device IDs live strictly in private 0700/0600
  service state (or --secrets DIR for local staging) and are never written to
  devices.yaml, Git, logs, or normal HTTP responses.
"""

EXAMPLES = (
    ("thermite power discover", "discover Tuya smart plugs on the local LAN"),
    ("thermite power discover --ip 192.0.2.50 --show-ids", "query one plug directly and print its gwId"),
    ("thermite power setup --ip 192.0.2.50 --id dock_pump --name 'Dock Pump' --room exterior", "add a discovered plug to devices.yaml"),
    ("thermite power commission dock_pump --verify", "prompt for a local key, verify TCP 6668, and store in 0600 custody"),
    ("thermite power sync", "sync tuya_local devices from devices.yaml and hot-refresh"),
    ("thermite power status", "query switch state, metering, and health for all plugs"),
    ("thermite power set dock_pump on", "turn a commissioned smart plug on"),
    ("thermite power serve", f"run the localhost helper on {daemon.LISTEN}"),
)


def _helper_url(raw: str | None) -> str:
    return (raw or f"http://{daemon.LISTEN}").rstrip("/")


def _http_json(url: str, method: str = "GET", body: Mapping[str, Any] | None = None, timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return resp.status, parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read(65536).decode("utf-8"))
        except Exception:
            parsed = {"ok": False, "error": f"http_{exc.code}"}
        return exc.code, parsed if isinstance(parsed, dict) else {"ok": False, "error": f"http_{exc.code}"}


def _read_secret_arg(
    *,
    file_path: Path | None,
    from_stdin: bool,
    from_env: bool,
    env_var: str,
    prompt: str,
) -> str:
    if file_path is not None:
        return file_path.read_text(encoding="utf-8").strip()
    if from_stdin:
        return sys.stdin.read().strip()
    if from_env:
        val = os.environ.get(env_var, "").strip()
        if not val:
            raise ValueError(f"environment variable {env_var} is empty or unset")
        return val
    return getpass.getpass(prompt).strip()


def _install_power_staging(staging_dir: Path) -> dict[str, Any]:
    """Install staged power secrets into production runtime custody via oh_install.secrets."""
    import oh_deploy as deploy
    import oh_host
    import oh_paths
    import oh_service

    host_file = oh_paths.SITE / "instance/host.yaml"
    if host_file.is_file():
        host = oh_host.load(host_file)
        runtime = deploy.state(host).root
        uid, gid = int(host["uid"]), int(host["gid"])
    else:
        runtime = Path(oh_host.DEFAULT_ROOT) / deploy.RUNTIME
        uid, gid = oh_service.UID, oh_service.GID
    secrets_mod = Path(__file__).resolve().parents[1] / "oh_install/secrets.py"
    argv = [
        sys.executable,
        str(secrets_mod),
        str(runtime),
        "--power",
        "--source",
        str(staging_dir),
        "--uid",
        str(uid),
        "--gid",
        str(gid),
    ]
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        argv = ["sudo", *argv]
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"secrets helper exited {proc.returncode}")
    return json.loads(proc.stdout)


def _house_power_specs(house_path: Path) -> list[dict[str, Any]]:
    import oh_conf

    house = oh_conf.House.load(house_path)
    specs: list[dict[str, Any]] = []
    for device in house.devices:
        controls = device.get("controls") or {}
        obs = controls.get("observe") or []
        ctl = controls.get("control") or []
        if "tuya_local" not in obs and "tuya_local" not in ctl:
            continue
        cfg = (device.get("config") or {}).get("tuya_local") or {}
        spec: dict[str, Any] = {
            "id": device["id"],
            "provider": daemon.TUYA_PROVIDER,
            "ip": str(device.get("ip") or ""),
            "label": house.label(device),
            "room": device["room"],
            "room_label": house.room_label(device["room"]),
            "kind": str(device.get("kind") or "smart_plug"),
            "control": "tuya_local" in ctl,
            "version": str(cfg.get("version") or "3.5"),
        }
        for key in (
            "product_key", "poll_interval_s", "switch_dp", "current_dp", "power_dp",
            "voltage_dp", "energy_dp", "current_scale", "power_scale", "voltage_scale",
            "energy_scale", "expected_min_watts", "expected_max_watts",
        ):
            if key in cfg and cfg[key] is not None:
                spec[key] = cfg[key]
        specs.append(spec)
    return specs


def _cmd_discover(args: argparse.Namespace) -> int:
    found = tuya.discover_lan(timeout=args.timeout, target_ip=args.ip)
    rows = [p.to_public_dict(include_ids=args.show_ids) for p in found]
    if args.json:
        oh_cli.emit({"ok": True, "devices": rows})
        return 0
    if not rows:
        print("No Tuya Local devices answered on the LAN.")
        return 0
    for row in rows:
        gid = row.get("gw_id") or row.get("gw_id_hint")
        pk = f"  product_key={row['product_key']}" if row.get("product_key") else ""
        print(f"{row['ip']:<16} v{row['version']:<4} gwId={gid}{pk}")
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    import oh_conf
    from oh_power import setup as power_setup

    found = tuya.discover_lan(timeout=args.timeout, target_ip=args.ip)
    house = oh_conf.House.load(args.house)
    proposals = power_setup.build_proposals(
        house.data,
        found,
        room=args.room,
        device_id=args.id,
        name=args.name,
        writes_enabled=not args.read_only,
    )
    if args.dry_run or not proposals:
        if args.json:
            oh_cli.emit({"ok": True, "dry_run": args.dry_run, "proposals": [p.to_public_dict() for p in proposals]})
        else:
            if not proposals:
                print("No Tuya Local devices discovered.")
            for prop in proposals:
                print(f"[{prop.action}] {prop.device_id} ({prop.name}) ip={prop.ip} v{prop.version} room={prop.room}")
        return 0

    changed, _text = power_setup.apply_house_update(args.house, proposals)
    if args.json:
        oh_cli.emit({"ok": True, "changed": changed, "proposals": [p.to_public_dict() for p in proposals]})
    else:
        for prop in proposals:
            print(f"[{prop.action}] {prop.device_id} ({prop.name}) ip={prop.ip} v{prop.version} room={prop.room}")
        if changed:
            print(f"Updated {args.house}. Run `thermite power commission <device>` next to install the 0600 local key.")
    return 0


def _cmd_commission(args: argparse.Namespace) -> int:
    try:
        local_key = _read_secret_arg(
            file_path=args.local_key_file,
            from_stdin=args.local_key_stdin,
            from_env=args.from_env,
            env_var=_ENV_LOCAL_KEY,
            prompt="Tuya 16-char local key: ",
        )
        tuya.validate_local_key(local_key)
    except (OSError, ValueError, tuya.TuyaAuthError) as exc:
        print(f"thermite power commission: {exc}", file=sys.stderr)
        return 2

    ip = args.ip
    gw_id = args.gw_id
    version = args.version
    spec_extra: dict[str, Any] = {}
    if args.house and args.house.is_file():
        for spec in _house_power_specs(args.house):
            if spec["id"] == args.device:
                spec_extra = dict(spec)
                ip = ip or spec.get("ip") or None
                version = version or spec.get("version") or None
                break

    if (not gw_id or not version) and ip:
        discovered = tuya.discover_lan(timeout=3.0, target_ip=ip)
        if discovered:
            gw_id = gw_id or discovered[0].gw_id
            version = version or discovered[0].version
            if discovered[0].product_key:
                spec_extra.setdefault("product_key", discovered[0].product_key)

    if not ip:
        print("thermite power commission: --ip is required (or device must have an ip in devices.yaml)", file=sys.stderr)
        return 2
    if not gw_id:
        print("thermite power commission: --gw-id is required when LAN UDP discovery did not report one", file=sys.stderr)
        return 2
    version = version or "3.5"

    payload: dict[str, Any] = {
        **spec_extra,
        "device_id": args.device,
        "ip": ip,
        "gw_id": gw_id,
        "local_key": local_key,
        "version": version,
        "verify": bool(args.verify),
    }

    if args.url:
        code, res = _http_json(f"{_helper_url(args.url)}/power/commission", "POST", payload)
        if args.json:
            oh_cli.emit(res)
        elif code == 200:
            print(f"Commissioned {args.device} ({ip}, v{version}).")
        else:
            print(f"thermite power commission: {res.get('error', f'http_{code}')}", file=sys.stderr)
        return 0 if code == 200 else 1

    if args.verify:
        try:
            cli = tuya.TuyaLocalClient(ip, gw_id, local_key, version=version, timeout=4.0)
            cli.status()
        except tuya.TuyaError as exc:
            print(f"thermite power commission: live verification failed: {exc}", file=sys.stderr)
            return 1

    contract = daemon.DeviceContract.from_secret_dict(args.device, payload)
    if args.secrets is not None:
        svc = daemon.PowerService(args.secrets)
        code, res = svc.commission({**payload, "verify": False})
        if args.json:
            oh_cli.emit(res)
        else:
            print(f"Stored 0600 contract for {args.device} in {args.secrets}/devices/{args.device}.json.")
        return 0 if code == 200 else 1

    stage = Path(tempfile.mkdtemp(prefix="thermite-power-stage-"))
    try:
        os.chmod(stage, 0o700)
        dev_dir = stage / "devices"
        dev_dir.mkdir(mode=0o700)
        daemon._atomic_write_json(dev_dir / f"{args.device}.json", contract.to_secret_dict())
        res = _install_power_staging(stage)
    except Exception as exc:
        print(f"thermite power commission: {exc}", file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    # Best-effort hot-refresh on running loopback helper
    try:
        _http_json(f"http://{daemon.LISTEN}/power/sync", "POST", {"devices": [spec_extra] if spec_extra else [], "poll": True}, timeout=5.0)
    except Exception:
        pass
    if args.json:
        oh_cli.emit({"ok": True, "device": args.device, "installed": res})
    else:
        print(f"Installed 0600 contract for {args.device} ({ip}, v{version}) into service custody.")
    return 0


def _cmd_fetch_key(args: argparse.Namespace) -> int:
    access_id = (args.access_id or os.environ.get(_ENV_ACCESS_ID, "")).strip()
    if not access_id:
        access_id = input("Tuya IoT Access ID (Client ID): ").strip()
    try:
        access_secret = _read_secret_arg(
            file_path=args.access_secret_file,
            from_stdin=args.access_secret_stdin,
            from_env=args.from_env,
            env_var=_ENV_ACCESS_SECRET,
            prompt="Tuya IoT Access Secret: ",
        )
        info = tuya.fetch_local_key_from_cloud(
            access_id=access_id,
            access_secret=access_secret,
            gw_id=args.gw_id,
            region=args.region,
        )
    except (OSError, ValueError, tuya.TuyaError) as exc:
        print(f"thermite power fetch-key: {exc}", file=sys.stderr)
        return 1

    if args.commission:
        if not args.ip:
            print("thermite power fetch-key: --ip is required with --commission", file=sys.stderr)
            return 2
        contract = daemon.DeviceContract.from_secret_dict(
            args.commission,
            {
                "device_id": args.commission,
                "ip": args.ip,
                "gw_id": args.gw_id,
                "local_key": info["local_key"],
                "version": args.version or "3.5",
                "product_key": info.get("product_id") or None,
            },
        )
        if args.secrets is not None:
            daemon._atomic_write_json(args.secrets / "devices" / f"{args.commission}.json", contract.to_secret_dict())
        else:
            stage = Path(tempfile.mkdtemp(prefix="thermite-power-stage-"))
            try:
                os.chmod(stage, 0o700)
                dev_dir = stage / "devices"
                dev_dir.mkdir(mode=0o700)
                daemon._atomic_write_json(dev_dir / f"{args.commission}.json", contract.to_secret_dict())
                _install_power_staging(stage)
            finally:
                shutil.rmtree(stage, ignore_errors=True)
        out = {k: v for k, v in info.items() if k != "local_key"}
        out["commissioned"] = args.commission
        if args.json:
            oh_cli.emit({"ok": True, **out})
        else:
            print(f"Fetched local key for {info.get('name') or args.gw_id} and commissioned {args.commission} in 0600 custody.")
        return 0

    if args.json:
        oh_cli.emit({"ok": True, **info})
    else:
        print(f"name: {info.get('name')}")
        print(f"model: {info.get('model') or info.get('product_name')}")
        print(f"gw_id: {info['gw_id']}")
        print(f"local_key: {info['local_key']}")
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    specs = _house_power_specs(args.house)
    if args.dry_run:
        if args.json:
            oh_cli.emit({"ok": True, "dry_run": True, "devices": specs})
        else:
            for spec in specs:
                print(f"[dry-run] {spec['id']} ({spec['label']}) ip={spec['ip']} v{spec['version']} control={spec['control']}")
        return 0

    if args.secrets is not None:
        svc = daemon.PowerService(args.secrets)
        code, res = svc.sync_specs({"devices": specs, "poll": False})
        if args.json:
            oh_cli.emit(res)
        else:
            print(f"Synced {len(specs)} power device(s) into {args.secrets}.")
        return 0 if code == 200 else 1

    code, res = _http_json(f"{_helper_url(args.url)}/power/sync", "POST", {"devices": specs, "poll": True})
    if args.json:
        oh_cli.emit(res)
    elif code == 200:
        print(f"Synced {len(specs)} power device(s) to helper.")
    else:
        print(f"thermite power sync: {res.get('error', f'http_{code}')}", file=sys.stderr)
    return 0 if code == 200 else 1


def _cmd_status(args: argparse.Namespace) -> int:
    base = _helper_url(args.url)
    try:
        if args.device:
            code, data = _http_json(f"{base}/power/devices/{args.device}", "GET")
            devices = [data] if code == 200 else []
        else:
            code, data = _http_json(f"{base}/power/overview", "GET")
            devices = data.get("devices") or [] if code == 200 else []
    except OSError as exc:
        print(f"thermite power status: cannot reach helper at {base}: {exc}", file=sys.stderr)
        return 2
    if code != 200:
        print(f"thermite power status: {data.get('error', f'http_{code}')}", file=sys.stderr)
        return 1
    if args.json:
        oh_cli.emit(data)
        return 0
    if not devices:
        print("No power devices configured.")
        return 0
    for dev in devices:
        sw = "ON" if dev.get("switch_on") is True else ("OFF" if dev.get("switch_on") is False else "UNKNOWN")
        meter = ""
        if dev.get("metered"):
            parts = []
            if dev.get("power_watts") is not None:
                parts.append(f"{dev['power_watts']}W")
            if dev.get("current_amps") is not None:
                parts.append(f"{dev['current_amps']}A")
            if dev.get("voltage_volts") is not None:
                parts.append(f"{dev['voltage_volts']}V")
            if dev.get("energy_kwh") is not None:
                parts.append(f"{dev['energy_kwh']}kWh")
            meter = "  [" + ", ".join(parts) + "]"
        print(f"{dev['id']:<20} {sw:<7} status={dev.get('status'):<14} ip={dev.get('ip') or '-':<15} write={dev.get('write_state')}{meter}")
    return 0


def _cmd_set(args: argparse.Namespace) -> int:
    base = _helper_url(args.url)
    desired = args.state.lower() == "on"
    try:
        code, data = _http_json(
            f"{base}/power/devices/{args.device}/command",
            "POST",
            {"action": "switch", "value": desired},
        )
    except OSError as exc:
        print(f"thermite power set: cannot reach helper at {base}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        oh_cli.emit(data)
    elif code == 200 and data.get("ok"):
        print(f"{args.device}: {'ON' if desired else 'OFF'} ({data.get('write_state')})")
    else:
        print(f"thermite power set: {data.get('error') or data.get('write_state') or f'http_{code}'}", file=sys.stderr)
    return 0 if code == 200 and data.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = oh_cli.command("power", DESCRIPTION, EXAMPLES, notes=NOTES)
    subs = oh_cli.actions(parser)

    p_setup = oh_cli.action(subs, "setup", "discover LAN plugs and add them to devices.yaml", description=SETUP)
    oh_cli.add_house(p_setup)
    p_setup.add_argument("--ip", help="probe one plug IPv4 address directly")
    p_setup.add_argument("--id", help="device id for a single discovered plug")
    p_setup.add_argument("--name", help="display name for a single discovered plug")
    p_setup.add_argument("--room", default="exterior", help="room id for new plugs (default: exterior)")
    p_setup.add_argument("--read-only", action="store_true", help="omit controls.control so the plug is observe-only")
    oh_cli.add_timeout(p_setup, 4.0, "LAN UDP discovery")
    oh_cli.add_dry_run(p_setup)
    oh_cli.add_yes(p_setup, "updating devices.yaml")
    oh_cli.add_json(p_setup)

    p_disc = oh_cli.action(subs, "discover", "discover Tuya Local smart plugs on the LAN", description=DISCOVER)
    p_disc.add_argument("--ip", help="probe one plug IPv4 address directly")
    oh_cli.add_timeout(p_disc, 4.0, "LAN UDP discovery")
    p_disc.add_argument("--show-ids", action="store_true", help="include full gwId values in output")
    oh_cli.add_json(p_disc)

    p_comm = oh_cli.action(subs, "commission", "store a plug's private 0600 Tuya local key", description=COMMISSION)
    p_comm.add_argument("device", help="device id from instance/devices.yaml")
    oh_cli.add_house(p_comm)
    p_comm.add_argument("--ip", help="plug IPv4 address (defaults to devices.yaml)")
    p_comm.add_argument("--gw-id", help="Tuya gwId / device ID (auto-discovered over UDP if omitted)")
    p_comm.add_argument("--version", choices=tuya.SUPPORTED_VERSIONS, help="Tuya protocol version (default: auto/3.5)")
    key_src = p_comm.add_mutually_exclusive_group()
    key_src.add_argument("--local-key-file", type=Path, metavar="FILE", help="read 16-char local key from FILE")
    key_src.add_argument("--local-key-stdin", action="store_true", help="read 16-char local key from stdin")
    key_src.add_argument("--from-env", action="store_true", help=f"read 16-char local key from {_ENV_LOCAL_KEY}")
    p_comm.add_argument("--verify", action="store_true", help="verify live TCP 6668 status query before saving")
    p_comm.add_argument("--secrets", type=Path, metavar="DIR", help="write into local staging DIR instead of service custody")
    p_comm.add_argument("--url", help="post directly to a running helper URL")
    oh_cli.add_json(p_comm)

    p_fetch = oh_cli.action(subs, "fetch-key", "one-time Tuya Cloud OpenAPI lookup for a plug's local_key", description=FETCH_KEY)
    p_fetch.add_argument("--gw-id", required=True, help="Tuya device ID (gwId) from `thermite power discover --show-ids`")
    p_fetch.add_argument("--region", default="us", choices=sorted(tuya.CLOUD_REGIONS), help="Tuya IoT cloud region (default: us)")
    p_fetch.add_argument("--access-id", help=f"Tuya IoT Access ID (or set {_ENV_ACCESS_ID})")
    sec_src = p_fetch.add_mutually_exclusive_group()
    sec_src.add_argument("--access-secret-file", type=Path, metavar="FILE", help="read Tuya IoT Access Secret from FILE")
    sec_src.add_argument("--access-secret-stdin", action="store_true", help="read Tuya IoT Access Secret from stdin")
    sec_src.add_argument("--from-env", action="store_true", help=f"read Tuya IoT Access Secret from {_ENV_ACCESS_SECRET}")
    p_fetch.add_argument("--commission", metavar="DEVICE", help="immediately store fetched local_key for DEVICE in 0600 custody")
    p_fetch.add_argument("--ip", help="plug IPv4 address when using --commission")
    p_fetch.add_argument("--version", choices=tuya.SUPPORTED_VERSIONS, default="3.5", help="Tuya protocol version (default: 3.5)")
    p_fetch.add_argument("--secrets", type=Path, metavar="DIR", help="local staging DIR when using --commission")
    oh_cli.add_json(p_fetch)

    p_sync = oh_cli.action(subs, "sync", "sync tuya_local devices from devices.yaml to the helper", description=SYNC)
    oh_cli.add_house(p_sync)
    p_sync.add_argument("--secrets", type=Path, metavar="DIR", help="sync directly into local secrets DIR")
    p_sync.add_argument("--url", help=f"helper URL (default: http://{daemon.LISTEN})")
    oh_cli.add_dry_run(p_sync)
    oh_cli.add_json(p_sync)

    p_status = oh_cli.action(subs, "status", "inspect smart plug status and electrical telemetry", description=STATUS)
    p_status.add_argument("device", nargs="?", help="optional single device id")
    p_status.add_argument("--url", help=f"helper URL (default: http://{daemon.LISTEN})")
    oh_cli.add_json(p_status)

    p_set = oh_cli.action(subs, "set", "turn a commissioned smart plug on or off", description=SET_DESC)
    p_set.add_argument("device", help="device id")
    p_set.add_argument("state", choices=("on", "off"), help="target relay state")
    p_set.add_argument("--url", help=f"helper URL (default: http://{daemon.LISTEN})")
    oh_cli.add_json(p_set)

    p_serve = oh_cli.action(subs, "serve", "run the localhost power helper daemon", description=SERVE)
    p_serve.add_argument("--listen", default=daemon.LISTEN, help=f"listen address (default: {daemon.LISTEN})")
    p_serve.add_argument("--secrets", type=Path, default=daemon.SECRETS, help="private 0600 secrets directory")
    p_serve.add_argument("--allow-remote", action="store_true", help="allow binding a non-loopback address")

    args = parser.parse_args(argv)
    if args.command == "serve":
        serve_argv = ["--listen", args.listen, "--secrets", str(args.secrets)]
        if args.allow_remote:
            serve_argv.append("--allow-remote")
        return daemon.serve(serve_argv)
    if args.command == "discover":
        return _cmd_discover(args)
    if args.command == "setup":
        return _cmd_setup(args)
    if args.command == "commission":
        return _cmd_commission(args)
    if args.command == "fetch-key":
        return _cmd_fetch_key(args)
    if args.command == "sync":
        return _cmd_sync(args)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "set":
        return _cmd_set(args)
    return 2
