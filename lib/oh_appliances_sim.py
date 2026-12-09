"""An offline stand-in for Liebherr SmartDevice HomeAPI v1 and the localhost
appliances helper daemon, for tests of lib/oh_appliances/ and lib/oh_cli/appliances.py.

FakeLiebherrCloud implements the oh_appliances.liebherr_api.LiebherrTransport
protocol over in-memory LiebherrSimAppliance objects with fault injection
(http_401, http_403, http_429, http_500, http_400, timeout, response_too_large).
LiebherrServer runs the real oh_appliances.daemon.AppliancesService on
127.0.0.1:0 in a background thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from oh_appliances import daemon, liebherr_api


@dataclass
class LiebherrSimZone:
    zone_id: int
    zone_position: str | None = "top"
    value: float | int | None = 38
    target: float | int | None = 38
    min_temp: float | int = 36
    max_temp: float | int = 48
    unit: str = "°F"

    def payload(self) -> dict[str, Any]:
        return {
            "zoneId": self.zone_id,
            "zonePosition": self.zone_position,
            "name": "temperature",
            "type": "TemperatureControl",
            "value": self.value,
            "target": self.target,
            "min": self.min_temp,
            "max": self.max_temp,
            "unit": self.unit,
        }


@dataclass
class LiebherrSimAppliance:
    """In-memory Liebherr appliance state; mutate under FakeLiebherrCloud.lock or from tests."""

    cloud_device_id: str = "192.0.2.99"
    device_id: str = "kitchen_fridge"
    nickname: str = "Kitchen Fridge"
    device_name: str = "CBNsda 5753"
    device_type: str = "COMBI"
    image_url: str = "https://home-api.smartdevice.liebherr.com/images/cbnsda-5753.png"
    zones: list[LiebherrSimZone] = field(default_factory=list)
    supercool: bool | None = False
    supercool_zone_id: int = 0
    superfrost: bool | None = False
    superfrost_zone_id: int = 1
    partymode: bool | None = False
    nightmode: bool | None = False
    extra_toggles: dict[str, tuple[int | None, bool]] = field(default_factory=dict)
    icemaker_mode: str | None = "ON"
    icemaker_zone_id: int = 1
    icemaker_has_max_ice: bool = True
    hydrobreeze_mode: str | None = "LOW"
    hydrobreeze_zone_id: int = 0
    biofreshplus_mode: str | None = None
    biofreshplus_zone_id: int = 0
    biofreshplus_supported: tuple[str, ...] = ("ZERO_ZERO", "ZERO_MINUS_TWO", "MINUS_TWO_MINUS_TWO")
    presentationlight_target: int | None = None
    presentationlight_max: int = 5
    autodoor_value: bool | None = None
    autodoor_zone_id: int = 0
    door_alarm: bool | None = None
    temp_alarm: bool | None = None

    def device_payload(self) -> dict[str, Any]:
        return {
            "deviceId": self.cloud_device_id,
            "nickname": self.nickname,
            "deviceName": self.device_name,
            "deviceType": self.device_type,
            "imageUrl": self.image_url,
        }

    def zone_by_id(self, zone_id: int) -> LiebherrSimZone | None:
        for z in self.zones:
            if z.zone_id == zone_id:
                return z
        return None

    def controls_payload(self) -> list[dict[str, Any]]:
        controls: list[dict[str, Any]] = [z.payload() for z in self.zones]
        if self.supercool is not None:
            z = self.zone_by_id(self.supercool_zone_id)
            controls.append({
                "zoneId": self.supercool_zone_id,
                "zonePosition": z.zone_position if z is not None else "top",
                "name": "supercool",
                "type": "ToggleControl",
                "value": self.supercool,
            })
        if self.superfrost is not None:
            z = self.zone_by_id(self.superfrost_zone_id)
            controls.append({
                "zoneId": self.superfrost_zone_id,
                "zonePosition": z.zone_position if z is not None else "bottom",
                "name": "superfrost",
                "type": "ToggleControl",
                "value": self.superfrost,
            })
        if self.partymode is not None:
            controls.append({
                "name": "partymode",
                "type": "ToggleControl",
                "value": self.partymode,
            })
        if self.nightmode is not None:
            controls.append({
                "name": "nightmode",
                "type": "ToggleControl",
                "value": self.nightmode,
            })
        for name, (zid, val) in sorted(self.extra_toggles.items()):
            entry: dict[str, Any] = {"name": name, "type": "ToggleControl", "value": val}
            if zid is not None:
                entry["zoneId"] = zid
            controls.append(entry)
        if self.icemaker_mode is not None:
            z = self.zone_by_id(self.icemaker_zone_id)
            controls.append({
                "zoneId": self.icemaker_zone_id,
                "zonePosition": z.zone_position if z is not None else "bottom",
                "name": "icemaker",
                "type": "IceMakerControl",
                "iceMakerMode": self.icemaker_mode,
                "hasMaxIce": self.icemaker_has_max_ice,
            })
        if self.hydrobreeze_mode is not None:
            z = self.zone_by_id(self.hydrobreeze_zone_id)
            controls.append({
                "zoneId": self.hydrobreeze_zone_id,
                "zonePosition": z.zone_position if z is not None else "top",
                "name": "hydrobreeze",
                "type": "HydroBreezeControl",
                "currentMode": self.hydrobreeze_mode,
            })
        if self.biofreshplus_mode is not None:
            z = self.zone_by_id(self.biofreshplus_zone_id)
            controls.append({
                "zoneId": self.biofreshplus_zone_id,
                "zonePosition": z.zone_position if z is not None else "top",
                "name": "biofreshplus",
                "type": "BioFreshPlusControl",
                "currentMode": self.biofreshplus_mode,
                "supportedModes": list(self.biofreshplus_supported),
            })
        if self.presentationlight_target is not None:
            controls.append({
                "name": "presentationlight",
                "type": "PresentationLightControl",
                "target": self.presentationlight_target,
                "max": self.presentationlight_max,
            })
        if self.autodoor_value is not None:
            z = self.zone_by_id(self.autodoor_zone_id)
            controls.append({
                "zoneId": self.autodoor_zone_id,
                "zonePosition": z.zone_position if z is not None else "top",
                "name": "autodoor",
                "type": "AutoDoorControl",
                "value": self.autodoor_value,
                "state": "OPEN" if self.autodoor_value else "CLOSED",
            })
        if self.door_alarm is not None:
            controls.append({
                "name": "dooralarm",
                "type": "AlarmControl",
                "value": self.door_alarm,
            })
        if self.temp_alarm is not None:
            controls.append({
                "name": "tempalarm",
                "type": "AlarmControl",
                "value": self.temp_alarm,
            })
        return controls


def default_liebherr_appliances() -> dict[str, LiebherrSimAppliance]:
    """Default fictional Liebherr fridge-freezer combi (`192.0.2.99`, Kitchen Fridge, CBNsda 5753)."""
    combi = LiebherrSimAppliance(
        cloud_device_id="192.0.2.99",
        device_id="kitchen_fridge",
        nickname="Kitchen Fridge",
        device_name="CBNsda 5753",
        device_type="COMBI",
        zones=[
            LiebherrSimZone(
                zone_id=0,
                zone_position="top",
                value=38,
                target=38,
                min_temp=36,
                max_temp=48,
                unit="°F",
            ),
            LiebherrSimZone(
                zone_id=1,
                zone_position="bottom",
                value=0,
                target=0,
                min_temp=-15,
                max_temp=5,
                unit="°F",
            ),
        ],
        supercool=False,
        superfrost=False,
        partymode=False,
        nightmode=False,
        icemaker_mode="ON",
        icemaker_has_max_ice=True,
        hydrobreeze_mode="LOW",
    )
    return {combi.cloud_device_id: combi}


def default_liebherr_contracts(
    appliances: Mapping[str, LiebherrSimAppliance] | None = None,
    *,
    writes_enabled: bool = False,
) -> dict[str, liebherr_api.LiebherrDeviceContract]:
    source = appliances if appliances is not None else default_liebherr_appliances()
    out: dict[str, liebherr_api.LiebherrDeviceContract] = {}
    for app in source.values():
        scale = "C" if (app.zones and "C" in app.zones[0].unit.upper()) else "F"
        out[app.device_id] = liebherr_api.LiebherrDeviceContract(
            device_id=app.device_id,
            cloud_device_id=app.cloud_device_id,
            writes_enabled=writes_enabled,
            nickname=app.nickname,
            scale=scale,
        )
    return out


class FakeLiebherrCloud:
    """In-memory Liebherr SmartDevice HomeAPI v1 transport for deterministic tests."""

    def __init__(
        self,
        appliances: Mapping[str, LiebherrSimAppliance] | None = None,
        *,
        expected_key: str | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.appliances: dict[str, LiebherrSimAppliance] = dict(
            appliances if appliances is not None else default_liebherr_appliances()
        )
        self.expected_key = expected_key if expected_key is not None else "-".join(("sim", "liebherr", "key", "1"))
        #: Fault injection for next GET: None, "http_401", "http_403", "http_429", "http_500", "timeout".
        self.next_read_fault: str | None = None
        #: Fault injection for next POST: None, "http_401", "http_403", "http_429", "http_500", "http_400", "timeout", "response_too_large".
        self.next_write_fault: str | None = None
        #: Persistent fault for all requests (cleared manually by test).
        self.persistent_fault: str | None = None
        #: Retry-After header returned on simulated 429 responses.
        self.retry_after: str | None = "45"
        #: Whether an indeterminate 500/timeout write still mutates appliance state.
        self.apply_on_indeterminate: bool = False
        #: HTTP 2xx status returned on successful POST writes (200, 202, or 204).
        self.write_status: int = 204
        #: Request log: (method, path, parsed_json_body).
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        #: Header names observed on each request (never stores raw secret values).
        self.seen_header_names: list[tuple[str, ...]] = []

    def _header(self, headers: Mapping[str, str], name: str) -> str | None:
        target = name.lower()
        for k, v in headers.items():
            if k.lower() == target:
                return v
        return None

    def _fault_response(self, fault: str, *, is_write: bool) -> liebherr_api.LiebherrResponse:
        if fault == "timeout":
            raise TimeoutError("simulated liebherr timeout")
        if fault == "http_401":
            return liebherr_api.LiebherrResponse(401, b'{"error":"unauthorized"}')
        if fault == "http_403":
            return liebherr_api.LiebherrResponse(403, b'{"error":"forbidden"}')
        if fault == "http_429":
            hdrs = {"Retry-After": self.retry_after} if self.retry_after is not None else {}
            return liebherr_api.LiebherrResponse(429, b'{"error":"rate_limited"}', hdrs)
        if fault == "http_500":
            return liebherr_api.LiebherrResponse(500, b'{"error":"internal_error"}')
        if fault == "http_400":
            return liebherr_api.LiebherrResponse(400, b'{"error":"bad_request"}')
        if fault == "response_too_large":
            return liebherr_api.LiebherrResponse(200, b"x" * (liebherr_api.MAX_BODY + 1))
        return liebherr_api.LiebherrResponse(500 if is_write else 503, b"fault")

    def __call__(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> liebherr_api.LiebherrResponse:
        parsed: dict[str, Any] | None = None
        if body:
            decoded = json.loads(body.decode("utf-8"))
            parsed = decoded if isinstance(decoded, dict) else None

        with self.lock:
            self.requests.append((method, path, parsed))
            self.seen_header_names.append(tuple(sorted(k.lower() for k in headers)))

            if self.persistent_fault is not None:
                return self._fault_response(self.persistent_fault, is_write=(method == "POST"))

            if self.expected_key is not None:
                sent_key = self._header(headers, liebherr_api._HEADER_API_KEY)
                if sent_key != self.expected_key:
                    return liebherr_api.LiebherrResponse(401, b'{"error":"unauthorized"}')

            parts = path.strip("/").split("/")

            if method == "GET":
                fault = self.next_read_fault
                self.next_read_fault = None
                if fault is not None:
                    return self._fault_response(fault, is_write=False)

                if parts == ["v1", "devices"]:
                    rows = [app.device_payload() for app in self.appliances.values()]
                    return liebherr_api.LiebherrResponse(200, json.dumps(rows).encode("utf-8"))
                if len(parts) == 4 and parts[0] == "v1" and parts[1] == "devices" and parts[3] == "controls":
                    app = self.appliances.get(parts[2])
                    if app is None:
                        return liebherr_api.LiebherrResponse(404, b'{"error":"not_found"}')
                    return liebherr_api.LiebherrResponse(
                        200,
                        json.dumps(app.controls_payload()).encode("utf-8"),
                    )
                return liebherr_api.LiebherrResponse(404, b'{"error":"not_found"}')

            if method == "POST":
                if not (len(parts) == 5 and parts[0] == "v1" and parts[1] == "devices" and parts[3] == "controls"):
                    return liebherr_api.LiebherrResponse(404, b'{"error":"not_found"}')
                app = self.appliances.get(parts[2])
                if app is None:
                    return liebherr_api.LiebherrResponse(404, b'{"error":"not_found"}')
                if not isinstance(parsed, dict):
                    return liebherr_api.LiebherrResponse(400, b'{"error":"bad_payload"}')
                ctrl = parts[4].lower()

                def _apply() -> liebherr_api.LiebherrResponse | None:
                    if ctrl == "temperature":
                        zid = parsed.get("zoneId")
                        target = parsed.get("target")
                        unit = parsed.get("unit")
                        if type(zid) is not int or isinstance(target, bool) or not isinstance(target, (int, float)):
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_temperature"}')
                        zone = app.zone_by_id(zid)
                        if zone is None or unit != zone.unit:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"unit_or_zone_mismatch"}')
                        if not (zone.min_temp <= target <= zone.max_temp):
                            return liebherr_api.LiebherrResponse(400, b'{"error":"out_of_range"}')
                        zone.target = target
                        return None
                    if ctrl == "supercool":
                        if app.supercool is None or type(parsed.get("value")) is not bool:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_supercool"}')
                        app.supercool = parsed["value"]
                        return None
                    if ctrl == "superfrost":
                        if app.superfrost is None or type(parsed.get("value")) is not bool:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_superfrost"}')
                        app.superfrost = parsed["value"]
                        return None
                    if ctrl == "partymode":
                        if app.partymode is None or type(parsed.get("value")) is not bool:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_partymode"}')
                        app.partymode = parsed["value"]
                        return None
                    if ctrl == "nightmode":
                        if app.nightmode is None or type(parsed.get("value")) is not bool:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_nightmode"}')
                        app.nightmode = parsed["value"]
                        return None
                    if ctrl == "icemaker":
                        mode = parsed.get("iceMakerMode")
                        allowed = ("OFF", "ON", "MAX_ICE") if app.icemaker_has_max_ice else ("OFF", "ON")
                        if app.icemaker_mode is None or mode not in allowed:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_icemaker"}')
                        app.icemaker_mode = mode
                        return None
                    if ctrl == "hydrobreeze":
                        mode = parsed.get("hydroBreezeMode")
                        if app.hydrobreeze_mode is None or mode not in liebherr_api.HYDROBREEZE_MODES:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_hydrobreeze"}')
                        app.hydrobreeze_mode = mode
                        return None
                    if ctrl == "biofreshplus":
                        mode = parsed.get("bioFreshPlusMode")
                        if app.biofreshplus_mode is None or mode not in app.biofreshplus_supported:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_biofreshplus"}')
                        app.biofreshplus_mode = mode
                        return None
                    if ctrl == "presentationlight":
                        target = parsed.get("target")
                        if (
                            app.presentationlight_target is None
                            or type(target) is not int
                            or not (0 <= target <= app.presentationlight_max)
                        ):
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_light"}')
                        app.presentationlight_target = target
                        return None
                    if ctrl == "autodoor":
                        val = parsed.get("value")
                        if app.autodoor_value is None or type(val) is not bool:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_autodoor"}')
                        app.autodoor_value = val
                        return None
                    if ctrl in app.extra_toggles:
                        val = parsed.get("value")
                        if type(val) is not bool:
                            return liebherr_api.LiebherrResponse(400, b'{"error":"invalid_toggle"}')
                        zid, _old = app.extra_toggles[ctrl]
                        app.extra_toggles[ctrl] = (zid, val)
                        return None
                    return liebherr_api.LiebherrResponse(404, b'{"error":"unknown_control"}')

                fault = self.next_write_fault
                self.next_write_fault = None
                if fault is not None:
                    if fault in ("timeout", "http_500", "response_too_large") and self.apply_on_indeterminate:
                        _apply()
                    return self._fault_response(fault, is_write=True)

                err_resp = _apply()
                if err_resp is not None:
                    return err_resp
                body_out = b"" if self.write_status == 204 else b'{"ok":true}'
                return liebherr_api.LiebherrResponse(self.write_status, body_out)

            return liebherr_api.LiebherrResponse(405, b'{"error":"method_not_allowed"}')


class LiebherrServer:
    """Real oh_appliances.daemon.AppliancesService on 127.0.0.1:0 backed by FakeLiebherrCloud."""

    def __init__(
        self,
        appliances: Mapping[str, LiebherrSimAppliance] | None = None,
        contracts: Mapping[str, liebherr_api.LiebherrDeviceContract] | None = None,
        *,
        secrets: Path | None = None,
        writes_enabled: bool = False,
        key_value: str | None = None,
        write_auth_file: bool = True,
        now: Callable[[], datetime] | None = None,
        log: Callable[[str], None] | None = None,
        **options: Any,
    ) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))
        sim_appliances = dict(appliances if appliances is not None else default_liebherr_appliances())
        default_key = key_value if key_value is not None else "-".join(("sim", "liebherr", "key", "1"))

        self.cloud = FakeLiebherrCloud(sim_appliances, expected_key=default_key)
        self._temp = tempfile.TemporaryDirectory(prefix="oh-appliances-") if secrets is None else None
        if self._temp is not None:
            self.secrets = Path(self._temp.name) / "appliances"
        else:
            assert secrets is not None
            self.secrets = Path(secrets)

        if write_auth_file:
            daemon.write_liebherr_auth(self.secrets, default_key)

        selected_contracts = (
            contracts
            if contracts is not None
            else default_liebherr_contracts(sim_appliances, writes_enabled=writes_enabled)
        )
        for contract in selected_contracts.values():
            daemon.write_device_contract(self.secrets, contract)

        self._log = log
        self._lines: list[str] = []
        self._lines_lock = threading.Lock()
        self._closed = False
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="oh-appliances-sim", daemon=True)
        self.thread.start()
        try:
            asyncio.run_coroutine_threadsafe(self._start(options), self.loop).result(10)
        except BaseException:
            self.close()
            raise

    async def _start(self, options: dict[str, Any]) -> None:
        self.service = daemon.AppliancesService(
            self.secrets,
            transport=self.cloud,
            now=self._now,
            log=self._record,
            **options,
        )
        self.server = await daemon.serve(self.service, "127.0.0.1", 0)

    def _record(self, line: str) -> None:
        with self._lines_lock:
            self._lines.append(line)
        if self._log is not None:
            self._log(line)

    def lines(self) -> list[str]:
        with self._lines_lock:
            return list(self._lines)

    @property
    def address(self) -> str:
        return "127.0.0.1:%d" % self.server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return f"http://{self.address}"

    async def _stop(self) -> None:
        server = getattr(self, "server", None)
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), 2)
        service = getattr(self, "service", None)
        if service is not None:
            await service.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.loop.is_running():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._stop(), self.loop).result(10)
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        if not self.thread.is_alive():
            self.loop.close()
        if self._temp is not None:
            self._temp.cleanup()

    def start(self) -> LiebherrServer:
        return self

    def stop(self) -> None:
        self.close()

    def __enter__(self) -> LiebherrServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
