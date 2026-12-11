"""Owner-invoked, finite installation of the two monitoring credentials and
of each network share's SMB login.

This standalone stdlib helper is invoked by an explicit approved administrative
command. It never discovers credentials or rotates an existing Grafana password.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

if __name__ == "__main__":
    # Release validation accepts installer-produced bytecode as inert.
    # Never execute or write adjacent .pyc files when run directly as root,
    # and keep this directory off sys.path so stdlib's secrets module wins.
    sys.dont_write_bytecode = True
    _here = Path(__file__).resolve().parent
    sys.pycache_prefix = str(_here / (".uncached-" + os.urandom(16).hex()))
    sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != _here]

import argparse
from contextlib import ExitStack
import fcntl
import json
import re
import stat
import time

NAMES = ("openhab-token", "grafana-admin-password")
MAXIMUM = 65536
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
#: Where each network share's SMB login goes, root's alone: oh_shares.CREDENTIALS,
#: named share-<name>.credentials after the share (oh_shares.NAME).
SHARES = Path("/etc/thermite")
SHARE = re.compile(r"[a-z][a-z0-9_]{0,31}")
#: What a login may say, in mount.cifs's credentials format.
LOGIN = ("username", "password", "domain")
#: Finite climate secret filenames and subdirectory contract names.
CLIMATE_TOP_FILES = frozenset({"tekmar_486.json", "oauth.json"})
CLIMATE_SUBDIRS = frozenset({"tekmar_buildings", "devices"})
CLIMATE_ITEM_FILE = re.compile(r"^[a-z][a-z0-9_]{0,63}\.json$")
KEEP_EXISTING_UUID = "__KEEP_EXISTING__"
#: Finite appliances secret filenames and subdirectory contract names.
APPLIANCES_TOP_FILES = frozenset({"liebherr.json"})
APPLIANCES_SUBDIRS = frozenset({"devices"})
#: Finite power secret subdirectory contract names.
POWER_SUBDIRS = frozenset({"devices"})


class SecretError(ValueError):
    pass


def _path(value):
    path = Path(value).expanduser()
    if ".." in path.parts:
        raise SecretError("credential paths must not contain parent traversal")
    return Path(os.path.abspath(path))


def _keep(stack, fd):
    stack.callback(os.close, fd)
    return fd


def _directory(path, stack):
    fd = _keep(stack, os.open("/", DIRECTORY))
    for part in path.parts[1:]:
        fd = _keep(stack, os.open(part, DIRECTORY, dir_fd=fd))
    return fd


def _child(parent, name, stack, *, create=False):
    try:
        return _keep(stack, os.open(name, DIRECTORY, dir_fd=parent))
    except FileNotFoundError:
        if not create:
            return None
    os.mkdir(name, mode=0o700, dir_fd=parent)
    return _keep(stack, os.open(name, DIRECTORY, dir_fd=parent))


def _regular(fd, *, source_uid=None):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAXIMUM:
        raise SecretError("credentials must be bounded nonempty regular files without hard links")
    if source_uid is not None and (info.st_uid != source_uid or stat.S_IMODE(info.st_mode) != 0o600):
        raise SecretError("the operator credential copy must be owned by the invoking administrator and mode 0600")
    return info


def _read(fd):
    with os.fdopen(fd, "rb", closefd=False) as stream:
        content = stream.read(MAXIMUM + 1)
    if not 0 < len(content) <= MAXIMUM:
        raise SecretError("credential size changed while reading")
    return content


def _unchanged(parent, name, info):
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
        raise SecretError("credential custody changed during installation")


def _owner_copy(parent, name, content, uid, gid):
    temporary = "." + name + "." + os.urandom(12).hex()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        # Publish without ever replacing another operator copy.
        os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=parent)
    os.fsync(parent)


def install(runtime, *, name, source=None, uid, gid, preserve_existing=False, generate_if_missing=False):
    """Install exact bytes, or preserve an existing password without opening source."""
    if name not in NAMES or type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a supported credential and non-root service uid/gid")
    if preserve_existing and name != "grafana-admin-password":
        raise SecretError("only the generated Grafana password may preserve an existing credential")
    if generate_if_missing and not preserve_existing:
        raise SecretError("generation requires preserving the existing Grafana password")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to install another service identity's credential")
    with ExitStack() as stack:
        root_fd = _directory(root, stack)
        monitoring = _child(root_fd, "monitoring", stack)
        private = _child(monitoring, "secrets", stack) if monitoring is not None else None
        existing, info = None, None
        if private is not None:
            try:
                existing = _keep(stack, os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=private))
            except FileNotFoundError:
                pass
            if existing is not None:
                info = _regular(existing)

        content = None
        preserved = existing is not None and preserve_existing
        changed = existing is None
        if not preserved:
            try:
                source_uid = int(os.environ.get("SUDO_UID", str(os.getuid())))
            except ValueError:
                raise SecretError("invalid invoking administrator identity") from None
            if source_uid < 0:
                raise SecretError("invalid invoking administrator identity")
            if source is None:
                raise SecretError("an operator-owned credential source is required for a missing or synchronized credential")
            source_path = _path(source)
            parent = _directory(source_path.parent, stack)
            try:
                source_fd = _keep(stack, os.open(source_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent))
            except FileNotFoundError:
                if not generate_if_missing:
                    raise
                info_parent = os.fstat(parent)
                if info_parent.st_uid != source_uid or info_parent.st_mode & 0o022:
                    raise SecretError("new credential copies require a non-writable administrator-owned parent") from None
                try:
                    source_gid = int(os.environ.get("SUDO_GID", str(os.getgid())))
                except ValueError:
                    raise SecretError("invalid invoking administrator group") from None
                if source_gid < 0:
                    raise SecretError("invalid invoking administrator group") from None
                content = os.urandom(24).hex().encode()
                _owner_copy(parent, source_path.name, content, source_uid, source_gid)
            else:
                _regular(source_fd, source_uid=source_uid)
                content = _read(source_fd)
            changed = existing is None or _read(existing) != content

        # Every root, ancestor, existing target and required source has now been
        # validated. Only these finite private parents may be created/repaired.
        if monitoring is None:
            monitoring = _child(root_fd, "monitoring", stack, create=True)
        if private is None:
            private = _child(monitoring, "secrets", stack, create=True)
        for fd, mode in ((monitoring, 0o750), (private, 0o700)):
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)
        if existing is not None:
            _unchanged(private, name, info)
        if not changed:
            os.fchown(existing, uid, gid)
            os.fchmod(existing, 0o600)
        else:
            temporary = "." + name + "." + os.urandom(12).hex()
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=private)
            try:
                with os.fdopen(fd, "wb") as stream:
                    os.fchown(stream.fileno(), uid, gid)
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, name, src_dir_fd=private, dst_dir_fd=private)
                os.fsync(private)
            finally:
                try:
                    os.unlink(temporary, dir_fd=private)
                except FileNotFoundError:
                    pass
        return {"installed": True, "name": name, "changed": changed, "preserved": preserved}


def share_login(content):
    """A mount.cifs login: username= and password= lines and an optional
    domain=, each once; blank lines and # comments aside, nothing else.
    The error never quotes the file."""
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        raise SecretError("a share login must be UTF-8 text") from None
    found = {}
    for line in text.split("\n"):
        if not line.strip() or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if (not separator or key not in LOGIN or key in found or not value
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise SecretError("a share login holds one username= and one password= line, and may hold a domain= line")
        found[key] = value
    if not {"username", "password"} <= found.keys():
        raise SecretError("a share login holds one username= and one password= line, and may hold a domain= line")
    return found


def install_share(name, *, source, directory=SHARES, uid=0, gid=0):
    """Install the invoking administrator's private copy of a share's login
    as directory/share-<name>.credentials, the owner's (root's) alone. The
    file starts with a random salt, which mount.cifs skips: the installed
    manifest records its digest, which must check no guessed password. While
    the login stays the same the file and its salt stay; its time is renewed,
    so that it is newer than the copy it was installed from."""
    if not isinstance(name, str) or not SHARE.fullmatch(name):
        raise SecretError("choose a share by its name")
    if type(uid) is not int or type(gid) is not int or uid < 0 or gid < 0:
        raise SecretError("choose the credential's owner")
    if os.geteuid() != 0 and (uid, gid) != (os.geteuid(), os.getegid()):
        raise SecretError("an administrative command is required to install a root-owned credential")
    try:
        source_uid = int(os.environ.get("SUDO_UID", str(os.getuid())))
    except ValueError:
        raise SecretError("invalid invoking administrator identity") from None
    if source_uid < 0:
        raise SecretError("invalid invoking administrator identity")
    target = f"share-{name}.credentials"
    with ExitStack() as stack:
        source_path = _path(source)
        parent = _directory(source_path.parent, stack)
        source_fd = _keep(stack, os.open(source_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent))
        _regular(source_fd, source_uid=source_uid)
        login = share_login(_read(source_fd))
        root = _path(directory)
        if root == Path("/"):
            raise SecretError("the filesystem root cannot hold share credentials")
        top = _directory(root.parent, stack)
        try:
            private = _keep(stack, os.open(root.name, DIRECTORY, dir_fd=top))
        except FileNotFoundError:
            os.mkdir(root.name, mode=0o755, dir_fd=top)
            private = _keep(stack, os.open(root.name, DIRECTORY, dir_fd=top))
        info = os.fstat(private)
        if info.st_uid != uid or info.st_mode & 0o022:
            raise SecretError("the share credentials directory must be the owner's and writable by no one else")
        existing, same = None, False
        try:
            existing = _keep(stack, os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=private))
        except FileNotFoundError:
            pass
        if existing is not None:
            found = _regular(existing)
            if found.st_uid != uid:
                raise SecretError("an installed share credential belongs to someone else")
            try:
                same = share_login(_read(existing)) == login
            except SecretError:
                same = False
        if same:
            os.fchown(existing, uid, gid)
            os.fchmod(existing, 0o600)
            os.utime(existing)
            return {"installed": True, "share": name, "changed": False}
        lines = [f"# thermite share {name} {os.urandom(16).hex()}", *(f"{key}={login[key]}" for key in LOGIN if key in login)]
        content = ("\n".join(lines) + "\n").encode("utf-8")
        temporary = "." + target + "." + os.urandom(12).hex()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=private)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchown(stream.fileno(), uid, gid)
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target, src_dir_fd=private, dst_dir_fd=private)
            os.fsync(private)
        finally:
            try:
                os.unlink(temporary, dir_fd=private)
            except FileNotFoundError:
                pass
        return {"installed": True, "share": name, "changed": True}


def _validate_runtime_token(url, content):
    """Verify a service credential with one bounded, read-only loopback request."""
    # Both modules are stdlib-only and ship together in every pinned release;
    # the administrative helper also runs directly, without package imports.
    if __package__:
        from . import native_auth
    else:
        # Release validation accepts installer-produced bytecode as inert.
        # Match the application's launcher: never execute adjacent .pyc files
        # when this finite helper runs with administrative privileges, and load
        # the sibling directly so -I works without shadowing stdlib secrets.
        import importlib.util
        sys.dont_write_bytecode = True
        here = Path(__file__).resolve().parent
        sys.pycache_prefix = str(here / (".uncached-" + os.urandom(16).hex()))
        spec = importlib.util.spec_from_file_location("native_auth", here / "native_auth.py")
        if spec is None or spec.loader is None:
            raise SecretError("installed runtime credential could not be verified")
        native_auth = importlib.util.module_from_spec(spec)
        sys.modules["native_auth"] = native_auth
        spec.loader.exec_module(native_auth)
    try:
        origin = native_auth._origin(url)
        token = content.decode("ascii").strip()
        if not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ValueError("invalid token")
        client = native_auth._Client(origin, time.monotonic() + 10, time.monotonic)
        native_auth._metadata(client, token)
    except (OSError, ValueError, RecursionError, native_auth.NativeAuthError):
        raise SecretError("installed runtime credential could not be verified") from None


def recover_runtime_token(runtime, *, destination, uid, gid, url):
    """Restore only a missing operator token from the installed service copy.

    No account or service secret is changed. Existing local credentials and
    managed journals require explicit recovery and are never replaced here.
    """
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root, destination = _path(runtime), _path(destination)
    if root == Path("/") or destination.name != "api-token":
        raise SecretError("choose the installed runtime state and operator api-token path")
    try:
        owner = int(os.environ.get("SUDO_UID", str(os.getuid())))
        group = int(os.environ.get("SUDO_GID", str(os.getgid())))
    except ValueError:
        raise SecretError("invalid invoking operator identity") from None
    if owner < 0 or group < 0 or os.geteuid() != 0 and (owner, group) != (os.getuid(), os.getgid()):
        raise SecretError("invalid invoking operator identity")
    with ExitStack() as stack:
        root_fd = _directory(root, stack)
        monitoring = _child(root_fd, "monitoring", stack)
        private = _child(monitoring, "secrets", stack) if monitoring is not None else None
        if private is None:
            raise SecretError("the installation has no saved runtime credential")
        directory = os.fstat(private)
        if (directory.st_uid, directory.st_gid, stat.S_IMODE(directory.st_mode)) != (uid, gid, 0o700):
            raise SecretError("installed credential directory has unsafe custody")
        credential = _keep(stack, os.open("openhab-token", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=private))
        info = _regular(credential, source_uid=uid)
        if info.st_gid != gid:
            raise SecretError("installed credential has the wrong group")
        content = _read(credential)
        parent = _directory(destination.parent, stack)
        directory = os.fstat(parent)
        if directory.st_uid != owner or stat.S_IMODE(directory.st_mode) != 0o700:
            raise SecretError("operator credential directory must be private and owned")
        lock = _keep(stack, os.open(".runtime-access.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                                   0o600, dir_fd=parent))
        lock_info = os.fstat(lock)
        if (not stat.S_ISREG(lock_info.st_mode) or lock_info.st_nlink != 1
                or stat.S_IMODE(lock_info.st_mode) != 0o600 or lock_info.st_uid not in {owner, os.geteuid()}):
            raise SecretError("runtime access lock has unsafe custody")
        os.fchown(lock, owner, group)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name in (destination.name, "runtime-credentials.json"):
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise SecretError("existing operator credentials require explicit recovery")
        _validate_runtime_token(url, content)
        _unchanged(private, "openhab-token", info)
        _owner_copy(parent, destination.name, content, owner, group)
    return {"recovered": True, "name": "openhab-token"}


def _write_atomic(parent_fd, name, content, uid, gid):
    temporary = "." + name + "." + os.urandom(12).hex()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass


def _read_existing_json(parent_fd, name, stack):
    try:
        fd = _keep(stack, os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd))
    except FileNotFoundError:
        return None, None
    _regular(fd)
    raw = _read(fd)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return raw, None
    return raw, parsed if isinstance(parsed, dict) else None


def climate_status(runtime, *, uid, gid):
    """Return non-secret climate commissioning metadata from <runtime>/climate/secrets.

    Never returns credentials, tokens, cookies, or building UUIDs.
    """
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to inspect service climate secrets")
    with ExitStack() as stack:
        root_fd = _directory(root, stack)
        climate_fd = _child(root_fd, "climate", stack)
        secrets_fd = _child(climate_fd, "secrets", stack) if climate_fd is not None else None
        if secrets_fd is None:
            return {"has_tekmar_auth": False, "buildings": {}, "nuheat_devices": []}
        _, auth_data = _read_existing_json(secrets_fd, "tekmar_486.json", stack)
        has_auth = bool(
            isinstance(auth_data, dict)
            and (auth_data.get("email") or auth_data.get("access_token") or auth_data.get("sso_cookies"))
        )
        buildings: dict[str, dict] = {}
        bdir = _child(secrets_fd, "tekmar_buildings", stack)
        if bdir is not None:
            for entry in sorted(os.listdir(bdir)):
                if not CLIMATE_ITEM_FILE.fullmatch(entry):
                    continue
                _, parsed = _read_existing_json(bdir, entry, stack)
                if not isinstance(parsed, dict):
                    continue
                b_id = entry[:-5]
                uuid_val = parsed.get("building_uuid")
                zones_out = []
                for z in parsed.get("zones") or ():
                    if not isinstance(z, dict) or not isinstance(z.get("device_id"), str):
                        continue
                    zones_out.append({
                        "device_id": z["device_id"],
                        "addr": z.get("addr"),
                        "writes_enabled": bool(z.get("writes_enabled")),
                        "hard_min": z.get("hard_min"),
                        "hard_max": z.get("hard_max"),
                        "hard_floor_min": z.get("hard_floor_min"),
                        "hard_floor_max": z.get("hard_floor_max"),
                        "writable_modes": list(z.get("writable_modes") or ()),
                    })
                buildings[b_id] = {
                    "has_uuid": isinstance(uuid_val, str) and bool(uuid_val.strip()),
                    "writes_enabled": bool(parsed.get("writes_enabled")),
                    "writable_scenes": list(parsed.get("writable_scenes") or ()),
                    "zones": zones_out,
                }
        nuheat_devices: list[str] = []
        ddir = _child(secrets_fd, "devices", stack)
        if ddir is not None:
            for entry in sorted(os.listdir(ddir)):
                if CLIMATE_ITEM_FILE.fullmatch(entry):
                    nuheat_devices.append(entry[:-5])
        return {"has_tekmar_auth": has_auth, "buildings": buildings, "nuheat_devices": nuheat_devices}


def install_climate(runtime, *, source, uid, gid):
    """Install finite operator-staged climate JSON secrets into <runtime>/climate/secrets
    owned by uid:gid (0700 dirs, 0600 files). Preserves existing building_uuid when a
    staged building contract uses KEEP_EXISTING_UUID or omits building_uuid.
    """
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to install service climate secrets")
    try:
        source_uid = int(os.environ.get("SUDO_UID", str(os.getuid())))
    except ValueError:
        raise SecretError("invalid invoking administrator identity") from None
    if source_uid < 0:
        raise SecretError("invalid invoking administrator identity")

    source_root = _path(source)
    with ExitStack() as stack:
        src_fd = _directory(source_root, stack)
        src_info = os.fstat(src_fd)
        if src_info.st_uid != source_uid or stat.S_IMODE(src_info.st_mode) != 0o700:
            raise SecretError("climate staging directory must be mode 0700 and owned by the invoking administrator")

        staged: list[tuple[str | None, str, dict]] = []
        for entry in sorted(os.listdir(src_fd)):
            if entry in CLIMATE_TOP_FILES:
                file_fd = _keep(stack, os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_fd))
                _regular(file_fd, source_uid=source_uid)
                raw = _read(file_fd)
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeError, ValueError):
                    raise SecretError(f"{entry} must be valid JSON") from None
                if not isinstance(parsed, dict):
                    raise SecretError(f"{entry} must be a JSON object")
                staged.append((None, entry, parsed))
            elif entry in CLIMATE_SUBDIRS:
                sub_fd = _keep(stack, os.open(entry, DIRECTORY, dir_fd=src_fd))
                sub_info = os.fstat(sub_fd)
                if sub_info.st_uid != source_uid or sub_info.st_mode & 0o077:
                    raise SecretError(f"staged {entry}/ must be private and owned by the invoking administrator")
                for child_name in sorted(os.listdir(sub_fd)):
                    if not CLIMATE_ITEM_FILE.fullmatch(child_name):
                        raise SecretError(f"unsupported climate secret file: {entry}/{child_name}")
                    file_fd = _keep(stack, os.open(child_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sub_fd))
                    _regular(file_fd, source_uid=source_uid)
                    raw = _read(file_fd)
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except (UnicodeError, ValueError):
                        raise SecretError(f"{entry}/{child_name} must be valid JSON") from None
                    if not isinstance(parsed, dict):
                        raise SecretError(f"{entry}/{child_name} must be a JSON object")
                    staged.append((entry, child_name, parsed))
            else:
                raise SecretError(f"unsupported climate staging entry: {entry}")

        if not staged:
            raise SecretError("climate staging directory contains no secret files")

        root_fd = _directory(root, stack)
        climate_fd = _child(root_fd, "climate", stack, create=True)
        secrets_fd = _child(climate_fd, "secrets", stack, create=True)
        for fd, mode in ((climate_fd, 0o750), (secrets_fd, 0o700)):
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)

        installed_files: list[str] = []
        changed_files: list[str] = []
        for subdir, filename, payload in staged:
            if subdir is None:
                dest_fd = secrets_fd
                rel = filename
            else:
                dest_fd = _child(secrets_fd, subdir, stack, create=True)
                os.fchown(dest_fd, uid, gid)
                os.fchmod(dest_fd, 0o700)
                rel = f"{subdir}/{filename}"

            existing_raw, existing_parsed = _read_existing_json(dest_fd, filename, stack)
            final_payload = dict(payload)
            if subdir == "tekmar_buildings":
                cur_uuid = final_payload.get("building_uuid")
                if not isinstance(cur_uuid, str) or not cur_uuid.strip() or cur_uuid == KEEP_EXISTING_UUID:
                    kept = existing_parsed.get("building_uuid") if isinstance(existing_parsed, dict) else None
                    if not isinstance(kept, str) or not kept.strip():
                        raise SecretError(f"{rel} has no building_uuid and none is installed to preserve")
                    final_payload["building_uuid"] = kept
            elif subdir is None and filename == "tekmar_486.json" and isinstance(existing_parsed, dict):
                # Preserve live token/cookies only when credentials did not change and staged omits them.
                same_email = final_payload.get("email") == existing_parsed.get("email")
                same_pass = final_payload.get("password") == existing_parsed.get("password")
                if same_email and same_pass:
                    for key in ("access_token", "expires_at", "sso_cookies", "gateway_cookies"):
                        if key not in final_payload and key in existing_parsed:
                            final_payload[key] = existing_parsed[key]

            encoded = (json.dumps(final_payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
            changed = existing_raw != encoded
            if not changed:
                fd_keep = _keep(stack, os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dest_fd))
                os.fchown(fd_keep, uid, gid)
                os.fchmod(fd_keep, 0o600)
            else:
                _write_atomic(dest_fd, filename, encoded, uid, gid)
                changed_files.append(rel)
            installed_files.append(rel)

        return {"installed": True, "files": installed_files, "changed": changed_files}


def appliances_status(runtime, *, uid, gid):
    """Report non-secret commissioned appliance metadata from <runtime>/appliances/secrets.
    Never returns API keys or cloud device secrets.
    """
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to inspect service appliance secrets")
    with ExitStack() as stack:
        root_fd = _directory(root, stack)
        appl_fd = _child(root_fd, "appliances", stack)
        secrets_fd = _child(appl_fd, "secrets", stack) if appl_fd is not None else None
        if secrets_fd is None:
            return {"has_liebherr_auth": False, "devices": {}}
        _, auth_data = _read_existing_json(secrets_fd, "liebherr.json", stack)
        has_auth = bool(isinstance(auth_data, dict) and isinstance(auth_data.get("api_key"), str) and auth_data["api_key"].strip())
        devices: dict[str, dict] = {}
        ddir = _child(secrets_fd, "devices", stack)
        if ddir is not None:
            for entry in sorted(os.listdir(ddir)):
                if not CLIMATE_ITEM_FILE.fullmatch(entry):
                    continue
                _, parsed = _read_existing_json(ddir, entry, stack)
                if not isinstance(parsed, dict):
                    continue
                d_id = entry[:-5]
                cid = parsed.get("cloud_device_id") or parsed.get("liebherr_device_id")
                devices[d_id] = {
                    "has_cloud_device_id": isinstance(cid, str) and bool(cid.strip()),
                    "writes_enabled": bool(parsed.get("writes_enabled")),
                    "scale": parsed.get("scale") or "F",
                }
        return {"has_liebherr_auth": has_auth, "devices": devices}


def install_appliances(runtime, *, source, uid, gid):
    """Install finite operator-staged appliance JSON secrets into <runtime>/appliances/secrets
    owned by uid:gid (0700 dirs, 0600 files)."""
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to install service appliance secrets")
    try:
        source_uid = int(os.environ.get("SUDO_UID", str(os.getuid())))
    except ValueError:
        raise SecretError("invalid invoking administrator identity") from None
    if source_uid < 0:
        raise SecretError("invalid invoking administrator identity")

    source_root = _path(source)
    with ExitStack() as stack:
        src_fd = _directory(source_root, stack)
        src_info = os.fstat(src_fd)
        if src_info.st_uid != source_uid or stat.S_IMODE(src_info.st_mode) != 0o700:
            raise SecretError("appliances staging directory must be mode 0700 and owned by the invoking administrator")

        staged: list[tuple[str | None, str, dict]] = []
        for entry in sorted(os.listdir(src_fd)):
            if entry in APPLIANCES_TOP_FILES:
                file_fd = _keep(stack, os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_fd))
                _regular(file_fd, source_uid=source_uid)
                raw = _read(file_fd)
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeError, ValueError):
                    raise SecretError(f"{entry} must be valid JSON") from None
                if not isinstance(parsed, dict):
                    raise SecretError(f"{entry} must be a JSON object")
                staged.append((None, entry, parsed))
            elif entry in APPLIANCES_SUBDIRS:
                sub_fd = _keep(stack, os.open(entry, DIRECTORY, dir_fd=src_fd))
                sub_info = os.fstat(sub_fd)
                if sub_info.st_uid != source_uid or sub_info.st_mode & 0o077:
                    raise SecretError(f"staged {entry}/ must be private and owned by the invoking administrator")
                for child_name in sorted(os.listdir(sub_fd)):
                    if not CLIMATE_ITEM_FILE.fullmatch(child_name):
                        raise SecretError(f"unsupported appliances secret file: {entry}/{child_name}")
                    file_fd = _keep(stack, os.open(child_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sub_fd))
                    _regular(file_fd, source_uid=source_uid)
                    raw = _read(file_fd)
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except (UnicodeError, ValueError):
                        raise SecretError(f"{entry}/{child_name} must be valid JSON") from None
                    if not isinstance(parsed, dict):
                        raise SecretError(f"{entry}/{child_name} must be a JSON object")
                    staged.append((entry, child_name, parsed))
            else:
                raise SecretError(f"unsupported appliances staging entry: {entry}")

        if not staged:
            raise SecretError("appliances staging directory contains no secret files")

        root_fd = _directory(root, stack)
        appl_fd = _child(root_fd, "appliances", stack, create=True)
        secrets_fd = _child(appl_fd, "secrets", stack, create=True)
        for fd, mode in ((appl_fd, 0o750), (secrets_fd, 0o700)):
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)

        installed_files: list[str] = []
        changed_files: list[str] = []
        for subdir, filename, payload in staged:
            if subdir is None:
                dest_fd = secrets_fd
                rel = filename
            else:
                dest_fd = _child(secrets_fd, subdir, stack, create=True)
                os.fchown(dest_fd, uid, gid)
                os.fchmod(dest_fd, 0o700)
                rel = f"{subdir}/{filename}"

            existing_raw, existing_parsed = _read_existing_json(dest_fd, filename, stack)
            final_payload = dict(payload)
            if subdir == "devices":
                key_name = "liebherr_device_id" if "liebherr_device_id" in final_payload else "cloud_device_id"
                cur_cid = final_payload.get(key_name)
                if not isinstance(cur_cid, str) or not cur_cid.strip() or cur_cid == KEEP_EXISTING_UUID:
                    kept = (
                        (existing_parsed.get("liebherr_device_id") or existing_parsed.get("cloud_device_id"))
                        if isinstance(existing_parsed, dict)
                        else None
                    )
                    if not isinstance(kept, str) or not kept.strip():
                        raise SecretError(f"{rel} has no cloud device id and none is installed to preserve")
                    final_payload[key_name] = kept
            encoded = (json.dumps(final_payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
            changed = existing_raw != encoded
            if not changed:
                fd_keep = _keep(stack, os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dest_fd))
                os.fchown(fd_keep, uid, gid)
                os.fchmod(fd_keep, 0o600)
            else:
                _write_atomic(dest_fd, filename, encoded, uid, gid)
                changed_files.append(rel)
            installed_files.append(rel)

        return {"installed": True, "files": installed_files, "changed": changed_files}


def power_status(runtime, *, uid, gid):
    """Report non-secret commissioned power device metadata from <runtime>/power/secrets.
    Never returns Tuya local keys or raw gwIds.
    """
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to inspect service power secrets")
    with ExitStack() as stack:
        root_fd = _directory(root, stack)
        power_fd = _child(root_fd, "power", stack)
        secrets_fd = _child(power_fd, "secrets", stack) if power_fd is not None else None
        if secrets_fd is None:
            return {"devices": {}}
        devices: dict[str, dict] = {}
        ddir = _child(secrets_fd, "devices", stack)
        if ddir is not None:
            for entry in sorted(os.listdir(ddir)):
                if not CLIMATE_ITEM_FILE.fullmatch(entry):
                    continue
                _, parsed = _read_existing_json(ddir, entry, stack)
                if not isinstance(parsed, dict):
                    continue
                d_id = entry[:-5]
                gw_id = parsed.get("gw_id")
                lkey = parsed.get("local_key")
                devices[d_id] = {
                    "has_gw_id": isinstance(gw_id, str) and bool(gw_id.strip()),
                    "has_local_key": isinstance(lkey, str) and bool(lkey.strip()),
                    "version": parsed.get("version") or "3.5",
                }
        return {"devices": devices}


def install_power(runtime, *, source, uid, gid):
    """Install finite operator-staged power JSON secrets into <runtime>/power/secrets
    owned by uid:gid (0700 dirs, 0600 files)."""
    if type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise SecretError("choose a non-root service identity")
    root = _path(runtime)
    if root == Path("/"):
        raise SecretError("the filesystem root cannot be the runtime state")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise SecretError("an administrative command is required to install service power secrets")
    try:
        source_uid = int(os.environ.get("SUDO_UID", str(os.getuid())))
    except ValueError:
        raise SecretError("invalid invoking administrator identity") from None
    if source_uid < 0:
        raise SecretError("invalid invoking administrator identity")

    source_root = _path(source)
    with ExitStack() as stack:
        src_fd = _directory(source_root, stack)
        src_info = os.fstat(src_fd)
        if src_info.st_uid != source_uid or stat.S_IMODE(src_info.st_mode) != 0o700:
            raise SecretError("power staging directory must be mode 0700 and owned by the invoking administrator")

        staged: list[tuple[str, str, dict]] = []
        for entry in sorted(os.listdir(src_fd)):
            if entry in POWER_SUBDIRS:
                sub_fd = _keep(stack, os.open(entry, DIRECTORY, dir_fd=src_fd))
                sub_info = os.fstat(sub_fd)
                if sub_info.st_uid != source_uid or sub_info.st_mode & 0o077:
                    raise SecretError(f"staged {entry}/ must be private and owned by the invoking administrator")
                for child_name in sorted(os.listdir(sub_fd)):
                    if not CLIMATE_ITEM_FILE.fullmatch(child_name):
                        raise SecretError(f"unsupported power secret file: {entry}/{child_name}")
                    file_fd = _keep(stack, os.open(child_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sub_fd))
                    _regular(file_fd, source_uid=source_uid)
                    raw = _read(file_fd)
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except (UnicodeError, ValueError):
                        raise SecretError(f"{entry}/{child_name} must be valid JSON") from None
                    if not isinstance(parsed, dict):
                        raise SecretError(f"{entry}/{child_name} must be a JSON object")
                    staged.append((entry, child_name, parsed))
            else:
                raise SecretError(f"unsupported power staging entry: {entry}")

        if not staged:
            raise SecretError("power staging directory contains no secret files")

        root_fd = _directory(root, stack)
        power_fd = _child(root_fd, "power", stack, create=True)
        secrets_fd = _child(power_fd, "secrets", stack, create=True)
        for fd, mode in ((power_fd, 0o750), (secrets_fd, 0o700)):
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)

        installed_files: list[str] = []
        changed_files: list[str] = []
        for subdir, filename, payload in staged:
            dest_fd = _child(secrets_fd, subdir, stack, create=True)
            os.fchown(dest_fd, uid, gid)
            os.fchmod(dest_fd, 0o700)
            rel = f"{subdir}/{filename}"

            existing_raw, existing_parsed = _read_existing_json(dest_fd, filename, stack)
            final_payload = dict(payload)
            if isinstance(existing_parsed, dict):
                for preserved in ("gw_id", "local_key"):
                    cur_val = final_payload.get(preserved)
                    if not isinstance(cur_val, str) or not cur_val.strip() or cur_val == KEEP_EXISTING_UUID:
                        kept = existing_parsed.get(preserved)
                        if isinstance(kept, str) and kept.strip():
                            final_payload[preserved] = kept
            encoded = (json.dumps(final_payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
            changed = existing_raw != encoded
            if not changed:
                fd_keep = _keep(stack, os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dest_fd))
                os.fchown(fd_keep, uid, gid)
                os.fchmod(fd_keep, 0o600)
            else:
                _write_atomic(dest_fd, filename, encoded, uid, gid)
                changed_files.append(rel)
            installed_files.append(rel)

        return {"installed": True, "files": installed_files, "changed": changed_files}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path, nargs="?")
    parser.add_argument("--name", choices=NAMES)
    parser.add_argument("--share", metavar="NAME", help=f"install a network share's SMB login into {SHARES}, root's alone")
    parser.add_argument("--climate", action="store_true", help="install staged climate JSON secrets into <runtime>/climate/secrets")
    parser.add_argument("--climate-status", action="store_true", help="report non-secret commissioned climate building metadata")
    parser.add_argument("--appliances", action="store_true", help="install staged appliances JSON secrets into <runtime>/appliances/secrets")
    parser.add_argument("--appliances-status", action="store_true", help="report non-secret commissioned appliances metadata")
    parser.add_argument("--power", action="store_true", help="install staged power JSON secrets into <runtime>/power/secrets")
    parser.add_argument("--power-status", action="store_true", help="report non-secret commissioned power metadata")
    parser.add_argument("--source", type=Path, help="invoking administrator's private mode-0600 copy (or mode-0700 dir for --climate/--appliances/--power)")
    parser.add_argument("--uid", type=int, help="the service account's (not with --share: root's)")
    parser.add_argument("--gid", type=int)
    parser.add_argument("--preserve-existing", action="store_true")
    parser.add_argument("--generate-if-missing", action="store_true", help="generate only a genuinely missing Grafana password and save the invoking administrator's private copy")
    parser.add_argument("--recover-runtime-token", action="store_true", help="restore a missing operator token from the installed service credential")
    parser.add_argument("--runtime-url", help="literal loopback runtime origin for credential recovery")
    args = parser.parse_args(argv)
    try:
        if args.climate:
            if (args.runtime is None or args.source is None or args.uid is None or args.gid is None
                    or args.name is not None or args.share is not None or args.climate_status
                    or args.appliances or args.appliances_status or args.power or args.power_status
                    or args.preserve_existing or args.generate_if_missing or args.recover_runtime_token
                    or args.runtime_url is not None):
                raise SecretError("invalid climate credential arguments")
            result = install_climate(args.runtime, source=args.source, uid=args.uid, gid=args.gid)
        elif args.climate_status:
            if (args.runtime is None or args.uid is None or args.gid is None
                    or args.name is not None or args.share is not None or args.source is not None
                    or args.appliances or args.appliances_status or args.power or args.power_status
                    or args.preserve_existing or args.generate_if_missing or args.recover_runtime_token
                    or args.runtime_url is not None):
                raise SecretError("invalid climate status arguments")
            result = climate_status(args.runtime, uid=args.uid, gid=args.gid)
        elif args.appliances:
            if (args.runtime is None or args.source is None or args.uid is None or args.gid is None
                    or args.name is not None or args.share is not None or args.appliances_status
                    or args.power or args.power_status
                    or args.preserve_existing or args.generate_if_missing or args.recover_runtime_token
                    or args.runtime_url is not None):
                raise SecretError("invalid appliances credential arguments")
            result = install_appliances(args.runtime, source=args.source, uid=args.uid, gid=args.gid)
        elif args.appliances_status:
            if (args.runtime is None or args.uid is None or args.gid is None
                    or args.name is not None or args.share is not None or args.source is not None
                    or args.power or args.power_status
                    or args.preserve_existing or args.generate_if_missing or args.recover_runtime_token
                    or args.runtime_url is not None):
                raise SecretError("invalid appliances status arguments")
            result = appliances_status(args.runtime, uid=args.uid, gid=args.gid)
        elif args.power:
            if (args.runtime is None or args.source is None or args.uid is None or args.gid is None
                    or args.name is not None or args.share is not None or args.power_status
                    or args.preserve_existing or args.generate_if_missing or args.recover_runtime_token
                    or args.runtime_url is not None):
                raise SecretError("invalid power credential arguments")
            result = install_power(args.runtime, source=args.source, uid=args.uid, gid=args.gid)
        elif args.power_status:
            if (args.runtime is None or args.uid is None or args.gid is None
                    or args.name is not None or args.share is not None or args.source is not None
                    or args.preserve_existing or args.generate_if_missing or args.recover_runtime_token
                    or args.runtime_url is not None):
                raise SecretError("invalid power status arguments")
            result = power_status(args.runtime, uid=args.uid, gid=args.gid)
        elif args.share is not None:
            if (args.runtime is not None or args.name is not None or args.source is None or args.preserve_existing
                    or args.generate_if_missing or args.recover_runtime_token or args.runtime_url is not None
                    or args.uid is not None or args.gid is not None):
                raise SecretError("invalid share credential arguments")
            result = install_share(args.share, source=args.source)
        elif args.runtime is None or args.name is None or args.uid is None or args.gid is None:
            raise SecretError("choose the runtime state, a credential and the service identity")
        elif args.recover_runtime_token:
            if args.name != "openhab-token" or args.source is None or args.preserve_existing or args.generate_if_missing:
                raise SecretError("invalid runtime recovery arguments")
            result = recover_runtime_token(args.runtime, destination=args.source, uid=args.uid, gid=args.gid, url=args.runtime_url)
        else:
            if args.runtime_url is not None:
                raise SecretError("runtime origin is only used for credential recovery")
            values = vars(args).copy()
            values.pop("recover_runtime_token")
            values.pop("runtime_url")
            values.pop("share")
            values.pop("climate")
            values.pop("climate_status")
            values.pop("appliances")
            values.pop("appliances_status")
            values.pop("power")
            values.pop("power_status")
            result = install(**values)
    except SecretError as exc:
        print(f"thermite credential: operation refused: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        print(f"thermite credential: operation refused: {detail}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
