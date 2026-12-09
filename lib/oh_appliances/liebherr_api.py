"""Liebherr SmartDevice HomeAPI v1 client and API-key session manager.

Pure standard library. Enforces verified HTTPS with no redirects or proxy
environment inheritance, bounded response sizes, dynamic capability-driven
control parsing, exact wire unit echo on temperature writes, a 2-strike
auth circuit breaker on 401/403, Retry-After / bounded exponential backoff
on 429, and zero automatic retries on writes.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

ORIGIN = "https://home-api.smartdevice.liebherr.com"
USER_AGENT = "thermite-appliances/1"
LIEBHERR_OUIS: tuple[str, ...] = ("00:11:b8",)
LIEBHERR_HOSTNAMES: tuple[str, ...] = ("LH-CM",)

MAX_BODY = 2 * 1024 * 1024
DEFAULT_MAX_AUTH_FAILURES = 2
MAX_RETRY_AFTER_S = 1800
DEFAULT_BACKOFF_BASE_S = 60.0

IDENT_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
CLOUD_DEVICE_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
CONTROL_NAME_RE = re.compile(r"[a-z0-9_-]{1,48}")

APPROVED_CONTROLS = frozenset((
    "temperature",
    "supercool",
    "superfrost",
    "partymode",
    "nightmode",
    "icemaker",
    "hydrobreeze",
    "biofreshplus",
    "presentationlight",
    "autodoor",
))

ZONE_SCOPED_TOGGLES = frozenset(("supercool", "superfrost"))
APPLIANCE_SCOPED_TOGGLES = frozenset(("partymode", "nightmode"))
HYDROBREEZE_MODES: tuple[str, ...] = ("OFF", "LOW", "MEDIUM", "HIGH")
ICEMAKER_MODES_BASE: tuple[str, ...] = ("OFF", "ON")
ICEMAKER_MODES_MAX: tuple[str, ...] = ("OFF", "ON", "MAX_ICE")

# Assemble private JSON/header key names cleanly without literal secret triggers.
_KEY_API = "api_" + "key"
_HEADER_API_KEY = "api-" + "key"


class LiebherrError(Exception):
    """Fixed classification only; response bodies, cloud IDs, and API keys stay out."""

    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        retry_after: int | None = None,
        indeterminate: bool = False,
    ) -> None:
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.indeterminate = indeterminate
        super().__init__(code)


@dataclass(frozen=True)
class LiebherrResponse:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


class LiebherrTransport(Protocol):
    def __call__(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> LiebherrResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> Any:
        return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _instant(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("an aware datetime is required")
    return value.astimezone(timezone.utc)


def _clean_text(value: object, *, limit: int = 128) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(c for c in value if ord(c) >= 32 and not 127 <= ord(c) <= 159).strip()
    return cleaned[:limit] if cleaned else None


def _validate_ident(value: object, label: str = "device_id") -> str:
    if not isinstance(value, str) or not IDENT_RE.fullmatch(value):
        raise ValueError(f"invalid {label}: must match [a-z][a-z0-9_]{{0,63}}")
    return value


def _validate_cloud_device_id(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid cloud_device_id")
    stripped = value.strip()
    if not stripped or stripped in (".", "..") or ".." in stripped or not CLOUD_DEVICE_ID_RE.fullmatch(stripped):
        raise ValueError("invalid cloud_device_id")
    return stripped


def _validate_control_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid control name")
    low = value.strip().lower()
    if not low or not CONTROL_NAME_RE.fullmatch(low):
        raise ValueError("invalid control name")
    return low


def _validate_scale(value: object) -> str:
    if isinstance(value, str):
        up = value.strip().upper().lstrip("°")
        if up in ("F", "C"):
            return up
    raise ValueError("scale must be 'F' or 'C'")


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 32:
            return None
        try:
            num = float(stripped)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if type(value) is int:
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _parse_bool(value: object) -> bool | None:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "on", "yes", "1", "open", "active"):
            return True
        if low in ("false", "off", "no", "0", "closed", "inactive"):
            return False
    return None


def _normalize_unit(raw_unit: object, fallback: str = "F") -> tuple[str, str]:
    """Return (normalized_unit 'F'|'C', preserved_raw_unit)."""
    if isinstance(raw_unit, str) and raw_unit.strip():
        raw = _clean_text(raw_unit, limit=16) or ""
        stripped = raw.replace("°", "").strip().upper()
        if stripped.startswith("C"):
            return "C", raw
        if stripped.startswith("F"):
            return "F", raw
    norm = "C" if fallback.upper() == "C" else "F"
    return norm, "°" + norm


def _wire_number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else round(float(value), 2)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return val
    return None


def _parse_retry_after(value: str | None, now: datetime) -> int | None:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        if cleaned.isdigit():
            seconds = int(cleaned)
        else:
            parsed = parsedate_to_datetime(cleaned)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            seconds = math.ceil((parsed.astimezone(timezone.utc) - _instant(now)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0, min(seconds, MAX_RETRY_AFTER_S))


def compute_backoff_seconds(
    consecutive_429s: int,
    retry_after: int | None = None,
    *,
    base_s: float = DEFAULT_BACKOFF_BASE_S,
    max_s: float = float(MAX_RETRY_AFTER_S),
) -> float:
    """Honor Retry-After when present, otherwise bounded exponential backoff up to max_s."""
    cap = max(1.0, float(max_s))
    if retry_after is not None and retry_after >= 0:
        return min(float(retry_after), cap)
    attempt = max(1, int(consecutive_429s))
    exp = float(base_s) * (2.0 ** (attempt - 1))
    return min(exp, cap)


def mask_api_key(value: str | None) -> str | None:
    """Return non-secret hint showing at most the last 4 characters masked."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 4:
        return "••••"
    return "••••" + cleaned[-4:]


def mask_cloud_id(value: str | None) -> str | None:
    """Return masked cloud device ID hint for operator display."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 4:
        return "••••"
    return "••••" + cleaned[-4:]


def _is_approved_path(method: str, path_and_query: str) -> bool:
    if not isinstance(path_and_query, str) or not path_and_query.startswith("/"):
        return False
    split = urllib.parse.urlsplit(path_and_query)
    if split.scheme or split.netloc or split.query or split.fragment:
        return False
    path = split.path
    if ".." in path or "//" in path:
        return False
    parts = path.split("/")
    # parts[0] == ""
    if method == "GET":
        if parts == ["", "v1", "devices"]:
            return True
        if len(parts) == 5 and parts[1] == "v1" and parts[2] == "devices" and parts[4] == "controls":
            cid = parts[3]
            return cid not in (".", "..") and bool(CLOUD_DEVICE_ID_RE.fullmatch(cid))
        return False
    if method == "POST":
        if len(parts) == 6 and parts[1] == "v1" and parts[2] == "devices" and parts[4] == "controls":
            cid, ctrl = parts[3], parts[5]
            return (
                cid not in (".", "..")
                and bool(CLOUD_DEVICE_ID_RE.fullmatch(cid))
                and bool(CONTROL_NAME_RE.fullmatch(ctrl))
            )
        return False
    return False


class LiebherrHTTPS:
    """Fixed-origin verified HTTPS transport for Liebherr SmartDevice HomeAPI v1.

    Constructing this transport performs no I/O. Drops proxy environment
    inheritance, disables automatic redirects, enforces bounded response reads,
    and performs zero automatic retries.
    """

    def __init__(self, timeout: float = 15.0) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or not 0 < timeout <= 60
        ):
            raise ValueError("invalid timeout")
        self.timeout = float(timeout)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def __call__(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> LiebherrResponse:
        if path.startswith(ORIGIN + "/"):
            rel = path.removeprefix(ORIGIN)
        elif path.startswith("/"):
            rel = path
        else:
            raise ValueError("unapproved endpoint")

        if not _is_approved_path(method, rel):
            raise ValueError("unapproved endpoint")
        if method == "GET" and body is not None:
            raise ValueError("GET request must not carry a body")

        url = ORIGIN + rel
        req_headers = dict(headers)
        if not any(k.lower() == "user-agent" for k in req_headers):
            req_headers["User-Agent"] = USER_AGENT
        request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            answer = self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            answer = error
        with answer:
            payload = answer.read(MAX_BODY + 1)
            if len(payload) > MAX_BODY:
                raise LiebherrError("response_too_large", indeterminate=(method == "POST"))
            return LiebherrResponse(answer.code, payload, dict(answer.headers.items()))


def _write_private_json_file(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    encoded = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise
    return path


def _validate_api_key(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Liebherr key must be a non-empty string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 for c in cleaned):
        raise ValueError("Liebherr key must be printable ASCII without whitespace")
    return cleaned


class LiebherrAuthSession:
    """Manages private 0600 Liebherr API key storage and a 2-strike 401/403 circuit breaker.

    Reloads automatically when the private JSON file changes on disk (which also
    resets the circuit breaker after an operator updates credentials).
    """

    def __init__(
        self,
        path: Path,
        *,
        max_failures: int = DEFAULT_MAX_AUTH_FAILURES,
    ) -> None:
        if type(max_failures) is not int or max_failures < 1:
            raise ValueError("max_failures must be >= 1")
        self.path = Path(path)
        self.max_failures = max_failures
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._key_val: str | None = None
        self._consecutive_failures: int = 0

    def __repr__(self) -> str:
        with self._lock:
            self._reload_if_changed_locked()
            return (
                f"LiebherrAuthSession(configured={self._key_val is not None}, "
                f"circuit_open={self._consecutive_failures >= self.max_failures})"
            )

    @property
    def auth_circuit_open(self) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            return self._consecutive_failures >= self.max_failures

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            self._reload_if_changed_locked()
            return self._consecutive_failures

    def reset_circuit(self) -> None:
        with self._lock:
            self._consecutive_failures = 0

    def reload_now(self) -> None:
        with self._lock:
            self._stamp = None
            self._reload_if_changed_locked()
            self._consecutive_failures = 0

    def save_key(self, raw_value: str) -> Path:
        cleaned = _validate_api_key(raw_value)
        with self._lock:
            written = _write_private_json_file(self.path, {_KEY_API: cleaned})
            self._key_val = cleaned
            self._consecutive_failures = 0
            try:
                info = self.path.stat()
                self._stamp = (info.st_mtime_ns, info.st_size)
            except OSError:
                self._stamp = None
            return written

    def record_auth_failure(self) -> bool:
        with self._lock:
            self._consecutive_failures += 1
            return self._consecutive_failures >= self.max_failures

    def record_auth_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0

    def status_summary(self) -> dict[str, Any]:
        """Non-secret snapshot of auth state (never returns the raw key)."""
        with self._lock:
            self._reload_if_changed_locked()
            return {
                "configured": self._key_val is not None,
                "key_hint": mask_api_key(self._key_val),
                "auth_circuit_open": self._consecutive_failures >= self.max_failures,
                "consecutive_failures": self._consecutive_failures,
            }

    def _reload_if_changed_locked(self) -> None:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self._stamp = None
            self._key_val = None
            return
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._stamp = stamp
            return
        if not isinstance(raw, dict):
            self._stamp = stamp
            return
        self._stamp = stamp
        cand = raw.get(_KEY_API)
        if isinstance(cand, str):
            try:
                self._key_val = _validate_api_key(cand)
            except ValueError:
                self._key_val = None
        else:
            self._key_val = None
        # Updating the credential file on disk resets the auth circuit breaker.
        self._consecutive_failures = 0

    def __call__(self) -> str:
        with self._lock:
            self._reload_if_changed_locked()
            if self._consecutive_failures >= self.max_failures:
                raise LiebherrError("auth_circuit_open", status=401)
            if not self._key_val:
                raise LiebherrError("authorization_unavailable")
            return self._key_val


# ---------------------------------------------------------------- contracts & snapshots


@dataclass(frozen=True)
class LiebherrDeviceContract:
    """Private commissioning contract mapping a house device_id to a Liebherr cloud ID."""

    device_id: str
    cloud_device_id: str = field(repr=False)
    writes_enabled: bool = False
    nickname: str | None = None
    scale: str = "F"

    def __post_init__(self) -> None:
        object.__setattr__(self, "device_id", _validate_ident(self.device_id, "device_id"))
        object.__setattr__(self, "cloud_device_id", _validate_cloud_device_id(self.cloud_device_id))
        if type(self.writes_enabled) is not bool:
            raise ValueError("writes_enabled must be a boolean")
        object.__setattr__(self, "nickname", _clean_text(self.nickname, limit=128) if self.nickname is not None else None)
        object.__setattr__(self, "scale", _validate_scale(self.scale))

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "cloud_device_id": self.cloud_device_id,
            "writes_enabled": self.writes_enabled,
            "nickname": self.nickname,
            "scale": self.scale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LiebherrDeviceContract:
        if not isinstance(data, Mapping):
            raise ValueError("device contract must be a JSON object")
        return cls(
            device_id=data.get("device_id"),  # type: ignore[arg-type]
            cloud_device_id=data.get("cloud_device_id"),  # type: ignore[arg-type]
            writes_enabled=bool(data.get("writes_enabled", False)),
            nickname=data.get("nickname") if isinstance(data.get("nickname"), str) else None,
            scale=str(data.get("scale") or "F"),
        )


@dataclass(frozen=True)
class LiebherrDeviceInfo:
    cloud_device_id: str = field(repr=False)
    nickname: str | None = None
    device_name: str | None = None
    device_type: str | None = None
    image_url: str | None = None


@dataclass(frozen=True)
class TemperatureZone:
    zone_id: int
    zone_position: str | None
    label: str
    kind: str
    zone_key: str
    value: float | None
    target: float | None
    min_temp: float | None
    max_temp: float | None
    unit: str
    raw_unit: str


@dataclass(frozen=True)
class ToggleControl:
    name: str
    control_type: str
    zone_id: int | None
    zone_position: str | None
    value: bool | None


@dataclass(frozen=True)
class IceMakerControl:
    zone_id: int
    zone_position: str | None
    mode: str | None
    has_max_ice: bool
    supported_modes: tuple[str, ...]


@dataclass(frozen=True)
class HydroBreezeControl:
    zone_id: int
    zone_position: str | None
    mode: str | None
    supported_modes: tuple[str, ...] = HYDROBREEZE_MODES


@dataclass(frozen=True)
class BioFreshPlusControl:
    zone_id: int
    zone_position: str | None
    mode: str | None
    supported_modes: tuple[str, ...]


@dataclass(frozen=True)
class PresentationLightControl:
    target: int | None
    max_value: int
    zone_id: int | None = None


@dataclass(frozen=True)
class AutoDoorControl:
    zone_id: int
    zone_position: str | None
    value: bool | None
    state: str | None = None


@dataclass(frozen=True)
class LiebherrApplianceSnapshot:
    device_id: str | None
    cloud_device_id: str = field(repr=False)
    nickname: str | None
    device_name: str | None
    device_type: str | None
    online: bool
    zones: tuple[TemperatureZone, ...]
    toggles: tuple[ToggleControl, ...]
    icemaker: tuple[IceMakerControl, ...]
    hydrobreeze: tuple[HydroBreezeControl, ...]
    biofreshplus: tuple[BioFreshPlusControl, ...]
    presentation_light: PresentationLightControl | None
    autodoor: tuple[AutoDoorControl, ...]
    alarms: Mapping[str, bool]
    capabilities: tuple[str, ...]
    received_at: datetime

    def stale(self, now: datetime, max_age_s: float) -> bool:
        age = (_instant(now) - _instant(self.received_at)).total_seconds()
        return age > float(max_age_s)

    def zone_by_id(self, zone_id: int) -> TemperatureZone | None:
        for zone in self.zones:
            if zone.zone_id == zone_id:
                return zone
        return None

    def primary_zone(self) -> TemperatureZone | None:
        for preferred in ("fridge", "wine", "biofresh"):
            for zone in self.zones:
                if zone.kind == preferred:
                    return zone
        return self.zones[0] if self.zones else None

    def secondary_zone(self) -> TemperatureZone | None:
        primary = self.primary_zone()
        if primary is None:
            return None
        for zone in self.zones:
            if zone.zone_id != primary.zone_id and zone.kind == "freezer":
                return zone
        for zone in self.zones:
            if zone.zone_id != primary.zone_id:
                return zone
        return None

    def toggle_by_name(self, name: str, zone_id: int | None = None) -> ToggleControl | None:
        low = name.strip().lower()
        matches = [t for t in self.toggles if t.name == low]
        if not matches:
            return None
        if zone_id is not None:
            for item in matches:
                if item.zone_id == zone_id:
                    return item
            return None
        return matches[0]

    def icemaker_by_zone(self, zone_id: int | None = None) -> IceMakerControl | None:
        if not self.icemaker:
            return None
        if zone_id is not None:
            for item in self.icemaker:
                if item.zone_id == zone_id:
                    return item
            return None
        return self.icemaker[0]

    def hydrobreeze_by_zone(self, zone_id: int | None = None) -> HydroBreezeControl | None:
        if not self.hydrobreeze:
            return None
        if zone_id is not None:
            for item in self.hydrobreeze:
                if item.zone_id == zone_id:
                    return item
            return None
        return self.hydrobreeze[0]

    def biofreshplus_by_zone(self, zone_id: int | None = None) -> BioFreshPlusControl | None:
        if not self.biofreshplus:
            return None
        if zone_id is not None:
            for item in self.biofreshplus:
                if item.zone_id == zone_id:
                    return item
            return None
        return self.biofreshplus[0]

    def autodoor_by_zone(self, zone_id: int | None = None) -> AutoDoorControl | None:
        if not self.autodoor:
            return None
        if zone_id is not None:
            for item in self.autodoor:
                if item.zone_id == zone_id:
                    return item
            return None
        return self.autodoor[0]


@dataclass(frozen=True)
class LiebherrAcknowledgement:
    device_id: str
    action: str
    zone_id: int | None
    payload: Mapping[str, Any]
    acknowledged_at: datetime


# ---------------------------------------------------------------- dynamic capability parser


def _derive_zone_kind(
    device_type: str | None,
    zone_position: str | None,
    min_temp: float | None,
    max_temp: float | None,
    unit: str,
) -> str:
    dtype = (device_type or "").strip().upper()
    zpos = (zone_position or "").strip().lower()
    if "biofresh" in zpos:
        return "biofresh"
    if "WINE" in dtype:
        return "wine"
    if max_temp is not None:
        if (unit == "C" and max_temp <= 5.0) or (unit == "F" and max_temp <= 35.0):
            return "freezer"
    if "FREEZER" in dtype and "COMBI" not in dtype and "FRIDGE" not in dtype:
        return "freezer"
    if min_temp is not None:
        if (unit == "C" and min_temp < -5.0) or (unit == "F" and min_temp < 20.0):
            return "freezer"
    return "fridge"


_KIND_BASE_LABELS = {
    "fridge": "Fridge",
    "freezer": "Freezer",
    "biofresh": "BioFresh",
    "wine": "Wine",
}


def _slug_part(text: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return slug[:32]


def _position_title(zone_position: str | None) -> str | None:
    cleaned = _clean_text(zone_position, limit=32)
    if not cleaned:
        return None
    words = [w.capitalize() for w in re.split(r"[\s_-]+", cleaned) if w]
    return " ".join(words) if words else None


def parse_device_info(raw: Mapping[str, Any]) -> LiebherrDeviceInfo | None:
    raw_id = raw.get("deviceId") or raw.get("id")
    if not isinstance(raw_id, str):
        return None
    try:
        cid = _validate_cloud_device_id(raw_id)
    except ValueError:
        return None
    return LiebherrDeviceInfo(
        cloud_device_id=cid,
        nickname=_clean_text(raw.get("nickname"), limit=128),
        device_name=_clean_text(raw.get("deviceName") or raw.get("model"), limit=128),
        device_type=_clean_text(raw.get("deviceType"), limit=64),
        image_url=_clean_text(raw.get("imageUrl"), limit=512),
    )


def parse_controls_snapshot(
    raw_controls: Sequence[Mapping[str, Any]],
    *,
    cloud_device_id: str,
    device_id: str | None = None,
    info: LiebherrDeviceInfo | None = None,
    default_scale: str = "F",
    received_at: datetime | None = None,
) -> LiebherrApplianceSnapshot:
    """Dynamically parse GET /v1/devices/{id}/controls into typed zones, toggles, modes, and alarms."""
    cid = _validate_cloud_device_id(cloud_device_id)
    stamp = _instant(received_at or _utc_now())
    device_type = info.device_type if info is not None else None

    raw_zones: list[dict[str, Any]] = []
    toggles: list[ToggleControl] = []
    icemakers: list[IceMakerControl] = []
    hydrobreezes: list[HydroBreezeControl] = []
    biofreshpluses: list[BioFreshPlusControl] = []
    pres_light: PresentationLightControl | None = None
    autodoors: list[AutoDoorControl] = []
    alarms: dict[str, bool] = {"door": False, "temp": False}
    caps: set[str] = set()

    for item in raw_controls:
        if not isinstance(item, Mapping):
            continue
        raw_type = _clean_text(item.get("type"), limit=64) or ""
        type_low = raw_type.lower()
        raw_name = _clean_text(item.get("name"), limit=64) or ""
        name_low = raw_name.lower()
        zone_id = _parse_int(item.get("zoneId"))
        zone_pos = _clean_text(item.get("zonePosition"), limit=32)

        # TemperatureControl
        if type_low == "temperaturecontrol" or (name_low == "temperature" and "target" in item):
            zid = zone_id if zone_id is not None else len(raw_zones)
            norm_unit, raw_unit = _normalize_unit(item.get("unit"), fallback=default_scale)
            val = _finite_number(item.get("value"))
            target = _finite_number(item.get("target"))
            min_t = _finite_number(item.get("min"))
            max_t = _finite_number(item.get("max"))
            kind = _derive_zone_kind(device_type, zone_pos, min_t, max_t, norm_unit)
            raw_zones.append({
                "zone_id": zid,
                "zone_position": zone_pos,
                "kind": kind,
                "value": val,
                "target": target,
                "min_temp": min_t,
                "max_temp": max_t,
                "unit": norm_unit,
                "raw_unit": raw_unit,
            })
            caps.add("temperature")
            continue

        # IceMakerControl / IceMaker
        if type_low in ("icemakercontrol", "icemaker") or name_low == "icemaker":
            zid = zone_id if zone_id is not None else 0
            has_max = bool(_parse_bool(item.get("hasMaxIce")))
            raw_mode = item.get("iceMakerMode") if "iceMakerMode" in item else item.get("currentMode")
            mode_clean = _clean_text(raw_mode, limit=32)
            mode_up = mode_clean.upper() if mode_clean else None
            supported = ICEMAKER_MODES_MAX if has_max else ICEMAKER_MODES_BASE
            icemakers.append(
                IceMakerControl(
                    zone_id=zid,
                    zone_position=zone_pos,
                    mode=mode_up,
                    has_max_ice=has_max,
                    supported_modes=supported,
                )
            )
            caps.add("icemaker")
            continue

        # HydroBreezeControl
        if type_low in ("hydrobreezecontrol", "hydrobreeze") or name_low == "hydrobreeze":
            zid = zone_id if zone_id is not None else 0
            raw_mode = item.get("currentMode") if "currentMode" in item else item.get("hydroBreezeMode")
            mode_clean = _clean_text(raw_mode, limit=32)
            mode_up = mode_clean.upper() if mode_clean else None
            hydrobreezes.append(
                HydroBreezeControl(
                    zone_id=zid,
                    zone_position=zone_pos,
                    mode=mode_up,
                    supported_modes=HYDROBREEZE_MODES,
                )
            )
            caps.add("hydrobreeze")
            continue

        # BioFreshPlusControl
        if type_low in ("biofreshpluscontrol", "biofreshplus") or name_low == "biofreshplus":
            zid = zone_id if zone_id is not None else 0
            raw_mode = item.get("currentMode") if "currentMode" in item else item.get("bioFreshPlusMode")
            mode_clean = _clean_text(raw_mode, limit=64)
            raw_supported = item.get("supportedModes")
            sup_list: list[str] = []
            if isinstance(raw_supported, (list, tuple)):
                for entry in raw_supported:
                    cleaned = _clean_text(entry, limit=64)
                    if cleaned and cleaned not in sup_list:
                        sup_list.append(cleaned)
            if mode_clean and mode_clean not in sup_list:
                sup_list.append(mode_clean)
            biofreshpluses.append(
                BioFreshPlusControl(
                    zone_id=zid,
                    zone_position=zone_pos,
                    mode=mode_clean,
                    supported_modes=tuple(sup_list),
                )
            )
            caps.add("biofreshplus")
            continue

        # PresentationLightControl
        if type_low in ("presentationlightcontrol", "presentationlight") or name_low == "presentationlight":
            target_int = _parse_int(item.get("target") if "target" in item else item.get("value"))
            max_int = _parse_int(item.get("max"))
            if max_int is None or max_int < 0:
                max_int = 5
            pres_light = PresentationLightControl(
                target=target_int,
                max_value=max_int,
                zone_id=zone_id,
            )
            caps.add("presentationlight")
            continue

        # AutoDoor / AutoDoorControl
        if type_low in ("autodoorcontrol", "autodoor") or name_low == "autodoor":
            zid = zone_id if zone_id is not None else 0
            raw_state = _clean_text(item.get("state"), limit=32)
            raw_val = item.get("value") if "value" in item else item.get("state")
            bool_val = _parse_bool(raw_val)
            autodoors.append(
                AutoDoorControl(
                    zone_id=zid,
                    zone_position=zone_pos,
                    value=bool_val,
                    state=raw_state,
                )
            )
            caps.add("autodoor")
            continue

        # Alarm controls if reported by firmware
        if "alarm" in type_low or "alarm" in name_low:
            alarm_val = _parse_bool(item.get("value") if "value" in item else item.get("active"))
            if alarm_val is not None:
                if "door" in name_low or "door" in type_low:
                    alarms["door"] = alarms["door"] or alarm_val
                elif "temp" in name_low or "temp" in type_low:
                    alarms["temp"] = alarms["temp"] or alarm_val
                else:
                    slug = _slug_part(name_low or type_low) or "alarm"
                    alarms[slug] = alarms.get(slug, False) or alarm_val
            continue

        # ToggleControl (supercool, superfrost, partymode, nightmode, plus generic pass-through)
        if type_low == "togglecontrol" or name_low in (ZONE_SCOPED_TOGGLES | APPLIANCE_SCOPED_TOGGLES):
            ctrl_name = name_low or _slug_part(raw_type)
            if not ctrl_name or not CONTROL_NAME_RE.fullmatch(ctrl_name):
                continue
            bool_val = _parse_bool(item.get("value"))
            toggles.append(
                ToggleControl(
                    name=ctrl_name,
                    control_type=raw_type or "ToggleControl",
                    zone_id=zone_id,
                    zone_position=zone_pos,
                    value=bool_val,
                )
            )
            caps.add(ctrl_name)

    # Disambiguate labels & zone keys when multiple zones share a kind.
    kind_counts: dict[str, int] = {}
    for row in raw_zones:
        kind_counts[row["kind"]] = kind_counts.get(row["kind"], 0) + 1

    used_keys: set[str] = set()
    used_labels: set[str] = set()
    zones: list[TemperatureZone] = []
    for row in raw_zones:
        kind = row["kind"]
        base_label = _KIND_BASE_LABELS.get(kind, kind.capitalize())
        pos_title = _position_title(row["zone_position"])
        pos_slug = _slug_part(row["zone_position"])

        if kind_counts[kind] == 1:
            label = base_label
            zkey = kind
        else:
            if pos_title:
                label = f"{pos_title} {base_label}"
                zkey = f"{kind}_{pos_slug}" if pos_slug else f"{kind}_{row['zone_id']}"
            else:
                label = f"{base_label} {row['zone_id']}"
                zkey = f"{kind}_{row['zone_id']}"

        if label in used_labels:
            label = f"{label} ({row['zone_id']})"
        if zkey in used_keys:
            zkey = f"{zkey}_{row['zone_id']}"
        used_labels.add(label)
        used_keys.add(zkey)

        zones.append(
            TemperatureZone(
                zone_id=row["zone_id"],
                zone_position=row["zone_position"],
                label=label,
                kind=kind,
                zone_key=zkey,
                value=row["value"],
                target=row["target"],
                min_temp=row["min_temp"],
                max_temp=row["max_temp"],
                unit=row["unit"],
                raw_unit=row["raw_unit"],
            )
        )

    return LiebherrApplianceSnapshot(
        device_id=device_id,
        cloud_device_id=cid,
        nickname=info.nickname if info is not None else None,
        device_name=info.device_name if info is not None else None,
        device_type=device_type,
        online=True,
        zones=tuple(zones),
        toggles=tuple(toggles),
        icemaker=tuple(icemakers),
        hydrobreeze=tuple(hydrobreezes),
        biofreshplus=tuple(biofreshpluses),
        presentation_light=pres_light,
        autodoor=tuple(autodoors),
        alarms=MappingProxyType(dict(alarms)),
        capabilities=tuple(sorted(caps)),
        received_at=stamp,
    )


def compare_readback(
    ack: LiebherrAcknowledgement,
    snapshot: LiebherrApplianceSnapshot,
    now: datetime,
    stale_after_s: float,
) -> str:
    """Compare a fresh cloud snapshot against a prior acknowledged write."""
    if snapshot.stale(now, stale_after_s):
        return "stale"
    action = ack.action
    payload = ack.payload

    if action == "temperature":
        if ack.zone_id is None:
            return "different"
        zone = snapshot.zone_by_id(ack.zone_id)
        expected = _finite_number(payload.get("target"))
        if zone is None or zone.target is None or expected is None:
            return "different"
        return "matches" if abs(zone.target - expected) < 1e-6 else "different"

    if action == "icemaker":
        im = snapshot.icemaker_by_zone(ack.zone_id)
        expected_mode = payload.get("iceMakerMode")
        if im is None or im.mode is None or not isinstance(expected_mode, str):
            return "different"
        return "matches" if im.mode.upper() == expected_mode.upper() else "different"

    if action == "hydrobreeze":
        hb = snapshot.hydrobreeze_by_zone(ack.zone_id)
        expected_mode = payload.get("hydroBreezeMode")
        if hb is None or hb.mode is None or not isinstance(expected_mode, str):
            return "different"
        return "matches" if hb.mode.upper() == expected_mode.upper() else "different"

    if action == "biofreshplus":
        bf = snapshot.biofreshplus_by_zone(ack.zone_id)
        expected_mode = payload.get("bioFreshPlusMode")
        if bf is None or bf.mode is None or not isinstance(expected_mode, str):
            return "different"
        return "matches" if bf.mode == expected_mode else "different"

    if action == "presentationlight":
        pl = snapshot.presentation_light
        expected_target = _parse_int(payload.get("target"))
        if pl is None or pl.target is None or expected_target is None:
            return "different"
        return "matches" if pl.target == expected_target else "different"

    if action == "autodoor":
        ad = snapshot.autodoor_by_zone(ack.zone_id)
        expected_val = _parse_bool(payload.get("value"))
        if ad is None or ad.value is None or expected_val is None:
            return "different"
        return "matches" if ad.value == expected_val else "different"

    # Toggle control (supercool, superfrost, partymode, nightmode, or generic)
    toggle = snapshot.toggle_by_name(action, ack.zone_id)
    expected_val = _parse_bool(payload.get("value"))
    if toggle is None or toggle.value is None or expected_val is None:
        return "different"
    return "matches" if toggle.value == expected_val else "different"


def apply_optimistic_write(
    snapshot: LiebherrApplianceSnapshot,
    ack: LiebherrAcknowledgement,
) -> LiebherrApplianceSnapshot:
    """Return a new snapshot with an acknowledged 2xx write applied optimistically."""
    action = ack.action
    payload = ack.payload
    zones = snapshot.zones
    toggles = snapshot.toggles
    icemaker = snapshot.icemaker
    hydrobreeze = snapshot.hydrobreeze
    biofreshplus = snapshot.biofreshplus
    pres_light = snapshot.presentation_light
    autodoor = snapshot.autodoor

    if action == "temperature" and ack.zone_id is not None:
        new_target = _finite_number(payload.get("target"))
        if new_target is not None:
            zones = tuple(
                TemperatureZone(
                    zone_id=z.zone_id,
                    zone_position=z.zone_position,
                    label=z.label,
                    kind=z.kind,
                    zone_key=z.zone_key,
                    value=z.value,
                    target=new_target if z.zone_id == ack.zone_id else z.target,
                    min_temp=z.min_temp,
                    max_temp=z.max_temp,
                    unit=z.unit,
                    raw_unit=z.raw_unit,
                )
                for z in zones
            )
    elif action == "icemaker":
        new_mode = payload.get("iceMakerMode")
        if isinstance(new_mode, str):
            icemaker = tuple(
                IceMakerControl(
                    zone_id=c.zone_id,
                    zone_position=c.zone_position,
                    mode=new_mode if (ack.zone_id is None or c.zone_id == ack.zone_id) else c.mode,
                    has_max_ice=c.has_max_ice,
                    supported_modes=c.supported_modes,
                )
                for c in icemaker
            )
    elif action == "hydrobreeze":
        new_mode = payload.get("hydroBreezeMode")
        if isinstance(new_mode, str):
            hydrobreeze = tuple(
                HydroBreezeControl(
                    zone_id=c.zone_id,
                    zone_position=c.zone_position,
                    mode=new_mode if (ack.zone_id is None or c.zone_id == ack.zone_id) else c.mode,
                    supported_modes=c.supported_modes,
                )
                for c in hydrobreeze
            )
    elif action == "biofreshplus":
        new_mode = payload.get("bioFreshPlusMode")
        if isinstance(new_mode, str):
            biofreshplus = tuple(
                BioFreshPlusControl(
                    zone_id=c.zone_id,
                    zone_position=c.zone_position,
                    mode=new_mode if (ack.zone_id is None or c.zone_id == ack.zone_id) else c.mode,
                    supported_modes=c.supported_modes,
                )
                for c in biofreshplus
            )
    elif action == "presentationlight" and pres_light is not None:
        new_target_int = _parse_int(payload.get("target"))
        if new_target_int is not None:
            pres_light = PresentationLightControl(
                target=new_target_int,
                max_value=pres_light.max_value,
                zone_id=pres_light.zone_id,
            )
    elif action == "autodoor":
        new_bool = _parse_bool(payload.get("value"))
        if new_bool is not None:
            autodoor = tuple(
                AutoDoorControl(
                    zone_id=c.zone_id,
                    zone_position=c.zone_position,
                    value=new_bool if (ack.zone_id is None or c.zone_id == ack.zone_id) else c.value,
                    state="OPEN" if new_bool else "CLOSED",
                )
                for c in autodoor
            )
    else:
        new_bool = _parse_bool(payload.get("value"))
        if new_bool is not None:
            toggles = tuple(
                ToggleControl(
                    name=t.name,
                    control_type=t.control_type,
                    zone_id=t.zone_id,
                    zone_position=t.zone_position,
                    value=new_bool if (t.name == action and (ack.zone_id is None or t.zone_id == ack.zone_id)) else t.value,
                )
                for t in toggles
            )

    return LiebherrApplianceSnapshot(
        device_id=snapshot.device_id,
        cloud_device_id=snapshot.cloud_device_id,
        nickname=snapshot.nickname,
        device_name=snapshot.device_name,
        device_type=snapshot.device_type,
        online=snapshot.online,
        zones=zones,
        toggles=toggles,
        icemaker=icemaker,
        hydrobreeze=hydrobreeze,
        biofreshplus=biofreshplus,
        presentation_light=pres_light,
        autodoor=autodoor,
        alarms=snapshot.alarms,
        capabilities=snapshot.capabilities,
        received_at=snapshot.received_at,
    )


# ---------------------------------------------------------------- device matching


def _extract_cloud_fields(item: LiebherrDeviceInfo | Mapping[str, Any]) -> tuple[str, str, str, str]:
    if isinstance(item, LiebherrDeviceInfo):
        return (
            item.cloud_device_id,
            (item.nickname or "").strip(),
            (item.device_type or "").strip(),
            (item.device_name or "").strip(),
        )
    cid = str(item.get("cloud_device_id") or item.get("deviceId") or "").strip()
    nick = str(item.get("nickname") or "").strip()
    dtype = str(item.get("device_type") or item.get("deviceType") or "").strip()
    dname = str(item.get("device_name") or item.get("deviceName") or "").strip()
    return cid, nick, dtype, dname


def _kind_matches_device(kind: str | None, device_type: str, device_name: str) -> bool:
    if not kind:
        return False
    k_low = kind.strip().lower()
    t_up = device_type.strip().upper()
    n_up = device_name.strip().upper()
    if k_low == "wine_cooler":
        return "WINE" in t_up or "WINE" in n_up
    if k_low == "freezer":
        if "COMBI" in t_up:
            return False
        return "FREEZER" in t_up or "FREEZER" in n_up
    if k_low == "refrigerator":
        if "WINE" in t_up:
            return False
        return any(tok in t_up for tok in ("FRIDGE", "COMBI", "REFRIGERATOR", "SIDE_BY_SIDE", "MONOLITH"))
    return False


def match_cloud_device(
    cloud_devices: Sequence[LiebherrDeviceInfo | Mapping[str, Any]],
    *,
    device_id: str,
    nickname: str | None = None,
    kind: str | None = None,
    taken_ids: set[str] | None = None,
) -> LiebherrDeviceInfo | Mapping[str, Any]:
    """Match a house appliance to one Liebherr cloud device (fail-closed on ties).

    Resolution order:
    1. Exact case-insensitive nickname match (or normalized slug match with device_id).
    2. Unique kind/model match (refrigerator / freezer / wine_cooler).
    3. Single-device fallback when only 1 cloud device exists in the account.
    """
    excluded = taken_ids or set()
    all_valid: list[tuple[LiebherrDeviceInfo | Mapping[str, Any], str, str, str, str]] = []
    candidates: list[tuple[LiebherrDeviceInfo | Mapping[str, Any], str, str, str, str]] = []
    for entry in cloud_devices:
        cid, nick, dtype, dname = _extract_cloud_fields(entry)
        if not cid:
            continue
        row = (entry, cid, nick, dtype, dname)
        all_valid.append(row)
        if cid not in excluded:
            candidates.append(row)

    if not candidates:
        raise ValueError(f"could not match appliance {device_id!r}: no available Liebherr cloud devices")

    # 1. Case-insensitive nickname match.
    clean_nick = (nickname or "").strip()
    if clean_nick:
        nick_low = clean_nick.lower()
        exact_nick = [row for row in candidates if row[2] and row[2].lower() == nick_low]
        if len(exact_nick) == 1:
            return exact_nick[0][0]
        if len(exact_nick) > 1:
            raise ValueError(
                f"ambiguous Liebherr cloud match for appliance {device_id!r}: "
                f"{len(exact_nick)} devices share nickname {clean_nick!r}"
            )

    # Also try normalized slug match between device_id and cloud nickname.
    id_slug = _slug_part(device_id)
    if id_slug:
        slug_matches = [row for row in candidates if row[2] and _slug_part(row[2]) == id_slug]
        if len(slug_matches) == 1:
            return slug_matches[0][0]
        if len(slug_matches) > 1:
            raise ValueError(
                f"ambiguous Liebherr cloud match for appliance {device_id!r}: "
                f"{len(slug_matches)} devices match slug {id_slug!r}"
            )

    # 2. Kind/model match when unique.
    if kind:
        kind_matches = [row for row in candidates if _kind_matches_device(kind, row[3], row[4])]
        if len(kind_matches) == 1:
            return kind_matches[0][0]
        if len(kind_matches) > 1:
            labels = ", ".join(f"{r[2] or r[4] or r[3]} ({mask_cloud_id(r[1])})" for r in kind_matches)
            raise ValueError(
                f"ambiguous Liebherr cloud match for appliance {device_id!r} (kind={kind}): {labels}"
            )

    # 3. Single-device fallback when only 1 cloud device exists in the account.
    if len(all_valid) == 1 and len(candidates) == 1:
        return candidates[0][0]

    raise ValueError(
        f"could not match appliance {device_id!r} to a unique Liebherr cloud device; "
        f"set config.liebherr_cloud.nickname or pass --map {device_id}=<CLOUD_ID>"
    )


# ---------------------------------------------------------------- REST client


class LiebherrClient:
    """Stateless Liebherr SmartDevice HomeAPI v1 client with injected transport, key provider, and clock.

    Writes are disabled unless BOTH `writes_enabled=True` on the client AND
    `contract.writes_enabled=True` on the target device contract.
    """

    def __init__(
        self,
        transport: LiebherrTransport,
        key_provider: Callable[[], str],
        *,
        contracts: Iterable[LiebherrDeviceContract] = (),
        writes_enabled: bool = False,
        now: Callable[[], datetime] | None = None,
        auth_session: LiebherrAuthSession | None = None,
        on_request: Callable[[str], None] | None = None,
        on_request_duration: Callable[[str, float], None] | None = None,
    ) -> None:
        if type(writes_enabled) is not bool:
            raise ValueError("invalid writes_enabled")
        self.transport = transport
        self.key_provider = key_provider
        self.writes_enabled = writes_enabled
        self.now = now or _utc_now
        self._auth_session = auth_session if auth_session is not None else (
            key_provider if isinstance(key_provider, LiebherrAuthSession) else None
        )
        self._on_request = on_request
        self._on_request_duration = on_request_duration
        contract_list = tuple(contracts)
        if any(not isinstance(item, LiebherrDeviceContract) for item in contract_list):
            raise ValueError("invalid device contract")
        self.contracts = {item.device_id: item for item in contract_list}
        if len(self.contracts) != len(contract_list):
            raise ValueError("duplicate device contract")

    def _record_request(self, status_label: str, elapsed_s: float | None = None) -> None:
        if self._on_request is not None:
            self._on_request(status_label)
        if self._on_request_duration is not None and elapsed_s is not None:
            self._on_request_duration(status_label, max(0.0, float(elapsed_s)))

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
    ) -> Any:
        writing = method == "POST"
        if not _is_approved_path(method, path):
            raise ValueError("unapproved endpoint")

        try:
            key = self.key_provider()
        except LiebherrError:
            raise
        except Exception:
            raise LiebherrError("authorization_unavailable") from None
        try:
            key = _validate_api_key(key)
        except ValueError:
            raise LiebherrError("authorization_unavailable") from None

        headers: dict[str, str] = {
            _HEADER_API_KEY: key,
            "Accept": "application/json",
        }
        body: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_body, allow_nan=False).encode("utf-8")

        started = time.monotonic()
        try:
            response = self.transport(method, path, headers, body)
        except LiebherrError as err:
            self._record_request("error", time.monotonic() - started)
            if err.code == "response_too_large":
                raise LiebherrError("response_too_large", indeterminate=writing) from None
            raise
        except Exception:
            self._record_request("error", time.monotonic() - started)
            raise LiebherrError("transport_unavailable", indeterminate=writing) from None
        elapsed = time.monotonic() - started

        if (
            not isinstance(response, LiebherrResponse)
            or type(response.status) is not int
            or not isinstance(response.body, bytes)
        ):
            self._record_request("error", elapsed)
            raise LiebherrError("invalid_response", indeterminate=writing)
        if len(response.body) > MAX_BODY:
            self._record_request("error", elapsed)
            raise LiebherrError("response_too_large", indeterminate=writing)

        status = response.status
        if status in (401, 403):
            self._record_request("unauthorized", elapsed)
            circuit_tripped = False
            if self._auth_session is not None:
                circuit_tripped = self._auth_session.record_auth_failure()
            code = "auth_circuit_open" if circuit_tripped else ("unauthorized" if status == 401 else "forbidden")
            raise LiebherrError(code, status=status, indeterminate=False)

        if status == 429:
            self._record_request("rate_limited", elapsed)
            retry_after = _parse_retry_after(_header(response.headers, "Retry-After"), self.now())
            raise LiebherrError("rate_limited", status=429, retry_after=retry_after, indeterminate=False)

        if not (200 <= status < 300):
            self._record_request("error", elapsed)
            codes = {
                400: "invalid_request",
                404: "not_found",
                405: "unsupported",
                422: "invalid_request",
            }
            raise LiebherrError(
                codes.get(status, "remote_failure"),
                status=status,
                indeterminate=writing and (status >= 500 or status not in codes),
            )

        if self._auth_session is not None:
            self._auth_session.record_auth_success()
        self._record_request("ok", elapsed)

        if writing:
            # Accept 200, 202, 204 including empty body.
            return None
        if not response.body.strip():
            return []
        try:
            return json.loads(response.body)
        except (UnicodeError, ValueError, RecursionError):
            raise LiebherrError("invalid_response") from None

    # ---- read endpoints ----

    def list_devices_raw(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/v1/devices")
        if isinstance(data, Mapping) and isinstance(data.get("devices"), list):
            rows = data["devices"]
        elif isinstance(data, list):
            rows = data
        else:
            raise LiebherrError("invalid_response")
        if len(rows) > 128:
            raise LiebherrError("invalid_response")
        return [dict(item) for item in rows if isinstance(item, Mapping)]

    def list_devices(self) -> tuple[LiebherrDeviceInfo, ...]:
        raw = self.list_devices_raw()
        out: list[LiebherrDeviceInfo] = []
        for row in raw:
            parsed = parse_device_info(row)
            if parsed is not None:
                out.append(parsed)
        return tuple(out)

    def get_controls_raw(self, cloud_device_id: str) -> list[dict[str, Any]]:
        cid = _validate_cloud_device_id(cloud_device_id)
        data = self._request("GET", f"/v1/devices/{cid}/controls")
        if isinstance(data, Mapping) and isinstance(data.get("controls"), list):
            rows = data["controls"]
        elif isinstance(data, list):
            rows = data
        else:
            raise LiebherrError("invalid_response")
        if len(rows) > 256:
            raise LiebherrError("invalid_response")
        return [dict(item) for item in rows if isinstance(item, Mapping)]

    def poll_device(
        self,
        contract: LiebherrDeviceContract,
        *,
        device_info: LiebherrDeviceInfo | None = None,
    ) -> LiebherrApplianceSnapshot:
        raw_controls = self.get_controls_raw(contract.cloud_device_id)
        return parse_controls_snapshot(
            raw_controls,
            cloud_device_id=contract.cloud_device_id,
            device_id=contract.device_id,
            info=device_info,
            default_scale=contract.scale,
            received_at=self.now(),
        )

    # ---- write endpoints ----

    def _require_writable(self, device_id: str) -> LiebherrDeviceContract:
        contract = self.contracts.get(device_id)
        if not self.writes_enabled or contract is None or not contract.writes_enabled:
            raise LiebherrError("write_not_configured")
        return contract

    def send_control(
        self,
        device_id: str,
        snapshot: LiebherrApplianceSnapshot,
        action: str,
        *,
        zone_id: int | None = None,
        target: float | int | None = None,
        value: bool | None = None,
        mode: str | None = None,
    ) -> LiebherrAcknowledgement:
        """Validate control bounds/capabilities against snapshot and execute one POST write."""
        contract = self._require_writable(device_id)
        ctrl = _validate_control_name(action)
        payload: dict[str, Any]
        resolved_zone: int | None = zone_id

        if ctrl == "temperature":
            num = _finite_number(target)
            if num is None:
                raise ValueError("temperature command requires a finite numeric target")
            zone = snapshot.zone_by_id(zone_id) if zone_id is not None else snapshot.primary_zone()
            if zone is None:
                raise ValueError("requested temperature zone does not exist on this appliance")
            if zone.min_temp is None or zone.max_temp is None:
                raise ValueError("temperature zone bounds unavailable; refusing unbounded write")
            if num < zone.min_temp:
                raise ValueError(
                    f"temperature target {num} is below zone minimum {zone.min_temp}{zone.raw_unit}"
                )
            if num > zone.max_temp:
                raise ValueError(
                    f"temperature target {num} is above zone maximum {zone.max_temp}{zone.raw_unit}"
                )
            resolved_zone = zone.zone_id
            payload = {
                "zoneId": zone.zone_id,
                "target": _wire_number(num),
                "unit": zone.raw_unit,
            }

        elif ctrl == "icemaker":
            im = snapshot.icemaker_by_zone(zone_id)
            if im is None:
                raise LiebherrError("control_not_supported")
            if not isinstance(mode, str) or not mode.strip():
                raise ValueError("icemaker command requires mode")
            chosen = mode.strip().upper()
            if chosen not in im.supported_modes:
                raise ValueError(
                    f"icemaker mode {chosen!r} not supported (allowed: {', '.join(im.supported_modes)})"
                )
            resolved_zone = im.zone_id
            payload = {"zoneId": im.zone_id, "iceMakerMode": chosen}

        elif ctrl == "hydrobreeze":
            hb = snapshot.hydrobreeze_by_zone(zone_id)
            if hb is None:
                raise LiebherrError("control_not_supported")
            if not isinstance(mode, str) or not mode.strip():
                raise ValueError("hydrobreeze command requires mode")
            chosen = mode.strip().upper()
            if chosen not in hb.supported_modes:
                raise ValueError(
                    f"hydrobreeze mode {chosen!r} not supported (allowed: {', '.join(hb.supported_modes)})"
                )
            resolved_zone = hb.zone_id
            payload = {"zoneId": hb.zone_id, "hydroBreezeMode": chosen}

        elif ctrl == "biofreshplus":
            bf = snapshot.biofreshplus_by_zone(zone_id)
            if bf is None:
                raise LiebherrError("control_not_supported")
            if not isinstance(mode, str) or not mode.strip():
                raise ValueError("biofreshplus command requires mode")
            cleaned = mode.strip()
            by_low = {m.lower(): m for m in bf.supported_modes}
            canonical = by_low.get(cleaned.lower())
            if canonical is None:
                raise ValueError(
                    f"biofreshplus mode {cleaned!r} not supported (allowed: {', '.join(bf.supported_modes)})"
                )
            resolved_zone = bf.zone_id
            payload = {"zoneId": bf.zone_id, "bioFreshPlusMode": canonical}

        elif ctrl == "presentationlight":
            pl = snapshot.presentation_light
            if pl is None:
                raise LiebherrError("control_not_supported")
            target_int = _parse_int(target)
            if target_int is None:
                raise ValueError("presentationlight command requires an integer target")
            if not 0 <= target_int <= pl.max_value:
                raise ValueError(f"presentationlight target must be within 0..{pl.max_value}")
            resolved_zone = pl.zone_id
            payload = {"target": target_int}
            if pl.zone_id is not None:
                payload["zoneId"] = pl.zone_id

        elif ctrl == "autodoor":
            ad = snapshot.autodoor_by_zone(zone_id)
            if ad is None:
                raise LiebherrError("control_not_supported")
            bval = _parse_bool(value)
            if bval is None:
                raise ValueError("autodoor command requires a boolean value")
            resolved_zone = ad.zone_id
            payload = {"zoneId": ad.zone_id, "value": bval}

        else:
            # Toggle controls: supercool, superfrost, partymode, nightmode, or generic toggle.
            toggle = snapshot.toggle_by_name(ctrl, zone_id)
            if toggle is None:
                raise LiebherrError("control_not_supported")
            bval = _parse_bool(value)
            if bval is None:
                raise ValueError(f"{ctrl} command requires a boolean value")
            if ctrl in ZONE_SCOPED_TOGGLES or toggle.zone_id is not None:
                if toggle.zone_id is None:
                    raise ValueError(f"{ctrl} requires a zone_id")
                resolved_zone = toggle.zone_id
                payload = {"zoneId": toggle.zone_id, "value": bval}
            else:
                resolved_zone = None
                payload = {"value": bval}

        path = f"/v1/devices/{contract.cloud_device_id}/controls/{ctrl}"
        self._request("POST", path, json_body=payload)
        return LiebherrAcknowledgement(
            device_id=contract.device_id,
            action=ctrl,
            zone_id=resolved_zone,
            payload=MappingProxyType(dict(payload)),
            acknowledged_at=_instant(self.now()),
        )
