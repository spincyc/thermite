"""The localhost power helper daemon: a small HTTP service on 127.0.0.1 that
drives commissioned local smart plugs (starting with Tuya Local v3.1–v3.5) for
openHAB and the Thermite gateway, and exports native Prometheus metrics.

Private device secrets (Tuya 16-byte `local_key` and raw `gw_id`) stay strictly
inside private 0700/0600 service state (`power/secrets/devices/<id>.json`),
never in `devices.yaml`, Git, `conf/`, logs, or normal HTTP responses.

    GET  /health                       {"ok": true, "devices": N, "commissioned": N, "online": N}
    GET  /metrics                      Prometheus text exposition (0.0.4)
    GET  /power/overview               all configured/commissioned power devices
    GET  /power/devices/<id>           single plug status, switch state, and metering (404 if unknown)
    POST /power/devices/<id>/command   send validated switch write (ON/OFF)
    POST /power/devices/<id>/refresh   cooldown-bounded immediate local LAN poll
    POST /power/discover               read-only LAN Tuya UDP discovery
    POST /power/commission             save 0600 device contract (gw_id + local_key), optional live verify
    POST /power/sync                   sync house specs into 0600 contracts (preserving keys) and hot-refresh

Binds 127.0.0.1:13631 (oh_ports.POWER_PORT) by default and refuses any
non-loopback address without --allow-remote. Standard library only.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import http
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.parse

from oh_paths import SITE as AREA
from oh_ports import POWER_PORT, listener
from oh_power import tuya_local as tuya

SECRETS = AREA / "var/secrets/power"
LISTEN = f"127.0.0.1:{POWER_PORT}"
DEVICE_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_BODY = 65536
MAX_HEAD = 8192
READ_TIMEOUT = 10.0
IDLE_TIMEOUT = 30.0

DEFAULT_POLL_INTERVAL_S = 30.0
DEFAULT_STALE_S = 120.0
DEFAULT_REFRESH_COOLDOWN_S = 5.0

DEVICES_DIR = "devices"
TUYA_PROVIDER = "tuya_local"
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

WRITE_OUTCOMES = ("confirmed", "different", "indeterminate", "refused", "failed")
POLL_STATUSES = ("ok", "timeout", "auth_error", "unreachable", "error")

METRIC_FAMILIES: dict[str, tuple[str, str]] = {
    "thermite_power_helper_up": (
        "gauge",
        "1 while the localhost power helper daemon is serving requests.",
    ),
    "thermite_power_device_commissioned": (
        "gauge",
        "1 when the power device has local credentials commissioned in private 0600 custody.",
    ),
    "thermite_power_device_online": (
        "gauge",
        "1 when the commissioned power device answered its last local poll.",
    ),
    "thermite_power_device_stale": (
        "gauge",
        "1 when the commissioned power device snapshot is absent or older than its freshness threshold.",
    ),
    "thermite_power_device_last_update_timestamp_seconds": (
        "gauge",
        "Unix timestamp of the power device's last successful local poll.",
    ),
    "thermite_power_switch_on": (
        "gauge",
        "1 when the smart plug relay is ON, 0 when OFF.",
    ),
    "thermite_power_watts": (
        "gauge",
        "Real-time active power draw in watts reported by a metering smart plug.",
    ),
    "thermite_power_current_amps": (
        "gauge",
        "Real-time electrical current in amperes reported by a metering smart plug.",
    ),
    "thermite_power_voltage_volts": (
        "gauge",
        "Line voltage in volts reported by a metering smart plug.",
    ),
    "thermite_power_energy_kwh": (
        "gauge",
        "Cumulative energy counter in kilowatt-hours reported by a metering smart plug.",
    ),
    "thermite_power_expected_min_watts": (
        "gauge",
        "Configured minimum expected load in watts while the smart plug relay is ON.",
    ),
    "thermite_power_expected_max_watts": (
        "gauge",
        "Configured maximum expected load in watts while the smart plug relay is ON.",
    ),
    "thermite_power_poll_requests_total": (
        "counter",
        "Local power device poll attempts by provider, device, and status.",
    ),
    "thermite_power_poll_duration_seconds_sum": (
        "counter",
        "Cumulative local power device poll duration in seconds.",
    ),
    "thermite_power_poll_duration_seconds_count": (
        "counter",
        "Total number of timed local power device poll attempts.",
    ),
    "thermite_power_write_outcomes_total": (
        "counter",
        "Power switch write outcomes by provider, device, and outcome.",
    ),
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _escape_prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_prom_val(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


@dataclass
class DeviceContract:
    """Private 0600 commissioning contract for one smart plug."""

    device_id: str
    provider: str = TUYA_PROVIDER
    ip: str = ""
    port: int = tuya.TUYA_TCP_PORT
    gw_id: str = ""
    local_key: str = ""
    version: str = "3.5"
    product_key: str | None = None
    label: str = ""
    room: str = ""
    room_label: str = ""
    kind: str = "smart_plug"
    control: bool = True
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    switch_dp: str = tuya.DEFAULT_SWITCH_DP
    current_dp: str = tuya.DEFAULT_CURRENT_DP
    power_dp: str = tuya.DEFAULT_POWER_DP
    voltage_dp: str = tuya.DEFAULT_VOLTAGE_DP
    energy_dp: str = tuya.DEFAULT_ENERGY_DP
    current_scale: float = tuya.DEFAULT_CURRENT_SCALE
    power_scale: float = tuya.DEFAULT_POWER_SCALE
    voltage_scale: float = tuya.DEFAULT_VOLTAGE_SCALE
    energy_scale: float = tuya.DEFAULT_ENERGY_SCALE
    expected_min_watts: float | None = None
    expected_max_watts: float | None = None

    @property
    def commissioned(self) -> bool:
        if not (self.ip and self.gw_id and self.local_key):
            return False
        try:
            tuya.validate_local_key(self.local_key)
        except tuya.TuyaAuthError:
            return False
        return self.version in tuya.SUPPORTED_VERSIONS

    def plug_spec(self) -> tuya.PlugSpec:
        return tuya.PlugSpec(
            switch_dp=self.switch_dp,
            current_dp=self.current_dp,
            power_dp=self.power_dp,
            voltage_dp=self.voltage_dp,
            energy_dp=self.energy_dp,
            current_scale=self.current_scale,
            power_scale=self.power_scale,
            voltage_scale=self.voltage_scale,
            energy_scale=self.energy_scale,
        )

    def to_secret_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "device_id": self.device_id,
            "provider": self.provider,
            "ip": self.ip,
            "port": self.port,
            "gw_id": self.gw_id,
            "local_key": self.local_key,
            "version": self.version,
            "label": self.label,
            "room": self.room,
            "room_label": self.room_label,
            "kind": self.kind,
            "control": self.control,
            "poll_interval_s": self.poll_interval_s,
            "switch_dp": self.switch_dp,
            "current_dp": self.current_dp,
            "power_dp": self.power_dp,
            "voltage_dp": self.voltage_dp,
            "energy_dp": self.energy_dp,
            "current_scale": self.current_scale,
            "power_scale": self.power_scale,
            "voltage_scale": self.voltage_scale,
            "energy_scale": self.energy_scale,
        }
        if self.product_key:
            out["product_key"] = self.product_key
        if self.expected_min_watts is not None:
            out["expected_min_watts"] = self.expected_min_watts
        if self.expected_max_watts is not None:
            out["expected_max_watts"] = self.expected_max_watts
        return out

    @classmethod
    def from_secret_dict(cls, device_id: str, data: Mapping[str, Any]) -> DeviceContract:
        def _dp(key: str, default: str) -> str:
            val = data.get(key)
            return str(val).strip() if val is not None and str(val).strip() else default

        def _scale(key: str, default: float) -> float:
            val = _finite(data.get(key))
            return val if val is not None and val > 0 else default

        poll_s = _finite(data.get("poll_interval_s"))
        port = data.get("port")
        version = str(data.get("version") or "3.5").strip()
        if version not in tuya.SUPPORTED_VERSIONS:
            version = "3.5"
        return cls(
            device_id=device_id,
            provider=str(data.get("provider") or TUYA_PROVIDER),
            ip=str(data.get("ip") or "").strip(),
            port=int(port) if type(port) is int and 1 <= port <= 65535 else tuya.TUYA_TCP_PORT,
            gw_id=str(data.get("gw_id") or "").strip(),
            local_key=str(data.get("local_key") or "").strip(),
            version=version,
            product_key=str(data.get("product_key") or "").strip() or None,
            label=str(data.get("label") or device_id),
            room=str(data.get("room") or ""),
            room_label=str(data.get("room_label") or ""),
            kind=str(data.get("kind") or "smart_plug"),
            control=bool(data.get("control", True)),
            poll_interval_s=max(10.0, min(300.0, poll_s)) if poll_s is not None else DEFAULT_POLL_INTERVAL_S,
            switch_dp=_dp("switch_dp", tuya.DEFAULT_SWITCH_DP),
            current_dp=_dp("current_dp", tuya.DEFAULT_CURRENT_DP),
            power_dp=_dp("power_dp", tuya.DEFAULT_POWER_DP),
            voltage_dp=_dp("voltage_dp", tuya.DEFAULT_VOLTAGE_DP),
            energy_dp=_dp("energy_dp", tuya.DEFAULT_ENERGY_DP),
            current_scale=_scale("current_scale", tuya.DEFAULT_CURRENT_SCALE),
            power_scale=_scale("power_scale", tuya.DEFAULT_POWER_SCALE),
            voltage_scale=_scale("voltage_scale", tuya.DEFAULT_VOLTAGE_SCALE),
            energy_scale=_scale("energy_scale", tuya.DEFAULT_ENERGY_SCALE),
            expected_min_watts=_finite(data.get("expected_min_watts")),
            expected_max_watts=_finite(data.get("expected_max_watts")),
        )


@dataclass
class DeviceState:
    """Live runtime snapshot for one smart plug."""

    contract: DeviceContract
    online: bool = False
    reading: tuya.PlugReading | None = None
    last_ok: datetime | None = None
    last_attempt: datetime | None = None
    last_error: str | None = None
    write_state: str = "idle"
    last_write_at: datetime | None = None
    last_refresh_req_mono: float = 0.0
    poll_counts: dict[str, int] | None = None
    poll_duration_sum: float = 0.0
    poll_duration_count: int = 0
    write_counts: dict[str, int] | None = None

    def __post_init__(self) -> None:
        if self.poll_counts is None:
            self.poll_counts = {s: 0 for s in POLL_STATUSES}
        if self.write_counts is None:
            self.write_counts = {o: 0 for o in WRITE_OUTCOMES}


ClientFactory = Callable[[DeviceContract], Any]


def default_client_factory(contract: DeviceContract) -> tuya.TuyaLocalClient:
    return tuya.TuyaLocalClient(
        contract.ip,
        contract.gw_id,
        contract.local_key,
        version=contract.version,
        port=contract.port,
        timeout=4.0,
    )


class PowerService:
    """Core state, polling, control, commissioning, and Prometheus metrics for smart plugs."""

    def __init__(
        self,
        secrets_dir: Path,
        *,
        clock: Callable[[], datetime] = _now_utc,
        monotonic: Callable[[], float] = time.monotonic,
        client_factory: ClientFactory = default_client_factory,
        discover_fn: Callable[..., list[tuya.DiscoveredPlug]] = tuya.discover_lan,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        stale_s: float = DEFAULT_STALE_S,
        refresh_cooldown_s: float = DEFAULT_REFRESH_COOLDOWN_S,
    ) -> None:
        self.secrets_dir = Path(secrets_dir)
        self.devices_dir = self.secrets_dir / DEVICES_DIR
        self._clock = clock
        self._monotonic = monotonic
        self._client_factory = client_factory
        self._discover_fn = discover_fn
        self.poll_interval_s = float(poll_interval_s)
        self.stale_s = float(stale_s)
        self.refresh_cooldown_s = float(refresh_cooldown_s)
        self._lock = threading.RLock()
        self._devices: dict[str, DeviceState] = {}
        self.load_contracts()

    def load_contracts(self) -> None:
        """Load or hot-reload device contracts from private 0600 state."""
        loaded: dict[str, DeviceContract] = {}
        if self.devices_dir.is_dir():
            for path in sorted(self.devices_dir.glob("*.json")):
                ident = path.stem
                if not DEVICE_ID.fullmatch(ident):
                    continue
                raw = _read_json(path)
                if raw is None:
                    continue
                loaded[ident] = DeviceContract.from_secret_dict(ident, raw)
        with self._lock:
            new_map: dict[str, DeviceState] = {}
            for ident, contract in loaded.items():
                prev = self._devices.get(ident)
                if prev is not None:
                    prev.contract = contract
                    new_map[ident] = prev
                else:
                    new_map[ident] = DeviceState(contract=contract)
            self._devices = new_map

    def _is_stale(self, state: DeviceState, now: datetime) -> bool:
        if not state.contract.commissioned:
            return False
        if state.last_ok is None:
            return True
        threshold = max(self.stale_s, state.contract.poll_interval_s * 3.0)
        return (now - state.last_ok).total_seconds() > threshold

    def _status_code(self, state: DeviceState, now: datetime) -> str:
        if not state.contract.commissioned:
            return "uncommissioned"
        if state.last_error == "auth_error":
            return "error"
        if not state.online and state.last_attempt is not None:
            return "offline"
        if self._is_stale(state, now):
            return "stale"
        if state.online:
            return "ok"
        return "unavailable"

    def _device_public(self, state: DeviceState, now: datetime) -> dict[str, Any]:
        c = state.contract
        stale = self._is_stale(state, now)
        status = self._status_code(state, now)
        r = state.reading
        reading_dict = r.to_dict() if r is not None else {
            "switch_on": None,
            "power_watts": None,
            "current_amps": None,
            "voltage_volts": None,
            "energy_kwh": None,
            "countdown_s": None,
            "relay_status": None,
            "metered": False,
            "dps": {},
        }
        load_warning: str | None = None
        if r is not None and r.switch_on is True and r.power_watts is not None:
            if c.expected_min_watts is not None and r.power_watts < c.expected_min_watts:
                load_warning = "below_expected_load"
            elif c.expected_max_watts is not None and r.power_watts > c.expected_max_watts:
                load_warning = "above_expected_load"
        return {
            "ok": status == "ok",
            "id": c.device_id,
            "provider": c.provider,
            "label": c.label or c.device_id,
            "room": c.room,
            "room_label": c.room_label or c.room,
            "kind": c.kind,
            "ip": c.ip,
            "version": c.version,
            "product_key": c.product_key,
            "gw_id_hint": tuya.redact_id(c.gw_id),
            "key_configured": bool(c.local_key),
            "commissioned": c.commissioned,
            "control": c.control,
            "online": state.online,
            "stale": stale,
            "has_error": state.last_error in ("auth_error", "protocol_error") or load_warning is not None,
            "status": status,
            "error": state.last_error,
            "load_warning": load_warning,
            "expected_min_watts": c.expected_min_watts,
            "expected_max_watts": c.expected_max_watts,
            "write_state": state.write_state,
            "last_write_at": _iso(state.last_write_at),
            "received_at": _iso(state.last_ok),
            "last_attempt_at": _iso(state.last_attempt),
            "time_basis": "local_lan_poll",
            "switch_on": reading_dict["switch_on"],
            "power_watts": reading_dict["power_watts"],
            "current_amps": reading_dict["current_amps"],
            "voltage_volts": reading_dict["voltage_volts"],
            "energy_kwh": reading_dict["energy_kwh"],
            "countdown_s": reading_dict["countdown_s"],
            "relay_status": reading_dict["relay_status"],
            "metered": reading_dict["metered"],
        }

    def health(self) -> dict[str, Any]:
        with self._lock:
            states = list(self._devices.values())
            total = len(states)
            commissioned = sum(1 for s in states if s.contract.commissioned)
            online = sum(1 for s in states if s.contract.commissioned and s.online)
        return {
            "ok": True,
            "devices": total,
            "commissioned": commissioned,
            "online": online,
        }

    def overview(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            items = [self._device_public(self._devices[k], now) for k in sorted(self._devices)]
        return {
            "ok": True,
            "generated_at": _iso(now),
            "devices": items,
        }

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        now = self._clock()
        with self._lock:
            state = self._devices.get(device_id)
            if state is None:
                return None
            return self._device_public(state, now)

    def poll_device(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._devices.get(device_id)
            if state is None:
                return None
            contract = state.contract
        if not contract.commissioned:
            return self.get_device(device_id)

        started = self._monotonic()
        now = self._clock()
        status_label = "error"
        reading: tuya.PlugReading | None = None
        err_code: str | None = None
        try:
            client = self._client_factory(contract)
            dps = client.status()
            reading = tuya.decode_plug_dps(dps, contract.plug_spec())
            status_label = "ok"
        except tuya.TuyaAuthError:
            status_label = "auth_error"
            err_code = "auth_error"
        except tuya.TuyaTimeoutError:
            status_label = "timeout"
            err_code = "transport_timeout"
        except tuya.TuyaConnectionError:
            status_label = "unreachable"
            err_code = "transport_unavailable"
        except tuya.TuyaError as exc:
            status_label = "error"
            err_code = exc.code or "protocol_error"
        except Exception:
            status_label = "error"
            err_code = "unexpected_error"

        elapsed = max(0.0, self._monotonic() - started)
        with self._lock:
            cur = self._devices.get(device_id)
            if cur is None:
                return None
            cur.last_attempt = now
            cur.poll_duration_sum += elapsed
            cur.poll_duration_count += 1
            assert cur.poll_counts is not None
            cur.poll_counts[status_label] = cur.poll_counts.get(status_label, 0) + 1
            if reading is not None:
                cur.reading = reading
                cur.online = True
                cur.last_ok = now
                cur.last_error = None
            else:
                cur.online = False
                cur.last_error = err_code
            return self._device_public(cur, now)

    def poll_all(self) -> None:
        with self._lock:
            ids = sorted(self._devices)
        for ident in ids:
            self.poll_device(ident)

    def refresh_device(self, device_id: str) -> tuple[int, dict[str, Any]]:
        now_mono = self._monotonic()
        with self._lock:
            state = self._devices.get(device_id)
            if state is None:
                return 404, {"ok": False, "error": "unknown_device"}
            if not state.contract.commissioned:
                return 409, {"ok": False, "error": "not_commissioned", "device": self._device_public(state, self._clock())}
            since = now_mono - state.last_refresh_req_mono
            if state.last_refresh_req_mono > 0 and since < self.refresh_cooldown_s:
                return 200, {
                    "ok": True,
                    "throttled": True,
                    "retry_after_s": round(self.refresh_cooldown_s - since, 1),
                    "device": self._device_public(state, self._clock()),
                }
            state.last_refresh_req_mono = now_mono
        updated = self.poll_device(device_id)
        return 200, {"ok": bool(updated and updated.get("ok")), "throttled": False, "device": updated}

    def command_device(self, device_id: str, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """Send a validated ON/OFF switch write with honest confirmation semantics."""
        with self._lock:
            state = self._devices.get(device_id)
            if state is None:
                return 404, {"ok": False, "error": "unknown_device"}
            contract = state.contract
            if not contract.control:
                assert state.write_counts is not None
                state.write_counts["refused"] += 1
                return 403, {"ok": False, "error": "read_only", "write_state": state.write_state}
            if not contract.commissioned:
                assert state.write_counts is not None
                state.write_counts["refused"] += 1
                return 409, {"ok": False, "error": "not_commissioned", "write_state": state.write_state}

        desired = _parse_switch_command(payload)
        if desired is None:
            with self._lock:
                cur = self._devices.get(device_id)
                if cur is not None and cur.write_counts is not None:
                    cur.write_counts["refused"] += 1
            return 400, {"ok": False, "error": "invalid_command"}

        now = self._clock()
        outcome = "failed"
        err_code: str | None = None
        reading: tuya.PlugReading | None = None
        http_status = 200

        try:
            client = self._client_factory(contract)
            dps = client.set_dps({contract.switch_dp: desired})
            reading = tuya.decode_plug_dps(dps, contract.plug_spec())
            if reading.switch_on is desired:
                outcome = "confirmed"
            elif reading.switch_on is None:
                outcome = "acknowledged"
            else:
                outcome = "different"
                err_code = "state_mismatch"
                http_status = 409
        except tuya.TuyaAuthError:
            outcome = "failed"
            err_code = "auth_error"
            http_status = 502
        except tuya.TuyaTimeoutError:
            # Ambiguous outcome after socket send/read timeout: NEVER retry automatically.
            outcome = "indeterminate"
            err_code = "transport_timeout"
            http_status = 504
        except tuya.TuyaConnectionError:
            outcome = "indeterminate"
            err_code = "transport_unavailable"
            http_status = 502
        except tuya.TuyaError as exc:
            outcome = "failed"
            err_code = exc.code or "protocol_error"
            http_status = 502
        except Exception:
            outcome = "failed"
            err_code = "unexpected_error"
            http_status = 502

        with self._lock:
            cur = self._devices.get(device_id)
            if cur is None:
                return 404, {"ok": False, "error": "unknown_device"}
            cur.last_write_at = now
            cur.write_state = outcome if outcome != "failed" else "indeterminate"
            assert cur.write_counts is not None
            metric_outcome = outcome if outcome in WRITE_OUTCOMES else "confirmed"
            if outcome == "acknowledged":
                metric_outcome = "confirmed"
            cur.write_counts[metric_outcome] = cur.write_counts.get(metric_outcome, 0) + 1
            if reading is not None:
                cur.reading = reading
                cur.online = True
                cur.last_ok = now
                cur.last_error = None
            elif err_code is not None:
                cur.last_error = err_code
                if err_code in ("transport_timeout", "transport_unavailable"):
                    cur.online = False
            public = self._device_public(cur, now)
        return http_status, {
            "ok": outcome in ("confirmed", "acknowledged"),
            "write_state": outcome,
            "error": err_code,
            "device": public,
        }

    def discover(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        req = payload or {}
        timeout = _finite(req.get("timeout"))
        wait = max(1.0, min(15.0, timeout)) if timeout is not None else 4.0
        target_ip = str(req.get("ip") or "").strip() or None
        include_ids = bool(req.get("include_ids", False))
        found = self._discover_fn(timeout=wait, target_ip=target_ip)
        return {
            "ok": True,
            "devices": [plug.to_public_dict(include_ids=include_ids) for plug in found],
        }

    def commission(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        ident = str(payload.get("device_id") or payload.get("id") or "").strip()
        if not DEVICE_ID.fullmatch(ident):
            return 400, {"ok": False, "error": "invalid_device_id"}
        existing = _read_json(self.devices_dir / f"{ident}.json") or {}
        ip = str(payload.get("ip") or existing.get("ip") or "").strip()
        gw_id = str(payload.get("gw_id") or existing.get("gw_id") or "").strip()
        local_key = str(payload.get("local_key") or existing.get("local_key") or "").strip()
        version = str(payload.get("version") or existing.get("version") or "3.5").strip()
        if not ip:
            return 400, {"ok": False, "error": "missing_ip"}
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            return 400, {"ok": False, "error": "invalid_ip"}
        if not gw_id or len(gw_id) > 64:
            return 400, {"ok": False, "error": "invalid_gw_id"}
        if version not in tuya.SUPPORTED_VERSIONS:
            return 400, {"ok": False, "error": "invalid_version"}
        try:
            tuya.validate_local_key(local_key)
        except tuya.TuyaAuthError:
            return 400, {"ok": False, "error": "invalid_local_key"}

        merged = dict(existing)
        merged.update({
            "device_id": ident,
            "provider": TUYA_PROVIDER,
            "ip": ip,
            "gw_id": gw_id,
            "local_key": local_key,
            "version": version,
        })
        for field in (
            "port", "product_key", "label", "room", "room_label", "kind", "control",
            "poll_interval_s", "switch_dp", "current_dp", "power_dp", "voltage_dp",
            "energy_dp", "current_scale", "power_scale", "voltage_scale", "energy_scale",
            "expected_min_watts", "expected_max_watts",
        ):
            if field in payload and payload[field] is not None:
                merged[field] = payload[field]

        contract = DeviceContract.from_secret_dict(ident, merged)
        verify = bool(payload.get("verify", False))
        if verify:
            try:
                client = self._client_factory(contract)
                dps = client.status()
                tuya.decode_plug_dps(dps, contract.plug_spec())
            except tuya.TuyaAuthError:
                return 401, {"ok": False, "error": "auth_error"}
            except tuya.TuyaTimeoutError:
                return 504, {"ok": False, "error": "transport_timeout"}
            except tuya.TuyaError as exc:
                return 502, {"ok": False, "error": exc.code or "transport_unavailable"}

        _atomic_write_json(self.devices_dir / f"{ident}.json", contract.to_secret_dict())
        self.load_contracts()
        polled = self.poll_device(ident) if verify else self.get_device(ident)
        return 200, {"ok": True, "verified": verify, "device": polled}

    def sync_specs(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """Sync non-secret house specs into 0600 contracts while preserving existing keys."""
        raw_devices = payload.get("devices")
        if not isinstance(raw_devices, list):
            return 400, {"ok": False, "error": "invalid_devices_list"}
        synced: list[str] = []
        keep_ids: set[str] = set()
        for entry in raw_devices:
            if not isinstance(entry, Mapping):
                continue
            ident = str(entry.get("id") or entry.get("device_id") or "").strip()
            if not DEVICE_ID.fullmatch(ident):
                return 400, {"ok": False, "error": f"invalid_device_id:{ident}"}
            keep_ids.add(ident)
            existing = _read_json(self.devices_dir / f"{ident}.json") or {}
            merged = dict(existing)
            for key, val in entry.items():
                if key in ("local_key", "gw_id") and not val:
                    continue
                if val is not None:
                    merged[key] = val
            merged["device_id"] = ident
            merged.setdefault("provider", TUYA_PROVIDER)
            contract = DeviceContract.from_secret_dict(ident, merged)
            _atomic_write_json(self.devices_dir / f"{ident}.json", contract.to_secret_dict())
            synced.append(ident)
        if bool(payload.get("prune", False)) and self.devices_dir.is_dir():
            for path in list(self.devices_dir.glob("*.json")):
                if path.stem not in keep_ids:
                    with contextlib.suppress(OSError):
                        path.unlink()
        self.load_contracts()
        if bool(payload.get("poll", True)):
            self.poll_all()
        return 200, {"ok": True, "synced": synced, "devices": self.overview()["devices"]}

    def metrics_text(self) -> str:
        """Render Prometheus text exposition 0.0.4 for all configured power devices."""
        now = self._clock()
        samples: list[tuple[str, dict[str, str], float]] = [
            ("thermite_power_helper_up", {}, 1.0),
        ]
        with self._lock:
            for ident in sorted(self._devices):
                state = self._devices[ident]
                c = state.contract
                base = {"provider": c.provider, "device": ident}
                samples.append(("thermite_power_device_commissioned", base, 1.0 if c.commissioned else 0.0))
                if not c.commissioned:
                    continue
                samples.append(("thermite_power_device_online", base, 1.0 if state.online else 0.0))
                samples.append(("thermite_power_device_stale", base, 1.0 if self._is_stale(state, now) else 0.0))
                if state.last_ok is not None:
                    samples.append((
                        "thermite_power_device_last_update_timestamp_seconds",
                        base,
                        state.last_ok.timestamp(),
                    ))
                r = state.reading
                if r is not None:
                    if r.switch_on is not None:
                        samples.append(("thermite_power_switch_on", base, 1.0 if r.switch_on else 0.0))
                    if r.power_watts is not None:
                        samples.append(("thermite_power_watts", base, r.power_watts))
                    if r.current_amps is not None:
                        samples.append(("thermite_power_current_amps", base, r.current_amps))
                    if r.voltage_volts is not None:
                        samples.append(("thermite_power_voltage_volts", base, r.voltage_volts))
                    if r.energy_kwh is not None:
                        samples.append(("thermite_power_energy_kwh", base, r.energy_kwh))
                if c.expected_min_watts is not None:
                    samples.append(("thermite_power_expected_min_watts", base, c.expected_min_watts))
                if c.expected_max_watts is not None:
                    samples.append(("thermite_power_expected_max_watts", base, c.expected_max_watts))
                assert state.poll_counts is not None
                for status_name in POLL_STATUSES:
                    samples.append((
                        "thermite_power_poll_requests_total",
                        {**base, "status": status_name},
                        float(state.poll_counts.get(status_name, 0)),
                    ))
                samples.append(("thermite_power_poll_duration_seconds_sum", base, state.poll_duration_sum))
                samples.append(("thermite_power_poll_duration_seconds_count", base, float(state.poll_duration_count)))
                assert state.write_counts is not None
                for outcome in WRITE_OUTCOMES:
                    samples.append((
                        "thermite_power_write_outcomes_total",
                        {**base, "outcome": outcome},
                        float(state.write_counts.get(outcome, 0)),
                    ))

        grouped: dict[str, list[tuple[str, dict[str, str], float]]] = {}
        for sample in samples:
            grouped.setdefault(sample[0], []).append(sample)
        lines: list[str] = []
        for name in METRIC_FAMILIES:
            if name not in grouped:
                continue
            kind, help_text = METRIC_FAMILIES[name]
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            for metric, labels, value in grouped[name]:
                if labels:
                    body = ",".join(f'{k}="{_escape_prom_label(v)}"' for k, v in labels.items())
                    lines.append(f"{metric}{{{body}}} {_format_prom_val(value)}")
                else:
                    lines.append(f"{metric} {_format_prom_val(value)}")
        return "\n".join(lines) + "\n"


def _parse_switch_command(payload: Mapping[str, Any]) -> bool | None:
    if "state" in payload and isinstance(payload["state"], str):
        word = payload["state"].strip().upper()
        if word == "ON":
            return True
        if word == "OFF":
            return False
        return None
    action = str(payload.get("action") or "switch").strip().lower()
    if action not in ("switch", "power"):
        return None
    val = payload.get("value")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        word = val.strip().upper()
        if word == "ON":
            return True
        if word == "OFF":
            return False
    return None


# ------------------------------------------------------------------ async HTTP server


class PowerHTTPServer:
    """Minimal asyncio HTTP/1.1 server for the localhost power helper."""

    def __init__(self, service: PowerService, *, host: str = "127.0.0.1", port: int = POWER_PORT) -> None:
        self.service = service
        self.host = host
        self.port = int(port)
        self._server: asyncio.AbstractServer | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sock = self._server.sockets[0] if self._server.sockets else None
        if sock is not None:
            self.port = int(sock.getsockname()[1])
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.service.poll_all)
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.service.poll_interval_s)
            except TimeoutError:
                continue

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=READ_TIMEOUT)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            return

        if len(head) > MAX_HEAD:
            await self._send(writer, 431, {"ok": False, "error": "headers_too_large"})
            return

        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            await self._send(writer, 400, {"ok": False, "error": "bad_request"})
            return
        method, raw_target = parts[0].upper(), parts[1]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        content_len = 0
        if "content-length" in headers:
            try:
                content_len = int(headers["content-length"])
            except ValueError:
                await self._send(writer, 400, {"ok": False, "error": "invalid_content_length"})
                return
        if content_len < 0 or content_len > MAX_BODY:
            await self._send(writer, 413, {"ok": False, "error": "body_too_large"})
            return

        body_bytes = b""
        if content_len > 0:
            try:
                body_bytes = await asyncio.wait_for(reader.readexactly(content_len), timeout=READ_TIMEOUT)
            except (TimeoutError, asyncio.IncompleteReadError, OSError):
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
                return

        parsed_url = urllib.parse.urlsplit(raw_target)
        path = parsed_url.path
        status, resp_body, content_type = await self._dispatch(method, path, body_bytes)
        await self._send(writer, status, resp_body, content_type=content_type)

    async def _dispatch(
        self,
        method: str,
        path: str,
        body_bytes: bytes,
    ) -> tuple[int, Any, str]:
        if method == "GET" and path == "/health":
            return 200, self.service.health(), "application/json"
        if method == "GET" and path == "/metrics":
            return 200, self.service.metrics_text(), PROMETHEUS_CONTENT_TYPE
        if method == "GET" and path == "/power/overview":
            return 200, self.service.overview(), "application/json"

        m_dev = re.fullmatch(r"/power/devices/([a-z][a-z0-9_]{0,63})", path)
        if m_dev and method == "GET":
            dev = self.service.get_device(m_dev.group(1))
            if dev is None:
                return 404, {"ok": False, "error": "unknown_device"}, "application/json"
            return 200, dev, "application/json"

        m_cmd = re.fullmatch(r"/power/devices/([a-z][a-z0-9_]{0,63})/command", path)
        if m_cmd and method == "POST":
            payload = _parse_json_body(body_bytes)
            if payload is None:
                return 400, {"ok": False, "error": "invalid_json"}, "application/json"
            code, res = await asyncio.to_thread(self.service.command_device, m_cmd.group(1), payload)
            return code, res, "application/json"

        m_ref = re.fullmatch(r"/power/devices/([a-z][a-z0-9_]{0,63})/refresh", path)
        if m_ref and method == "POST":
            code, res = await asyncio.to_thread(self.service.refresh_device, m_ref.group(1))
            return code, res, "application/json"

        if method == "POST" and path == "/power/discover":
            payload = _parse_json_body(body_bytes) if body_bytes else {}
            if payload is None:
                return 400, {"ok": False, "error": "invalid_json"}, "application/json"
            res = await asyncio.to_thread(self.service.discover, payload)
            return 200, res, "application/json"

        if method == "POST" and path == "/power/commission":
            payload = _parse_json_body(body_bytes)
            if payload is None:
                return 400, {"ok": False, "error": "invalid_json"}, "application/json"
            code, res = await asyncio.to_thread(self.service.commission, payload)
            return code, res, "application/json"

        if method == "POST" and path == "/power/sync":
            payload = _parse_json_body(body_bytes)
            if payload is None:
                return 400, {"ok": False, "error": "invalid_json"}, "application/json"
            code, res = await asyncio.to_thread(self.service.sync_specs, payload)
            return code, res, "application/json"

        return 404, {"ok": False, "error": "not_found"}, "application/json"

    async def _send(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: Any,
        *,
        content_type: str = "application/json",
    ) -> None:
        raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, sort_keys=True).encode("utf-8")
        try:
            reason = http.HTTPStatus(status).phrase
        except ValueError:
            reason = "OK"
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(raw)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        try:
            writer.write(head + raw)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


def _parse_json_body(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _serve_forever(host: str, port: int, secrets_dir: Path) -> None:
    service = PowerService(secrets_dir)
    server = PowerHTTPServer(service, host=host, port=port)
    await server.start()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)
    try:
        await stop_event.wait()
    finally:
        await server.stop()


def parse_listen(value: str) -> tuple[str, int]:
    host, sep, port_str = value.rpartition(":")
    host = host.strip("[]")
    try:
        ipaddress.ip_address(host)
        number = int(port_str)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not IP:PORT") from None
    if not sep or not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError(f"{value!r} is not IP:PORT")
    if number:
        try:
            listener("power", number)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
    return host, number


def serve(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="thermite power serve")
    parser.add_argument("--listen", default=LISTEN)
    parser.add_argument("--secrets", type=Path, default=SECRETS)
    parser.add_argument("--allow-remote", action="store_true")
    args = parser.parse_args(argv)
    try:
        host, port = parse_listen(args.listen)
    except argparse.ArgumentTypeError as exc:
        print(f"power helper invalid --listen: {exc}", file=sys.stderr)
        return 2
    if not args.allow_remote and not _is_loopback(host):
        print(f"power helper refuses non-loopback listen address {host} without --allow-remote", file=sys.stderr)
        return 2
    try:
        asyncio.run(_serve_forever(host, port, args.secrets))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
