"""Local identity bootstrap, TLS service composition, worker, and site login."""

import getpass
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import oh_cli
import oh_ports
import oh_secrets
from oh_access import AccessError

DESCRIPTION = """Run a site's HTTPS boundary and room-policy worker, or log
this terminal into a site. The Security page holds what guests see. Local
setup issues a one-use code to create the first admin there; bootstrap instead
prompts privately and creates it at once. If every administrator's password
is lost, reset-admin gives one existing account a new one.

Normal deployment uses thermite install and updates use thermite upgrade.
Those commands stage, hand over, migrate and start the gateway, preserve
callbacks and verify the native network boundary; no action here stages a
release or installs a unit. Migrate, verify, serve and worker are what its
services and the installer run, not a separate deployment sequence.
"""

#: The terminal's subcommands: like thermite tui, they need no private site.
TERMINAL = ("login", "logout", "status")
#: Operator-facing service subcommands: default --descriptor to the installed
#: gateway release and delegate into its container when run as the operator.
OPERATOR_SERVICE = ("bootstrap", "setup", "reset-admin", "audit", "prune", "music-tidal")
#: Operator service subcommands that read from or require an interactive terminal.
INTERACTIVE_SERVICE = ("bootstrap", "setup", "reset-admin", "music-tidal")
#: --descriptor's help in the actions that run as the service account. It is
#: not spelled --config: that selects the private site in every verb, before
#: any parser runs (oh_paths.select_args).
SERVICE_DESCRIPTOR = "the release's private service descriptor (its config.json)"
OPERATOR_DESCRIPTOR = (SERVICE_DESCRIPTOR + "; omit on this host to use the installed gateway release")
EXAMPLES = (("thermite access login --url https://thermite.example:13601 --user operator", "save this site's personal credential privately"),
            ("thermite access setup", "arm first admin setup on the HTTPS Security page using the installed gateway"),
            ("thermite access migrate --descriptor /srv/thermite/access/releases/RELEASE/config.json", "upgrade identity schema after stopping services and backing up state"),
            ("thermite access bootstrap --user admin", "initialize one site's first admin locally"),
            ("thermite access reset-admin --user admin", "give an account a new password and make it an administrator, after a lost password"),
            ("thermite access verify --descriptor /srv/thermite/access/releases/RELEASE/config.json", "check service ownership and configuration as thermite before activation"),
            ("thermite access serve --descriptor /srv/thermite/access/releases/RELEASE/config.json", "serve the compiled site over verified TLS"),
            ("thermite access worker --descriptor /srv/thermite/access/releases/RELEASE/config.json", "run the single supervised room-policy worker"),
            ("thermite access prune", "delete saved policies for rooms the house no longer has"),
            ("thermite access audit --since 7d --action login", "read the security audit on this host"),
            ("thermite access music-tidal", "sign Music Assistant into TIDAL on this host"))


def _installed_gateway_quadlet() -> dict | None:
    """Read the root-owned gateway quadlet to find the active release, state,
    image, and service uid/gid. Returns None when no quadlet is installed."""
    quadlet = Path("/etc/containers/systemd/thermite-access.container")
    try:
        for ancestor in (quadlet, *quadlet.parents):
            if ancestor.is_symlink():
                raise AccessError("installed gateway unit path contains a symlink")
        info = quadlet.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AccessError(f"cannot inspect installed gateway unit: {exc}") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or (info.st_mode & 0o022):
        raise AccessError("installed gateway unit is not protected by root custody")
    try:
        text = quadlet.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AccessError(f"cannot read installed gateway unit: {exc}") from None
    section = None
    release = image = uid = gid = state = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
        elif section == "[Container]" and "=" in line and not line.startswith(("#", ";")):
            key, value = line.split("=", 1)
            if key == "Image":
                image = value
            elif key == "User" and value.isdecimal():
                uid = int(value)
            elif key == "Group" and value.isdecimal():
                gid = int(value)
            elif key == "PodmanArgs" and value.startswith("--workdir="):
                release = Path(value.removeprefix("--workdir="))
            elif key == "Volume":
                parts = value.split(":")
                if len(parts) >= 2 and parts[0] == parts[1] and (len(parts) < 3 or "ro" not in parts[2].split(",")):
                    if state is None and Path(parts[0]).name == "state":
                        state = Path(parts[0])
    if release is None or not release.is_absolute() or ".." in release.parts or uid is None or gid is None or not image:
        raise AccessError("installed gateway unit does not identify its release safely")
    if state is None:
        state = release.parent.parent / "state"
    return {"release": release, "state": state, "image": image, "uid": uid, "gid": gid}


def _delegate_args(args) -> list[str]:
    """Forward parsed operator action flags into the containerized command."""
    forwarded: list[str] = []
    if args.command in ("bootstrap", "reset-admin"):
        forwarded += ["--user", args.user]
    if args.command == "audit":
        if args.since:
            forwarded += ["--since", args.since]
        for action in args.action:
            forwarded += ["--action", action]
        if args.json:
            forwarded.append("--json")
    return forwarded


def _delegate_to_gateway(args, gateway: dict) -> int:
    """Run an operator service action inside the installed gateway container."""
    if args.command == "setup" and (not sys.stdout.isatty() or not sys.stdin.isatty()):
        raise AccessError("Setup codes require an interactive terminal; do not redirect them to logs")
    if args.command in ("bootstrap", "reset-admin") and not sys.stdin.isatty():
        raise AccessError("Password entry requires an interactive terminal")
    release, state, image = gateway["release"], gateway["state"], gateway["image"]
    uid, gid = gateway["uid"], gateway["gid"]
    interactive = args.command in INTERACTIVE_SERVICE
    tty_flags = (["-it"] if interactive and sys.stdin.isatty() and sys.stdout.isatty()
                 else ["-i"] if interactive and sys.stdin.isatty() else [])
    inner = [
        str(release / "env/bin/python"),
        str(release / "program/bin/thermite"),
        *(["-v"] if oh_cli.switches.verbose else []),
        "access",
        args.command,
        "--descriptor",
        str(release / "config.json"),
        *_delegate_args(args),
    ]
    sudo_prefix = [] if os.geteuid() == 0 else ["sudo"]
    if sudo_prefix and shutil.which("sudo") is None:
        raise AccessError("sudo is required to run gateway administration as the thermite service account")
    running = (shutil.which("systemctl") is not None
               and subprocess.run(["systemctl", "is-active", "--quiet", "thermite-access.service"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  check=False).returncode == 0)
    if running:
        argv = [*sudo_prefix, "podman", "exec", *tty_flags, "thermite-access", *inner]
    else:
        from oh_access import environment
        network = "host" if args.command == "music-tidal" else "none"
        argv = [
            *sudo_prefix, "podman", "run", "--rm", *tty_flags,
            "--runtime=runc", f"--network={network}", "--read-only",
            "--user", f"{uid}:{gid}", "--umask=0077", "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--env", f"THERMITE_SERVICE_IDENTITY={uid}:{gid}",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--volume", f"{environment.plain(release)}:{environment.plain(release)}:ro,z",
            "--volume", f"{environment.plain(state)}:{environment.plain(state)}:z",
            f"--workdir={environment.plain(release)}",
            image, *inner,
        ]
    return subprocess.run(argv, check=False).returncode


def hidden_password(prompt="Password: ", *, confirm=False):
    if not sys.stdin.isatty():
        raise AccessError("Password entry requires an interactive terminal")
    secret = getpass.getpass(prompt)
    if confirm and (len(secret) < 12 or secret != getpass.getpass("Confirm password: ")):
        raise AccessError("Passwords must match and contain at least 12 characters")
    return secret


def main(argv=None):
    parser = oh_cli.command("access", DESCRIPTION, EXAMPLES)
    commands = oh_cli.actions(parser)
    for name in ("bootstrap", "setup", "migrate", "serve", "worker", "verify", "prune"):
        sub = oh_cli.action(commands, name, {"bootstrap": "initialize the first admin locally", "setup": "issue a one-use code for first admin setup on the Security page", "migrate": "upgrade identity schema after backing up state and stopping access services", "serve": "serve one HTTPS site", "worker": "run the single room-policy worker", "verify": "verify service custody without initializing state", "prune": "delete saved policies for rooms the compiled house no longer has"}[name], examples=[example for example in EXAMPLES if " " + name in example[0]])
        operator_verb = name in OPERATOR_SERVICE
        sub.add_argument("--descriptor", required=not operator_verb, type=Path, metavar="FILE",
                         help=OPERATOR_DESCRIPTOR if operator_verb else SERVICE_DESCRIPTOR)
        if name == "bootstrap":
            sub.add_argument("--user", required=True, help="first admin's username")
    sub = oh_cli.action(commands, "reset-admin", "recover from a lost administrator password: set a new one on an "
                        "existing account and make it an active administrator",
                        description="""Run this on the host as the operator (which delegates into the installed
gateway container as the thermite service account) or directly as thermite with
--descriptor FILE, with the gateway running or stopped. It asks for the new
password at the terminal, ends that account's sessions and tokens, changes no
other account, lock, setting or pairing, and is recorded in the security audit
as user.reset_admin by a local principal.""",
                        examples=[example for example in EXAMPLES if " reset-admin" in example[0]])
    sub.add_argument("--descriptor", required=False, type=Path, metavar="FILE", help=OPERATOR_DESCRIPTOR)
    sub.add_argument("--user", required=True, help="the existing account's username")
    sub = oh_cli.action(commands, "audit", "read the security audit (logins, tokens, accounts, locks, what guests see)",
                        examples=[example for example in EXAMPLES if " audit" in example[0]])
    sub.add_argument("--descriptor", required=False, type=Path, metavar="FILE", help=OPERATOR_DESCRIPTOR)
    sub.add_argument("--since", metavar="WHEN", help="only rows since 30m, 12h, 7d, or an ISO date or time (site timezone)")
    sub.add_argument("--action", action="append", default=[], help="only this action or family, such as login, token or room.lock (repeatable)")
    oh_cli.add_json(sub)
    sub = oh_cli.action(commands, "music-tidal", "sign the site's Music Assistant into TIDAL: show a code to approve at "
                        "link.tidal.com and wait", examples=[example for example in EXAMPLES if " music-tidal" in example[0]])
    sub.add_argument("--descriptor", required=False, type=Path, metavar="FILE", help=OPERATOR_DESCRIPTOR)
    sub = oh_cli.action(commands, "callbacks", "run the explicitly configured plaintext UPnP NOTIFY listener", examples=[("thermite access callbacks --descriptor /srv/thermite/access/releases/RELEASE/callbacks.json", "run only verified callback paths and peers")])
    sub.add_argument("--descriptor", required=True, type=Path, metavar="FILE",
                     help="the release's private mode0600 callback-only descriptor (its callbacks.json)")
    for name in TERMINAL:
        sub = oh_cli.action(commands, name, {"login": "log this terminal into a site", "logout": "revoke this terminal's site credential", "status": "read this terminal's current site identity and policies"}[name], examples=[("thermite access " + name + " --url https://thermite.example:13601" + (" --user operator" if name == "login" else ""), "use this site's private terminal credential")])
        sub.add_argument("--url", metavar="URL", help="the gateway as https://HOST:PORT, HOST:PORT or HOST, as thermite tui "
                         f"takes it (default: {oh_cli.URL_VARIABLE} when it names a server, else a selected site's "
                         f"installed gateway, else https://thermite:{oh_ports.ACCESS_PORT})")
        if name == "login":
            sub.add_argument("--user", required=True, help="site username")
            sub.add_argument("--ca-file", type=Path, help="trusted private CA certificate file")
        if name == "status":
            sub.add_argument("--room", action="append", default=[], help="also read this room's policy (repeatable)")
        oh_cli.add_json(sub)
    args = parser.parse_args(argv)
    if args.command not in TERMINAL:
        # Operator verbs run without --descriptor delegate into the installed
        # gateway container on this host, so they do not require a site checkout.
        if not (args.command in OPERATOR_SERVICE and args.descriptor is None):
            # The server's subcommands run on its private site, so they check it
            # as a site verb's parser does; the terminal's need none.
            import oh_paths
            try:
                oh_paths.require_compatible()
            except ValueError as exc:
                return oh_cli.usage_error(str(exc))
    try:
        if args.command in OPERATOR_SERVICE and args.descriptor is None:
            local = Path.cwd() / "config.json"
            gateway = _installed_gateway_quadlet()
            if gateway is None:
                if local.is_file():
                    args.descriptor = local
                else:
                    raise AccessError("no installed HTTPS gateway found; pass --descriptor FILE or run thermite install first")
            elif os.geteuid() == gateway["uid"]:
                args.descriptor = gateway["release"] / "config.json"
            else:
                return _delegate_to_gateway(args, gateway)
        if args.command in TERMINAL:
            from oh_access import client
            from oh_cli import tui
            # The gateway and its trust as thermite tui finds them, so both
            # use the one credential saved for that address.
            try:
                args.url = tui.resolve(args.url)
            except ValueError as exc:
                raise AccessError(str(exc)) from None
            if args.command == "login":
                try:
                    ca, _ = tui.trust(args.url, args.ca_file)
                except tui.Problem as exc:
                    for line in exc.lines:
                        print("thermite access: " + line, file=sys.stderr)
                    return 2
                result = client.login(args.url, args.user, hidden_password(), ca_file=ca)
            elif args.command == "logout":
                result = client.logout(args.url)
            else:
                result = client.status(args.url, rooms=args.room)
        elif args.command == "setup":
            if not sys.stdout.isatty() or not sys.stdin.isatty():
                raise AccessError("Setup codes require an interactive terminal; do not redirect them to logs")
            from oh_access.service import prepare_setup
            code = prepare_setup(args.descriptor)
            print("Open the site's HTTPS Security page and create the first administrator.")
            print("One-use setup code (expires in 15 minutes): " + code)
            return 0
        elif args.command == "migrate":
            from oh_access.service import migrate
            result = migrate(args.descriptor)
        elif args.command == "prune":
            from oh_access.service import prune_policies
            result = prune_policies(args.descriptor)
        elif args.command == "music-tidal":
            from oh_access.files import require_service_account
            require_service_account()
            from oh_music import tidal
            return tidal.sign_in(*tidal.site(args.descriptor))
        elif args.command == "audit":
            from oh_access import audit
            result = audit.rows(args.descriptor, after=args.since, actions=args.action)
            if not args.json:
                for entry in result:
                    print(audit.text(entry))
                return 0
        elif args.command == "bootstrap":
            from oh_access.files import require_service_account
            require_service_account()
            from oh_access.service import bootstrap
            result = bootstrap(args.descriptor, args.user, hidden_password("First admin password: ", confirm=True))
        elif args.command == "reset-admin":
            from oh_access.files import require_service_account
            require_service_account()
            from oh_access.service import reset_admin
            result = reset_admin(args.descriptor, args.user, hidden_password("New administrator password: ", confirm=True))
        elif args.command == "verify":
            from oh_access.staging import verify
            result = verify(args.descriptor)
        elif args.command == "serve":
            from oh_access.service import serve
            serve(args.descriptor)
            return 0
        elif args.command == "worker":
            from oh_access.worker import run
            run(args.descriptor)
            return 0
        elif args.command == "callbacks":
            from oh_access.callback_service import serve
            serve(args.descriptor)
            return 0
        if getattr(args, "json", False):
            oh_cli.emit(result)
            return 0
        if args.command == "login":
            expires = result.get("expires_at")
            print(f"Logged in to {result.get('origin', args.url)}" + (f" (expires {expires})" if expires else ""))
            return 0
        if args.command == "logout":
            print(f"Logged out of {result.get('origin', args.url)}")
            return 0
        if args.command == "status":
            user = result.get("user") if isinstance(result.get("user"), dict) else {}
            username = user.get("username")
            role = "admin" if user.get("admin") else "editor" if user.get("can_edit") else "viewer"
            site = result.get("origin", args.url)
            print(f"{site}: {username} ({role})" if username else f"{site}: signed in")
            policies = result.get("policies") if isinstance(result.get("policies"), dict) else {}
            for room, policy in sorted(policies.items()):
                print(f"  {room}: {json.dumps(policy, sort_keys=True)}")
            return 0
        print(json.dumps(result, indent=2))
        return 0
    except AccessError as exc:
        print("thermite access: " + str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        if oh_cli.switches.verbose:
            import traceback
            tb = oh_secrets.redact(traceback.format_exc())
            sys.stderr.write(tb)
            detail = oh_secrets.redact(f"{type(exc).__name__}: {exc}")
            print("thermite access: " + detail, file=sys.stderr)
        else:
            # Do not print exceptions from dependencies, TLS clients, or password APIs.
            print("thermite access: operation refused; check configuration, custody permissions, credentials, and HTTPS trust (rerun with -v for details)", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
