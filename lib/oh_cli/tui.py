"""Run the house remote in a terminal against a Thermite gateway, from any computer.

    thermite tui [--url URL] [--ca-file FILE] [--room ID] [--pair] [--theme NAME|FILE] [--state-file FILE] ...

It needs no private site: the gateway serves the house's model, and
thermite remote's launch path (oh_cli.remote.launch) runs tui/remote/main.js.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

import oh_cli
import oh_ports
import oh_trace
from oh_cli import remote

#: Most homes run their Thermite server on a computer of this name.
HOST = "thermite"
#: The default without a site: the product's HTTPS application port. A
#: selected site's instance/host.yaml can move it (gateway.port; default_url).
DEFAULT_URL = f"https://{HOST}:{oh_ports.ACCESS_PORT}"
#: The only hosts non-Guest plain http may name, as web/remote/access.js allows them.
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
#: The gateway's copy of the house model; Guests may read it.
MODEL_PATH = "/static/remote/house.js"
#: The gateway's access-mode script; the plain-HTTP Guest listener marks itself here.
ACCESS_CONFIG_PATH = "/static/remote/access-config.js"
ACCESS_CONFIG_LIMIT = 4096
ACCESS_CONFIG_PREFIX = "globalThis.THERMITE_ACCESS_CONFIG = Object.freeze("
ACCESS_CONFIG_SUFFIX = ");"
_HOST = re.compile(r"[a-z0-9.:-]+")
#: The installed gateway's quadlet; its container's working directory is
#: <gateway root>/releases/<release> (oh_install.access.Gateway), and
#: <gateway root>/tls-cert.pem its authority.
UNIT = Path("/etc/containers/systemd/thermite-access.container")
WORKDIR = "PodmanArgs=--workdir="
AUTHORITY = "tls-cert.pem"
#: Where a server keeps that file in the default installation root,
#: /srv/thermite: the gateway root is its access/ directory.
EXAMPLE_AUTHORITY = "/srv/thermite/access/" + AUTHORITY
TIMEOUT = 10
#: X509_V_ERR_CERT_HAS_EXPIRED and X509_V_ERR_HOSTNAME_MISMATCH.
EXPIRED, MISNAMED = 10, 62

DESCRIPTION = f"""\
The house remote in this terminal, as thermite remote draws it, against a
Thermite gateway: from the server itself or from any other computer with
thermite installed, such as a laptop. It needs no private configuration:
the gateway serves the house's rooms and controls. It needs Node.js; the
first run installs the pinned blessed into ~/.cache/thermite/tui-remote
($XDG_CACHE_HOME) with npm ci.

--url names the gateway as https://HOST:PORT, http://HOST:PORT (for a site's
plain-HTTP Guest port), HOST:PORT or HOST (on port {oh_ports.ACCESS_PORT} without one).
Without --url it opens {oh_cli.URL_VARIABLE} where that names a server: an https or
Guest http URL, or the HOST of an ssh://[USER@]HOST URL, which then means https
on port {oh_ports.ACCESS_PORT} as a bare HOST does. Without either it opens the selected
site's installed gateway, else {DEFAULT_URL}: most homes run their Thermite
server on a computer named {HOST}. With a private site selected (--config DIR),
the HTTPS port its instance/host.yaml sets, gateway.port, replaces {oh_ports.ACCESS_PORT} in
all of these. Pointed at a site's plain-HTTP Guest port (http://HOST:PORT or a
bare HOST:PORT without --ca-file), it opens Home and Remotes as a Guest with no
certificate or login, and never sends a credential. Plain http to anything else
reaches only this computer: localhost, 127.0.0.1 or [::1].

Guests control unlocked rooms without a login. After thermite access login
for the same HTTPS address, that account's personal credential is used.
"""

TRUST = f"""\
trust:
  The gateway's certificate is signed by the server's private certificate
  authority: {AUTHORITY} in the gateway root, the installation root's
  access/ directory (e.g. {EXAMPLE_AUTHORITY}); thermite
  install prints its path. On the server itself the installation's copy is
  used. On another computer, copy that file once and pass it with
  --ca-file; it is then remembered for that address, as thermite access
  login --ca-file remembers it. Certificates are always verified. A site's
  opt-in plain-HTTP Guest port needs no certificate and only admits Guest
  controls (Home and Remotes).
"""

EXIT = """\
exit status:
  0  the remote was quit
  1  the remote stopped on an error (printed once the terminal is restored)
  2  a wrong switch, no Node.js, the gateway not found, not answering, not
     serving a house or Guest port, or its certificate not trusted
"""

EXAMPLES = (
    ("thermite tui", f"the house on {DEFAULT_URL}, the server named {HOST}"),
    ("thermite tui --url 192.0.2.50", f"a server of another name: https://192.0.2.50:{oh_ports.ACCESS_PORT}"),
    ("thermite tui --url http://192.0.2.50:13600", "Guest controls on a site's plain-HTTP Guest port (no certificate)"),
    ("thermite tui --config ~/thermite-site --url 192.0.2.50",
     "the same, on the HTTPS port that site's instance/host.yaml sets (gateway.port)"),
    (f"thermite tui --url https://192.0.2.50:{oh_ports.ACCESS_PORT} --ca-file ~/thermite-ca.pem",
     f"from a laptop, trusting a copy of the server's {AUTHORITY}"),
    (f"thermite access login --url {DEFAULT_URL} --user operator",
     "sign in once; thermite tui then uses that account"),
    ("thermite tui --room ROOM --light", "start in that room, in the theme's light mode"),
)


class Problem(Exception):
    """Why the remote cannot open, as the lines to print."""

    def __init__(self, *lines: str):
        super().__init__(lines[0])
        self.lines = lines


class PlainHTTP(Problem):
    """A TLS handshake failed because the port answered plain HTTP."""


def _home(variable: str, default: str) -> Path:
    value = os.environ.get(variable, "")
    return Path(value) if os.path.isabs(value) else Path.home() / default


def cache() -> Path:
    return _home("XDG_CACHE_HOME", ".cache") / "thermite/tui-remote"


def state_file() -> Path:
    return _home("XDG_STATE_HOME", ".local/state") / "thermite/tui-remote/state.json"


def build() -> Path:
    """Where blessed is installed: thermite remote's, when this thermite has
    it (or OPENHAB_REMOTE_TUI_BUILD names it), else this user's cache."""
    if os.environ.get("OPENHAB_REMOTE_TUI_BUILD") or remote.ready(remote.BUILD):
        return remote.BUILD
    return cache() / "build"


def default_port() -> int:
    """The HTTPS application port: the selected site's gateway.port, else the
    product default; raises ValueError for a host file it cannot use."""
    try:
        return remote.gateway_port(oh_cli.AREA)
    except ValueError as exc:
        raise ValueError(f"{exc}; fix it, or name the gateway's port with --url HOST:PORT") from None


def default_url() -> str:
    """The gateway without --url: the server named thermite, on default_port()."""
    return f"https://{HOST}:{default_port()}"


def named_server() -> tuple[str | None, str | None]:
    """THERMITE_URL's gateway as gateway() reads it (oh_cli.named_server()),
    and the source to name in an error; (None, None) without one."""
    named = oh_cli.named_server()
    if not named:
        return None, None
    variable = os.environ.get(oh_cli.URL_VARIABLE, "").strip()
    if variable.startswith("ssh://") and ":" in named:
        # urlsplit took the brackets off an IPv6 address; a bare HOST needs them.
        named = f"[{named}]"
    return named, f"{oh_cli.URL_VARIABLE}={variable}"


def chosen(value: str | None) -> tuple[str | None, str | None]:
    """The gateway to open, as gateway() reads it, and where it came from:
    --url, then THERMITE_URL (oh_cli.named_server(): an https URL, or the
    HOST of an ssh:// one, which is then https on default_port() as a bare
    HOST is), then the selected site's installed gateway; (None, None) for
    default_url()."""
    if value:
        return value, None
    named, source = named_server()
    if named:
        return named, source
    profile = installed_profile()
    if profile:
        return profile["url"], f"the installed gateway {profile['url']}"
    return None, None


def resolve(value: str | None, *, allow_guest_http: bool = False) -> str:
    """The gateway's origin from --url, or the default chosen() finds;
    raises ValueError naming where a wrong one came from."""
    return gateway(*chosen(value), allow_guest_http=allow_guest_http)


def gateway(value: str | None, source: str | None = None, *, allow_guest_http: bool = False) -> str:
    """The gateway's origin from --url (or from source, where the value came
    from instead): a bare HOST or HOST:PORT is https, on default_port() when
    it names none; raises ValueError. Non-loopback plain http is only accepted
    when allow_guest_http is true (for thermite tui against a Guest port)."""
    text = (value or default_url()).strip()
    given = source or (f"--url {value}" if value else f"the default {text}")
    bare = "://" not in text
    if bare:
        text = "https://" + text
    wrong = ValueError(f"{given}: give the gateway as https://HOST:PORT, HOST:PORT or HOST")
    try:
        parsed = urlsplit(text)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise wrong from None
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise wrong
    scheme = parsed.scheme.lower()
    if scheme == "http":
        if host not in LOOPBACK and not allow_guest_http:
            raise ValueError(f"{given}: plain http only reaches this computer (localhost, 127.0.0.1 "
                             f"or [::1]); a gateway on {host} needs https")
        try:
            normalized = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise wrong from None
        if not _HOST.fullmatch(normalized) or ".." in normalized or normalized.endswith("."):
            raise wrong
        shown = f"[{normalized}]" if ":" in normalized else normalized
        return f"http://{shown}" + (f":{port}" if port not in (None, 80) else "")
    if scheme != "https":
        raise ValueError(f"{given}: a gateway is https, not {scheme}")
    if bare and port is None:
        port = default_port()
    from oh_access import client

    shown = f"[{host}]" if ":" in host else host
    return client.origin(f"https://{shown}" + (f":{port}" if port is not None else ""))


def installed_profile() -> dict | None:
    """The selected site's verified gateway profile ({url, ca_file}), if any."""
    from oh_access import client

    try:
        return client.deployment(oh_cli.AREA)
    except (ValueError, OSError):
        return None


def installed_authority() -> str | None:
    """This computer's own gateway authority certificate: its site's profile,
    else beside the release the installed gateway unit runs."""
    profile = installed_profile()
    if profile:
        return profile["ca_file"]
    try:
        text = UNIT.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    section, directory = None, None
    for line in map(str.strip, text.splitlines()):
        if line.startswith("["):
            section = line
        elif section == "[Container]" and line.startswith(WORKDIR):
            directory = line.removeprefix(WORKDIR)
    release = Path(directory) if directory else None
    if release is None or not release.is_absolute() or release.parent.name != "releases":
        return None
    trust = release.parent.parent / AUTHORITY
    return str(trust) if trust.is_file() else None


def copy_hint(url: str) -> str:
    return (f"copy {AUTHORITY} from the server's gateway root (e.g. {EXAMPLE_AUTHORITY}; thermite install "
            f"prints its path) and pass it once: thermite tui --url {url} --ca-file FILE")


def trust(url: str, ca_file: Path | None) -> tuple[str | None, str]:
    """The CA file to trust for url, and where it came from: --ca-file, this
    computer's installation (for its own address), the CA saved for url by
    thermite access login or an earlier --ca-file, this computer's
    installation, NODE_EXTRA_CA_CERTS; else (None, the system's)."""
    if not url.startswith("https:"):
        return None, "plain http"
    if ca_file is not None:
        try:
            chosen = str(Path(ca_file).expanduser().resolve(strict=True))
        except OSError:
            raise Problem(f"--ca-file {ca_file}: no such file", copy_hint(url)) from None
        source = "--ca-file"
    else:
        from oh_access import AccessError, client

        profile = installed_profile()
        if profile and profile["url"] == url:
            return _checked(url, profile["ca_file"], "this computer's installation")
        try:
            saved = client.saved_ca(client.credential_path(url))
        except AccessError:
            raise Problem(f"the CA file saved for {url} is missing or unreadable", copy_hint(url)) from None
        if saved:
            chosen, source = saved, "saved for " + url
        elif local := installed_authority():
            chosen, source = local, "this computer's installation"
        elif os.environ.get("NODE_EXTRA_CA_CERTS"):
            chosen, source = os.environ["NODE_EXTRA_CA_CERTS"], "NODE_EXTRA_CA_CERTS"
        else:
            return None, "the system's"
    return _checked(url, chosen, source)


def _checked(url: str, chosen: str, source: str) -> tuple[str, str]:
    try:
        ssl.create_default_context().load_verify_locations(cafile=chosen)
    except (OSError, ssl.SSLError):
        raise Problem(f"{chosen} ({source}) is not a readable PEM certificate file", copy_hint(url)) from None
    return chosen, source


def _untrusted(url: str, ca: str | None, source: str, error: ssl.SSLCertVerificationError) -> Problem:
    host = urlsplit(url).hostname
    if error.verify_code == MISNAMED:
        return Problem(f"{url}'s certificate does not name {host}",
                       "use --url with a name or address the gateway was installed for "
                       "(thermite install prints its HTTPS address)")
    if error.verify_code == EXPIRED:
        return Problem(f"{url}'s certificate has expired", "run thermite upgrade on the server: it renews it")
    if ca is None:
        return Problem(f"{url} presents a certificate this computer does not trust: Thermite gateways use "
                       "a private certificate authority", copy_hint(url))
    return Problem(f"{url} presents a certificate the authority in {ca} ({source}) did not sign",
                   "that is another server's authority, or an older one: " + copy_hint(url))


def fetch(url: str, ca: str | None, source: str) -> bytes:
    """The gateway's house model, as a Guest, over verified TLS; raises Problem."""
    context = ssl.create_default_context()
    if ca:
        context.load_verify_locations(cafile=ca)
    from oh_access.client import NoRedirect

    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
    oh_trace.trace(f"trust {ca or 'the system certificates'} ({source})")
    oh_trace.http("GET", url + MODEL_PATH)
    host = urlsplit(url).hostname
    try:
        with opener.open(Request(url + MODEL_PATH), timeout=TIMEOUT) as response:
            return response.read(remote.MODEL_LIMIT + 1)
    except HTTPError as exc:
        exc.close()
        raise Problem(f"{url} answered HTTP {exc.code} for the house's remote model",
                      "is it a Thermite gateway, installed and generated? (thermite status on the server)") from None
    except (URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise _untrusted(url, ca, source, reason) from None
        if isinstance(reason, socket.gaierror):
            if host == HOST:
                raise Problem(f"cannot find a computer named {HOST} from here",
                              f"most homes name their Thermite server {HOST}; if yours has another name, or "
                              "this network does not resolve it, pass its name or address with --url, "
                              "e.g. thermite tui --url 192.0.2.50") from None
            raise Problem(f"cannot find {host}", "check the name, or pass the server's address with --url") from None
        if isinstance(reason, ssl.SSLError):
            port = urlsplit(url).port or 443
            if host and plain_http(host, port):
                shown = f"[{host}]" if ":" in host else host
                raise PlainHTTP(
                    f"{url} is not HTTPS: {shown}:{port} answers plain HTTP",
                    f"that is not the gateway's HTTPS port. Pass the HTTPS port (thermite tui --url {shown}:PORT), "
                    f"or use http://{shown}:{port} for Guest access on the plain-HTTP Guest port "
                    "(thermite status on the server shows both)",
                ) from None
            raise Problem(f"cannot make a secure connection to {url}",
                          f"is it a Thermite gateway's HTTPS port? ({oh_ports.ACCESS_PORT} unless the site's "
                          "instance/host.yaml sets gateway.port)") from None
        if isinstance(reason, ConnectionRefusedError):
            raise Problem(f"nothing answers at {url}",
                          "check that the server is up (thermite status on it), or pass another --url") from None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise Problem(f"no answer from {url} within {TIMEOUT} seconds",
                          "check the address and the network, or pass another --url") from None
        raise Problem(f"cannot reach {url}: {getattr(reason, 'strerror', None) or reason}",
                      "check the address and the network, or pass another --url") from None


def parse_guest_config(content: bytes) -> dict[str, str | None] | None:
    """Parse /static/remote/access-config.js from a plain-HTTP Guest listener.

    Returns {"secure": <canonical https origin or None>} only when the payload
    explicitly declares version 1, mode "guest"; otherwise None.
    """
    try:
        text = content.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not (text.startswith(ACCESS_CONFIG_PREFIX) and text.endswith(ACCESS_CONFIG_SUFFIX)):
        return None
    try:
        data = json.loads(text[len(ACCESS_CONFIG_PREFIX):-len(ACCESS_CONFIG_SUFFIX)])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("version") != 1 or data.get("mode") != "guest":
        return None
    secure: str | None = None
    raw_secure = data.get("secure")
    if isinstance(raw_secure, str) and raw_secure:
        from oh_access import AccessError, client

        try:
            secure = client.origin(raw_secure)
        except AccessError:
            secure = None
    return {"secure": secure}


def _http_error_code(exc: HTTPError) -> str | None:
    try:
        raw = exc.read(4096)
        data = json.loads(raw.decode("utf-8"))
        return data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), str) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def fetch_guest_config(url: str, *, probe: bool = False) -> dict[str, str | None] | None:
    """Ask a plain-HTTP origin whether it is a Thermite Guest listener.

    Returns {"secure": ...} when /static/remote/access-config.js reports mode
    "guest", None when the server answers something else (or when probe=True
    and the network probe fails), and raises Problem on unreachable origins or
    a Guest listener's invalid_host refusal.
    """
    from oh_access.client import NoRedirect

    opener = build_opener(ProxyHandler({}), NoRedirect())
    oh_trace.http("GET", url + ACCESS_CONFIG_PATH)
    host = urlsplit(url).hostname or ""
    try:
        with opener.open(Request(url + ACCESS_CONFIG_PATH), timeout=TIMEOUT) as response:
            raw = response.read(ACCESS_CONFIG_LIMIT + 1)
            if len(raw) > ACCESS_CONFIG_LIMIT:
                return None
            return parse_guest_config(raw)
    except HTTPError as exc:
        code = _http_error_code(exc) if exc.code == 400 else None
        exc.close()
        if code == "invalid_host":
            raise Problem(
                f"{url} refused host name {host} on the plain-HTTP Guest port",
                "use an address or name listed under guest_http.listen / guest_http.names "
                "(thermite status on the server shows them)",
            ) from None
        return None
    except (URLError, OSError) as exc:
        if probe:
            return None
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, socket.gaierror):
            raise Problem(f"cannot find {host}", "check the name, or pass the server's address with --url") from None
        if isinstance(reason, ConnectionRefusedError):
            raise Problem(f"nothing answers at {url}",
                          "check that the server is up (thermite status on it), or pass another --url") from None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise Problem(f"no answer from {url} within {TIMEOUT} seconds",
                          "check the address and the network, or pass another --url") from None
        raise Problem(f"cannot reach {url}: {getattr(reason, 'strerror', None) or reason}",
                      "check the address and the network, or pass another --url") from None


def _guest_http_origin(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port or 443
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}" + (f":{port}" if port != 80 else "")


def plain_http(host: str, port: int) -> bool:
    """Whether host:port answers plain HTTP, as a Guest port does, where a TLS
    handshake failed: asked for a page's headers, its answer starts HTTP/."""
    shown = f"[{host}]" if ":" in host else host
    oh_trace.http("HEAD", f"http://{shown}:{port}/")
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT) as connection:
            connection.sendall(f"HEAD / HTTP/1.1\r\nHost: {shown}:{port}\r\nConnection: close\r\n\r\n"
                               .encode("ascii"))
            start = b""
            while len(start) < 5 and (chunk := connection.recv(5 - len(start))):
                start += chunk
            return start == b"HTTP/"
    except (OSError, UnicodeError):
        return False


def remember(url: str, ca: str) -> None:
    """Save ca for url where thermite access login --ca-file saves it."""
    from oh_access import AccessError, client
    from oh_access.files import json_private

    try:
        path = client.credential_path(url)
        if client.saved_ca(path) != ca:
            json_private(client.ca_path(path), {"version": 1, "ca_file": ca})
            print(f"thermite tui: trusting {ca} for {url} from now on", file=sys.stderr)
    except (AccessError, OSError):
        print(f"thermite tui: could not remember {ca} for {url}; pass --ca-file again next time", file=sys.stderr)


#: --url's help in thermite tui, thermite handheld serve and thermite access.
URL_HELP = (f"the gateway: https://HOST:PORT, HOST:PORT or HOST (default: {oh_cli.URL_VARIABLE} when it names "
            f"a server, else a selected site's installed gateway, else {DEFAULT_URL}, on that site's "
            "gateway.port where it sets one)")


def parser() -> argparse.ArgumentParser:
    parser = oh_cli.command("tui", DESCRIPTION, EXAMPLES, TRUST + "\n" + remote.NOTES + "\n" + EXIT)
    parser.add_argument("--url", metavar="URL", help=URL_HELP)
    parser.add_argument("--ca-file", type=Path, metavar="FILE",
                        help=f"trust this copy of the server's {AUTHORITY}; remembered for that address")
    remote.add_view(parser, "thermite")
    oh_cli.add_state_file(parser, "where the last room, volume mode, theme mode, motion and log visibility are "
                                  "kept (default: ~/.local/state/thermite/tui-remote/state.json, under "
                                  "$XDG_STATE_HOME)")
    return parser


def main(argv: list[str] | None = None) -> int:
    options = parser()
    arguments = options.parse_args(argv)
    if oh_cli.switches.quiet:
        options.error("--quiet would hide the remote itself")
    raw_value, raw_source = chosen(arguments.url)
    bare = bool(raw_value and "://" not in raw_value.strip()
                and not (raw_source or "").startswith(f"{oh_cli.URL_VARIABLE}=ssh://"))
    try:
        url = gateway(raw_value, raw_source, allow_guest_http=True)
    except ValueError as exc:
        options.error(str(exc))
    import oh_brand as brand

    chosen_theme = remote.colors("tui", lambda: brand.load(arguments.theme))
    if chosen_theme is None:
        return 2
    guest_mode: dict[str, str | None] | None = None
    try:
        if url.startswith("http:"):
            if arguments.ca_file is not None:
                raise Problem("--ca-file applies to HTTPS gateways, not plain http")
            host = urlsplit(url).hostname or ""
            guest_mode = fetch_guest_config(url)
            if guest_mode is None and host not in LOOPBACK:
                shown = f"[{host}]" if ":" in host else host
                raise Problem(
                    f"{url} is not a Thermite plain-HTTP Guest port",
                    f"plain http off this computer is only for a site's Guest port (guest_http); "
                    f"for an HTTPS gateway, use https://{shown}:PORT",
                )
            ca, source = None, "plain http"
            content = fetch(url, None, source)
        else:
            ca, source = trust(url, arguments.ca_file)
            try:
                content = fetch(url, ca, source)
            except PlainHTTP:
                if not bare or arguments.ca_file is not None:
                    raise
                http_url = _guest_http_origin(url)
                guest_mode = fetch_guest_config(http_url, probe=True)
                if guest_mode is None:
                    raise
                url = http_url
                ca, source = None, "plain http"
                content = fetch(url, None, source)
        if guest_mode is not None and arguments.pair:
            secure_hint = f" ({guest_mode['secure']})" if guest_mode.get("secure") else ""
            raise Problem("pairing is not available on the plain-HTTP Guest port",
                          f"use the gateway's HTTPS port{secure_hint}")
        try:
            model = remote.cached_model(content, cache() / "models")
        except (ValueError, OSError):
            raise Problem(f"{url} serves a house model this thermite cannot read",
                          "update thermite here or on the server, so both run the same release") from None
    except Problem as problem:
        for line in problem.lines:
            print(f"thermite tui: {line}", file=sys.stderr)
        return 2
    if arguments.ca_file is not None and ca:
        remember(url, ca)
    where = build()
    state = arguments.state_file or state_file()

    def prepare(node: str) -> tuple[list[str], dict]:
        from oh_access import client

        environment = {**os.environ, remote.LOOK: remote.look(chosen_theme), "THERMITE_REMOTE_HOUSE_FILE": str(model)}
        backend = ["--url", url]
        if guest_mode is not None:
            backend.append("--guest")
            if guest_mode.get("secure"):
                backend.extend(["--secure", str(guest_mode["secure"])])
            credential = None
            node_ca = None
        else:
            credential = client.credential_path(url) if url.startswith("https:") else None
            node_ca = ca
        return (remote.main_js(node, where, state, backend, arguments),
                remote.gateway_environment(environment, credential, node_ca))

    return remote.launch("tui", prepare, where)
