"""The localhost appliances helper daemon: a small HTTP service on 127.0.0.1
that drives commissioned Liebherr SmartDevice HomeAPI appliances for openHAB
and exports native Prometheus metrics, keeping API keys and private
commissioning contracts strictly inside private 0600 service state.

    GET  /health                           {"ok": true, "commissioned": N, "liebherr_devices": N, "auth_circuit_open": false}
    GET  /metrics                          Prometheus text exposition (0.0.4)
    GET  /liebherr/overview                all commissioned Liebherr appliances
    GET  /liebherr/devices/<id>            single appliance status + zones + modes + alarms (404 if uncommissioned)
    POST /liebherr/devices/<id>/command    send validated control write (temperature, toggles, modes)
    POST /liebherr/devices/<id>/refresh    cooldown-bounded immediate cloud poll
    GET  /liebherr/auth                    non-secret auth summary (key_hint, circuit breaker)
    POST /liebherr/auth                    save 0600 key, optionally verify against /v1/devices, reset circuit
    POST /liebherr/discover                read-only cloud discovery of devices and controls
    POST /liebherr/sync                    sync house appliance specs into 0600 contracts and hot-refresh

Every answer omits cloud device IDs (except explicit discover include_ids) and
API keys, surfaces cloud-receipt freshness (`stale`, `received_at`,
`time_basis: "cloud_receipt"`), honors 429 Retry-After / bounded exponential
backoff, and tracks honest write state (`"idle"`, `"acknowledged"`,
`"confirmed"`, `"different"`, `"indeterminate"`). Ambiguous POST failures are
NEVER auto-retried and NEVER claimed confirmed.

The service binds 127.0.0.1:13630 (oh_ports.APPLIANCES_PORT) by default and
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
import random
import re
import signal
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from oh_appliances import liebherr_api
from oh_paths import SITE as AREA
from oh_ports import APPLIANCES_PORT, listener

SECRETS = AREA / "var/secrets/appliances"
LISTEN = f"127.0.0.1:{APPLIANCES_PORT}"
DEVICE_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_BODY = 65536
MAX_HEAD = 8192
READ_TIMEOUT = 10.0
IDLE_TIMEOUT = 30.0

DEFAULT_POLL_INTERVAL_S = 90.0
DEFAULT_DISCOVERY_INTERVAL_S = 300.0
DEFAULT_STALE_S = 300.0
DEFAULT_REFRESH_COOLDOWN_S = 15.0

LIEBHERR_AUTH_FILE = "liebherr.json"
DEVICES_DIR = "devices"
LIEBHERR_PROVIDER = "liebherr_cloud"
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_KEY_API = "api_" + "key"

WRITE_OUTCOMES = ("confirmed", "different", "indeterminate", "refused", "failed")
CLOUD_REQUEST_STATUSES = ("ok", "rate_limited", "unauthorized", "error")

METRIC_FAMILIES: dict[str, tuple[str, str]] = {
    "thermite_appliances_helper_up": (
        "gauge",
        "1 while the localhost appliances helper daemon is serving requests.",
    ),
    "thermite_appliances_auth_circuit_open": (
        "gauge",
        "1 when the provider's 2-strike auth circuit breaker is open.",
    ),
    "thermite_appliances_device_online": (
        "gauge",
        "1 when the commissioned appliance is reported online and its last cloud poll succeeded.",
    ),
    "thermite_appliances_device_stale": (
        "gauge",
        "1 when the appliance snapshot is absent or older than the freshness threshold.",
    ),
    "thermite_appliances_device_last_update_timestamp_seconds": (
        "gauge",
        "Unix timestamp of the appliance's last successful cloud receipt.",
    ),
    "thermite_appliances_zone_temp_degrees": (
        "gauge",
        "Appliance compartment measured temperature in the zone's reported unit.",
    ),
    "thermite_appliances_zone_target_degrees": (
        "gauge",
        "Appliance compartment target setpoint in the zone's reported unit.",
    ),
    "thermite_appliances_zone_min_degrees": (
        "gauge",
        "Appliance compartment minimum allowed target setpoint in the zone's reported unit.",
    ),
    "thermite_appliances_zone_max_degrees": (
        "gauge",
        "Appliance compartment maximum allowed target setpoint in the zone's reported unit.",
    ),
    "thermite_appliances_mode_active": (
        "gauge",
        "1 when an appliance operating mode or feature toggle is active.",
    ),
    "thermite_appliances_mode_state": (
        "gauge",
        "1 for the currently active discrete state of a multi-state appliance feature.",
    ),
    "thermite_appliances_presentation_light_level": (
        "gauge",
        "Current presentation light target level on appliances that support it.",
    ),
    "thermite_appliances_alarm_active": (
        "gauge",
        "1 when an appliance alarm condition is active.",
    ),
    "thermite_appliances_rate_limit_backoff_seconds": (
        "gauge",
        "Remaining seconds of active upstream 429 rate-limit backoff (0 when clear).",
    ),
    "thermite_appliances_write_outcomes_total": (
        "counter",
        "Appliance write outcomes by provider, device, and outcome.",
    ),
    "thermite_appliances_cloud_requests_total": (
        "counter",
        "Appliance cloud API requests by provider and status.",
    ),
    "thermite_appliances_cloud_request_duration_seconds_sum": (
        "counter",
        "Cumulative upstream appliance cloud API request duration in seconds.",
    ),
    "thermite_appliances_cloud_request_duration_seconds_count": (
        "counter",
        "Total number of timed upstream appliance cloud API requests.",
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


def _slugify(text: str | None, fallback: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = fallback
    return cleaned[:48]


# ---------------------------------------------------------------- private 0600 storage


def liebherr_auth_path(secrets: Path) -> Path:
    return Path(secrets) / LIEBHERR_AUTH_FILE


def device_contract_path(secrets: Path, device_id: str) -> Path:
    return Path(secrets) / DEVICES_DIR / f"{_validate_ident(device_id)}.json"


def write_liebherr_auth(secrets: Path, key_value: str) -> Path:
    """Persist private Liebherr API key atomically (0600); never logged."""
    cleaned = liebherr_api._validate_api_key(key_value)
    _ensure_private_dir(Path(secrets))
    return _write_private_json(liebherr_auth_path(secrets), {_KEY_API: cleaned})


def write_device_contract(secrets: Path, contract: liebherr_api.LiebherrDeviceContract) -> Path:
    """Persist one appliance commissioning contract atomically (0600 inside 0700 devices/)."""
    if not isinstance(contract, liebherr_api.LiebherrDeviceContract):
        raise ValueError("invalid Liebherr device contract")
    _ensure_private_dir(Path(secrets))
    return _write_private_json(device_contract_path(secrets, contract.device_id), contract.to_dict())


def read_device_contract(secrets: Path, device_id: str) -> liebherr_api.LiebherrDeviceContract | None:
    """Load one appliance commissioning contract, or None if not commissioned."""
    try:
        path = device_contract_path(secrets, device_id)
    except ValueError:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return None
    try:
        contract = liebherr_api.LiebherrDeviceContract.from_dict(raw)
    except ValueError:
        return None
    if contract.device_id != device_id:
        return None
    return contract


def load_device_contracts(secrets: Path) -> dict[str, liebherr_api.LiebherrDeviceContract]:
    """Load all valid LiebherrDeviceContracts from `<secrets>/devices/`."""
    directory = Path(secrets) / DEVICES_DIR
    if not directory.is_dir():
        return {}
    loaded: dict[str, liebherr_api.LiebherrDeviceContract] = {}
    for entry in sorted(directory.iterdir()):
        if not entry.name.endswith(".json") or not entry.is_file() or entry.is_symlink():
            continue
        ident = entry.name.removesuffix(".json")
        if not DEVICE_ID.fullmatch(ident):
            continue
        contract = read_device_contract(secrets, ident)
        if contract is not None:
            loaded[ident] = contract
    return loaded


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


# ---------------------------------------------------------------- per-device state


class _ApplianceState:
    """In-memory poll cache, refresh cooldown, and write tracking for one commissioned appliance."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.snapshot: liebherr_api.LiebherrApplianceSnapshot | None = None
        self.last_attempt: datetime | None = None
        self.last_manual_refresh: datetime | None = None
        self.not_reported: bool = False
        self.error: str | None = None
        self.last_ack: liebherr_api.LiebherrAcknowledgement | None = None
        self.last_write_state: str = "idle"
        self.counted_state: str | None = None
        self.lock = asyncio.Lock()


# ---------------------------------------------------------------- payload serialization


def _serialize_snapshot_details(snap: liebherr_api.LiebherrApplianceSnapshot) -> dict[str, Any]:
    zones_out: list[dict[str, Any]] = []
    for z in snap.zones:
        z_entry: dict[str, Any] = {
            "zone_id": z.zone_id,
            "zone_position": z.zone_position,
            "zone_key": z.zone_key,
            "label": z.label,
            "kind": z.kind,
            "value": z.value,
            "target": z.target,
            "min": z.min_temp,
            "max": z.max_temp,
            "unit": z.unit,
            "raw_unit": z.raw_unit,
        }
        sc_z = snap.toggle_by_name("supercool", z.zone_id)
        if sc_z is not None:
            z_entry["supercool"] = sc_z.value
        sf_z = snap.toggle_by_name("superfrost", z.zone_id)
        if sf_z is not None:
            z_entry["superfrost"] = sf_z.value
        im_z = snap.icemaker_by_zone(z.zone_id)
        if im_z is not None:
            z_entry["icemaker"] = im_z.mode
            z_entry["has_max_ice"] = im_z.has_max_ice
        hb_z = snap.hydrobreeze_by_zone(z.zone_id)
        if hb_z is not None:
            z_entry["hydrobreeze"] = hb_z.mode
        bf_z = snap.biofreshplus_by_zone(z.zone_id)
        if bf_z is not None:
            z_entry["biofreshplus"] = bf_z.mode
            z_entry["biofreshplus_modes"] = list(bf_z.supported_modes)
        ad_z = snap.autodoor_by_zone(z.zone_id)
        if ad_z is not None:
            z_entry["autodoor"] = ad_z.value
        zones_out.append(z_entry)
    toggles_out = [
        {
            "name": t.name,
            "type": t.control_type,
            "zone_id": t.zone_id,
            "zone_position": t.zone_position,
            "value": t.value,
        }
        for t in snap.toggles
    ]
    appliance_toggles: dict[str, bool] = {
        t.name: bool(t.value)
        for t in snap.toggles
        if t.zone_id is None and t.value is not None
    }
    icemaker_out = [
        {
            "zone_id": c.zone_id,
            "zone_position": c.zone_position,
            "mode": c.mode,
            "has_max_ice": c.has_max_ice,
            "supported_modes": list(c.supported_modes),
        }
        for c in snap.icemaker
    ]
    hydrobreeze_out = [
        {
            "zone_id": c.zone_id,
            "zone_position": c.zone_position,
            "mode": c.mode,
            "supported_modes": list(c.supported_modes),
        }
        for c in snap.hydrobreeze
    ]
    biofreshplus_out = [
        {
            "zone_id": c.zone_id,
            "zone_position": c.zone_position,
            "mode": c.mode,
            "supported_modes": list(c.supported_modes),
        }
        for c in snap.biofreshplus
    ]
    pres_light_out = (
        {
            "target": snap.presentation_light.target,
            "max": snap.presentation_light.max_value,
            "zone_id": snap.presentation_light.zone_id,
        }
        if snap.presentation_light is not None
        else None
    )
    lights_out = [pres_light_out] if pres_light_out is not None else []
    autodoor_out = [
        {
            "zone_id": c.zone_id,
            "zone_position": c.zone_position,
            "value": c.value,
            "state": c.state,
        }
        for c in snap.autodoor
    ]

    primary = snap.primary_zone()
    secondary = snap.secondary_zone()
    sc = snap.toggle_by_name("supercool")
    sf = snap.toggle_by_name("superfrost")
    pm = snap.toggle_by_name("partymode")
    nm = snap.toggle_by_name("nightmode")
    im = snap.icemaker_by_zone()
    hb = snap.hydrobreeze_by_zone()
    bf = snap.biofreshplus_by_zone()
    ad = snap.autodoor_by_zone()
    alarms_dict = dict(snap.alarms)

    modes_dict: dict[str, Any] = {
        "supercool": sc.value if sc is not None else None,
        "superfrost": sf.value if sf is not None else None,
        "partymode": pm.value if pm is not None else None,
        "nightmode": nm.value if nm is not None else None,
        "toggles": toggles_out,
        "icemaker": icemaker_out,
        "hydrobreeze": hydrobreeze_out,
        "biofreshplus": biofreshplus_out,
        "presentationlight": pres_light_out,
        "autodoor": autodoor_out,
    }

    return {
        "primary_temp": primary.value if primary is not None else None,
        "primary_target": primary.target if primary is not None else None,
        "primary_unit": primary.unit if primary is not None else None,
        "primary_zone_id": primary.zone_id if primary is not None else None,
        "secondary_temp": secondary.value if secondary is not None else None,
        "secondary_target": secondary.target if secondary is not None else None,
        "secondary_unit": secondary.unit if secondary is not None else None,
        "secondary_zone_id": secondary.zone_id if secondary is not None else None,
        "supercool": sc.value if sc is not None else None,
        "superfrost": sf.value if sf is not None else None,
        "partymode": pm.value if pm is not None else None,
        "nightmode": nm.value if nm is not None else None,
        "icemaker": im.mode if im is not None else None,
        "hydrobreeze": hb.mode if hb is not None else None,
        "biofreshplus": bf.mode if bf is not None else None,
        "presentationlight": snap.presentation_light.target if snap.presentation_light is not None else None,
        "autodoor": ad.value if ad is not None else None,
        "door_alarm": alarms_dict.get("door"),
        "temp_alarm": alarms_dict.get("temp"),
        "zones": zones_out,
        "toggles": appliance_toggles,
        "lights": lights_out,
        "modes": modes_dict,
        "capabilities": list(snap.capabilities),
        "alarms": alarms_dict,
    }


def _empty_details() -> dict[str, Any]:
    return {
        "primary_temp": None,
        "primary_target": None,
        "primary_unit": None,
        "primary_zone_id": None,
        "secondary_temp": None,
        "secondary_target": None,
        "secondary_unit": None,
        "secondary_zone_id": None,
        "supercool": None,
        "superfrost": None,
        "partymode": None,
        "nightmode": None,
        "icemaker": None,
        "hydrobreeze": None,
        "biofreshplus": None,
        "presentationlight": None,
        "autodoor": None,
        "door_alarm": None,
        "temp_alarm": None,
        "zones": [],
        "toggles": {},
        "lights": [],
        "modes": {
            "supercool": None,
            "superfrost": None,
            "partymode": None,
            "nightmode": None,
            "toggles": [],
            "icemaker": [],
            "hydrobreeze": [],
            "biofreshplus": [],
            "presentationlight": None,
            "autodoor": [],
        },
        "capabilities": [],
        "alarms": {},
    }


# ---------------------------------------------------------------- service


class AppliancesService:
    """Liebherr SmartDevice HomeAPI localhost helper behind the HTTP API and /metrics."""

    def __init__(
        self,
        secrets: Path,
        *,
        transport: liebherr_api.LiebherrTransport | None = None,
        auth: liebherr_api.LiebherrAuthSession | None = None,
        now: Callable[[], datetime] = _utc_now,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        discovery_interval_s: float = DEFAULT_DISCOVERY_INTERVAL_S,
        stale_after_s: float = DEFAULT_STALE_S,
        refresh_cooldown_s: float = DEFAULT_REFRESH_COOLDOWN_S,
        jitter_s: float = 0.0,
        auto_poll: bool = True,
        background_poll: bool = False,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.secrets = Path(secrets)
        self.transport: liebherr_api.LiebherrTransport = transport or liebherr_api.LiebherrHTTPS()
        self.now = now
        self.poll_interval_s = float(poll_interval_s)
        self.discovery_interval_s = float(discovery_interval_s)
        self.stale_after_s = float(stale_after_s)
        self.refresh_cooldown_s = float(refresh_cooldown_s)
        self.jitter_s = max(0.0, float(jitter_s))
        self.auto_poll = auto_poll
        self.background_poll = background_poll
        self.log = log or (lambda line: print(line, file=sys.stderr, flush=True))

        self._auth = auth if auth is not None else liebherr_api.LiebherrAuthSession(liebherr_auth_path(self.secrets))
        self._states: dict[str, _ApplianceState] = {}
        self._poll_tasks: dict[str, asyncio.Task[tuple[bool, str | None]]] = {}
        self._bg_poller_task: asyncio.Task[None] | None = None
        self._clients: set[asyncio.StreamWriter] = set()

        self._discovery_lock = asyncio.Lock()
        self._last_discovery_at: datetime | None = None
        self._discovered_devices: dict[str, liebherr_api.LiebherrDeviceInfo] = {}

        self._backoff_lock = threading.Lock()
        self._consecutive_429s: int = 0
        self._backoff_until: datetime | None = None

        self._metrics_lock = threading.Lock()
        self._write_outcomes: dict[tuple[str, str, str], int] = {}
        self._cloud_requests: dict[tuple[str, str], int] = {}
        self._cloud_duration_sum: dict[str, float] = {}
        self._cloud_duration_count: dict[str, int] = {}

    # ---- counters & backoff ----

    def _inc_write_outcome(self, device_id: str, outcome: str) -> None:
        if outcome not in WRITE_OUTCOMES:
            return
        with self._metrics_lock:
            key = (LIEBHERR_PROVIDER, device_id, outcome)
            self._write_outcomes[key] = self._write_outcomes.get(key, 0) + 1

    def _inc_cloud_request(self, status_label: str) -> None:
        with self._metrics_lock:
            key = (LIEBHERR_PROVIDER, status_label)
            self._cloud_requests[key] = self._cloud_requests.get(key, 0) + 1

    def _observe_cloud_duration(self, _status_label: str, elapsed_s: float) -> None:
        if not math.isfinite(elapsed_s) or elapsed_s < 0.0:
            return
        with self._metrics_lock:
            self._cloud_duration_sum[LIEBHERR_PROVIDER] = (
                self._cloud_duration_sum.get(LIEBHERR_PROVIDER, 0.0) + float(elapsed_s)
            )
            self._cloud_duration_count[LIEBHERR_PROVIDER] = (
                self._cloud_duration_count.get(LIEBHERR_PROVIDER, 0) + 1
            )

    def _record_rate_limit(self, retry_after: int | None) -> int:
        with self._backoff_lock:
            self._consecutive_429s += 1
            wait_s = liebherr_api.compute_backoff_seconds(self._consecutive_429s, retry_after)
            self._backoff_until = self.now() + timedelta(seconds=wait_s)
            return int(math.ceil(wait_s))

    def _clear_rate_limit(self) -> None:
        with self._backoff_lock:
            self._consecutive_429s = 0
            self._backoff_until = None

    def _backoff_remaining_s(self) -> int | None:
        with self._backoff_lock:
            if self._backoff_until is None:
                return None
            rem = (self._backoff_until - self.now()).total_seconds()
            if rem <= 0:
                self._backoff_until = None
                return None
            return max(1, int(math.ceil(rem)))

    # ---- helpers ----

    def _contracts(self) -> dict[str, liebherr_api.LiebherrDeviceContract]:
        return load_device_contracts(self.secrets)

    def _state(self, device_id: str) -> _ApplianceState:
        state = self._states.get(device_id)
        if state is None:
            state = self._states[device_id] = _ApplianceState(device_id)
        return state

    def auth_circuit_open(self) -> bool:
        return self._auth.auth_circuit_open

    def _client(
        self,
        contracts: tuple[liebherr_api.LiebherrDeviceContract, ...] = (),
        *,
        writes_enabled: bool = False,
    ) -> liebherr_api.LiebherrClient:
        return liebherr_api.LiebherrClient(
            self.transport,
            self._auth,
            contracts=contracts,
            writes_enabled=writes_enabled,
            now=self.now,
            auth_session=self._auth,
            on_request=self._inc_cloud_request,
            on_request_duration=self._observe_cloud_duration,
        )

    def _reconcile_readback(
        self,
        state: _ApplianceState,
        snap: liebherr_api.LiebherrApplianceSnapshot,
    ) -> None:
        if state.last_ack is not None and state.last_write_state in ("acknowledged", "different"):
            comp = liebherr_api.compare_readback(state.last_ack, snap, self.now(), self.stale_after_s)
            if comp == "matches":
                state.last_write_state = "confirmed"
                if state.counted_state != "confirmed":
                    self._inc_write_outcome(state.device_id, "confirmed")
                    state.counted_state = "confirmed"
            elif comp == "different":
                state.last_write_state = "different"
                if state.counted_state != "different":
                    self._inc_write_outcome(state.device_id, "different")
                    state.counted_state = "different"

    async def _ensure_discovery(self, *, force: bool = False) -> tuple[bool, str | None, int | None]:
        async with self._discovery_lock:
            now = self.now()
            if (
                not force
                and self._last_discovery_at is not None
                and (now - self._last_discovery_at).total_seconds() < self.discovery_interval_s
            ):
                return True, None, None
            rem = self._backoff_remaining_s()
            if rem is not None:
                return False, "rate_limited", rem
            client = self._client(writes_enabled=False)
            try:
                devices = await asyncio.to_thread(client.list_devices)
            except liebherr_api.LiebherrError as err:
                retry_s = self._record_rate_limit(err.retry_after) if err.code == "rate_limited" else None
                self.log(f"liebherr discovery failed ({err.code})")
                return False, err.code, retry_s
            self._clear_rate_limit()
            self._discovered_devices = {d.cloud_device_id: d for d in devices}
            self._last_discovery_at = self.now()
            return True, None, None

    async def _poll_device_locked(
        self,
        contract: liebherr_api.LiebherrDeviceContract,
        state: _ApplianceState,
        *,
        force_discovery: bool = False,
    ) -> tuple[bool, str | None, int | None]:
        was_missing_or_err = state.snapshot is None or state.error is not None
        rem = self._backoff_remaining_s()
        if rem is not None:
            state.error = "rate_limited"
            return False, "rate_limited", rem

        disc_ok, disc_err, disc_retry = await self._ensure_discovery(force=force_discovery)
        state.last_attempt = self.now()
        if not disc_ok:
            state.error = disc_err
            return False, disc_err, disc_retry

        # If discovery succeeded and this device is absent from /v1/devices, report explicitly!
        info = self._discovered_devices.get(contract.cloud_device_id)
        if info is None:
            state.not_reported = True
            state.error = "device_not_reported"
            self.log(f"{contract.device_id}: device not reported by Liebherr /v1/devices")
            return False, "device_not_reported", None

        state.not_reported = False
        client = self._client((contract,), writes_enabled=False)
        try:
            snap = await asyncio.to_thread(client.poll_device, contract, device_info=info)
        except liebherr_api.LiebherrError as err:
            retry_s: int | None = None
            if err.code == "rate_limited":
                retry_s = self._record_rate_limit(err.retry_after)
                state.error = "rate_limited"
            elif err.code == "not_found":
                state.not_reported = True
                state.error = "device_not_reported"
                self.log(f"{contract.device_id}: device controls returned 404")
                return False, "device_not_reported", None
            else:
                state.error = err.code
            self.log(f"{contract.device_id}: poll failed ({err.code})")
            return False, state.error, retry_s

        self._clear_rate_limit()
        state.snapshot = snap
        state.error = None
        self._reconcile_readback(state, snap)
        if was_missing_or_err:
            self.log(f"{contract.device_id}: liebherr poll ok ({len(snap.zones)} zones)")
        return True, None, None

    def _start_poll_task(
        self,
        contract: liebherr_api.LiebherrDeviceContract,
        state: _ApplianceState,
    ) -> asyncio.Task[tuple[bool, str | None]]:
        existing = self._poll_tasks.get(contract.device_id)
        if existing is not None and not existing.done():
            return existing

        async def _runner() -> tuple[bool, str | None]:
            async with state.lock:
                ok, err, _retry = await self._poll_device_locked(contract, state)
                return ok, err

        task: asyncio.Task[tuple[bool, str | None]] = asyncio.create_task(_runner())
        self._poll_tasks[contract.device_id] = task
        return task

    def start_background_poller(self) -> None:
        """Start periodic non-blocking background polling with jitter and 429 backoff."""
        if not self.auto_poll or (self._bg_poller_task is not None and not self._bg_poller_task.done()):
            return

        async def _loop() -> None:
            while True:
                contracts = self._contracts()
                if contracts and not self.auth_circuit_open():
                    rem = self._backoff_remaining_s()
                    if rem is None:
                        await self._ensure_discovery(force=False)
                        tasks = [
                            self._start_poll_task(contract, self._state(dev_id))
                            for dev_id, contract in sorted(contracts.items())
                        ]
                        await asyncio.gather(*tasks, return_exceptions=True)
                base_wait = max(1.0, float(self.poll_interval_s))
                rem = self._backoff_remaining_s()
                wait_s = max(base_wait, float(rem)) if rem is not None else base_wait
                if self.jitter_s > 0.0:
                    wait_s += random.uniform(0.0, self.jitter_s)
                await asyncio.sleep(wait_s)

        self._bg_poller_task = asyncio.create_task(_loop())

    async def _ensure_device_polled(
        self,
        contract: liebherr_api.LiebherrDeviceContract,
        state: _ApplianceState,
        *,
        force: bool = False,
    ) -> tuple[bool, str | None, int | None]:
        if self.background_poll and not force:
            needs_fetch = self.auto_poll and (
                (state.snapshot is None and not state.not_reported)
                or state.last_attempt is None
                or (self.now() - state.last_attempt).total_seconds() >= self.poll_interval_s
            )
            if state.snapshot is not None or state.not_reported:
                if needs_fetch and self._backoff_remaining_s() is None:
                    self._start_poll_task(contract, state)
                return (state.error is None and not state.not_reported), state.error, self._backoff_remaining_s()
            if not needs_fetch:
                return state.error is None, state.error, self._backoff_remaining_s()
            task = self._start_poll_task(contract, state)
            try:
                ok, err = await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                return ok, err, self._backoff_remaining_s()
            except TimeoutError:
                return True, "initializing", None

        async with state.lock:
            needs_fetch = force or (
                self.auto_poll
                and (
                    (state.snapshot is None and not state.not_reported)
                    or state.last_attempt is None
                    or (self.now() - state.last_attempt).total_seconds() >= self.poll_interval_s
                )
            )
            if needs_fetch:
                return await self._poll_device_locked(contract, state, force_discovery=force)
            return (state.error is None and not state.not_reported), state.error, self._backoff_remaining_s()

    # ---- device payloads ----

    def uncommissioned_payload(self, device_id: str) -> dict[str, Any]:
        return {
            "id": device_id,
            "provider": LIEBHERR_PROVIDER,
            "commissioned": False,
            "nickname": None,
            "device_name": None,
            "device_type": None,
            "scale": None,
            "online": None,
            "stale": True,
            "received_at": None,
            "time_basis": "cloud_receipt",
            "writes_enabled": False,
            "last_write_state": "idle",
            "auth_circuit_open": self.auth_circuit_open(),
            **_empty_details(),
            "ok": False,
            "error": "not_commissioned",
        }

    def device_payload(
        self,
        contract: liebherr_api.LiebherrDeviceContract,
        state: _ApplianceState,
        *,
        ok: bool = True,
        error: str | None = None,
        indeterminate: bool | None = None,
        retry_after: int | None = None,
    ) -> dict[str, Any]:
        snap = state.snapshot
        current_now = self.now()
        eff_error = error if error is not None else state.error
        if state.not_reported:
            online: bool | None = False
            if eff_error is None or eff_error == "initializing":
                eff_error = "device_not_reported"
        elif snap is not None:
            online = snap.online
        elif eff_error == "initializing":
            online = None
        else:
            online = False

        stale = True if (snap is None or state.not_reported) else snap.stale(current_now, self.stale_after_s)
        details = _serialize_snapshot_details(snap) if (snap is not None and not state.not_reported) else _empty_details()

        payload: dict[str, Any] = {
            "id": contract.device_id,
            "provider": LIEBHERR_PROVIDER,
            "commissioned": True,
            "nickname": (snap.nickname if snap is not None and snap.nickname else contract.nickname),
            "device_name": snap.device_name if snap is not None else None,
            "device_type": snap.device_type if snap is not None else None,
            "scale": contract.scale,
            "online": online,
            "stale": stale,
            "received_at": _iso(snap.received_at) if snap is not None else None,
            "time_basis": "cloud_receipt",
            "writes_enabled": contract.writes_enabled,
            "last_write_state": state.last_write_state,
            "auth_circuit_open": self.auth_circuit_open(),
            **details,
            "ok": ok and not state.not_reported,
            "error": eff_error,
        }
        if indeterminate is not None:
            payload["indeterminate"] = indeterminate
        if retry_after is not None:
            payload["retry_after"] = retry_after
        return payload

    # ---- Liebherr endpoints ----

    async def get_liebherr_overview(self) -> tuple[int, dict[str, Any]]:
        contracts = self._contracts()
        items = sorted(contracts.items())
        if len(items) > 1 and self.background_poll:
            results = await asyncio.gather(
                *(self._ensure_device_polled(contract, self._state(dev_id), force=False) for dev_id, contract in items)
            )
        else:
            results = [
                await self._ensure_device_polled(contract, self._state(dev_id), force=False)
                for dev_id, contract in items
            ]
        devices_out: dict[str, Any] = {}
        all_ok = True
        for (dev_id, contract), (ok, err, retry_s) in zip(items, results, strict=True):
            state = self._state(dev_id)
            if not ok:
                all_ok = False
            devices_out[dev_id] = self.device_payload(contract, state, ok=ok, error=err, retry_after=retry_s)
        return 200, {
            "ok": all_ok and not self.auth_circuit_open(),
            "provider": LIEBHERR_PROVIDER,
            "auth_circuit_open": self.auth_circuit_open(),
            "received_at": _iso(self.now()),
            "time_basis": "cloud_receipt",
            "devices": devices_out,
        }

    async def get_liebherr_device(self, device_id: str) -> tuple[int, dict[str, Any]]:
        contract = read_device_contract(self.secrets, device_id)
        if contract is None:
            return 404, self.uncommissioned_payload(device_id)
        state = self._state(device_id)
        ok, err, retry_s = await self._ensure_device_polled(contract, state, force=False)
        return 200, self.device_payload(contract, state, ok=ok, error=err, retry_after=retry_s)

    async def refresh_liebherr_device(self, device_id: str) -> tuple[int, dict[str, Any]]:
        contract = read_device_contract(self.secrets, device_id)
        if contract is None:
            return 404, self.uncommissioned_payload(device_id)
        state = self._state(device_id)
        async with state.lock:
            current_now = self.now()
            if state.last_manual_refresh is not None and self.refresh_cooldown_s > 0:
                elapsed = (current_now - state.last_manual_refresh).total_seconds()
                if elapsed < self.refresh_cooldown_s:
                    remaining = max(1, int(math.ceil(self.refresh_cooldown_s - elapsed)))
                    return 429, self.device_payload(
                        contract,
                        state,
                        ok=False,
                        error="refresh_cooldown",
                        retry_after=remaining,
                    )
            rem = self._backoff_remaining_s()
            if rem is not None:
                return 429, self.device_payload(
                    contract,
                    state,
                    ok=False,
                    error="rate_limited",
                    retry_after=rem,
                )
            state.last_manual_refresh = current_now
            ok, err, retry_s = await self._poll_device_locked(contract, state, force_discovery=True)
            if ok:
                status = 200
            elif err == "rate_limited":
                status = 429
            elif err in ("authorization_unavailable", "auth_circuit_open", "unauthorized", "forbidden"):
                status = 409
            else:
                status = 502
            return status, self.device_payload(contract, state, ok=ok, error=err, retry_after=retry_s)

    async def command_liebherr_device(self, device_id: str, data: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        contract = read_device_contract(self.secrets, device_id)
        if contract is None:
            return 404, self.uncommissioned_payload(device_id)

        allowed_fields = {"action", "control", "zone_id", "target", "value", "mode", "unit"}
        unknown = sorted(set(data) - allowed_fields)
        if unknown:
            raise HttpError(400, f"unknown command field(s): {', '.join(unknown)}")

        raw_control = data.get("control")
        raw_action = data.get("action")
        raw_zone = data.get("zone_id")
        raw_target = data.get("target")
        raw_value = data.get("value")
        raw_mode = data.get("mode")
        raw_unit = data.get("unit")

        if raw_unit is not None:
            try:
                liebherr_api._validate_scale(raw_unit)
            except ValueError:
                raise HttpError(400, "unit must be 'F' or 'C'.") from None

        # Accept gateway {"control": "..."} as well as direct/openHAB {"action": "..."} and shorthand {"zone_id", "target"}.
        autodoor_action: str | None = None
        if raw_control is not None:
            if not isinstance(raw_control, str) or not raw_control.strip():
                raise HttpError(400, "control must be a non-empty string.")
            try:
                action = liebherr_api._validate_control_name(raw_control)
            except ValueError:
                raise HttpError(400, f"invalid control: {raw_control!r}") from None
            if action == "autodoor" and isinstance(raw_action, str):
                autodoor_action = raw_action.strip().lower()
        elif raw_action is None:
            if raw_target is not None:
                action = "temperature"
            else:
                raise HttpError(400, "command must include 'action' (or 'target' for temperature).")
        elif isinstance(raw_action, str) and raw_action.strip():
            try:
                action = liebherr_api._validate_control_name(raw_action)
            except ValueError:
                raise HttpError(400, f"invalid action: {raw_action!r}") from None
        else:
            raise HttpError(400, "action must be a non-empty string.")

        zone_id: int | None = None
        if raw_zone is not None:
            if type(raw_zone) is not int:
                raise HttpError(400, "zone_id must be an integer.")
            zone_id = raw_zone

        # Normalize flexible parameter placement for mode/target/value before locking.
        eff_target = raw_target if raw_target is not None else (
            raw_value if action in ("temperature", "presentationlight") else None
        )
        eff_mode = raw_mode if raw_mode is not None else (
            raw_value if action in ("icemaker", "hydrobreeze", "biofreshplus") and isinstance(raw_value, str) else None
        )
        if action == "autodoor" and raw_value is None and autodoor_action is not None:
            if autodoor_action == "open":
                eff_value: Any = True
            elif autodoor_action == "close":
                eff_value = False
            else:
                raise HttpError(400, f"invalid autodoor action: {autodoor_action!r}")
        else:
            eff_value = raw_value if action not in ("temperature", "presentationlight", "icemaker", "hydrobreeze", "biofreshplus") else None

        state = self._state(device_id)
        async with state.lock:
            if not contract.writes_enabled:
                self._inc_write_outcome(device_id, "refused")
                return 409, self.device_payload(contract, state, ok=False, error="writes_disabled")

            auth_info = self._auth.status_summary()
            if not auth_info["configured"]:
                self._inc_write_outcome(device_id, "refused")
                return 409, self.device_payload(contract, state, ok=False, error="auth_required")
            if auth_info["auth_circuit_open"]:
                self._inc_write_outcome(device_id, "refused")
                return 409, self.device_payload(contract, state, ok=False, error="auth_circuit_open")

            rem = self._backoff_remaining_s()
            if rem is not None:
                self._inc_write_outcome(device_id, "failed")
                return 429, self.device_payload(
                    contract, state, ok=False, error="rate_limited", retry_after=rem
                )

            # Ensure we have a snapshot with bounds, capabilities, and exact raw_unit.
            if state.snapshot is None:
                ok_poll, poll_err, poll_retry = await self._poll_device_locked(contract, state)
                if not ok_poll or state.snapshot is None:
                    self._inc_write_outcome(device_id, "failed")
                    p_status = (
                        429 if poll_err == "rate_limited"
                        else 409 if poll_err in ("authorization_unavailable", "auth_circuit_open", "unauthorized", "forbidden")
                        else 502
                    )
                    return p_status, self.device_payload(
                        contract, state, ok=False, error=poll_err or "device_unavailable", retry_after=poll_retry
                    )

            client = self._client((contract,), writes_enabled=True)
            try:
                ack = await asyncio.to_thread(
                    client.send_control,
                    device_id,
                    state.snapshot,
                    action,
                    zone_id=zone_id,
                    target=eff_target,
                    value=eff_value,
                    mode=eff_mode,
                )
            except ValueError as err:
                self._inc_write_outcome(device_id, "refused")
                raise HttpError(400, str(err)) from None
            except liebherr_api.LiebherrError as err:
                if err.code == "control_not_supported":
                    self._inc_write_outcome(device_id, "refused")
                    raise HttpError(400, f"control {action!r} is not supported on {device_id}") from None
                if err.code == "invalid_request":
                    self._inc_write_outcome(device_id, "refused")
                    return 400, self.device_payload(contract, state, ok=False, error=err.code, indeterminate=False)
                if err.indeterminate:
                    state.last_ack = None
                    state.last_write_state = "indeterminate"
                    state.counted_state = None
                    state.error = err.code
                    self._inc_write_outcome(device_id, "indeterminate")
                    self.log(f"{device_id}: write {action} indeterminate ({err.code}); not retrying")
                    return 502, self.device_payload(contract, state, ok=False, error=err.code, indeterminate=True)
                if err.code == "rate_limited":
                    retry_s = self._record_rate_limit(err.retry_after)
                    state.error = "rate_limited"
                    self._inc_write_outcome(device_id, "failed")
                    self.log(f"{device_id}: write {action} rate-limited (retry_after={retry_s}s)")
                    return 429, self.device_payload(
                        contract, state, ok=False, error="rate_limited", indeterminate=False, retry_after=retry_s
                    )
                if err.code in ("write_not_configured", "authorization_unavailable", "auth_circuit_open", "unauthorized", "forbidden"):
                    outcome = "refused" if err.code == "write_not_configured" else "failed"
                    state.error = err.code
                    self._inc_write_outcome(device_id, outcome)
                    self.log(f"{device_id}: write {action} rejected ({err.code})")
                    return 409, self.device_payload(contract, state, ok=False, error=err.code, indeterminate=False)
                state.error = err.code
                self._inc_write_outcome(device_id, "failed")
                self.log(f"{device_id}: write {action} failed ({err.code})")
                return 502, self.device_payload(contract, state, ok=False, error=err.code, indeterminate=False)

            # Optimistic update on 2xx write + honest "acknowledged" write state until readback.
            self._clear_rate_limit()
            state.snapshot = liebherr_api.apply_optimistic_write(state.snapshot, ack)
            state.last_ack = ack
            state.last_write_state = "acknowledged"
            state.counted_state = None
            state.error = None
            self.log(f"{device_id}: write {action} acknowledged")
            return 200, self.device_payload(contract, state, ok=True, error=None, indeterminate=False)

    # ---- auth, discover, sync ----

    def get_liebherr_auth(self) -> tuple[int, dict[str, Any]]:
        info = self._auth.status_summary()
        contracts = self._contracts()
        return 200, {
            "ok": True,
            "provider": LIEBHERR_PROVIDER,
            **info,
            "devices_commissioned": sorted(contracts),
        }

    def _verify_and_save_auth_sync(self, raw_key: str, *, verify: bool) -> dict[str, Any]:
        cleaned = liebherr_api._validate_api_key(raw_key)
        devices_discovered: int | None = None
        if verify:
            test_client = liebherr_api.LiebherrClient(
                self.transport,
                lambda: cleaned,
                writes_enabled=False,
                now=self.now,
                on_request=self._inc_cloud_request,
                on_request_duration=self._observe_cloud_duration,
            )
            found = test_client.list_devices()
            devices_discovered = len(found)
        self._auth.save_key(cleaned)
        self._clear_rate_limit()
        return {"verified": verify, "devices_discovered": devices_discovered}

    async def set_liebherr_auth(self, data: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        allowed = {_KEY_API, "verify"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise HttpError(400, f"unknown field(s): {', '.join(unknown)}")
        raw_key = data.get(_KEY_API)
        verify = data.get("verify", True)
        if not isinstance(verify, bool):
            raise HttpError(400, "verify must be a boolean.")
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise HttpError(400, f"{_KEY_API} must be a non-empty string.")
        try:
            liebherr_api._validate_api_key(raw_key)
        except ValueError as err:
            raise HttpError(400, str(err)) from None

        try:
            ver_info = await asyncio.to_thread(self._verify_and_save_auth_sync, raw_key, verify=verify)
        except liebherr_api.LiebherrError as err:
            self.log(f"liebherr auth update rejected ({err.code})")
            if err.code in ("unauthorized", "forbidden", "auth_circuit_open"):
                return 401, {"ok": False, "error": err.code}
            if err.code == "rate_limited":
                retry_s = self._record_rate_limit(err.retry_after)
                return 429, {"ok": False, "error": "rate_limited", "retry_after": retry_s}
            return 502, {"ok": False, "error": err.code}

        self._last_discovery_at = None
        self.log("liebherr auth credentials updated")

        # Refresh any already-commissioned devices after updating auth.
        contracts = self._contracts()
        if contracts:
            async def _refresh_one(contract: liebherr_api.LiebherrDeviceContract) -> None:
                st = self._state(contract.device_id)
                async with st.lock:
                    st.error = None
                    await self._poll_device_locked(contract, st, force_discovery=True)

            await asyncio.gather(
                *(_refresh_one(c) for c in contracts.values()),
                return_exceptions=True,
            )

        _, summary = self.get_liebherr_auth()
        summary["verified"] = bool(ver_info["verified"])
        if ver_info["devices_discovered"] is not None:
            summary["devices_discovered"] = ver_info["devices_discovered"]
        return 200, summary

    def _discover_cloud_sync(
        self,
        *,
        include_ids: bool = False,
        include_raw: bool = False,
    ) -> list[dict[str, Any]]:
        client = self._client(writes_enabled=False)
        raw_devices = client.list_devices_raw()
        out: list[dict[str, Any]] = []
        seen_slugs: set[str] = set()
        for idx, raw_dev in enumerate(raw_devices, start=1):
            info = liebherr_api.parse_device_info(raw_dev)
            if info is None:
                continue
            raw_controls = client.get_controls_raw(info.cloud_device_id)
            snap = liebherr_api.parse_controls_snapshot(
                raw_controls,
                cloud_device_id=info.cloud_device_id,
                info=info,
                received_at=self.now(),
            )
            base_slug = _slugify(info.nickname or info.device_name, f"appliance_{idx}")
            slug = base_slug
            suffix = 2
            while slug in seen_slugs:
                slug = f"{base_slug}_{suffix}"
                suffix += 1
            seen_slugs.add(slug)

            details = _serialize_snapshot_details(snap)
            entry: dict[str, Any] = {
                "suggested_id": slug,
                "cloud_id_hint": liebherr_api.mask_cloud_id(info.cloud_device_id),
                "nickname": info.nickname,
                "device_name": info.device_name,
                "device_type": info.device_type,
                **details,
            }
            if include_ids:
                entry["cloud_device_id"] = info.cloud_device_id
            if include_raw:
                entry["raw_device"] = raw_dev
                entry["raw_controls"] = raw_controls
            out.append(entry)
        return out

    async def discover_liebherr(self, data: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        unknown = sorted(set(data) - {"include_ids", "include_raw"})
        if unknown:
            raise HttpError(400, f"unknown field(s): {', '.join(unknown)}")
        include_ids = bool(data.get("include_ids", False))
        include_raw = bool(data.get("include_raw", False))
        auth_info = self._auth.status_summary()
        if not auth_info["configured"]:
            return 409, {"ok": False, "error": "liebherr_auth_required"}
        if auth_info["auth_circuit_open"]:
            return 409, {"ok": False, "error": "auth_circuit_open"}
        rem = self._backoff_remaining_s()
        if rem is not None:
            return 429, {"ok": False, "error": "rate_limited", "retry_after": rem}
        try:
            devices = await asyncio.to_thread(
                self._discover_cloud_sync,
                include_ids=include_ids,
                include_raw=include_raw,
            )
        except liebherr_api.LiebherrError as err:
            if err.code == "rate_limited":
                retry_s = self._record_rate_limit(err.retry_after)
                return 429, {"ok": False, "error": "rate_limited", "retry_after": retry_s}
            if err.code in ("unauthorized", "forbidden"):
                return 401, {"ok": False, "error": err.code}
            if err.code == "auth_circuit_open":
                return 409, {"ok": False, "error": err.code}
            return 502, {"ok": False, "error": err.code}
        self._clear_rate_limit()
        return 200, {
            "ok": True,
            "provider": LIEBHERR_PROVIDER,
            "devices": devices,
        }

    async def sync_liebherr_devices(self, data: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        unknown = sorted(set(data) - {"devices", "discover", "dry_run"})
        if unknown:
            raise HttpError(400, f"unknown field(s): {', '.join(unknown)}")
        raw_devices = data.get("devices")
        if not isinstance(raw_devices, list):
            raise HttpError(400, "devices must be a list.")
        discover = bool(data.get("discover", False))
        dry_run = bool(data.get("dry_run", False))

        existing = self._contracts()
        parsed_specs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in raw_devices:
            if not isinstance(entry, Mapping):
                raise HttpError(400, "each device entry must be an object.")
            dev_id = entry.get("device_id")
            if not isinstance(dev_id, str) or not DEVICE_ID.fullmatch(dev_id):
                raise HttpError(400, f"invalid device_id: {dev_id!r}")
            if dev_id in seen_ids:
                raise HttpError(400, f"duplicate device_id: {dev_id!r}")
            seen_ids.add(dev_id)

            raw_scale = entry.get("scale", "F")
            try:
                scale = liebherr_api._validate_scale(raw_scale)
            except ValueError as err:
                raise HttpError(400, f"invalid scale for {dev_id!r}: {err}") from None

            cid_override = entry.get("cloud_device_id")
            if cid_override is not None:
                try:
                    cid_override = liebherr_api._validate_cloud_device_id(cid_override)
                except ValueError as err:
                    raise HttpError(400, f"invalid cloud_device_id for {dev_id!r}: {err}") from None

            parsed_specs.append({
                "device_id": dev_id,
                "nickname": liebherr_api._clean_text(entry.get("nickname"), limit=128),
                "kind": liebherr_api._clean_text(entry.get("kind"), limit=64),
                "scale": scale,
                "writes_enabled": bool(entry.get("writes_enabled", False)),
                "cloud_device_id": cid_override,
            })

        need_discover = discover or any(
            spec["cloud_device_id"] is None and spec["device_id"] not in existing
            for spec in parsed_specs
        )
        cloud_infos: tuple[liebherr_api.LiebherrDeviceInfo, ...] = ()
        if need_discover:
            auth_info = self._auth.status_summary()
            if not auth_info["configured"]:
                return 409, {"ok": False, "error": "liebherr_auth_required"}
            if auth_info["auth_circuit_open"]:
                return 409, {"ok": False, "error": "auth_circuit_open"}
            rem = self._backoff_remaining_s()
            if rem is not None:
                return 429, {"ok": False, "error": "rate_limited", "retry_after": rem}
            try:
                client = self._client(writes_enabled=False)
                cloud_infos = await asyncio.to_thread(client.list_devices)
            except liebherr_api.LiebherrError as err:
                if err.code == "rate_limited":
                    retry_s = self._record_rate_limit(err.retry_after)
                    return 429, {"ok": False, "error": "rate_limited", "retry_after": retry_s}
                if err.code in ("unauthorized", "forbidden"):
                    return 401, {"ok": False, "error": err.code}
                if err.code == "auth_circuit_open":
                    return 409, {"ok": False, "error": err.code}
                return 502, {"ok": False, "error": err.code}
            self._clear_rate_limit()
            async with self._discovery_lock:
                self._discovered_devices = {d.cloud_device_id: d for d in cloud_infos}
                self._last_discovery_at = self.now()

        taken_ids: set[str] = {
            spec["cloud_device_id"] for spec in parsed_specs if spec["cloud_device_id"]
        }
        for dev_id, contract in existing.items():
            if dev_id not in seen_ids:
                taken_ids.add(contract.cloud_device_id)
            elif not discover:
                spec_match = next((s for s in parsed_specs if s["device_id"] == dev_id), None)
                if spec_match is not None and spec_match["cloud_device_id"] is None:
                    taken_ids.add(contract.cloud_device_id)

        created: list[str] = []
        updated: list[str] = []
        unchanged: list[str] = []
        unmatched: list[str] = []
        warnings: list[str] = []
        planned: list[dict[str, Any]] = []
        to_write: list[liebherr_api.LiebherrDeviceContract] = []

        for spec in parsed_specs:
            dev_id = spec["device_id"]
            ex = existing.get(dev_id)
            matched_nickname: str | None = spec["nickname"]

            if spec["cloud_device_id"] is not None:
                chosen_cid = spec["cloud_device_id"]
                id_source = "override"
            elif ex is not None and not discover:
                chosen_cid = ex.cloud_device_id
                id_source = "preserved"
            else:
                try:
                    matched = liebherr_api.match_cloud_device(
                        cloud_infos,
                        device_id=dev_id,
                        nickname=spec["nickname"],
                        kind=spec["kind"],
                        taken_ids=taken_ids,
                    )
                except ValueError as err:
                    unmatched.append(dev_id)
                    warnings.append(str(err))
                    planned.append({
                        "device_id": dev_id,
                        "action": "unmatched",
                        "id_source": "none",
                        "writes_enabled": spec["writes_enabled"],
                        "scale": spec["scale"],
                        "refreshed": False,
                    })
                    continue
                assert isinstance(matched, liebherr_api.LiebherrDeviceInfo)
                chosen_cid = matched.cloud_device_id
                taken_ids.add(chosen_cid)
                id_source = "discovered"
                if not matched_nickname and matched.nickname:
                    matched_nickname = matched.nickname

            desired = liebherr_api.LiebherrDeviceContract(
                device_id=dev_id,
                cloud_device_id=chosen_cid,
                writes_enabled=spec["writes_enabled"],
                nickname=matched_nickname,
                scale=spec["scale"],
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
                "refreshed": False,
            })

        if not dry_run and to_write:
            for contract in to_write:
                write_device_contract(self.secrets, contract)
            changed_names = [c.device_id for c in to_write]
            self.log(f"liebherr sync updated devices: {', '.join(changed_names)}")

            by_id = {c.device_id: c for c in to_write}

            async def _refresh_one(item: dict[str, Any], contract: liebherr_api.LiebherrDeviceContract) -> None:
                st = self._state(contract.device_id)
                async with st.lock:
                    ok_poll, _err, _retry = await self._poll_device_locked(contract, st, force_discovery=False)
                    item["refreshed"] = ok_poll

            await asyncio.gather(
                *(_refresh_one(item, by_id[item["device_id"]]) for item in planned if item["device_id"] in by_id),
                return_exceptions=True,
            )

        return 200, {
            "ok": True,
            "dry_run": dry_run,
            "changed": [*created, *updated],
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "unmatched": unmatched,
            "warnings": warnings,
            "devices": planned,
        }

    # ---- Prometheus /metrics ----

    async def render_metrics(self) -> str:
        contracts = self._contracts()
        for dev_id, contract in sorted(contracts.items()):
            state = self._state(dev_id)
            await self._ensure_device_polled(contract, state, force=False)

        samples: list[tuple[str, dict[str, str], float]] = []
        samples.append(("thermite_appliances_helper_up", {}, 1.0))
        samples.append((
            "thermite_appliances_auth_circuit_open",
            {"provider": LIEBHERR_PROVIDER},
            1.0 if self.auth_circuit_open() else 0.0,
        ))
        backoff_rem = self._backoff_remaining_s()
        samples.append((
            "thermite_appliances_rate_limit_backoff_seconds",
            {"provider": LIEBHERR_PROVIDER},
            float(backoff_rem) if backoff_rem is not None else 0.0,
        ))

        current_now = self.now()
        for dev_id, _contract in sorted(contracts.items()):
            state = self._state(dev_id)
            snap = state.snapshot
            is_online = bool(snap is not None and snap.online and not state.not_reported and state.error is None)
            is_stale = True if (snap is None or state.not_reported) else snap.stale(current_now, self.stale_after_s)
            samples.append((
                "thermite_appliances_device_online",
                {"provider": LIEBHERR_PROVIDER, "device": dev_id},
                1.0 if is_online else 0.0,
            ))
            samples.append((
                "thermite_appliances_device_stale",
                {"provider": LIEBHERR_PROVIDER, "device": dev_id},
                1.0 if is_stale else 0.0,
            ))

            if snap is None or state.not_reported:
                continue

            samples.append((
                "thermite_appliances_device_last_update_timestamp_seconds",
                {"provider": LIEBHERR_PROVIDER, "device": dev_id},
                snap.received_at.timestamp(),
            ))

            for zone in snap.zones:
                if zone.value is not None:
                    samples.append((
                        "thermite_appliances_zone_temp_degrees",
                        {"provider": LIEBHERR_PROVIDER, "device": dev_id, "zone": zone.zone_key, "unit": zone.unit},
                        zone.value,
                    ))
                if zone.target is not None:
                    samples.append((
                        "thermite_appliances_zone_target_degrees",
                        {"provider": LIEBHERR_PROVIDER, "device": dev_id, "zone": zone.zone_key, "unit": zone.unit},
                        zone.target,
                    ))
                if zone.min_temp is not None:
                    samples.append((
                        "thermite_appliances_zone_min_degrees",
                        {"provider": LIEBHERR_PROVIDER, "device": dev_id, "zone": zone.zone_key, "unit": zone.unit},
                        zone.min_temp,
                    ))
                if zone.max_temp is not None:
                    samples.append((
                        "thermite_appliances_zone_max_degrees",
                        {"provider": LIEBHERR_PROVIDER, "device": dev_id, "zone": zone.zone_key, "unit": zone.unit},
                        zone.max_temp,
                    ))

            mode_active: dict[str, bool] = {}
            mode_states: dict[tuple[str, str], bool] = {}
            for toggle in snap.toggles:
                if toggle.value is not None:
                    mode_active[toggle.name] = mode_active.get(toggle.name, False) or bool(toggle.value)
            if snap.icemaker:
                mode_active["icemaker"] = any(c.mode in ("ON", "MAX_ICE") for c in snap.icemaker)
                if any(c.has_max_ice for c in snap.icemaker):
                    mode_active["max_ice"] = any(c.mode == "MAX_ICE" for c in snap.icemaker)
                for im in snap.icemaker:
                    allowed_im = list(im.supported_modes) if im.supported_modes else list(
                        liebherr_api.ICEMAKER_MODES_MAX if im.has_max_ice else liebherr_api.ICEMAKER_MODES_BASE
                    )
                    if im.mode and im.mode not in allowed_im:
                        allowed_im.append(im.mode)
                    for st_name in allowed_im:
                        key_ms = ("icemaker", st_name)
                        mode_states[key_ms] = mode_states.get(key_ms, False) or (im.mode == st_name)
            if snap.hydrobreeze:
                mode_active["hydrobreeze"] = any(c.mode not in (None, "OFF") for c in snap.hydrobreeze)
                for hb in snap.hydrobreeze:
                    allowed_hb = list(hb.supported_modes) if hb.supported_modes else list(liebherr_api.HYDROBREEZE_MODES)
                    if hb.mode and hb.mode not in allowed_hb:
                        allowed_hb.append(hb.mode)
                    for st_name in allowed_hb:
                        key_ms = ("hydrobreeze", st_name)
                        mode_states[key_ms] = mode_states.get(key_ms, False) or (hb.mode == st_name)
            if snap.biofreshplus:
                mode_active["biofreshplus"] = any(c.mode not in (None, "OFF") for c in snap.biofreshplus)
                for bf in snap.biofreshplus:
                    allowed_bf = list(bf.supported_modes)
                    if bf.mode and bf.mode not in allowed_bf:
                        allowed_bf.append(bf.mode)
                    for st_name in allowed_bf:
                        key_ms = ("biofreshplus", st_name)
                        mode_states[key_ms] = mode_states.get(key_ms, False) or (bf.mode == st_name)
            if snap.presentation_light is not None and snap.presentation_light.target is not None:
                mode_active["presentationlight"] = snap.presentation_light.target > 0
                samples.append((
                    "thermite_appliances_presentation_light_level",
                    {"provider": LIEBHERR_PROVIDER, "device": dev_id},
                    float(snap.presentation_light.target),
                ))
            if snap.autodoor:
                mode_active["autodoor"] = any(c.value is True for c in snap.autodoor)

            for mode_name in sorted(mode_active):
                samples.append((
                    "thermite_appliances_mode_active",
                    {"provider": LIEBHERR_PROVIDER, "device": dev_id, "mode": mode_name},
                    1.0 if mode_active[mode_name] else 0.0,
                ))
            for mode_name, state_name in sorted(mode_states):
                samples.append((
                    "thermite_appliances_mode_state",
                    {"provider": LIEBHERR_PROVIDER, "device": dev_id, "mode": mode_name, "state": state_name},
                    1.0 if mode_states[(mode_name, state_name)] else 0.0,
                ))

            for alarm_name in sorted(snap.alarms):
                samples.append((
                    "thermite_appliances_alarm_active",
                    {"provider": LIEBHERR_PROVIDER, "device": dev_id, "alarm": alarm_name},
                    1.0 if snap.alarms[alarm_name] else 0.0,
                ))

        with self._metrics_lock:
            write_counts = dict(self._write_outcomes)
            cloud_counts = dict(self._cloud_requests)
            duration_sums = dict(self._cloud_duration_sum)
            duration_counts = dict(self._cloud_duration_count)

        device_keys: list[tuple[str, str]] = [(LIEBHERR_PROVIDER, dev_id) for dev_id in sorted(contracts)]
        for prov, dev_id, _outcome in sorted(write_counts):
            if (prov, dev_id) not in device_keys:
                device_keys.append((prov, dev_id))
        for prov, dev_id in device_keys:
            for outcome in WRITE_OUTCOMES:
                samples.append((
                    "thermite_appliances_write_outcomes_total",
                    {"provider": prov, "device": dev_id, "outcome": outcome},
                    float(write_counts.get((prov, dev_id, outcome), 0)),
                ))

        statuses = list(CLOUD_REQUEST_STATUSES)
        for prov, st_label in sorted(cloud_counts):
            if prov == LIEBHERR_PROVIDER and st_label not in statuses:
                statuses.append(st_label)
        for st_label in statuses:
            samples.append((
                "thermite_appliances_cloud_requests_total",
                {"provider": LIEBHERR_PROVIDER, "status": st_label},
                float(cloud_counts.get((LIEBHERR_PROVIDER, st_label), 0)),
            ))
        samples.append((
            "thermite_appliances_cloud_request_duration_seconds_sum",
            {"provider": LIEBHERR_PROVIDER},
            float(duration_sums.get(LIEBHERR_PROVIDER, 0.0)),
        ))
        samples.append((
            "thermite_appliances_cloud_request_duration_seconds_count",
            {"provider": LIEBHERR_PROVIDER},
            float(duration_counts.get(LIEBHERR_PROVIDER, 0)),
        ))

        return _render_prometheus(samples)

    # ---- HTTP routing ----

    async def request(self, method: str, target: str, body: bytes) -> tuple[int, dict[str, Any] | _TextBody]:
        split = urllib.parse.urlsplit(target)
        if split.path == "/health":
            if method != "GET":
                raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
            count = len(self._contracts())
            return 200, {
                "ok": True,
                "commissioned": count,
                "liebherr_devices": count,
                "auth_circuit_open": self.auth_circuit_open(),
            }

        if split.path == "/metrics":
            if method != "GET":
                raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
            return 200, _TextBody(await self.render_metrics(), PROMETHEUS_CONTENT_TYPE)

        segments = split.path.split("/")
        if len(segments) >= 3 and segments[:2] == ["", "liebherr"]:
            sub = urllib.parse.unquote(segments[2])
            if sub == "overview" and len(segments) == 3:
                if method != "GET":
                    raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
                return await self.get_liebherr_overview()

            if sub == "auth" and len(segments) == 3:
                if method == "GET":
                    return self.get_liebherr_auth()
                if method == "POST":
                    return await self.set_liebherr_auth(parse_body(body))
                raise HttpError(405, f"{method} is not allowed here; use GET or POST.", allow="GET, POST")

            if sub == "discover" and len(segments) == 3:
                if method != "POST":
                    raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
                return await self.discover_liebherr(parse_body(body, allow_empty=True))

            if sub == "sync" and len(segments) == 3:
                if method != "POST":
                    raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
                return await self.sync_liebherr_devices(parse_body(body))

            if sub == "devices" and len(segments) in (4, 5):
                ident = urllib.parse.unquote(segments[3])
                if not DEVICE_ID.fullmatch(ident):
                    raise HttpError(400, f"The device id {ident[:70]!r} is not valid.")
                if len(segments) == 4:
                    if method != "GET":
                        raise HttpError(405, f"{method} is not allowed here; use GET.", allow="GET")
                    return await self.get_liebherr_device(ident)
                action = urllib.parse.unquote(segments[4])
                if action not in ("command", "refresh"):
                    raise HttpError(404, f"No such path: {split.path[:100]}")
                if method != "POST":
                    raise HttpError(405, f"{method} is not allowed here; use POST.", allow="POST")
                if action == "refresh":
                    return await self.refresh_liebherr_device(ident)
                return await self.command_liebherr_device(ident, parse_body(body))

        raise HttpError(404, f"No such path: {split.path[:100]}")

    async def close(self) -> None:
        if self._bg_poller_task is not None:
            self._bg_poller_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._bg_poller_task
            self._bg_poller_task = None
        for task in list(self._poll_tasks.values()):
            task.cancel()
        if self._poll_tasks:
            await asyncio.gather(*self._poll_tasks.values(), return_exceptions=True)
            self._poll_tasks.clear()
        for writer in list(self._clients):
            with contextlib.suppress(Exception):
                writer.close()


def parse_body(body: bytes, *, allow_empty: bool = False) -> dict[str, Any]:
    if allow_empty and not body.strip():
        return {}
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HttpError(400, "The body is not JSON.") from None
    if not isinstance(data, dict):
        raise HttpError(400, "The body must be a JSON object.")
    return data


async def read_request(
    reader: asyncio.StreamReader,
    *,
    first_timeout: float = READ_TIMEOUT,
) -> tuple[str, str, bytes, bool]:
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
    retry_after: int | None = None,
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
    if retry_after is not None:
        head.append(f"Retry-After: {retry_after}")
    return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + payload


async def _exchange(
    service: AppliancesService,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    service._clients.add(writer)
    first = True
    try:
        while True:
            allow = None
            keep_alive = False
            answer: dict[str, Any] | _TextBody
            try:
                method, target, body, keep_alive = await read_request(
                    reader,
                    first_timeout=READ_TIMEOUT if first else IDLE_TIMEOUT,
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
                ra_val = answer.get("retry_after") if status == 429 and isinstance(answer, dict) else None
                ra_int = ra_val if type(ra_val) is int and ra_val >= 0 else None
                writer.write(response(status, answer, allow, keep_alive=keep_alive, retry_after=ra_int))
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


async def serve(service: AppliancesService, host: str, port: int) -> asyncio.Server:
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
            listener("appliances", number)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
    return host, number


def check_listen(host: str, *, allow_remote: bool = False) -> None:
    """Refuse non-loopback bind addresses unless allow_remote is explicitly set."""
    if not ipaddress.ip_address(host).is_loopback and not allow_remote:
        raise ValueError(
            f"refusing to listen on non-loopback address {host}; the API has no authentication, "
            "so it serves only this host unless --allow-remote is given"
        )


async def _run(arguments: argparse.Namespace) -> None:
    host, port = arguments.listen
    service = AppliancesService(arguments.secrets, background_poll=True, jitter_s=5.0)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oh_appliances.daemon", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--listen",
        type=parse_listen,
        default=parse_listen(LISTEN),
        metavar="HOST:PORT",
        help=f"address to serve on (default {LISTEN})",
    )
    parser.add_argument(
        "--secrets",
        type=Path,
        default=SECRETS,
        metavar="DIR",
        help=f"where commissioning contracts and Liebherr API keys are stored (default {SECRETS})",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback --listen address: anyone who reaches it can read and "
             "command commissioned appliances, as the localhost API has no authentication",
    )
    arguments = parser.parse_args(argv)
    try:
        check_listen(arguments.listen[0], allow_remote=arguments.allow_remote)
    except ValueError as err:
        parser.error(str(err))
    asyncio.run(_run(arguments))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
