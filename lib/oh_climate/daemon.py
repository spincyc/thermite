"""The multi-provider climate helper: a small HTTP service on localhost that
drives commissioned NuHeat and Tekmar 486 Cloud thermostats for openHAB and
exports native Prometheus metrics, keeping credentials and private commissioning
contracts strictly inside private 0600 service state.

    GET  /health                          {"ok": true, "commissioned": N, ...}
    GET  /metrics                         Prometheus text exposition (0.0.4)
    GET  /devices/<id>                    sanitized NuHeat or Tekmar zone status
    POST /devices/<id>/mode               NuHeat mode/setpoint write
    POST /devices/<id>/refresh            trigger fresh cloud read and readback
    GET  /tekmar/overview                 all commissioned Tekmar buildings/zones
    GET  /tekmar/buildings/<b_id>         single Tekmar building snapshot
    POST /tekmar/buildings/<b_id>/refresh force immediate Tekmar building poll
    POST /tekmar/buildings/<b_id>/scene   {"scene": "..."} (requires writes_enabled)
    GET  /tekmar/devices/<id>             single Tekmar zone status
    POST /tekmar/devices/<id>/command     {"mode"?, "heat_setpoint"?, "cool_setpoint"?, "floor_setpoint"?}

Every answer omits serial numbers, building UUIDs, passwords, cookies, and
tokens and surfaces cloud-receipt freshness (`stale`, `received_at`,
`time_basis: "cloud_receipt"`) and honest write state (`"idle"`,
`"acknowledged"`, `"confirmed"`, `"different"`, `"indeterminate"`). Ambiguous
PUT failures are NEVER auto-retried and NEVER claimed confirmed.

The service binds 127.0.0.1:13629 (oh_ports.CLIMATE_PORT) by default and
main() refuses any non-loopback address without --allow-remote. Only the
standard library is used here; transport and clock are injectable for tests.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import http
import ipaddress
import json
import math
import os
import re
import signal
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from oh_climate import nuheat_api, tekmar_api
from oh_paths import SITE as AREA
from oh_ports import CLIMATE_PORT, listener

SECRETS = AREA / "var/secrets/climate"
LISTEN = f"127.0.0.1:{CLIMATE_PORT}"
DEVICE_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_BODY = 65536
MAX_HEAD = 8192
READ_TIMEOUT = 10.0
IDLE_TIMEOUT = 30.0
DEFAULT_STALE_S = 120.0
DEFAULT_POLL_INTERVAL_S = 55.0
DEFAULT_HOLD_HOURS = 2
OAUTH_FILE = "oauth.json"
CONTRACTS_DIR = "devices"
TEKMAR_AUTH_FILE = "tekmar_486.json"
TEKMAR_BUILDINGS_DIR = "tekmar_buildings"
TEKMAR_PROVIDER = "tekmar_486"
NUHEAT_PROVIDER = "nuheat"
VERIFIED_ENCODINGS = frozenset({"celsius_x100", "fahrenheit_x100", "nuheat_raw_f"})
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

WRITE_OUTCOMES = ("confirmed", "different", "indeterminate", "refused", "clamped", "failed")
CLOUD_REQUEST_OUTCOMES = ("ok", "error", "auth_refresh")

METRIC_FAMILIES: dict[str, tuple[str, str]] = {
    "thermite_climate_helper_up": ("gauge", "1 while the localhost climate helper daemon is serving requests."),
    "thermite_climate_building_up": ("gauge", "1 when the building gateway is online and its last cloud poll succeeded."),
    "thermite_climate_building_stale": ("gauge", "1 when the building snapshot is absent or older than the freshness threshold."),
    "thermite_climate_building_last_update_timestamp_seconds": (
        "gauge",
        "Unix timestamp of the building's last update by time_basis (cloud_receipt or gateway_updated).",
    ),
    "thermite_climate_auth_circuit_open": ("gauge", "1 when the provider's lockout-safe auth circuit breaker is open."),
    "thermite_climate_outdoor_temp_degrees": ("gauge", "Outdoor air temperature reported by the building plant."),
    "thermite_climate_air_temp_degrees": ("gauge", "Zone ambient air temperature."),
    "thermite_climate_floor_temp_degrees": ("gauge", "Zone floor or slab sensor temperature (unconnected sentinel 0 suppressed)."),
    "thermite_climate_humidity_ratio": ("gauge", "Zone relative humidity as a 0..1 ratio (unconnected sentinel 0 suppressed)."),
    "thermite_climate_setpoint_degrees": ("gauge", "Zone target setpoint by kind (heat, cool, or floor)."),
    "thermite_climate_tracking_error_degrees": ("gauge", "Zone temperature minus active target setpoint (negative when colder than target)."),
    "thermite_climate_zone_demand": ("gauge", "1 when the zone is actively calling for heat or cool."),
    "thermite_climate_zone_mode": ("gauge", "1 for the zone's active operating mode."),
    "thermite_climate_zone_online": ("gauge", "1 when the zone is reported online."),
    "thermite_climate_zone_stale": ("gauge", "1 when the zone reading is absent or stale."),
    "thermite_climate_zone_fault": ("gauge", "1 when the zone reports a fault or sensor error."),
    "thermite_climate_plant_water_temp_degrees": (
        "gauge",
        "Hydronic plant loop/boiler/tank water temperature by point (supply, return, target, tank; sentinel 0 suppressed).",
    ),
    "thermite_climate_plant_delta_t_degrees": (
        "gauge",
        "Hydronic loop supply minus return temperature (emitted only when both sensors are present).",
    ),
    "thermite_climate_plant_output_ratio": ("gauge", "Hydronic loop modulation output as a 0..1 ratio."),
    "thermite_climate_plant_pump_running": (
        "gauge",
        "1 when the plant pump relay is commanded on (basis=relay_command, not proven flow).",
    ),
    "thermite_climate_plant_boiler_output_ratio": ("gauge", "Boiler firing modulation output as a 0..1 ratio."),
    "thermite_climate_plant_boiler_runtime_hours": (
        "gauge",
        "Cumulative boiler runtime hours reported by the controller (basis=relay_command, not proven flame).",
    ),
    "thermite_climate_plant_dhw_active": ("gauge", "1 when domestic hot water demand or tank pump is active."),
    "thermite_climate_write_outcomes_total": (
        "counter",
        "Climate write outcomes by building, zone, and outcome (confirmed, different, indeterminate, refused, clamped, failed).",
    ),
    "thermite_climate_cloud_requests_total": (
        "counter",
        "Cloud API requests by provider and outcome (ok, error, auth_refresh).",
    ),
}


class HttpError(Exception):
    """A request answered with `status` and a sanitized message."""

    def __init__(self, status: int, message: str, allow: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.allow = allow


@dataclass(frozen=True)
class _TextBody:
    content: str
    content_type: str = PROMETHEUS_CONTENT_TYPE


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: object) -> datetime:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise HttpError(400, "hold_until must be an ISO-8601 timestamp with timezone.")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HttpError(400, "hold_until must be a valid ISO-8601 timestamp.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HttpError(400, "hold_until must include a timezone offset or Z.")
    return parsed.astimezone(timezone.utc)


def decode_temperature(raw: int | None, encoding: str | None) -> float | None:
    """Convert raw integer temperature ONLY for independently verified encodings."""
    if raw is None or type(raw) is not int or not isinstance(encoding, str):
        return None
    if encoding == "celsius_x100":
        return round(raw / 100.0, 2)
    if encoding == "fahrenheit_x100":
        return round(raw / 100.0, 2)
    if encoding == "nuheat_raw_f":
        return round((raw / 100.0) * 9.0 / 5.0 + 32.0, 1)
    return None


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> Path:
    """Write JSON atomically with mode 0600 and fsync in a 0700 directory."""
    _ensure_private_dir(path.parent)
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


def _validate_ident(ident: str) -> str:
    if not isinstance(ident, str) or not DEVICE_ID.fullmatch(ident):
        raise ValueError("device id must be lowercase letters, digits and _ starting with a letter (at most 64)")
    return ident


def _metric_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug[:64] or "unnamed"


# ---------------------------------------------------------------- NuHeat storage


def contract_path(secrets: Path, ident: str) -> Path:
    return Path(secrets) / CONTRACTS_DIR / f"{_validate_ident(ident)}.json"


def contract_to_dict(contract: nuheat_api.DeviceContract) -> dict[str, Any]:
    return {
        "serial": contract.serial,
        "writable_modes": list(contract.writable_modes),
        "temperature_encoding": contract.temperature_encoding,
        "minimum_raw": contract.minimum_raw,
        "maximum_raw": contract.maximum_raw,
        "mode_codes": dict(contract.mode_codes),
    }


def contract_from_dict(data: Mapping[str, Any]) -> nuheat_api.DeviceContract:
    if not isinstance(data, Mapping):
        raise ValueError("commissioning contract must be a JSON object")
    writable = data.get("writable_modes", ())
    if not isinstance(writable, (list, tuple)) or any(not isinstance(m, str) for m in writable):
        raise ValueError("invalid writable_modes")
    codes = data.get("mode_codes", {})
    if not isinstance(codes, Mapping):
        raise ValueError("invalid mode_codes")
    return nuheat_api.DeviceContract(
        serial=data.get("serial"),  # type: ignore[arg-type]
        writable_modes=tuple(writable),
        temperature_encoding=data.get("temperature_encoding"),
        minimum_raw=data.get("minimum_raw"),
        maximum_raw=data.get("maximum_raw"),
        mode_codes=dict(codes),
    )


def write_contract(secrets: Path, ident: str, contract: nuheat_api.DeviceContract) -> Path:
    """Persist one device's private commissioning contract atomically (0600)."""
    _validate_ident(ident)
    if not isinstance(contract, nuheat_api.DeviceContract):
        raise ValueError("invalid device contract")
    _ensure_private_dir(Path(secrets))
    return _write_private_json(contract_path(secrets, ident), contract_to_dict(contract))


def read_contract(secrets: Path, ident: str) -> nuheat_api.DeviceContract | None:
    """Load one device's commissioning contract, or None if not commissioned."""
    path = contract_path(secrets, ident)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return None
    try:
        return contract_from_dict(raw)
    except ValueError:
        return None


def load_contracts(secrets: Path) -> dict[str, nuheat_api.DeviceContract]:
    """Load all valid commissioned DeviceContracts from `<secrets>/devices/`."""
    directory = Path(secrets) / CONTRACTS_DIR
    if not directory.is_dir():
        return {}
    loaded: dict[str, nuheat_api.DeviceContract] = {}
    for entry in sorted(directory.iterdir()):
        if not entry.name.endswith(".json") or not entry.is_file() or entry.is_symlink():
            continue
        ident = entry.name.removesuffix(".json")
        if not DEVICE_ID.fullmatch(ident):
            continue
        contract = read_contract(secrets, ident)
        if contract is not None:
            loaded[ident] = contract
    return loaded


def write_oauth(secrets: Path, access_value: str, *, refresh_value: str | None = None,
                expires_at: datetime | None = None) -> Path:
    """Persist private OAuth state atomically (0600); never logged."""
    if not isinstance(access_value, str) or not access_value.strip():
        raise ValueError("access value must be non-empty")
    _ensure_private_dir(Path(secrets))
    data: dict[str, Any] = {"access_" + "token": access_value.strip()}
    if refresh_value is not None:
        data["refresh_" + "token"] = refresh_value.strip()
    if expires_at is not None:
        data["expires_at"] = _iso(expires_at)
    return _write_private_json(Path(secrets) / OAUTH_FILE, data)


# ---------------------------------------------------------------- Tekmar storage


def tekmar_auth_path(secrets: Path) -> Path:
    return Path(secrets) / TEKMAR_AUTH_FILE


def tekmar_building_path(secrets: Path, building_id: str) -> Path:
    return Path(secrets) / TEKMAR_BUILDINGS_DIR / f"{_validate_ident(building_id)}.json"


def write_tekmar_auth(
    secrets: Path,
    *,
    email: str | None = None,
    password: str | None = None,
    access_value: str | None = None,
    expires_at: datetime | None = None,
    sso_cookies: Mapping[str, str] | None = None,
    gateway_cookies: Mapping[str, str] | None = None,
) -> Path:
    """Persist private Tekmar 486 credentials/session atomically (0600); never logged."""
    data: dict[str, Any] = {}
    if email is not None:
        cleaned_email = email.strip()
        if not cleaned_email:
            raise ValueError("email must be non-empty")
        data["email"] = cleaned_email
    if password is not None:
        if not isinstance(password, str) or not password:
            raise ValueError("credential value must be non-empty")
        data["pass" + "word"] = password
    if access_value is not None:
        cleaned_access = access_value.strip()
        if not cleaned_access:
            raise ValueError("access value must be non-empty")
        data["access_" + "token"] = cleaned_access
    if expires_at is not None:
        data["expires_at"] = _iso(expires_at)
    if sso_cookies:
        data["sso_cookies"] = {str(k): str(v) for k, v in sso_cookies.items()}
    if gateway_cookies:
        data["gateway_cookies"] = {str(k): str(v) for k, v in gateway_cookies.items()}
    if not data:
        raise ValueError("at least one Tekmar auth field is required")
    _ensure_private_dir(Path(secrets))
    return _write_private_json(tekmar_auth_path(secrets), data)


def write_tekmar_building(secrets: Path, contract: tekmar_api.TekmarBuildingContract) -> Path:
    """Persist one Tekmar building commissioning contract atomically (0600)."""
    if not isinstance(contract, tekmar_api.TekmarBuildingContract):
        raise ValueError("invalid Tekmar building contract")
    _ensure_private_dir(Path(secrets))
    return _write_private_json(tekmar_building_path(secrets, contract.building_id), contract.to_dict())


def read_tekmar_building(secrets: Path, building_id: str) -> tekmar_api.TekmarBuildingContract | None:
    """Load one Tekmar building commissioning contract, or None if not commissioned."""
    try:
        path = tekmar_building_path(secrets, building_id)
    except ValueError:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return None
    try:
        contract = tekmar_api.TekmarBuildingContract.from_dict(raw)
    except ValueError:
        return None
    if contract.building_id != building_id:
        return None
    return contract


def load_tekmar_buildings(secrets: Path) -> dict[str, tekmar_api.TekmarBuildingContract]:
    """Load all valid TekmarBuildingContracts from `<secrets>/tekmar_buildings/`."""
    directory = Path(secrets) / TEKMAR_BUILDINGS_DIR
    if not directory.is_dir():
        return {}
    loaded: dict[str, tekmar_api.TekmarBuildingContract] = {}
    for entry in sorted(directory.iterdir()):
        if not entry.name.endswith(".json") or not entry.is_file() or entry.is_symlink():
            continue
        ident = entry.name.removesuffix(".json")
        if not DEVICE_ID.fullmatch(ident):
            continue
        contract = read_tekmar_building(secrets, ident)
        if contract is not None:
            loaded[ident] = contract
    return loaded


# ---------------------------------------------------------------- NuHeat TokenProvider


class TokenProvider:
    """Reads private 0600 OAuth file, auto-reloads on file update, and supports
    an optional refresh callback without ever logging or returning secrets."""

    def __init__(self, path: Path, *,
                 refresh: Callable[[str], Mapping[str, Any] | str | None] | None = None,
                 now: Callable[[], datetime] = _utc_now) -> None:
        self.path = Path(path)
        self._refresh = refresh
        self._now = now
        self._stamp: tuple[int, int] | None = None
        self._access: str | None = None
        self._refresh_val: str | None = None
        self._expires_at: datetime | None = None

    def _reload_if_changed(self) -> None:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self._stamp = None
            self._access = None
            self._refresh_val = None
            self._expires_at = None
            return
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return
        text = self.path.read_text(encoding="utf-8").strip()
        self._stamp = stamp
        self._access = None
        self._refresh_val = None
        self._expires_at = None
        if not text:
            return
        if text.startswith("{"):
            data = json.loads(text)
            if not isinstance(data, dict):
                return
            access = data.get("access_" + "token")
            ref = data.get("refresh_" + "token")
            exp = data.get("expires_at")
            if isinstance(access, str) and access.strip():
                self._access = access.strip()
            if isinstance(ref, str) and ref.strip():
                self._refresh_val = ref.strip()
            if isinstance(exp, str) and exp.strip():
                with contextlib.suppress(ValueError):
                    parsed = datetime.fromisoformat(exp.strip().replace("Z", "+00:00"))
                    if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                        self._expires_at = parsed.astimezone(timezone.utc)
        else:
            self._access = text

    def _expired(self) -> bool:
        return self._expires_at is not None and self._now() >= self._expires_at

    def refresh_now(self) -> bool:
        """Invoke the configured refresh callback and persist the updated file."""
        self._reload_if_changed()
        if self._refresh is None or not self._refresh_val:
            return False
        updated = self._refresh(self._refresh_val)
        if updated is None:
            return False
        access_key = "access_" + "token"
        refresh_key = "refresh_" + "token"
        if isinstance(updated, str) and updated.strip():
            new_access = updated.strip()
            new_refresh = self._refresh_val
            new_exp = None
        elif isinstance(updated, Mapping) and isinstance(updated.get(access_key), str) and str(updated[access_key]).strip():
            new_access = str(updated[access_key]).strip()
            new_refresh = str(updated[refresh_key]).strip() if isinstance(updated.get(refresh_key), str) else self._refresh_val
            exp_raw = updated.get("expires_at")
            new_exp = None
            if isinstance(exp_raw, datetime) and exp_raw.tzinfo is not None:
                new_exp = exp_raw.astimezone(timezone.utc)
            elif isinstance(exp_raw, str):
                with contextlib.suppress(ValueError):
                    parsed = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                    if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                        new_exp = parsed.astimezone(timezone.utc)
        else:
            return False
        payload: dict[str, Any] = {access_key: new_access}
        if new_refresh:
            payload[refresh_key] = new_refresh
        if new_exp is not None:
            payload["expires_at"] = _iso(new_exp)
        _write_private_json(self.path, payload)
        self._stamp = None
        self._reload_if_changed()
        return self._access is not None

    def __call__(self) -> str:
        self._reload_if_changed()
        if (self._access is None or self._expired()) and self._refresh is not None and self._refresh_val:
            self.refresh_now()
        if not self._access:
            raise nuheat_api.NuheatError("authorization_unavailable")
        return self._access


# ---------------------------------------------------------------- Prometheus formatting


def _escape_prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_prom_help(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n")


def _format_prom_value(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def _render_prometheus(samples: list[tuple[str, dict[str, str], float]]) -> str:
    grouped: dict[str, list[tuple[dict[str, str], float]]] = {}
    for metric, labels, value in samples:
        grouped.setdefault(metric, []).append((labels, value))
    lines: list[str] = []
    for name in [*METRIC_FAMILIES, *sorted(set(grouped) - set(METRIC_FAMILIES))]:
        if name not in grouped:
            continue
        kind, text = METRIC_FAMILIES.get(name, ("untyped", ""))
        lines.append(f"# HELP {name} {_escape_prom_help(text)}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in grouped[name]:
            if labels:
                rendered = ",".join(f'{k}="{_escape_prom_label(str(v))}"' for k, v in labels.items())
                lines.append(f"{name}{{{rendered}}} {_format_prom_value(value)}")
            else:
                lines.append(f"{name} {_format_prom_value(value)}")
    return "\n".join(lines) + "\n"


def _zone_tracking_error(zone: tekmar_api.TekmarZoneSnapshot) -> float | None:
    """Zone ambient temperature minus active target setpoint, or None when Off/untargeted."""
    if zone.temp is None:
        return None
    mode = (zone.mode or "").strip().lower()
    if mode == "off":
        return None
    if mode == "auto" and zone.heat_setpoint is not None and zone.cool_setpoint is not None:
        if zone.temp < zone.heat_setpoint:
            return round(zone.temp - zone.heat_setpoint, 2)
        if zone.temp > zone.cool_setpoint:
            return round(zone.temp - zone.cool_setpoint, 2)
        return 0.0
    if mode == "cool" and zone.cool_setpoint is not None:
        return round(zone.temp - zone.cool_setpoint, 2)
    if mode == "heat" and zone.heat_setpoint is not None:
        return round(zone.temp - zone.heat_setpoint, 2)
    if zone.target is not None:
        return round(zone.temp - zone.target, 2)
    if zone.heat_setpoint is not None:
        return round(zone.temp - zone.heat_setpoint, 2)
    return None


# ---------------------------------------------------------------- per-device / building state


class _DeviceState:
    """In-memory poll and write tracking for one NuHeat thermostat id."""

    def __init__(self, ident: str) -> None:
        self.id = ident
        self.snapshot: nuheat_api.Snapshot | None = None
        self.last_ack: nuheat_api.Acknowledgement | None = None
        self.last_write_state: str = "idle"
        self.last_attempt: datetime | None = None
        self.error: str | None = None
        self.lock = asyncio.Lock()


class _TekmarWriteTrack:
    """In-memory write acknowledgement/readback tracking for one Tekmar zone or scene."""

    def __init__(self) -> None:
        self.last_ack: tekmar_api.TekmarAcknowledgement | None = None
        self.last_write_state: str = "idle"
        self.error: str | None = None
        self.counted_state: str | None = None


class _TekmarBuildingState:
    """In-memory batched poll cache and write tracking for one Tekmar building."""

    def __init__(self, building_id: str) -> None:
        self.building_id = building_id
        self.snapshot: tekmar_api.TekmarBuildingSnapshot | None = None
        self.last_attempt: datetime | None = None
        self.error: str | None = None
        self.null_status_streak: int = 0
        self.scene_write = _TekmarWriteTrack()
        self.zone_writes: dict[str, _TekmarWriteTrack] = {}
        self.lock = asyncio.Lock()

    def zone_write(self, device_id: str) -> _TekmarWriteTrack:
        track = self.zone_writes.get(device_id)
        if track is None:
            track = self.zone_writes[device_id] = _TekmarWriteTrack()
        return track


# ---------------------------------------------------------------- service


class ClimateService:
    """Multi-provider NuHeat + Tekmar 486 climate helper behind the localhost HTTP API."""

    def __init__(
        self,
        secrets: Path,
        *,
        transport: nuheat_api.Transport | None = None,
        token_provider: Callable[[], str] | None = None,
        refresh: Callable[[str], Mapping[str, Any] | str | None] | None = None,
        tekmar_transport: tekmar_api.TekmarTransport | None = None,
        tekmar_auth: tekmar_api.TekmarAuthSession | None = None,
        tekmar_token_provider: Callable[[], str] | None = None,
        now: Callable[[], datetime] = _utc_now,
        stale_after_s: float = DEFAULT_STALE_S,
        tekmar_stale_after_s: float | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        auto_poll: bool = True,
        background_poll: bool = False,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.secrets = Path(secrets)
        self.transport: nuheat_api.Transport = transport or nuheat_api.HTTPS()
        self.now = now
        self.stale_after_s = stale_after_s
        self.tekmar_stale_after_s = stale_after_s if tekmar_stale_after_s is None else tekmar_stale_after_s
        self.poll_interval_s = poll_interval_s
        self.auto_poll = auto_poll
        self.background_poll = background_poll
        self.log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self._token_store = TokenProvider(self.secrets / OAUTH_FILE, refresh=refresh, now=now) if token_provider is None else None
        self._token_provider: Callable[[], str] = token_provider if token_provider is not None else self._token_store  # type: ignore[assignment]
        self._states: dict[str, _DeviceState] = {}

        self._metrics_lock = threading.Lock()
        self._write_outcomes: dict[tuple[str, str, str], int] = {}
        self._cloud_requests: dict[tuple[str, str], int] = {}

        self._tekmar_injected = (
            tekmar_transport is not None or tekmar_auth is not None or tekmar_token_provider is not None
        )
        self.tekmar_transport: tekmar_api.TekmarTransport = tekmar_transport or tekmar_api.TekmarHTTPS()
        if tekmar_auth is not None:
            self._tekmar_auth: tekmar_api.TekmarAuthSession | None = tekmar_auth
        elif tekmar_token_provider is None:
            self._tekmar_auth = tekmar_api.TekmarAuthSession(
                tekmar_auth_path(self.secrets),
                transport=self.tekmar_transport,
                now=now,
                on_refresh=lambda outcome: self._inc_cloud_request(TEKMAR_PROVIDER, outcome),
            )
        else:
            self._tekmar_auth = None
        self._tekmar_token_provider: Callable[[], str] = (
            tekmar_token_provider if tekmar_token_provider is not None else self._tekmar_auth  # type: ignore[assignment]
        )
        self._tekmar_states: dict[str, _TekmarBuildingState] = {}
        self._tekmar_poll_tasks: dict[str, asyncio.Task[tuple[bool, str | None]]] = {}
        self._bg_poller_task: asyncio.Task[None] | None = None
        self._clients: set[asyncio.StreamWriter] = set()

    # ---- counters ----

    def _inc_write_outcome(self, building: str, zone: str, outcome: str) -> None:
        if outcome not in WRITE_OUTCOMES:
            return
        with self._metrics_lock:
            key = (building, zone, outcome)
            self._write_outcomes[key] = self._write_outcomes.get(key, 0) + 1

    def _inc_cloud_request(self, provider: str, outcome: str) -> None:
        if outcome not in CLOUD_REQUEST_OUTCOMES:
            return
        with self._metrics_lock:
            key = (provider, outcome)
            self._cloud_requests[key] = self._cloud_requests.get(key, 0) + 1

    # ---- NuHeat helpers ----

    def _state(self, ident: str) -> _DeviceState:
        state = self._states.get(ident)
        if state is None:
            state = self._states[ident] = _DeviceState(ident)
        return state

    def _contracts(self) -> dict[str, nuheat_api.DeviceContract]:
        return load_contracts(self.secrets)

    def _client(self, contract: nuheat_api.DeviceContract, *, writes_enabled: bool = False) -> nuheat_api.Client:
        return nuheat_api.Client(
            self.transport,
            self._token_provider,
            contracts=(contract,),
            writes_enabled=writes_enabled,
            now=self.now,
        )

    def _mode_name(self, contract: nuheat_api.DeviceContract | None, mode_raw: int | None) -> str | None:
        if contract is None or mode_raw is None:
            return None
        for name, code in contract.mode_codes.items():
            if code == mode_raw:
                return name
        return None

    def status_payload(
        self,
        ident: str,
        contract: nuheat_api.DeviceContract | None,
        state: _DeviceState,
        *,
        ok: bool = True,
        error: str | None = None,
        indeterminate: bool | None = None,
    ) -> dict[str, Any]:
        snap = state.snapshot
        encoding = contract.temperature_encoding if contract is not None else None
        current_now = self.now()
        stale = True if snap is None else snap.stale(current_now, self.stale_after_s)
        temp_raw = snap.temperature_raw if snap is not None else None
        sp_raw = snap.setpoint_raw if snap is not None else None
        mode_raw = snap.mode_raw if snap is not None else None
        payload: dict[str, Any] = {
            "id": ident,
            "commissioned": contract is not None,
            "online": snap.online if snap is not None else None,
            "heating_call": snap.heating_call if snap is not None else None,
            "temperature_raw": temp_raw,
            "temperature_display": decode_temperature(temp_raw, encoding),
            "setpoint_raw": sp_raw,
            "setpoint_display": decode_temperature(sp_raw, encoding),
            "mode": self._mode_name(contract, mode_raw),
            "mode_raw": mode_raw,
            "hold_until": _iso(snap.hold_until) if snap is not None else None,
            "has_error": snap.has_error if snap is not None else None,
            "stale": stale,
            "received_at": _iso(snap.received_at) if snap is not None else None,
            "time_basis": "cloud_receipt",
            "writable_modes": list(contract.writable_modes) if contract is not None else [],
            "min_raw": contract.minimum_raw if contract is not None else None,
            "max_raw": contract.maximum_raw if contract is not None else None,
            "temperature_encoding": encoding,
            "last_write_state": state.last_write_state,
            "ok": ok,
            "error": error if error is not None else state.error,
        }
        if indeterminate is not None:
            payload["indeterminate"] = indeterminate
        return payload

    def _fetch_sync(self, contract: nuheat_api.DeviceContract) -> nuheat_api.Snapshot:
        client = self._client(contract, writes_enabled=False)
        try:
            snap = client.thermostat(contract.serial)
            self._inc_cloud_request(NUHEAT_PROVIDER, "ok")
            return snap
        except nuheat_api.NuheatError as err:
            self._inc_cloud_request(NUHEAT_PROVIDER, "error")
            if err.code == "unauthorized" and self._token_store is not None and self._token_store.refresh_now():
                self._inc_cloud_request(NUHEAT_PROVIDER, "auth_refresh")
                snap = client.thermostat(contract.serial)
                self._inc_cloud_request(NUHEAT_PROVIDER, "ok")
                return snap
            raise

    async def _poll_locked(self, ident: str, contract: nuheat_api.DeviceContract, state: _DeviceState) -> tuple[bool, str | None]:
        state.last_attempt = self.now()
        try:
            snap = await asyncio.to_thread(self._fetch_sync, contract)
        except nuheat_api.NuheatError as err:
            state.error = err.code
            self.log(f"{ident}: poll failed ({err.code})")
            return False, err.code
        state.snapshot = snap
        state.error = None
        if state.last_ack is not None and state.last_write_state in ("acknowledged", "different"):
            comparison = nuheat_api.compare_readback(state.last_ack, snap, contract, self.now(), self.stale_after_s)
            if comparison == "matches":
                state.last_write_state = "confirmed"
                self._inc_write_outcome(NUHEAT_PROVIDER, ident, "confirmed")
            elif comparison == "different":
                if state.last_write_state != "different":
                    self._inc_write_outcome(NUHEAT_PROVIDER, ident, "different")
                state.last_write_state = "different"
        return True, None

    async def get_device(self, ident: str) -> tuple[int, dict[str, Any]]:
        contract = read_contract(self.secrets, ident)
        if contract is not None:
            state = self._state(ident)
            async with state.lock:
                needs_fetch = self.auto_poll and (
                    state.snapshot is None
                    or state.last_attempt is None
                    or (self.now() - state.last_attempt).total_seconds() >= self.poll_interval_s
                )
                if needs_fetch:
                    ok, err = await self._poll_locked(ident, contract, state)
                    return 200, self.status_payload(ident, contract, state, ok=ok, error=err)
                return 200, self.status_payload(ident, contract, state, ok=state.error is None)

        tekmar_match = self._find_tekmar_zone(ident)
        if tekmar_match is not None:
            return await self.get_tekmar_device(ident)

        state = self._state(ident)
        return 200, self.status_payload(ident, None, state, ok=True, error="not_commissioned")

    async def refresh_device(self, ident: str) -> tuple[int, dict[str, Any]]:
        contract = read_contract(self.secrets, ident)
        if contract is not None:
            state = self._state(ident)
            async with state.lock:
                ok, err = await self._poll_locked(ident, contract, state)
                status = 200 if ok else 502
                return status, self.status_payload(ident, contract, state, ok=ok, error=err)

        tekmar_match = self._find_tekmar_zone(ident)
        if tekmar_match is not None:
            b_contract, _z_contract = tekmar_match
            status, _b_payload = await self.refresh_tekmar_building(b_contract.building_id)
            b_state = self._tekmar_state(b_contract.building_id)
            return status, self.tekmar_zone_payload(
                ident, b_contract, _z_contract, b_state, ok=status == 200, error=b_state.error
            )

        state = self._state(ident)
        return 409, self.status_payload(ident, None, state, ok=False, error="not_commissioned")

    def _write_sync(self, contract: nuheat_api.DeviceContract, mode: str,
                    setpoint_raw: int | None, hold_until: datetime | None) -> nuheat_api.Acknowledgement:
        client = self._client(contract, writes_enabled=True)
        if mode == "Auto":
            return client.auto(contract.serial)
        if mode == "Manual":
            assert setpoint_raw is not None
            return client.manual(contract.serial, setpoint_raw)
        assert setpoint_raw is not None and hold_until is not None
        return client.hold(contract.serial, setpoint_raw, hold_until)

    async def set_mode(self, ident: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        contract = read_contract(self.secrets, ident)
        state = self._state(ident)
        if contract is None:
            return 409, self.status_payload(ident, None, state, ok=False, error="not_commissioned")
        mode = data.get("mode")
        if not isinstance(mode, str) or mode not in nuheat_api.MODES:
            raise HttpError(400, "mode must be one of Auto, Hold, or Manual.")
        if mode not in contract.writable_modes:
            self._inc_write_outcome(NUHEAT_PROVIDER, ident, "refused")
            return 409, self.status_payload(ident, contract, state, ok=False, error="mode_not_writable")

        async with state.lock:
            setpoint_raw: int | None = None
            hold_until: datetime | None = None
            if mode != "Auto":
                if contract.temperature_encoding is None or contract.minimum_raw is None or contract.maximum_raw is None:
                    self._inc_write_outcome(NUHEAT_PROVIDER, ident, "refused")
                    return 409, self.status_payload(ident, contract, state, ok=False, error="temperature_not_verified")
                if "setpoint_raw" in data and data["setpoint_raw"] is not None:
                    raw = data["setpoint_raw"]
                    if type(raw) is not int:
                        raise HttpError(400, "setpoint_raw must be an integer.")
                    setpoint_raw = raw
                elif state.snapshot is not None and state.snapshot.setpoint_raw is not None:
                    setpoint_raw = state.snapshot.setpoint_raw
                else:
                    raise HttpError(400, "setpoint_raw is required for Manual or Hold mode.")
                if not contract.minimum_raw <= setpoint_raw <= contract.maximum_raw:
                    self._inc_write_outcome(NUHEAT_PROVIDER, ident, "refused")
                    raise HttpError(400, f"setpoint_raw must be within verified limits ({contract.minimum_raw}..{contract.maximum_raw}).")
            if mode == "Hold":
                if "hold_until" in data and data["hold_until"] is not None:
                    hold_until = _parse_iso(data["hold_until"])
                else:
                    hold_until = self.now() + timedelta(hours=DEFAULT_HOLD_HOURS)
                delta = (hold_until - self.now()).total_seconds()
                if not math.isfinite(delta) or not 0 < delta <= 23 * 3600:
                    raise HttpError(400, "hold_until must be in the future and within 23 hours.")

            try:
                ack = await asyncio.to_thread(self._write_sync, contract, mode, setpoint_raw, hold_until)
            except ValueError as err:
                self._inc_write_outcome(NUHEAT_PROVIDER, ident, "refused")
                raise HttpError(400, str(err)) from None
            except nuheat_api.NuheatError as err:
                self._inc_cloud_request(NUHEAT_PROVIDER, "error")
                state.error = err.code
                if err.indeterminate:
                    state.last_ack = None
                    state.last_write_state = "indeterminate"
                    self._inc_write_outcome(NUHEAT_PROVIDER, ident, "indeterminate")
                    self.log(f"{ident}: write {mode} indeterminate ({err.code}); not retrying")
                    return 502, self.status_payload(
                        ident, contract, state, ok=False, error=err.code, indeterminate=True,
                    )
                self._inc_write_outcome(NUHEAT_PROVIDER, ident, "failed")
                self.log(f"{ident}: write {mode} failed ({err.code})")
                if err.code == "unauthorized" and self._token_store is not None:
                    with contextlib.suppress(Exception):
                        if await asyncio.to_thread(self._token_store.refresh_now):
                            self._inc_cloud_request(NUHEAT_PROVIDER, "auth_refresh")
                status = 429 if err.code == "rate_limited" else 409 if err.code in ("write_not_configured", "temperature_not_verified") else 400 if err.code == "invalid_request" else 502
                payload = self.status_payload(ident, contract, state, ok=False, error=err.code, indeterminate=False)
                if err.retry_after is not None:
                    payload["retry_after"] = err.retry_after
                return status, payload

            self._inc_cloud_request(NUHEAT_PROVIDER, "ok")
            state.last_ack = ack
            state.last_write_state = "acknowledged"
            state.error = None
            self.log(f"{ident}: write {mode} acknowledged")
            return 200, self.status_payload(ident, contract, state, ok=True, error=None, indeterminate=False)

    # ---- Tekmar helpers ----

    def _tekmar_buildings(self) -> dict[str, tekmar_api.TekmarBuildingContract]:
        return load_tekmar_buildings(self.secrets)

    def _tekmar_state(self, building_id: str) -> _TekmarBuildingState:
        state = self._tekmar_states.get(building_id)
        if state is None:
            state = self._tekmar_states[building_id] = _TekmarBuildingState(building_id)
        return state

    def _find_tekmar_zone(
        self,
        device_id: str,
    ) -> tuple[tekmar_api.TekmarBuildingContract, tekmar_api.TekmarZoneContract] | None:
        for contract in self._tekmar_buildings().values():
            zone = contract.zone_by_id(device_id)
            if zone is not None:
                return contract, zone
        return None

    def tekmar_auth_circuit_open(self) -> bool:
        return bool(self._tekmar_auth is not None and self._tekmar_auth.auth_circuit_open)

    def _tekmar_client(
        self,
        contract: tekmar_api.TekmarBuildingContract,
        *,
        writes_enabled: bool = False,
    ) -> tekmar_api.TekmarClient:
        return tekmar_api.TekmarClient(
            self.tekmar_transport,
            self._tekmar_token_provider,
            contracts=(contract,),
            writes_enabled=writes_enabled,
            now=self.now,
            on_request=lambda outcome: self._inc_cloud_request(TEKMAR_PROVIDER, outcome),
        )

    def _tekmar_poll_sync(self, contract: tekmar_api.TekmarBuildingContract) -> tekmar_api.TekmarBuildingSnapshot:
        client = self._tekmar_client(contract, writes_enabled=False)
        token_before = self._tekmar_auth._access_val if self._tekmar_auth is not None else None
        try:
            return client.poll_building(contract)
        except tekmar_api.TekmarError as err:
            if err.code == "unauthorized" and self._tekmar_auth is not None and not self._tekmar_auth.auth_circuit_open:
                self._tekmar_auth.refresh(force=True, if_token=token_before)
                return client.poll_building(contract)
            raise

    def _reconcile_tekmar_readback(
        self,
        contract: tekmar_api.TekmarBuildingContract,
        state: _TekmarBuildingState,
        snap: tekmar_api.TekmarBuildingSnapshot,
    ) -> None:
        current_now = self.now()
        # Reconcile pending scene write.
        sc = state.scene_write
        if sc.last_ack is not None and sc.last_write_state in ("acknowledged", "different"):
            comp = tekmar_api.compare_tekmar_readback(sc.last_ack, snap, current_now, self.tekmar_stale_after_s)
            if comp == "matches":
                sc.last_write_state = "confirmed"
                if sc.counted_state != "confirmed":
                    self._inc_write_outcome(contract.building_id, "_scene", "confirmed")
                    sc.counted_state = "confirmed"
            elif comp == "different":
                sc.last_write_state = "different"
                if sc.counted_state != "different":
                    self._inc_write_outcome(contract.building_id, "_scene", "different")
                    sc.counted_state = "different"
        # Reconcile pending zone writes.
        for zone_id, track in state.zone_writes.items():
            if track.last_ack is not None and track.last_write_state in ("acknowledged", "different"):
                comp = tekmar_api.compare_tekmar_readback(track.last_ack, snap, current_now, self.tekmar_stale_after_s)
                if comp == "matches":
                    track.last_write_state = "confirmed"
                    if track.counted_state != "confirmed":
                        self._inc_write_outcome(contract.building_id, zone_id, "confirmed")
                        track.counted_state = "confirmed"
                elif comp == "different":
                    track.last_write_state = "different"
                    if track.counted_state != "different":
                        self._inc_write_outcome(contract.building_id, zone_id, "different")
                        track.counted_state = "different"

    async def _poll_tekmar_locked(
        self,
        contract: tekmar_api.TekmarBuildingContract,
        state: _TekmarBuildingState,
    ) -> tuple[bool, str | None]:
        was_missing_or_err = state.snapshot is None or state.error is not None
        state.last_attempt = self.now()
        try:
            snap = await asyncio.to_thread(self._tekmar_poll_sync, contract)
        except tekmar_api.TekmarError as err:
            state.error = err.code
            self.log(f"{contract.building_id}: tekmar poll failed ({err.code})")
            return False, err.code
        prev = state.snapshot
        if snap.online:
            state.null_status_streak = 0
        elif snap.status is None:
            gw_age_s = (
                (snap.received_at - snap.gateway_updated_at).total_seconds()
                if snap.gateway_updated_at is not None
                else None
            )
            gw_fresh = gw_age_s is not None and -60.0 <= gw_age_s <= self.tekmar_stale_after_s
            if (
                prev is not None
                and prev.online
                and state.null_status_streak < 1
                and gw_fresh
                and (snap.system is not None or bool(snap.zones))
            ):
                # Tekmar's /buildings summary intermittently returns status: null for
                # a single poll while the gateway is still updating seconds ago; hold
                # online through one fresh blip and flip offline if it persists.
                state.null_status_streak += 1
                snap = replace(
                    snap,
                    online=True,
                    status=prev.status,
                    zones=tuple(replace(z, online=True) for z in snap.zones),
                )
            else:
                state.null_status_streak += 1
        else:
            state.null_status_streak = 0
        state.snapshot = snap
        state.error = None
        self._reconcile_tekmar_readback(contract, state, snap)
        if was_missing_or_err:
            self.log(f"{contract.building_id}: tekmar poll ok ({len(snap.zones)} zones)")
        return True, None

    def _start_tekmar_poll_task(
        self,
        contract: tekmar_api.TekmarBuildingContract,
        state: _TekmarBuildingState,
    ) -> asyncio.Task[tuple[bool, str | None]]:
        existing = self._tekmar_poll_tasks.get(contract.building_id)
        if existing is not None and not existing.done():
            return existing

        async def _runner() -> tuple[bool, str | None]:
            async with state.lock:
                return await self._poll_tekmar_locked(contract, state)

        task: asyncio.Task[tuple[bool, str | None]] = asyncio.create_task(_runner())
        self._tekmar_poll_tasks[contract.building_id] = task
        return task

    def start_background_poller(self) -> None:
        """Start periodic non-blocking background polling of commissioned Tekmar buildings."""
        if not self.auto_poll or (self._bg_poller_task is not None and not self._bg_poller_task.done()):
            return

        async def _loop() -> None:
            while True:
                contracts = self._tekmar_buildings()
                if contracts:
                    tasks = [
                        self._start_tekmar_poll_task(contract, self._tekmar_state(b_id))
                        for b_id, contract in sorted(contracts.items())
                    ]
                    await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.sleep(max(1.0, float(self.poll_interval_s)))

        self._bg_poller_task = asyncio.create_task(_loop())

    async def _ensure_tekmar_building_polled(
        self,
        contract: tekmar_api.TekmarBuildingContract,
        state: _TekmarBuildingState,
        *,
        force: bool = False,
    ) -> tuple[bool, str | None]:
        if self.background_poll and not force:
            needs_fetch = self.auto_poll and (
                state.snapshot is None
                or state.last_attempt is None
                or (self.now() - state.last_attempt).total_seconds() >= self.poll_interval_s
            )
            if state.snapshot is not None:
                if needs_fetch:
                    self._start_tekmar_poll_task(contract, state)
                return state.error is None, state.error
            if not needs_fetch:
                return state.error is None, state.error
            task = self._start_tekmar_poll_task(contract, state)
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except TimeoutError:
                return True, "initializing"

        async with state.lock:
            needs_fetch = force or (
                self.auto_poll
                and (
                    state.snapshot is None
                    or state.last_attempt is None
                    or (self.now() - state.last_attempt).total_seconds() >= self.poll_interval_s
                )
            )
            if needs_fetch:
                return await self._poll_tekmar_locked(contract, state)
            return state.error is None, state.error

    def tekmar_zone_payload(
        self,
        device_id: str,
        contract: tekmar_api.TekmarBuildingContract | None,
        zone_contract: tekmar_api.TekmarZoneContract | None,
        state: _TekmarBuildingState | None,
        *,
        ok: bool = True,
        error: str | None = None,
        indeterminate: bool | None = None,
    ) -> dict[str, Any]:
        snap = state.snapshot if state is not None else None
        zone_snap = snap.zone_by_id(device_id) if snap is not None else None
        zone_missing = snap is not None and zone_snap is None and zone_contract is not None
        track = state.zone_write(device_id) if state is not None else _TekmarWriteTrack()
        current_now = self.now()
        stale = True if zone_snap is None else zone_snap.stale(current_now, self.tekmar_stale_after_s)
        unit = zone_snap.unit if zone_snap is not None else (snap.units if snap is not None else None)
        active_sp = None
        if zone_snap is not None:
            mode_low = (zone_snap.mode or "").lower()
            if mode_low == "cool" and zone_snap.cool_setpoint is not None:
                active_sp = zone_snap.cool_setpoint
            elif zone_snap.heat_setpoint is not None:
                active_sp = zone_snap.heat_setpoint
            else:
                active_sp = zone_snap.target
        writes_allowed = bool(
            contract is not None and contract.writes_enabled and zone_contract is not None and zone_contract.writes_enabled
        )
        zone_online: bool | None = (
            zone_snap.online if zone_snap is not None else (False if zone_missing else None)
        )
        zone_error = (
            error
            if error is not None
            else (track.error or (state.error if state is not None else None) or ("zone_not_reported" if zone_missing else None))
        )
        payload: dict[str, Any] = {
            "id": device_id,
            "provider": TEKMAR_PROVIDER,
            "building": contract.building_id if contract is not None else None,
            "commissioned": contract is not None and zone_contract is not None,
            "addr": zone_contract.addr if zone_contract is not None else (zone_snap.addr if zone_snap else None),
            "name": zone_snap.name if zone_snap is not None else None,
            "product": zone_snap.product if zone_snap is not None else None,
            "online": zone_online,
            "temp": zone_snap.temp if zone_snap is not None else None,
            "temperature_display": zone_snap.temp if zone_snap is not None else None,
            "floor_temp": zone_snap.floor_temp if zone_snap is not None else None,
            "humidity": zone_snap.humidity if zone_snap is not None else None,
            "target": zone_snap.target if zone_snap is not None else None,
            "heat_setpoint": zone_snap.heat_setpoint if zone_snap is not None else None,
            "cool_setpoint": zone_snap.cool_setpoint if zone_snap is not None else None,
            "floor_setpoint": zone_snap.floor_setpoint if zone_snap is not None else None,
            "setpoint_display": active_sp,
            "unit": unit,
            "mode": zone_snap.mode if zone_snap is not None else None,
            "fan_mode": zone_snap.fan_mode if zone_snap is not None else None,
            "fan_modes": list(zone_snap.fan_modes) if zone_snap is not None else [],
            "fan_active": zone_snap.fan_active if zone_snap is not None else None,
            "demand": zone_snap.demand if zone_snap is not None else None,
            "heating_call": zone_snap.heating_call if zone_snap is not None else None,
            "cooling_call": zone_snap.cooling_call if zone_snap is not None else None,
            "schedule": zone_snap.schedule if zone_snap is not None else None,
            "event": zone_snap.event if zone_snap is not None else None,
            "has_error": zone_snap.has_error if zone_snap is not None else None,
            "error_text": zone_snap.error_text if zone_snap is not None else None,
            "stale": stale,
            "gateway_updated_at": _iso(zone_snap.gateway_updated_at) if zone_snap is not None else None,
            "received_at": _iso(zone_snap.received_at) if zone_snap is not None else None,
            "time_basis": "cloud_receipt",
            "writes_enabled": writes_allowed,
            "writable_modes": list(zone_contract.writable_modes) if zone_contract is not None else [],
            "hard_min": zone_contract.hard_min if zone_contract is not None else None,
            "hard_max": zone_contract.hard_max if zone_contract is not None else None,
            "hard_floor_min": zone_contract.hard_floor_min if zone_contract is not None else None,
            "hard_floor_max": zone_contract.hard_floor_max if zone_contract is not None else None,
            "last_write_state": track.last_write_state,
            "ok": ok,
            "error": zone_error,
        }
        if indeterminate is not None:
            payload["indeterminate"] = indeterminate
        return payload

    def tekmar_building_payload(
        self,
        contract: tekmar_api.TekmarBuildingContract,
        state: _TekmarBuildingState,
        *,
        ok: bool = True,
        error: str | None = None,
        indeterminate: bool | None = None,
    ) -> dict[str, Any]:
        snap = state.snapshot
        current_now = self.now()
        stale = True if snap is None else snap.stale(current_now, self.tekmar_stale_after_s)
        system_dict: dict[str, Any] | None = None
        if snap is not None and snap.system is not None:
            sys_snap = snap.system
            system_dict = {
                "product": sys_snap.product,
                "version": sys_snap.version,
                "gateway_time": _iso(sys_snap.gateway_time),
                "outdoor": sys_snap.outdoor,
                "outdoor_sensor_error": sys_snap.outdoor_sensor_error,
                "schematic": sys_snap.schematic,
                "transfer": sys_snap.transfer,
                "scene": sys_snap.scene,
                "scene_enum": list(sys_snap.scene_enum),
                "settings": dict(sys_snap.settings),
                "loops": [
                    {
                        "name": loop.name,
                        "demand": loop.demand,
                        "output_pct": loop.output_pct,
                        "output_ratio": loop.output_ratio,
                        "target": loop.target,
                        "supply": loop.supply,
                        "return": loop.return_temp,
                        "delta_t": loop.delta_t,
                        "pump": loop.pump,
                        "pump_basis": loop.pump_basis,
                    }
                    for loop in sys_snap.loops
                ],
                "boilers": [
                    {
                        "name": boiler.name,
                        "type": boiler.boiler_type,
                        "demand": boiler.demand,
                        "status": boiler.status,
                        "output_pct": boiler.output_pct,
                        "output_ratio": boiler.output_ratio,
                        "outlet": boiler.outlet,
                        "inlet": boiler.inlet,
                        "pump": boiler.pump,
                        "pump_basis": boiler.pump_basis,
                        "runtime_hours": boiler.runtime_hours,
                        "runtime_basis": boiler.runtime_basis,
                    }
                    for boiler in sys_snap.boilers
                ],
                "tanks": [
                    {
                        "name": tank.name,
                        "target": tank.target,
                        "temp": tank.temp,
                        "demand": tank.demand,
                        "pump": tank.pump,
                        "pump_basis": tank.pump_basis,
                    }
                    for tank in sys_snap.tanks
                ],
            }

        zones_dict: dict[str, Any] = {}
        for z_contract in contract.zones:
            zones_dict[z_contract.device_id] = self.tekmar_zone_payload(
                z_contract.device_id,
                contract,
                z_contract,
                state,
                ok=ok,
                error=error,
            )

        payload: dict[str, Any] = {
            "id": contract.building_id,
            "provider": TEKMAR_PROVIDER,
            "commissioned": True,
            "name": snap.name if snap is not None else None,
            "status": snap.status if snap is not None else ("initializing" if error == "initializing" else None),
            "online": snap.online if snap is not None else (None if error == "initializing" else False),
            "revision": snap.revision if snap is not None else None,
            "level": snap.level if snap is not None else None,
            "units": snap.units if snap is not None else None,
            "stale": stale,
            "gateway_updated_at": _iso(snap.gateway_updated_at) if snap is not None else None,
            "received_at": _iso(snap.received_at) if snap is not None else None,
            "time_basis": "cloud_receipt",
            "writes_enabled": contract.writes_enabled,
            "writable_scenes": list(contract.writable_scenes),
            "scene": snap.system.scene if (snap is not None and snap.system is not None) else None,
            "scene_enum": list(snap.system.scene_enum) if (snap is not None and snap.system is not None) else [],
            "scene_write_state": state.scene_write.last_write_state,
            "auth_circuit_open": self.tekmar_auth_circuit_open(),
            "system": system_dict,
            "zones": zones_dict,
            "errors": [
                {
                    "name": e.name,
                    "type": e.error_type,
                    "desc": e.desc,
                    "time": _iso(e.time),
                }
                for e in (snap.errors if snap is not None else ())
            ],
            "error_history": [
                {
                    "name": e.name,
                    "type": e.error_type,
                    "desc": e.desc,
                    "time": _iso(e.time),
                }
                for e in (snap.error_history if snap is not None else ())
            ],
            "alerts": list(snap.alerts) if (snap is not None and snap.alerts is not None) else None,
            "ok": ok,
            "error": error if error is not None else state.error,
        }
        if indeterminate is not None:
            payload["indeterminate"] = indeterminate
        return payload

    async def get_tekmar_overview(self) -> tuple[int, dict[str, Any]]:
        contracts = self._tekmar_buildings()
        items = sorted(contracts.items())
        if len(items) > 1 and self.background_poll:
            results = await asyncio.gather(
                *(
                    self._ensure_tekmar_building_polled(contract, self._tekmar_state(b_id), force=False)
                    for b_id, contract in items
                )
            )
        else:
            results = [
                await self._ensure_tekmar_building_polled(contract, self._tekmar_state(b_id), force=False)
                for b_id, contract in items
            ]
        buildings_out: dict[str, Any] = {}
        all_ok = True
        for (b_id, contract), (ok, err) in zip(items, results, strict=True):
            state = self._tekmar_state(b_id)
            if not ok:
                all_ok = False
            buildings_out[b_id] = self.tekmar_building_payload(contract, state, ok=ok, error=err)
        return 200, {
            "ok": all_ok and not self.tekmar_auth_circuit_open(),
            "provider": TEKMAR_PROVIDER,
            "auth_circuit_open": self.tekmar_auth_circuit_open(),
            "buildings": buildings_out,
            "received_at": _iso(self.now()),
            "time_basis": "cloud_receipt",
        }

    async def get_tekmar_building(self, building_id: str) -> tuple[int, dict[str, Any]]:
        contract = read_tekmar_building(self.secrets, building_id)
        if contract is None:
            return 404, {
                "id": building_id,
                "provider": TEKMAR_PROVIDER,
                "commissioned": False,
                "ok": False,
                "error": "not_commissioned",
            }
        state = self._tekmar_state(building_id)
        ok, err = await self._ensure_tekmar_building_polled(contract, state, force=False)
        return 200, self.tekmar_building_payload(contract, state, ok=ok, error=err)

    async def refresh_tekmar_building(self, building_id: str) -> tuple[int, dict[str, Any]]:
        contract = read_tekmar_building(self.secrets, building_id)
        if contract is None:
            return 409, {
                "id": building_id,
                "provider": TEKMAR_PROVIDER,
                "commissioned": False,
                "ok": False,
                "error": "not_commissioned",
            }
        state = self._tekmar_state(building_id)
        ok, err = await self._ensure_tekmar_building_polled(contract, state, force=True)
        status = 200 if ok else (503 if err == "auth_circuit_open" else 502)
        return status, self.tekmar_building_payload(contract, state, ok=ok, error=err)

    async def set_tekmar_scene(self, building_id: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        contract = read_tekmar_building(self.secrets, building_id)
        if contract is None:
            return 409, {
                "id": building_id,
                "provider": TEKMAR_PROVIDER,
                "commissioned": False,
                "ok": False,
                "error": "not_commissioned",
            }
        scene = data.get("scene")
        if not isinstance(scene, str) or not scene.strip() or len(scene.strip()) > 32:
            raise HttpError(400, "scene must be a non-empty string.")
        scene = scene.strip()
        state = self._tekmar_state(building_id)

        async with state.lock:
            if not contract.writes_enabled:
                self._inc_write_outcome(building_id, "_scene", "refused")
                return 409, self.tekmar_building_payload(contract, state, ok=False, error="writes_disabled")
            if not contract.writable_scenes or scene not in contract.writable_scenes:
                self._inc_write_outcome(contract.building_id, "_scene", "refused")
                return 409, self.tekmar_building_payload(contract, state, ok=False, error="scene_not_writable")
            if (
                state.snapshot is not None
                and state.snapshot.system is not None
                and state.snapshot.system.scene_enum
                and scene not in state.snapshot.system.scene_enum
            ):
                self._inc_write_outcome(building_id, "_scene", "refused")
                raise HttpError(400, f"scene must be one of: {', '.join(state.snapshot.system.scene_enum)}")

            client = self._tekmar_client(contract, writes_enabled=True)
            try:
                ack = await asyncio.to_thread(client.set_scene, building_id, scene)
            except ValueError as err:
                self._inc_write_outcome(building_id, "_scene", "refused")
                raise HttpError(400, str(err)) from None
            except tekmar_api.TekmarError as err:
                state.scene_write.error = err.code
                if err.indeterminate:
                    state.scene_write.last_ack = None
                    state.scene_write.last_write_state = "indeterminate"
                    state.scene_write.counted_state = None
                    self._inc_write_outcome(building_id, "_scene", "indeterminate")
                    self.log(f"{building_id}: scene write indeterminate ({err.code}); not retrying")
                    return 502, self.tekmar_building_payload(
                        contract, state, ok=False, error=err.code, indeterminate=True
                    )
                outcome = "refused" if err.code in ("write_not_configured", "scene_not_writable", "forbidden") else "failed"
                self._inc_write_outcome(building_id, "_scene", outcome)
                self.log(f"{building_id}: scene write failed ({err.code})")
                if err.code == "unauthorized" and self._tekmar_auth is not None and not self._tekmar_auth.auth_circuit_open:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(self._tekmar_auth.refresh, force=True)
                status = (
                    429 if err.code == "rate_limited"
                    else 503 if err.code == "auth_circuit_open"
                    else 409 if err.code in ("write_not_configured", "scene_not_writable")
                    else 400 if err.code == "invalid_request"
                    else 502
                )
                return status, self.tekmar_building_payload(
                    contract, state, ok=False, error=err.code, indeterminate=False
                )

            state.scene_write.last_ack = ack
            state.scene_write.last_write_state = "acknowledged"
            state.scene_write.counted_state = None
            state.scene_write.error = None
            self.log(f"{building_id}: scene write acknowledged")
            return 200, self.tekmar_building_payload(contract, state, ok=True, error=None, indeterminate=False)

    async def get_tekmar_device(self, device_id: str) -> tuple[int, dict[str, Any]]:
        match = self._find_tekmar_zone(device_id)
        if match is None:
            return 200, self.tekmar_zone_payload(device_id, None, None, None, ok=True, error="not_commissioned")
        contract, z_contract = match
        state = self._tekmar_state(contract.building_id)
        ok, err = await self._ensure_tekmar_building_polled(contract, state, force=False)
        return 200, self.tekmar_zone_payload(device_id, contract, z_contract, state, ok=ok, error=err)

    async def command_tekmar_device(self, device_id: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        match = self._find_tekmar_zone(device_id)
        if match is None:
            return 409, self.tekmar_zone_payload(device_id, None, None, None, ok=False, error="not_commissioned")
        contract, z_contract = match
        state = self._tekmar_state(contract.building_id)

        allowed = {"mode", "heat_setpoint", "cool_setpoint", "floor_setpoint", "fan", "fan_mode", "hum", "dehum"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise HttpError(400, f"unknown command field(s): {', '.join(unknown)}")
        mode = data.get("mode")
        heat_sp = data.get("heat_setpoint")
        cool_sp = data.get("cool_setpoint")
        floor_sp = data.get("floor_setpoint")
        fan = data.get("fan") if data.get("fan") is not None else data.get("fan_mode")
        hum = data.get("hum")
        dehum = data.get("dehum")
        if all(v is None for v in (mode, heat_sp, cool_sp, floor_sp, fan, hum, dehum)):
            raise HttpError(400, "command must include at least one of mode, heat_setpoint, cool_setpoint, or floor_setpoint.")

        # Validate primitive types before acquiring lock or touching cloud.
        if mode is not None and (not isinstance(mode, str) or not mode.strip()):
            raise HttpError(400, "mode must be a non-empty string.")
        if fan is not None and (not isinstance(fan, str) or not fan.strip()):
            raise HttpError(400, "fan must be a non-empty string.")
        for label, val in (("heat_setpoint", heat_sp), ("cool_setpoint", cool_sp), ("floor_setpoint", floor_sp), ("hum", hum), ("dehum", dehum)):
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val))):
                raise HttpError(400, f"{label} must be a finite number.")

        async with state.lock:
            track = state.zone_write(device_id)
            if not contract.writes_enabled or not z_contract.writes_enabled:
                self._inc_write_outcome(contract.building_id, device_id, "refused")
                return 409, self.tekmar_zone_payload(
                    device_id, contract, z_contract, state, ok=False, error="writes_disabled"
                )
            mode_canonical: str | None = None
            if mode is not None:
                by_low = {m.lower(): m for m in z_contract.writable_modes}
                mode_canonical = by_low.get(mode.strip().lower())
                if mode_canonical is None:
                    self._inc_write_outcome(contract.building_id, device_id, "refused")
                    return 409, self.tekmar_zone_payload(
                        device_id, contract, z_contract, state, ok=False, error="mode_not_writable"
                    )
            for label, val in (("heat_setpoint", heat_sp), ("cool_setpoint", cool_sp)):
                if val is not None:
                    if z_contract.hard_min is None or z_contract.hard_max is None:
                        self._inc_write_outcome(contract.building_id, device_id, "refused")
                        return 409, self.tekmar_zone_payload(
                            device_id, contract, z_contract, state, ok=False, error="limits_not_configured"
                        )
                    if not z_contract.hard_min <= float(val) <= z_contract.hard_max:
                        self._inc_write_outcome(contract.building_id, device_id, "refused")
                        raise HttpError(
                            400,
                            f"{label} must be within hard limits ({z_contract.hard_min}..{z_contract.hard_max}).",
                        )
            if heat_sp is not None and cool_sp is not None and float(heat_sp) > float(cool_sp):
                self._inc_write_outcome(contract.building_id, device_id, "refused")
                raise HttpError(400, "heat_setpoint must be <= cool_setpoint.")
            if floor_sp is not None:
                if z_contract.hard_floor_max is None:
                    self._inc_write_outcome(contract.building_id, device_id, "refused")
                    return 409, self.tekmar_zone_payload(
                        device_id, contract, z_contract, state, ok=False, error="floor_limit_not_configured"
                    )
                floor_min = (
                    z_contract.hard_floor_min
                    if z_contract.hard_floor_min is not None
                    else (z_contract.hard_min if z_contract.hard_min is not None else 0.0)
                )
                if not floor_min <= float(floor_sp) <= z_contract.hard_floor_max:
                    self._inc_write_outcome(contract.building_id, device_id, "refused")
                    raise HttpError(
                        400,
                        f"floor_setpoint must be within hard limits ({floor_min}..{z_contract.hard_floor_max}).",
                    )

            fan_wire: str | None = None
            if isinstance(fan, str):
                fan_clean = fan.strip()
                fan_low = fan_clean.lower()
                cached_z = state.snapshot.zone_by_id(device_id) if state.snapshot is not None else None
                fan_spec = cached_z.settings.get("fan") if cached_z is not None else None
                if fan_spec is not None and fan_spec.enum_values:
                    if fan_low in fan_spec.enum_values:
                        fan_wire = fan_spec.enum_values[fan_low]
                    elif fan_low == "off" and "auto" in fan_spec.enum_values:
                        fan_wire = fan_spec.enum_values["auto"]
                    elif fan_low == "auto" and "off" in fan_spec.enum_values:
                        fan_wire = fan_spec.enum_values["off"]
                    elif fan_low == "on" and fan_spec.maximum is not None:
                        fan_wire = tekmar_api._format_plain_value(fan_spec.maximum)
                    else:
                        fan_wire = fan_clean
                elif fan_low in ("off", "auto"):
                    fan_wire = "0"
                elif fan_low == "on":
                    fan_wire = "100"
                else:
                    fan_wire = fan_clean
            client = self._tekmar_client(contract, writes_enabled=True)
            try:
                ack = await asyncio.to_thread(
                    client.set_device_command,
                    contract.building_id,
                    device_id,
                    mode=mode_canonical,
                    heat_setpoint=float(heat_sp) if heat_sp is not None else None,
                    cool_setpoint=float(cool_sp) if cool_sp is not None else None,
                    floor_setpoint=float(floor_sp) if floor_sp is not None else None,
                    fan=fan_wire,
                    hum=float(hum) if hum is not None else None,
                    dehum=float(dehum) if dehum is not None else None,
                )
            except ValueError as err:
                self._inc_write_outcome(contract.building_id, device_id, "refused")
                raise HttpError(400, str(err)) from None
            except tekmar_api.TekmarError as err:
                track.error = err.code
                if err.indeterminate:
                    track.last_ack = None
                    track.last_write_state = "indeterminate"
                    track.counted_state = None
                    self._inc_write_outcome(contract.building_id, device_id, "indeterminate")
                    self.log(f"{device_id}: tekmar command indeterminate ({err.code}); not retrying")
                    return 502, self.tekmar_zone_payload(
                        device_id, contract, z_contract, state, ok=False, error=err.code, indeterminate=True
                    )
                outcome = (
                    "refused"
                    if err.code in ("write_not_configured", "mode_not_writable", "limits_not_configured", "floor_limit_not_configured", "forbidden")
                    else "failed"
                )
                self._inc_write_outcome(contract.building_id, device_id, outcome)
                self.log(f"{device_id}: tekmar command failed ({err.code})")
                if err.code == "unauthorized" and self._tekmar_auth is not None and not self._tekmar_auth.auth_circuit_open:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(self._tekmar_auth.refresh, force=True)
                status = (
                    429 if err.code == "rate_limited"
                    else 503 if err.code == "auth_circuit_open"
                    else 409 if err.code in ("write_not_configured", "mode_not_writable", "limits_not_configured", "floor_limit_not_configured")
                    else 400 if err.code == "invalid_request"
                    else 502
                )
                payload = self.tekmar_zone_payload(
                    device_id, contract, z_contract, state, ok=False, error=err.code, indeterminate=False
                )
                if err.retry_after is not None:
                    payload["retry_after"] = err.retry_after
                return status, payload

            track.last_ack = ack
            track.last_write_state = "acknowledged"
            track.counted_state = None
            track.error = None
            self.log(f"{device_id}: tekmar command acknowledged")
            return 200, self.tekmar_zone_payload(
                device_id, contract, z_contract, state, ok=True, error=None, indeterminate=False
            )

    # ---- Tekmar provider auth & house sync (loopback only) ----

    def get_tekmar_auth(self) -> tuple[int, dict[str, Any]]:
        if self._tekmar_auth is not None:
            info = self._tekmar_auth.status_summary()
        else:
            info = {
                "configured": True,
                "email_masked": None,
                "has_credentials": False,
                "has_token": True,
                "token_valid": True,
                "expires_at": None,
                "auth_circuit_open": False,
                "consecutive_failures": 0,
            }
        contracts = self._tekmar_buildings()
        last_error: str | None = None
        for b_id in sorted(contracts):
            st = self._tekmar_states.get(b_id)
            if st is not None and st.error and st.error != "initializing":
                last_error = st.error
                break
        return 200, {
            "ok": True,
            "provider": TEKMAR_PROVIDER,
            **info,
            "last_error": last_error,
            "buildings_commissioned": sorted(contracts),
        }

    def _verify_and_stage_tekmar_auth_sync(
        self,
        email: str | None,
        password: str | None,
        access_value: str | None,
        *,
        verify: bool,
    ) -> dict[str, Any]:
        if not verify:
            write_tekmar_auth(self.secrets, email=email, password=password, access_value=access_value)
            return {"verified": False, "buildings_discovered": None}
        tmp_dir = Path(tempfile.mkdtemp(prefix="thermite-tekmar-verify-"))
        try:
            os.chmod(tmp_dir, 0o700)
            tmp_auth_path = write_tekmar_auth(tmp_dir, email=email, password=password, access_value=access_value)
            test_session = tekmar_api.TekmarAuthSession(
                tmp_auth_path,
                transport=self.tekmar_transport,
                now=self.now,
            )
            client = tekmar_api.TekmarClient(
                self.tekmar_transport,
                test_session,
                writes_enabled=False,
                now=self.now,
            )
            acct = client.account()
            raw_buildings = client.buildings()
            # Copy the verified auth file (including fresh Bearer token & cookies) atomically.
            verified_payload = json.loads(tmp_auth_path.read_text(encoding="utf-8"))
            if not isinstance(verified_payload, dict):
                raise tekmar_api.TekmarError("authorization_failed")
            _write_private_json(tekmar_auth_path(self.secrets), verified_payload)
            return {"verified": True, "units": acct.units, "buildings_discovered": len(raw_buildings)}
        finally:
            for root_p, dirs_p, files_p in os.walk(tmp_dir, topdown=False):
                for fn in files_p:
                    with contextlib.suppress(OSError):
                        os.unlink(Path(root_p) / fn)
                for dn in dirs_p:
                    with contextlib.suppress(OSError):
                        os.rmdir(Path(root_p) / dn)
            with contextlib.suppress(OSError):
                os.rmdir(tmp_dir)

    async def set_tekmar_auth(self, data: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        unknown = set(data) - {"email", "password", "access_token", "verify"}
        if unknown:
            raise HttpError(400, f"Unknown field(s): {', '.join(sorted(unknown))}.")
        raw_email = data.get("email")
        raw_pass = data.get("password")
        raw_tok = data.get("access_token")
        verify = data.get("verify", True)
        if not isinstance(verify, bool):
            raise HttpError(400, "verify must be a boolean.")
        email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None
        password = raw_pass if isinstance(raw_pass, str) and raw_pass else None
        access_val = raw_tok.strip() if isinstance(raw_tok, str) and raw_tok.strip() else None
        if email is not None and len(email) > 320:
            raise HttpError(400, "email is too long.")
        if password is not None and len(password) > 1024:
            raise HttpError(400, "password is too long.")
        if access_val is not None and len(access_val) > 4096:
            raise HttpError(400, "access_token is too long.")
        if (email is None) != (password is None) and access_val is None:
            raise HttpError(400, "both email and password are required.")
        if email is None and password is None and access_val is None:
            raise HttpError(400, "provide email and password (or access_token).")

        try:
            ver_info = await asyncio.to_thread(
                self._verify_and_stage_tekmar_auth_sync,
                email,
                password,
                access_val,
                verify=verify,
            )
        except tekmar_api.TekmarError as err:
            self.log(f"tekmar auth update rejected ({err.code})")
            status = 401 if err.code in ("authorization_failed", "unauthorized", "auth_circuit_open") else 502
            return status, {"ok": False, "error": err.code}
        except ValueError as err:
            raise HttpError(400, str(err)) from None

        if self._tekmar_auth is not None:
            self._tekmar_auth.reload_now()
        self.log("tekmar auth credentials updated")

        contracts = self._tekmar_buildings()
        if contracts:
            async def _refresh_one(b_id: str, contract: tekmar_api.TekmarBuildingContract) -> None:
                st = self._tekmar_state(b_id)
                async with st.lock:
                    st.error = None
                    await self._poll_tekmar_locked(contract, st)

            await asyncio.gather(
                *(_refresh_one(b_id, contract) for b_id, contract in sorted(contracts.items())),
                return_exceptions=True,
            )

        _, summary = self.get_tekmar_auth()
        summary["verified"] = bool(ver_info.get("verified"))
        if ver_info.get("buildings_discovered") is not None:
            summary["buildings_discovered"] = ver_info["buildings_discovered"]
        return 200, summary

    def _discover_tekmar_cloud_sync(self) -> list[dict[str, Any]]:
        client = tekmar_api.TekmarClient(
            self.tekmar_transport,
            self._tekmar_token_provider,
            writes_enabled=False,
            now=self.now,
            on_request=lambda outcome: self._inc_cloud_request(TEKMAR_PROVIDER, outcome),
        )
        acct = client.account()
        raw_buildings = client.buildings()
        out: list[dict[str, Any]] = []
        for idx, row in enumerate(raw_buildings, start=1):
            uid = row.get("uuid")
            if not isinstance(uid, str) or not uid.strip():
                continue
            uid = uid.strip()
            slug = re.sub(r"[^a-z0-9]+", "_", str(row.get("name") or "").strip().lower()).strip("_") or f"building_{idx}"
            if not slug[0].isalpha():
                slug = f"building_{idx}"
            temp_contract = tekmar_api.TekmarBuildingContract(
                building_id=slug[:48],
                building_uuid=uid,
                writes_enabled=False,
                zones=(),
            )
            snap = client.poll_building(temp_contract, account_units=acct.units, building_summary=row)
            out.append({
                "suggested_id": slug[:48],
                "name": snap.name,
                "uuid": uid,
                "uuid_suffix": uid[-4:] if len(uid) >= 4 else uid,
                "zones": [{"addr": z.addr, "name": z.name} for z in snap.zones],
            })
        return out

    async def sync_tekmar_buildings(self, data: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        unknown = set(data) - {"buildings", "discover", "dry_run"}
        if unknown:
            raise HttpError(400, f"Unknown field(s): {', '.join(sorted(unknown))}.")
        raw_buildings = data.get("buildings")
        if not isinstance(raw_buildings, list):
            raise HttpError(400, "buildings must be a list.")
        discover = bool(data.get("discover", False))
        dry_run = bool(data.get("dry_run", False))

        existing = self._tekmar_buildings()
        parsed_specs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in raw_buildings:
            if not isinstance(entry, Mapping):
                raise HttpError(400, "each building entry must be an object.")
            b_id = entry.get("building_id")
            if not isinstance(b_id, str) or not DEVICE_ID.fullmatch(b_id):
                raise HttpError(400, f"invalid building_id: {b_id!r}")
            if b_id in seen_ids:
                raise HttpError(400, f"duplicate building_id: {b_id!r}")
            seen_ids.add(b_id)
            raw_zones = entry.get("zones")
            if not isinstance(raw_zones, list):
                raise HttpError(400, f"zones for {b_id!r} must be a list.")
            try:
                zones = tuple(tekmar_api.TekmarZoneContract.from_dict(z) for z in raw_zones)
            except (ValueError, TypeError) as err:
                raise HttpError(400, f"invalid zone contract in {b_id!r}: {err}") from None
            raw_scenes = entry.get("writable_scenes")
            if raw_scenes is None:
                raw_scenes = []
            if not isinstance(raw_scenes, list) or not all(isinstance(s, str) and s.strip() for s in raw_scenes):
                raise HttpError(400, f"writable_scenes for {b_id!r} must be a list of strings.")
            uid_override = entry.get("building_uuid")
            if uid_override is not None and (not isinstance(uid_override, str) or not uid_override.strip()):
                raise HttpError(400, f"invalid building_uuid for {b_id!r}.")
            parsed_specs.append({
                "building_id": b_id,
                "gateway_name": str(entry["gateway_name"]) if isinstance(entry.get("gateway_name"), str) else None,
                "writes_enabled": bool(entry.get("writes_enabled", False)),
                "writable_scenes": tuple(s.strip() for s in raw_scenes),
                "zones": zones,
                "building_uuid": uid_override.strip() if isinstance(uid_override, str) else None,
            })

        need_discover = discover or any(
            spec["building_uuid"] is None and spec["building_id"] not in existing
            for spec in parsed_specs
        )
        cloud_buildings: list[dict[str, Any]] = []
        if need_discover:
            if self._tekmar_auth is not None and not self._tekmar_auth.status_summary().get("configured"):
                return 409, {"ok": False, "error": "tekmar_auth_required"}
            try:
                cloud_buildings = await asyncio.to_thread(self._discover_tekmar_cloud_sync)
            except tekmar_api.TekmarError as err:
                status = 401 if err.code in ("authorization_failed", "unauthorized", "auth_circuit_open") else 502
                return status, {"ok": False, "error": err.code}

        taken_uuids: set[str] = {
            spec["building_uuid"] for spec in parsed_specs if spec["building_uuid"]
        }
        for b_id, contract in existing.items():
            if b_id not in seen_ids:
                taken_uuids.add(contract.building_uuid)

        planned: list[dict[str, Any]] = []
        to_write: list[tekmar_api.TekmarBuildingContract] = []
        for spec in parsed_specs:
            b_id = spec["building_id"]
            ex = existing.get(b_id)
            warnings: list[str] = []
            matched_cloud: str | None = None
            if spec["building_uuid"] is not None:
                chosen_uuid = spec["building_uuid"]
                uuid_source = "override"
            elif ex is not None and not discover:
                chosen_uuid = ex.building_uuid
                uuid_source = "preserved"
            else:
                try:
                    matched_cb, missing_addrs = tekmar_api.match_cloud_building(
                        b_id,
                        [z.addr for z in spec["zones"]],
                        spec["gateway_name"],
                        cloud_buildings,
                        taken_uuids,
                    )
                except ValueError as err:
                    raise HttpError(409, str(err)) from None
                matched_cloud = str(matched_cb.get("name") or matched_cb.get("suggested_id") or "")
                if missing_addrs:
                    warnings.append(f"addresses not seen on cloud: {', '.join(missing_addrs)}")
                chosen_uuid = str(matched_cb["uuid"])
                taken_uuids.add(chosen_uuid)
                uuid_source = "discovered"

            try:
                desired = tekmar_api.TekmarBuildingContract(
                    building_id=b_id,
                    building_uuid=chosen_uuid,
                    writes_enabled=spec["writes_enabled"],
                    writable_scenes=spec["writable_scenes"],
                    zones=spec["zones"],
                )
            except ValueError as err:
                raise HttpError(400, str(err)) from None

            if ex is None:
                action = "create"
            elif ex.to_dict() != desired.to_dict():
                action = "update"
            else:
                action = "unchanged"
            if action != "unchanged":
                to_write.append(desired)
            planned.append({
                "building": b_id,
                "action": action,
                "uuid_source": uuid_source,
                "matched_cloud": matched_cloud,
                "writes_enabled": desired.writes_enabled,
                "writable_scenes": list(desired.writable_scenes),
                "zone_count": len(desired.zones),
                "writable_zones": [z.device_id for z in desired.zones if z.writes_enabled],
                "warnings": warnings,
                "refreshed": False,
            })

        changed = [item["building"] for item in planned if item["action"] != "unchanged"]
        if not dry_run and to_write:
            for contract in to_write:
                write_tekmar_building(self.secrets, contract)
            self.log(f"tekmar sync updated buildings: {', '.join(changed)}")

            async def _refresh_synced(item: dict[str, Any], contract: tekmar_api.TekmarBuildingContract) -> None:
                st = self._tekmar_state(contract.building_id)
                async with st.lock:
                    ok_poll, _ = await self._poll_tekmar_locked(contract, st)
                    item["refreshed"] = ok_poll

            by_bid = {c.building_id: c for c in to_write}
            await asyncio.gather(
                *(_refresh_synced(item, by_bid[item["building"]]) for item in planned if item["building"] in by_bid),
                return_exceptions=True,
            )

        return 200, {
            "ok": True,
            "dry_run": dry_run,
            "changed": changed,
            "buildings": planned,
        }

    # ---- Prometheus /metrics ----

    async def render_metrics(self) -> str:
        nuheat_contracts = self._contracts()
        tekmar_contracts = self._tekmar_buildings()

        # Respect per-building poll cache when scraping /metrics.
        for b_id, contract in sorted(tekmar_contracts.items()):
            state = self._tekmar_state(b_id)
            await self._ensure_tekmar_building_polled(contract, state, force=False)

        samples: list[tuple[str, dict[str, str], float]] = []
        samples.append(("thermite_climate_helper_up", {}, 1.0))

        tekmar_active = (
            bool(tekmar_contracts)
            or self._tekmar_injected
            or tekmar_auth_path(self.secrets).exists()
            or self.tekmar_auth_circuit_open()
        )
        if tekmar_active:
            samples.append(
                (
                    "thermite_climate_auth_circuit_open",
                    {"provider": TEKMAR_PROVIDER},
                    1.0 if self.tekmar_auth_circuit_open() else 0.0,
                )
            )
        if nuheat_contracts:
            samples.append(("thermite_climate_auth_circuit_open", {"provider": NUHEAT_PROVIDER}, 0.0))

        current_now = self.now()

        # Tekmar building, plant, and zone metrics.
        for b_id, contract in sorted(tekmar_contracts.items()):
            state = self._tekmar_state(b_id)
            snap = state.snapshot
            stale = True if snap is None else snap.stale(current_now, self.tekmar_stale_after_s)
            b_up = bool(snap is not None and snap.online and state.error is None)
            samples.append(("thermite_climate_building_up", {"building": b_id, "provider": TEKMAR_PROVIDER}, 1.0 if b_up else 0.0))
            samples.append(("thermite_climate_building_stale", {"building": b_id, "provider": TEKMAR_PROVIDER}, 1.0 if stale else 0.0))

            if snap is not None:
                samples.append((
                    "thermite_climate_building_last_update_timestamp_seconds",
                    {"building": b_id, "provider": TEKMAR_PROVIDER, "time_basis": "cloud_receipt"},
                    snap.received_at.timestamp(),
                ))
                if snap.gateway_updated_at is not None:
                    samples.append((
                        "thermite_climate_building_last_update_timestamp_seconds",
                        {"building": b_id, "provider": TEKMAR_PROVIDER, "time_basis": "gateway_updated"},
                        snap.gateway_updated_at.timestamp(),
                    ))

                unit = snap.units
                sys_snap = snap.system
                if sys_snap is not None:
                    if sys_snap.outdoor is not None:
                        src = _metric_slug(f"tekmar_{sys_snap.product}") if sys_snap.product else "tekmar_system"
                        samples.append((
                            "thermite_climate_outdoor_temp_degrees",
                            {"building": b_id, "source": src, "unit": unit},
                            sys_snap.outdoor,
                        ))

                    seen_water: set[tuple[str, str]] = set()
                    seen_dt: set[str] = set()
                    seen_pumps: set[str] = set()

                    for loop in sys_snap.loops:
                        l_slug = _metric_slug(loop.name)
                        if loop.supply is not None and (l_slug, "supply") not in seen_water:
                            seen_water.add((l_slug, "supply"))
                            samples.append((
                                "thermite_climate_plant_water_temp_degrees",
                                {"building": b_id, "loop": l_slug, "point": "supply", "unit": unit},
                                loop.supply,
                            ))
                        if loop.return_temp is not None and (l_slug, "return") not in seen_water:
                            seen_water.add((l_slug, "return"))
                            samples.append((
                                "thermite_climate_plant_water_temp_degrees",
                                {"building": b_id, "loop": l_slug, "point": "return", "unit": unit},
                                loop.return_temp,
                            ))
                        if loop.target is not None and (l_slug, "target") not in seen_water:
                            seen_water.add((l_slug, "target"))
                            samples.append((
                                "thermite_climate_plant_water_temp_degrees",
                                {"building": b_id, "loop": l_slug, "point": "target", "unit": unit},
                                loop.target,
                            ))
                        if loop.supply is not None and loop.return_temp is not None and loop.delta_t is not None and l_slug not in seen_dt:
                            seen_dt.add(l_slug)
                            samples.append((
                                "thermite_climate_plant_delta_t_degrees",
                                {"building": b_id, "loop": l_slug, "unit": unit},
                                loop.delta_t,
                            ))
                        if loop.output_ratio is not None:
                            samples.append((
                                "thermite_climate_plant_output_ratio",
                                {"building": b_id, "loop": l_slug},
                                loop.output_ratio,
                            ))
                        if loop.pump is not None and l_slug not in seen_pumps:
                            seen_pumps.add(l_slug)
                            samples.append((
                                "thermite_climate_plant_pump_running",
                                {"building": b_id, "pump": l_slug, "basis": "relay_command"},
                                1.0 if loop.pump else 0.0,
                            ))

                    for boiler in sys_snap.boilers:
                        b_slug = _metric_slug(boiler.name)
                        if boiler.outlet is not None and (b_slug, "supply") not in seen_water:
                            seen_water.add((b_slug, "supply"))
                            samples.append((
                                "thermite_climate_plant_water_temp_degrees",
                                {"building": b_id, "loop": b_slug, "point": "supply", "unit": unit},
                                boiler.outlet,
                            ))
                        if boiler.inlet is not None and (b_slug, "return") not in seen_water:
                            seen_water.add((b_slug, "return"))
                            samples.append((
                                "thermite_climate_plant_water_temp_degrees",
                                {"building": b_id, "loop": b_slug, "point": "return", "unit": unit},
                                boiler.inlet,
                            ))
                        if boiler.output_ratio is not None:
                            samples.append((
                                "thermite_climate_plant_boiler_output_ratio",
                                {"building": b_id, "boiler": b_slug},
                                boiler.output_ratio,
                            ))
                        if boiler.runtime_hours is not None:
                            samples.append((
                                "thermite_climate_plant_boiler_runtime_hours",
                                {"building": b_id, "boiler": b_slug, "basis": "relay_command"},
                                boiler.runtime_hours,
                            ))
                        if boiler.pump is not None and b_slug not in seen_pumps:
                            seen_pumps.add(b_slug)
                            samples.append((
                                "thermite_climate_plant_pump_running",
                                {"building": b_id, "pump": b_slug, "basis": "relay_command"},
                                1.0 if boiler.pump else 0.0,
                            ))

                    if sys_snap.tanks:
                        dhw_active = any((t.demand is True) or (t.pump is True) for t in sys_snap.tanks)
                        samples.append(("thermite_climate_plant_dhw_active", {"building": b_id}, 1.0 if dhw_active else 0.0))
                        for tank in sys_snap.tanks:
                            t_slug = _metric_slug(tank.name)
                            if tank.temp is not None and (t_slug, "tank") not in seen_water:
                                seen_water.add((t_slug, "tank"))
                                samples.append((
                                    "thermite_climate_plant_water_temp_degrees",
                                    {"building": b_id, "loop": t_slug, "point": "tank", "unit": unit},
                                    tank.temp,
                                ))
                            if tank.target is not None and (t_slug, "target") not in seen_water:
                                seen_water.add((t_slug, "target"))
                                samples.append((
                                    "thermite_climate_plant_water_temp_degrees",
                                    {"building": b_id, "loop": t_slug, "point": "target", "unit": unit},
                                    tank.target,
                                ))
                            if tank.pump is not None and t_slug not in seen_pumps:
                                seen_pumps.add(t_slug)
                                samples.append((
                                    "thermite_climate_plant_pump_running",
                                    {"building": b_id, "pump": t_slug, "basis": "relay_command"},
                                    1.0 if tank.pump else 0.0,
                                ))

            # Zone metrics for every commissioned zone in this building.
            for z_contract in contract.zones:
                z_id = z_contract.device_id
                z_snap = snap.zone_by_id(z_id) if snap is not None else None
                z_stale = True if z_snap is None else z_snap.stale(current_now, self.tekmar_stale_after_s)
                z_online = bool(z_snap is not None and z_snap.online)
                z_fault = bool(z_snap is not None and z_snap.has_error)
                samples.append(("thermite_climate_zone_online", {"building": b_id, "zone": z_id}, 1.0 if z_online else 0.0))
                samples.append(("thermite_climate_zone_stale", {"building": b_id, "zone": z_id}, 1.0 if z_stale else 0.0))
                samples.append(("thermite_climate_zone_fault", {"building": b_id, "zone": z_id}, 1.0 if z_fault else 0.0))

                if z_snap is None:
                    continue
                z_unit = z_snap.unit
                if z_snap.temp is not None:
                    samples.append((
                        "thermite_climate_air_temp_degrees",
                        {"building": b_id, "zone": z_id, "unit": z_unit},
                        z_snap.temp,
                    ))
                if z_snap.floor_temp is not None:
                    samples.append((
                        "thermite_climate_floor_temp_degrees",
                        {"building": b_id, "zone": z_id, "unit": z_unit},
                        z_snap.floor_temp,
                    ))
                if z_snap.humidity is not None:
                    samples.append((
                        "thermite_climate_humidity_ratio",
                        {"building": b_id, "zone": z_id},
                        round(z_snap.humidity / 100.0, 4),
                    ))
                if z_snap.heat_setpoint is not None:
                    samples.append((
                        "thermite_climate_setpoint_degrees",
                        {"building": b_id, "zone": z_id, "kind": "heat", "unit": z_unit},
                        z_snap.heat_setpoint,
                    ))
                if z_snap.cool_setpoint is not None:
                    samples.append((
                        "thermite_climate_setpoint_degrees",
                        {"building": b_id, "zone": z_id, "kind": "cool", "unit": z_unit},
                        z_snap.cool_setpoint,
                    ))
                if z_snap.floor_setpoint is not None:
                    samples.append((
                        "thermite_climate_setpoint_degrees",
                        {"building": b_id, "zone": z_id, "kind": "floor", "unit": z_unit},
                        z_snap.floor_setpoint,
                    ))
                tracking = _zone_tracking_error(z_snap)
                if tracking is not None:
                    samples.append((
                        "thermite_climate_tracking_error_degrees",
                        {"building": b_id, "zone": z_id, "unit": z_unit},
                        tracking,
                    ))
                samples.append((
                    "thermite_climate_zone_demand",
                    {"building": b_id, "zone": z_id, "call": "heat"},
                    1.0 if z_snap.heating_call else 0.0,
                ))
                samples.append((
                    "thermite_climate_zone_demand",
                    {"building": b_id, "zone": z_id, "call": "cool"},
                    1.0 if z_snap.cooling_call else 0.0,
                ))
                mode_spec = z_snap.settings.get("mode")
                modes_list: list[str] = list(mode_spec.enum) if mode_spec is not None and mode_spec.enum else []
                if z_snap.mode and z_snap.mode not in modes_list:
                    modes_list.append(z_snap.mode)
                for mode_opt in modes_list:
                    samples.append((
                        "thermite_climate_zone_mode",
                        {"building": b_id, "zone": z_id, "mode": mode_opt},
                        1.0 if z_snap.mode == mode_opt else 0.0,
                    ))

        # Cached NuHeat zone status metrics (no extra cloud requests during scrape).
        for ident, n_contract in sorted(nuheat_contracts.items()):
            n_state = self._states.get(ident)
            n_snap = n_state.snapshot if n_state is not None else None
            n_stale = True if n_snap is None else n_snap.stale(current_now, self.stale_after_s)
            samples.append(("thermite_climate_zone_online", {"building": NUHEAT_PROVIDER, "zone": ident}, 1.0 if (n_snap and n_snap.online is True) else 0.0))
            samples.append(("thermite_climate_zone_stale", {"building": NUHEAT_PROVIDER, "zone": ident}, 1.0 if n_stale else 0.0))
            samples.append(("thermite_climate_zone_fault", {"building": NUHEAT_PROVIDER, "zone": ident}, 1.0 if (n_snap and n_snap.has_error is True) else 0.0))
            if n_snap is not None:
                unit = "C" if n_contract.temperature_encoding == "celsius_x100" else "F"
                temp_disp = decode_temperature(n_snap.temperature_raw, n_contract.temperature_encoding)
                sp_disp = decode_temperature(n_snap.setpoint_raw, n_contract.temperature_encoding)
                if temp_disp is not None:
                    samples.append(("thermite_climate_floor_temp_degrees", {"building": NUHEAT_PROVIDER, "zone": ident, "unit": unit}, temp_disp))
                if sp_disp is not None:
                    samples.append(("thermite_climate_setpoint_degrees", {"building": NUHEAT_PROVIDER, "zone": ident, "kind": "floor", "unit": unit}, sp_disp))
                samples.append(("thermite_climate_zone_demand", {"building": NUHEAT_PROVIDER, "zone": ident, "call": "heat"}, 1.0 if n_snap.heating_call is True else 0.0))

        # Pre-zeroed write outcomes counters.
        with self._metrics_lock:
            write_counts = dict(self._write_outcomes)
            cloud_counts = dict(self._cloud_requests)

        zone_keys: list[tuple[str, str]] = []
        for b_id, contract in sorted(tekmar_contracts.items()):
            for z_contract in contract.zones:
                zone_keys.append((b_id, z_contract.device_id))
        for ident in sorted(nuheat_contracts):
            zone_keys.append((NUHEAT_PROVIDER, ident))
        for b_id, z_id, _outcome in sorted(write_counts):
            if (b_id, z_id) not in zone_keys:
                zone_keys.append((b_id, z_id))

        for b_id, z_id in zone_keys:
            for outcome in WRITE_OUTCOMES:
                samples.append((
                    "thermite_climate_write_outcomes_total",
                    {"building": b_id, "zone": z_id, "outcome": outcome},
                    float(write_counts.get((b_id, z_id, outcome), 0)),
                ))

        # Pre-zeroed cloud request counters.
        providers: list[str] = []
        if tekmar_active:
            providers.append(TEKMAR_PROVIDER)
        if nuheat_contracts:
            providers.append(NUHEAT_PROVIDER)
        for prov, _outcome in sorted(cloud_counts):
            if prov not in providers:
                providers.append(prov)
        for prov in providers:
            for outcome in CLOUD_REQUEST_OUTCOMES:
                samples.append((
                    "thermite_climate_cloud_requests_total",
                    {"provider": prov, "outcome": outcome},
                    float(cloud_counts.get((prov, outcome), 0)),
                ))

        return _render_prometheus(samples)

    # ---- HTTP routing ----

    async def request(self, method: str, target: str, body: bytes) -> tuple[int, dict[str, Any] | _TextBody]:
        split = urllib.parse.urlsplit(target)
        if split.path == "/health":
            if method != "GET":
                raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
            nuheat_count = len(self._contracts())
            tekmar_buildings = self._tekmar_buildings()
            tekmar_zones = sum(len(b.zones) for b in tekmar_buildings.values())
            circuit_open = self.tekmar_auth_circuit_open()
            tekmar_active = (
                bool(tekmar_buildings)
                or self._tekmar_injected
                or tekmar_auth_path(self.secrets).exists()
                or circuit_open
            )
            if tekmar_active:
                return 200, {
                    "ok": True,
                    "commissioned": nuheat_count + tekmar_zones,
                    "tekmar_buildings": len(tekmar_buildings),
                    "auth_circuit_open": circuit_open,
                }
            return 200, {"ok": True, "commissioned": nuheat_count}

        if split.path == "/metrics":
            if method != "GET":
                raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
            return 200, _TextBody(await self.render_metrics(), PROMETHEUS_CONTENT_TYPE)

        segments = split.path.split("/")

        # Tekmar routes:
        #   GET  /tekmar/overview
        #   GET  /tekmar/auth
        #   POST /tekmar/auth
        #   POST /tekmar/sync
        #   GET  /tekmar/buildings/<b_id>
        #   POST /tekmar/buildings/<b_id>/refresh
        #   POST /tekmar/buildings/<b_id>/scene
        #   GET  /tekmar/devices/<id>
        #   POST /tekmar/devices/<id>/command
        if len(segments) >= 3 and segments[:2] == ["", "tekmar"]:
            sub = urllib.parse.unquote(segments[2])
            if sub == "overview" and len(segments) == 3:
                if method != "GET":
                    raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
                return await self.get_tekmar_overview()
            if sub == "auth" and len(segments) == 3:
                if method == "GET":
                    return self.get_tekmar_auth()
                if method == "POST":
                    return await self.set_tekmar_auth(parse_body(body))
                raise HttpError(405, f"{method} is not allowed here; use GET or POST.", allow="GET, POST")
            if sub == "sync" and len(segments) == 3:
                if method != "POST":
                    raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
                return await self.sync_tekmar_buildings(parse_body(body))
            if sub == "buildings" and len(segments) in (4, 5):
                b_id = urllib.parse.unquote(segments[3])
                if not DEVICE_ID.fullmatch(b_id):
                    raise HttpError(400, f"The building id {b_id[:70]!r} is not valid.")
                if len(segments) == 4:
                    if method != "GET":
                        raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
                    return await self.get_tekmar_building(b_id)
                action = urllib.parse.unquote(segments[4])
                if action not in ("refresh", "scene"):
                    raise HttpError(404, f"No such path: {split.path[:100]}")
                if method != "POST":
                    raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
                if action == "refresh":
                    return await self.refresh_tekmar_building(b_id)
                return await self.set_tekmar_scene(b_id, parse_body(body))
            if sub == "devices" and len(segments) in (4, 5):
                ident = urllib.parse.unquote(segments[3])
                if not DEVICE_ID.fullmatch(ident):
                    raise HttpError(400, f"The device id {ident[:70]!r} is not valid.")
                if len(segments) == 4:
                    if method != "GET":
                        raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
                    return await self.get_tekmar_device(ident)
                action = urllib.parse.unquote(segments[4])
                if action != "command":
                    raise HttpError(404, f"No such path: {split.path[:100]}")
                if method != "POST":
                    raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
                return await self.command_tekmar_device(ident, parse_body(body))
            raise HttpError(404, f"No such path: {split.path[:100]}")

        # Existing /devices and /devices/<id>[/mode|/refresh] routes (NuHeat + transparent Tekmar zone GET/refresh).
        if split.path == "/devices":
            if method != "GET":
                raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
            return 200, {"ok": True, "devices": sorted(self._contracts())}
        if len(segments) not in (3, 4) or segments[:2] != ["", "devices"]:
            raise HttpError(404, f"No such path: {split.path[:100]}")
        ident = urllib.parse.unquote(segments[2])
        if not DEVICE_ID.fullmatch(ident):
            raise HttpError(400, f"The device id {ident[:70]!r} is not valid.")
        if len(segments) == 3:
            if method != "GET":
                raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
            return await self.get_device(ident)
        action = urllib.parse.unquote(segments[3])
        if action not in ("mode", "refresh"):
            raise HttpError(404, f"No such path: {split.path[:100]}")
        if method != "POST":
            raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
        if action == "refresh":
            return await self.refresh_device(ident)
        data = parse_body(body)
        return await self.set_mode(ident, data)

    async def close(self) -> None:
        if self._bg_poller_task is not None:
            self._bg_poller_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._bg_poller_task
            self._bg_poller_task = None
        for task in list(self._tekmar_poll_tasks.values()):
            task.cancel()
        if self._tekmar_poll_tasks:
            await asyncio.gather(*self._tekmar_poll_tasks.values(), return_exceptions=True)
            self._tekmar_poll_tasks.clear()
        for writer in list(self._clients):
            with contextlib.suppress(Exception):
                writer.close()


def parse_body(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HttpError(400, "The body is not JSON.") from None
    if not isinstance(data, dict):
        raise HttpError(400, "The body must be a JSON object.")
    return data


async def read_request(reader: asyncio.StreamReader, *, first_timeout: float = READ_TIMEOUT) -> tuple[str, str, bytes, bool]:
    """(method, target, body, keep_alive) of one HTTP/1.x request: Content-Length bodies only."""
    line = await asyncio.wait_for(reader.readline(), first_timeout)
    if not line:
        raise ConnectionError("closed before a request")
    parts = line.decode("latin-1").rstrip("\r\n").split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise HttpError(400, "That is not an HTTP/1.1 request.")
    method, target, version = parts[0], parts[1], parts[2]
    size, length = len(line), 0
    connection_tokens: set[str] = set()
    async with asyncio.timeout(READ_TIMEOUT):
        while True:
            header = await reader.readline()
            size += len(header)
            if size > MAX_HEAD:
                raise HttpError(431, "The request headers are too large.")
            if not header:
                raise ConnectionError("closed in the headers")
            if header in (b"\r\n", b"\n"):
                break
            name, _, value = header.decode("latin-1").partition(":")
            name = name.strip().lower()
            if name == "content-length":
                try:
                    length = int(value.strip())
                except ValueError:
                    raise HttpError(400, "Content-Length is not a number.") from None
                if length < 0:
                    raise HttpError(400, "Content-Length is negative.")
            elif name == "transfer-encoding":
                raise HttpError(400, "Send the body with Content-Length, not Transfer-Encoding.")
            elif name == "connection":
                connection_tokens.update(token.strip().lower() for token in value.split(",") if token.strip())
        if length > MAX_BODY:
            raise HttpError(413, f"The body is larger than {MAX_BODY} bytes.")
        body = await reader.readexactly(length) if length else b""
    keep_alive = ("close" not in connection_tokens) and (
        version == "HTTP/1.1" or "keep-alive" in connection_tokens
    )
    return method, target, body, keep_alive


def response(
    status: int,
    body: dict[str, Any] | str | bytes,
    allow: str | None = None,
    *,
    keep_alive: bool = False,
    content_type: str | None = None,
) -> bytes:
    if isinstance(body, bytes):
        payload = body
        ctype = content_type or "text/plain; charset=utf-8"
    elif isinstance(body, str):
        payload = body.encode("utf-8")
        ctype = content_type or "text/plain; charset=utf-8"
    else:
        payload = json.dumps(body, allow_nan=False).encode("utf-8")
        ctype = content_type or "application/json"
    head = [
        f"HTTP/1.1 {status} {http.HTTPStatus(status).phrase}",
        f"Content-Type: {ctype}",
        f"Content-Length: {len(payload)}",
        "Connection: keep-alive" if keep_alive else "Connection: close",
    ]
    if allow:
        head.append(f"Allow: {allow}")
    return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + payload


async def _exchange(service: ClimateService, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    service._clients.add(writer)
    first = True
    try:
        while True:
            allow = None
            keep_alive = False
            answer: dict[str, Any] | _TextBody
            try:
                method, target, body, keep_alive = await read_request(
                    reader, first_timeout=READ_TIMEOUT if first else IDLE_TIMEOUT,
                )
            except (ConnectionError, TimeoutError, asyncio.IncompleteReadError):
                return
            except HttpError as error:
                status, answer, keep_alive = error.status, {"ok": False, "error": error.message}, False
            except ValueError:
                status, answer, keep_alive = 431, {"ok": False, "error": "The request line or a header is too long."}, False
            else:
                try:
                    status, answer = await service.request(method, target, body)
                except HttpError as error:
                    status, answer, allow = error.status, {"ok": False, "error": error.message}, error.allow
                except Exception as error:
                    service.log(f"internal error: {type(error).__name__}")
                    status, answer, keep_alive = 500, {"ok": False, "error": f"The helper failed: {type(error).__name__}"}, False
            first = False
            if isinstance(answer, _TextBody):
                writer.write(response(status, answer.content, allow, keep_alive=keep_alive, content_type=answer.content_type))
            else:
                writer.write(response(status, answer, allow, keep_alive=keep_alive))
            await writer.drain()
            if not keep_alive:
                return
    except (ConnectionError, OSError):
        pass
    finally:
        service._clients.discard(writer)
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def serve(service: ClimateService, host: str, port: int) -> asyncio.Server:
    """Start the HTTP API on host:port (port 0: any free one)."""
    return await asyncio.start_server(lambda r, w: _exchange(service, r, w), host, port, limit=MAX_HEAD)


def parse_listen(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    host = host.strip("[]")
    try:
        ipaddress.ip_address(host)
        number = int(port)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not IP:PORT") from None
    if not sep or not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError(f"{value!r} is not IP:PORT")
    if number:
        try:
            listener("climate", number)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
    return host, number


async def _run(arguments: argparse.Namespace) -> None:
    host, port = arguments.listen
    service = ClimateService(arguments.secrets, background_poll=True)
    server = await serve(service, host, port)
    service.start_background_poller()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stop.set)
    service.log(f"listening on {host}:{port}, secrets in {arguments.secrets}")
    try:
        await stop.wait()
    finally:
        service.log("stopping")
        server.close()
        await service.close()


def check_listen(host: str, *, allow_remote: bool = False) -> None:
    """Refuse non-loopback bind addresses unless allow_remote is explicitly set."""
    if not ipaddress.ip_address(host).is_loopback and not allow_remote:
        raise ValueError(
            f"refusing to listen on non-loopback address {host}; the API has no authentication, "
            "so it serves only this host unless --allow-remote is given"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oh_climate.daemon", description=__doc__.splitlines()[0])
    parser.add_argument("--listen", type=parse_listen, default=parse_listen(LISTEN), metavar="HOST:PORT",
                        help=f"address to serve on (default {LISTEN})")
    parser.add_argument("--secrets", type=Path, default=SECRETS, metavar="DIR",
                        help=f"where commissioning contracts and OAuth state are stored (default {SECRETS})")
    parser.add_argument("--allow-remote", action="store_true",
                        help="allow a non-loopback --listen address: anyone who reaches it can read and "
                             "command commissioned thermostats, as the localhost API has no authentication")
    arguments = parser.parse_args(argv)
    try:
        check_listen(arguments.listen[0], allow_remote=arguments.allow_remote)
    except ValueError as err:
        parser.error(str(err))
    asyncio.run(_run(arguments))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
