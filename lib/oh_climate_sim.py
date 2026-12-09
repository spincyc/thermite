"""A stand-in for NuHeat OpenAPI v2 and the localhost climate helper daemon,
for tests of lib/oh_climate/daemon.py and lib/oh_integrations/nuheat_http.

FakeNuheat implements the oh_climate.nuheat_api.Transport protocol over
in-memory Thermostat objects, supporting mode/setpoint writes, indeterminate
5xx or timeout write faults, device error flags, offline states, and read
failures. Server runs the real oh_climate.daemon.ClimateService on 127.0.0.1
with an ephemeral port in a background thread.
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
import urllib.parse

from oh_climate import daemon, nuheat_api, tekmar_api


@dataclass
class Thermostat:
    """In-memory NuHeat thermostat state; mutate under FakeNuheat.lock or from tests."""

    serial: str
    name: str = "Floor Thermostat"
    online: bool = True
    is_heating: bool = False
    current_temperature: int = 2150
    setpoint_temperature: int = 2200
    mode: int = 1
    hold_until: str | None = None
    error_state: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "serialNumber": self.serial,
            "name": self.name,
            "online": self.online,
            "isHeating": self.is_heating,
            "currentTemperature": self.current_temperature,
            "setPointTemperature": self.setpoint_temperature,
            "mode": self.mode,
            "holdUntil": self.hold_until,
            "errorState": self.error_state,
        }


class FakeNuheat:
    """In-memory NuHeat OpenAPI v2 Transport for deterministic tests."""

    def __init__(
        self,
        thermostats: Mapping[str, Thermostat],
        *,
        expected_bearer: str | None = None,
        mode_codes: Mapping[str, int] | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.thermostats: dict[str, Thermostat] = dict(thermostats)
        self.expected_bearer = expected_bearer
        self.mode_codes: dict[str, int] = dict(mode_codes or {"Auto": 1, "Hold": 2, "Manual": 3})
        #: Fault injection: None, "timeout", "http_500", "http_401", "http_429", "http_400".
        self.next_write_fault: str | None = None
        #: Optional fault for next GET: None, "timeout", "http_503", "http_401".
        self.next_read_fault: str | None = None
        #: Whether a 500/timeout write still mutates state (simulating ambiguous cloud apply).
        self.apply_on_indeterminate: bool = False
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> nuheat_api.Response:
        parsed = json.loads(body.decode("utf-8")) if body else None
        with self.lock:
            self.requests.append((method, path, parsed))
            if self.expected_bearer is not None:
                auth = headers.get("Authorization")
                if auth != "Bearer " + self.expected_bearer:
                    return nuheat_api.Response(401, b'{"error":"unauthorized"}')

            if method == "GET":
                fault = self.next_read_fault
                self.next_read_fault = None
                if fault == "timeout":
                    raise TimeoutError("simulated cloud read timeout")
                if fault == "http_503":
                    return nuheat_api.Response(503, b"service unavailable")
                if fault == "http_401":
                    return nuheat_api.Response(401, b"unauthorized")
                if path == "/api/v2/Thermostat":
                    rows = [row.payload() for row in self.thermostats.values()]
                    return nuheat_api.Response(200, json.dumps(rows).encode("utf-8"))
                if path.startswith("/api/v2/Thermostat/"):
                    serial = path.removeprefix("/api/v2/Thermostat/")
                    unit = self.thermostats.get(serial)
                    if unit is None:
                        return nuheat_api.Response(404, b"not found")
                    return nuheat_api.Response(200, json.dumps(unit.payload()).encode("utf-8"))
                if path == "/api/v2/Account":
                    return nuheat_api.Response(200, json.dumps({"temperatureScale": "F", "language": "en"}).encode("utf-8"))
                return nuheat_api.Response(404, b"not found")

            if method == "PUT" and path.startswith("/api/v2/Mode/"):
                mode = path.removeprefix("/api/v2/Mode/")
                if not isinstance(parsed, dict):
                    return nuheat_api.Response(400, b"bad payload")
                serial_raw = parsed.get("serialNumber")
                unit = self.thermostats.get(str(serial_raw)) if isinstance(serial_raw, str) else None
                if unit is None:
                    return nuheat_api.Response(404, b"not found")

                def _apply() -> None:
                    if mode in self.mode_codes:
                        unit.mode = self.mode_codes[mode]
                    if "temperature" in parsed and type(parsed["temperature"]) is int:
                        unit.setpoint_temperature = parsed["temperature"]
                    unit.hold_until = parsed.get("holdUntil") if mode == "Hold" else None

                fault = self.next_write_fault
                self.next_write_fault = None
                if fault == "timeout":
                    if self.apply_on_indeterminate:
                        _apply()
                    raise TimeoutError("simulated cloud write timeout")
                if fault == "http_500":
                    if self.apply_on_indeterminate:
                        _apply()
                    return nuheat_api.Response(500, b"internal error")
                if fault == "http_401":
                    return nuheat_api.Response(401, b"unauthorized")
                if fault == "http_429":
                    return nuheat_api.Response(429, b"rate limited", {"Retry-After": "30"})
                if fault == "http_400":
                    return nuheat_api.Response(400, b"invalid request")
                _apply()
                return nuheat_api.Response(204, b"")

            return nuheat_api.Response(404, b"not found")


class Server:
    """Real oh_climate.daemon.ClimateService on 127.0.0.1 over FakeNuheat."""

    def __init__(
        self,
        thermostats: Mapping[str, Thermostat],
        contracts: Mapping[str, nuheat_api.DeviceContract] | None = None,
        *,
        secrets: Path | None = None,
        bearer: str | None = None,
        refresh_bearer: str | None = None,
        refresh: Callable[[str], Mapping[str, Any] | str | None] | None = None,
        now: Callable[[], datetime] | None = None,
        mode_codes: Mapping[str, int] | None = None,
        log: Callable[[str], None] | None = None,
        **options: Any,
    ) -> None:
        self._default_bearer = bearer if bearer is not None else ("sim-" + "nuheat-" + "access")
        self.cloud = FakeNuheat(thermostats, expected_bearer=self._default_bearer, mode_codes=mode_codes)
        self._temp = tempfile.TemporaryDirectory(prefix="oh-climate-") if secrets is None else None
        if self._temp is not None:
            self.secrets = Path(self._temp.name) / "climate"
        else:
            assert secrets is not None
            self.secrets = Path(secrets)
        daemon.write_oauth(self.secrets, self._default_bearer, refresh_value=refresh_bearer)
        for ident, contract in (contracts or {}).items():
            daemon.write_contract(self.secrets, ident, contract)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._refresh = refresh
        self._log = log
        self._lines: list[str] = []
        self._lines_lock = threading.Lock()
        self._closed = False
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="oh-climate-sim", daemon=True)
        self.thread.start()
        try:
            asyncio.run_coroutine_threadsafe(self._start(options), self.loop).result(10)
        except BaseException:
            self.close()
            raise

    async def _start(self, options: dict[str, Any]) -> None:
        self.service = daemon.ClimateService(
            self.secrets,
            transport=self.cloud,
            refresh=self._refresh,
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

    def start(self) -> Server:
        return self

    def stop(self) -> None:
        self.close()

    def __enter__(self) -> Server:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# ---------------------------------------------------------------- Tekmar 486 simulator


@dataclass
class TekmarSimLoop:
    name: str
    demand: bool = True
    output: float = 50.0
    target: float = 120.0
    supply: float = 118.5
    return_temp: float = 104.0
    pump: bool = True

    def payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "demand": self.demand,
            "output": self.output,
            "target": self.target,
            "supply": self.supply,
            "return": self.return_temp,
            "pump": self.pump,
        }


@dataclass
class TekmarSimBoiler:
    name: str
    boiler_type: str = "Modulating"
    demand: bool = True
    status: str = "Firing"
    output: float = 65.0
    outlet: float = 152.0
    inlet: float = 0.0
    pump: bool = True
    runtime: float = 142.5

    def payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.boiler_type,
            "demand": self.demand,
            "status": self.status,
            "output": self.output,
            "outlet": self.outlet,
            "inlet": self.inlet,
            "pump": self.pump,
            "runtime": self.runtime,
        }


@dataclass
class TekmarSimTank:
    name: str = "DHW"
    target: float = 130.0
    temp: float = 128.0
    demand: bool = False
    pump: bool = False

    def payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target": self.target,
            "temp": self.temp,
            "demand": self.demand,
            "pump": self.pump,
        }


@dataclass
class TekmarSimZone:
    addr: str
    device_id: str
    name: str
    product: str = "562"
    version: str = "1.2"
    temp: float = 69.5
    floor_temp: float = 0.0
    humidity: float = 42.0
    heat_setpoint: float = 70.0
    cool_setpoint: float = 76.0
    floor_setpoint: float | None = None
    mode: str = "Heat"
    demand: str = "Off"
    sched: str = "Home"
    event: str = "Occupied"
    error: str | None = None
    fan: str = "Auto"
    modes: tuple[str, ...] = ("Off", "Heat", "Cool", "Auto")

    def summary_payload(self) -> dict[str, Any]:
        target = self.cool_setpoint if self.mode == "Cool" else self.heat_setpoint
        return {
            "addr": int(self.addr) if self.addr.isdigit() else self.addr,
            "id": self.product,
            "version": self.version,
            "name": self.name,
            "temp": self.temp,
            "target": target,
            "mode": self.mode,
            "demand": self.demand,
            "sched": self.sched,
            "event": self.event,
            "h1": 1 if self.demand == "Heating" else 0,
            "c1": 1 if self.demand == "Cooling" else 0,
            "error": self.error,
            "floor": 1,
            "x": 0,
            "y": 0,
        }

    def detail_payload(self, units: str = "f") -> dict[str, Any]:
        u_label = "F" if units.lower().startswith("f") else "C"
        target = self.cool_setpoint if self.mode == "Cool" else self.heat_setpoint
        sensors: dict[str, Any] = {
            "room": self.temp,
            "floor": self.floor_temp,
            "hum": self.humidity,
            "setp": target,
        }
        settings: dict[str, Any] = {
            "mode": {"val": self.mode, "enum": list(self.modes)},
            "heat": {"val": self.heat_setpoint, "min": 40, "max": 90, "steps": 0.5, "units": u_label},
            "cool": {"val": self.cool_setpoint, "min": 45, "max": 95, "steps": 0.5, "units": u_label},
            "fan": {"val": self.fan, "enum": ["Auto", "On"]},
        }
        if self.floor_setpoint is not None:
            settings["floor"] = {"val": self.floor_setpoint, "min": 45, "max": 90, "steps": 0.5, "units": u_label}
        return {
            "addr": int(self.addr) if self.addr.isdigit() else self.addr,
            "id": self.product,
            "version": self.version,
            "name": self.name,
            "type": "Thermostat",
            "product": self.product,
            "temp": self.temp,
            "mode": self.mode,
            "demand": self.demand,
            "sched": self.sched,
            "event": self.event,
            "sensors": sensors,
            "demands": {"room": self.demand, "fan": self.fan},
            "settings": settings,
        }


@dataclass
class TekmarSimBuilding:
    building_id: str
    uuid: str
    name: str
    status: str | None = "Okay"
    updated: str = "2026-12-08T22:35:58Z"
    revision: int = 12
    level: int = 3
    product: str = "403"
    version: str = "1.4.2"
    system_time: str = "2026-12-08T14:35:58-800"
    outdoor: float | None = 34.5
    schematic: int = 4
    transfer: int = 0
    scene: str = "Home"
    scene_enum: tuple[str, ...] = ("Home", "Away", "Sleep", "Vacation")
    loops: list[TekmarSimLoop] = field(default_factory=list)
    boilers: list[TekmarSimBoiler] = field(default_factory=list)
    tanks: list[TekmarSimTank] = field(default_factory=list)
    zones: dict[str, TekmarSimZone] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[int] = field(default_factory=lambda: [0, 0, 0])
    alerts_401: bool = False
    plant_settings: dict[str, Any] = field(default_factory=dict)

    def summary_payload(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "name": self.name,
            "status": self.status,
            "updated": self.updated,
            "revision": self.revision,
            "level": self.level,
            "devices": [z.summary_payload() for z in self.zones.values()],
            "errors": list(self.errors),
        }

    def system_payload(self) -> dict[str, Any]:
        return {
            "id": self.product,
            "version": self.version,
            "product": self.product,
            "time": self.system_time,
            "outdoor": self.outdoor,
            "schematic": self.schematic,
            "transfer": self.transfer,
            "settings": {
                "scene": {"val": self.scene, "enum": list(self.scene_enum)},
            },
            "loops": [loop.payload() for loop in self.loops],
            "boilers": [boiler.payload() for boiler in self.boilers],
            "tanks": [tank.payload() for tank in self.tanks],
        }

    def system_settings_payload(self, units: str = "f") -> dict[str, Any]:
        base = {
            "design_indoor": 70.0,
            "design_outdoor": 10.0,
            "design_supply": 140.0,
            "boil_min": 110.0,
            "boil_max": 180.0,
            "dhw_occ": 130.0,
            "dhw_unocc": 115.0,
            "room_hi": 82.0,
            "room_lo": 50.0,
            "hum_hi": 65.0,
            "hum_lo": 20.0,
            "floor_hi": 85.0,
            "floor_lo": 55.0,
            "scene": self.scene,
            "units": units,
        }
        base.update(self.plant_settings)
        return base


def default_tekmar_buildings() -> dict[str, TekmarSimBuilding]:
    """Two fictional Tekmar 486 buildings: main_house (403 plant + 4 stats) and guest_house."""
    main_house = TekmarSimBuilding(
        building_id="main_house",
        uuid="00000000-0000-4000-8000-000000000101",
        name="Main House",
        status="Okay",
        updated="2026-12-08T22:35:58Z",
        system_time="2026-12-08T14:35:58-800",
        outdoor=34.5,
        scene="Home",
        loops=[
            TekmarSimLoop(
                name="Boiler Plant",
                demand=True,
                output=65.0,
                target=155.0,
                supply=152.0,
                return_temp=0.0,  # Unconnected sentinel 0 -> must map to None, no bogus delta_t.
                pump=True,
            ),
            TekmarSimLoop(
                name="Mix 1",
                demand=True,
                output=52.0,
                target=120.0,
                supply=118.5,
                return_temp=104.0,  # Connected sensor -> real delta_t = 14.5.
                pump=True,
            ),
        ],
        boilers=[
            TekmarSimBoiler(
                name="Boiler 1",
                boiler_type="Modulating",
                demand=True,
                status="Firing",
                output=65.0,
                outlet=152.0,
                inlet=0.0,  # Unconnected sentinel 0.
                pump=True,
                runtime=142.5,
            ),
        ],
        tanks=[
            TekmarSimTank(name="DHW", target=130.0, temp=128.0, demand=False, pump=False),
        ],
        zones={
            "1": TekmarSimZone(
                addr="1",
                device_id="great_room_stat",
                name="Great Room",
                temp=69.5,
                floor_temp=74.0,  # Hardwood floor sensor.
                humidity=42.0,
                heat_setpoint=70.0,
                cool_setpoint=76.0,
                floor_setpoint=75.0,
                mode="Heat",
                demand="Heating",
            ),
            "2": TekmarSimZone(
                addr="2",
                device_id="primary_suite_stat",
                name="Primary Suite",
                temp=68.0,
                floor_temp=0.0,  # Unconnected sentinel 0.
                humidity=0.0,  # Unconnected sentinel 0.
                heat_setpoint=68.0,
                cool_setpoint=75.0,
                mode="Heat",
                demand="Off",
            ),
            "3": TekmarSimZone(
                addr="3",
                device_id="kitchen_stat",
                name="Kitchen",
                temp=71.0,
                floor_temp=73.5,
                humidity=44.0,
                heat_setpoint=69.0,
                cool_setpoint=75.0,
                floor_setpoint=74.0,
                mode="Auto",
                demand="Off",
            ),
            "4": TekmarSimZone(
                addr="4",
                device_id="study_stat",
                name="Study",
                temp=67.5,
                floor_temp=0.0,
                humidity=38.0,
                heat_setpoint=70.0,
                cool_setpoint=76.0,
                mode="Heat",
                demand="Heating",
            ),
        },
    )

    guest_house = TekmarSimBuilding(
        building_id="guest_house",
        uuid="00000000-0000-4000-8000-000000000202",
        name="Guest House",
        status="Okay",
        updated="2026-12-08T22:34:00Z",
        system_time="2026-12-08T14:34:00-800",
        outdoor=34.0,
        scene="Away",
        loops=[
            TekmarSimLoop(
                name="Guest Loop",
                demand=False,
                output=0.0,
                target=0.0,
                supply=72.0,
                return_temp=71.0,
                pump=False,
            ),
        ],
        boilers=[
            TekmarSimBoiler(
                name="Guest Boiler",
                boiler_type="On/Off",
                demand=False,
                status="Standby",
                output=0.0,
                outlet=72.0,
                inlet=0.0,
                pump=False,
                runtime=31.0,
            ),
        ],
        tanks=[],
        zones={
            "1": TekmarSimZone(
                addr="1",
                device_id="guest_main_stat",
                name="Guest Main",
                temp=55.0,
                floor_temp=0.0,
                humidity=35.0,
                heat_setpoint=52.0,
                cool_setpoint=82.0,
                mode="Heat",
                demand="Off",
                sched="Away",
                event="Unoccupied",
            ),
        },
    )
    return {"main_house": main_house, "guest_house": guest_house}


def default_tekmar_contracts(
    buildings: Mapping[str, TekmarSimBuilding] | None = None,
    *,
    writes_enabled: bool = False,
) -> dict[str, tekmar_api.TekmarBuildingContract]:
    source = buildings if buildings is not None else default_tekmar_buildings()
    contracts: dict[str, tekmar_api.TekmarBuildingContract] = {}
    for b_id, bldg in source.items():
        zone_contracts: list[tekmar_api.TekmarZoneContract] = []
        for zone in bldg.zones.values():
            zone_contracts.append(
                tekmar_api.TekmarZoneContract(
                    device_id=zone.device_id,
                    addr=zone.addr,
                    writes_enabled=True,
                    hard_min=50.0,
                    hard_max=78.0,
                    hard_floor_min=55.0 if zone.floor_setpoint is not None else None,
                    hard_floor_max=82.0 if zone.floor_setpoint is not None else None,
                    writable_modes=zone.modes,
                )
            )
        contracts[b_id] = tekmar_api.TekmarBuildingContract(
            building_id=b_id,
            building_uuid=bldg.uuid,
            writes_enabled=writes_enabled,
            writable_scenes=bldg.scene_enum,
            zones=tuple(zone_contracts),
        )
    return contracts


class FakeTekmarCloud:
    """In-memory Tekmar 486 Cloud Gateway + Azure AD B2C transport for deterministic tests."""

    def __init__(
        self,
        buildings: Mapping[str, TekmarSimBuilding] | None = None,
        *,
        units: str = "f",
        country: str = "US",
        expected_bearer: str | None = None,
        valid_email: str | None = None,
        valid_credential: str | None = None,
        valid_sso_cookie: str | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.buildings: dict[str, TekmarSimBuilding] = dict(
            buildings if buildings is not None else default_tekmar_buildings()
        )
        self.units = units
        self.country = country
        self.expected_bearer = expected_bearer if expected_bearer is not None else "-".join(("sim", "tekmar", "bearer", "1"))
        self.valid_email = valid_email or "demo@example.invalid"
        self.valid_credential = valid_credential or "-".join(("sim", "tekmar", "cred"))
        self.valid_sso_cookie = valid_sso_cookie or "-".join(("sim", "sso", "cookie", "1"))
        self._token_seq = 1
        self._csrf = "-".join(("sim", "csrf", "1"))
        self._tx = "StateProperties=sim-tx-1"

        #: Fault injection for next PUT: None, "timeout", "http_500", "http_401", "http_429", "http_400", "response_too_large".
        self.next_write_fault: str | None = None
        #: Fault injection for next GET: None, "timeout", "http_503", "http_401", "http_429".
        self.next_read_fault: str | None = None
        #: Whether a 500/timeout write still mutates state (simulating ambiguous cloud apply).
        self.apply_on_indeterminate: bool = False
        #: Force the next authorized API call to return 401 and rotate expected_bearer.
        self.expire_auth_once: bool = False
        #: Force silent SSO prompt=none refresh to return login_required.
        self.sso_expired: bool = False
        self.requests: list[tuple[str, str, str | None]] = []

    def _building_by_uuid(self, uid: str) -> TekmarSimBuilding | None:
        for bldg in self.buildings.values():
            if bldg.uuid == uid:
                return bldg
        return None

    def _issue_bearer(self) -> str:
        self._token_seq += 1
        self.expected_bearer = "-".join(("sim", "tekmar", "bearer", str(self._token_seq)))
        return self.expected_bearer

    def _handle_b2c(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> tekmar_api.TekmarResponse:
        split = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(split.query)
        cookie_hdr = headers.get("Cookie", "")

        if method == "GET" and split.path.endswith("/oauth2/v2.0/authorize"):
            if query.get("prompt") == ["none"]:
                if not self.sso_expired and f"x-ms-cpim-sso={self.valid_sso_cookie}" in cookie_hdr:
                    fresh = self._issue_bearer()
                    loc = f"{tekmar_api.B2C_REDIRECT_URI}#access_" + f"token={fresh}&expires_in=900"
                    return tekmar_api.TekmarResponse(
                        302,
                        b"",
                        {"Location": loc},
                        (f"x-ms-cpim-sso={self.valid_sso_cookie}; Path=/; HttpOnly",),
                    )
                return tekmar_api.TekmarResponse(
                    302,
                    b"",
                    {"Location": f"{tekmar_api.B2C_REDIRECT_URI}#error=login_required"},
                )
            settings_json = json.dumps({
                "csrf": self._csrf,
                "transId": self._tx,
                "api": "CombinedSigninAndSignup",
            })
            page = f"<html><script>var SETTINGS = {settings_json};</script></html>".encode("utf-8")
            return tekmar_api.TekmarResponse(
                200,
                page,
                {"Content-Type": "text/html"},
                (f"x-ms-cpim-csrf={self._csrf}; Path=/",),
            )

        if method == "POST" and split.path.endswith("/SelfAsserted"):
            form = urllib.parse.parse_qs((body or b"").decode("utf-8", errors="replace"))
            csrf = headers.get("X-CSRF-TOKEN", "")
            email = form.get("signInName", [""])[0]
            cred = form.get("pass" + "word", [""])[0]
            if csrf == self._csrf and email == self.valid_email and cred == self.valid_credential:
                self.sso_expired = False
                return tekmar_api.TekmarResponse(
                    200,
                    b'{"status":"200"}',
                    {"Content-Type": "application/json"},
                    (f"x-ms-cpim-sso={self.valid_sso_cookie}; Path=/; HttpOnly",),
                )
            return tekmar_api.TekmarResponse(
                200,
                b'{"status":"400","message":"Invalid credentials"}',
                {"Content-Type": "application/json"},
            )

        if method == "GET" and split.path.endswith("/confirmed"):
            if f"x-ms-cpim-sso={self.valid_sso_cookie}" in cookie_hdr:
                fresh = self._issue_bearer()
                loc = f"{tekmar_api.B2C_REDIRECT_URI}#access_" + f"token={fresh}&expires_in=900"
                return tekmar_api.TekmarResponse(
                    302,
                    b"",
                    {"Location": loc},
                    (f"x-ms-cpim-sso={self.valid_sso_cookie}; Path=/; HttpOnly",),
                )
            return tekmar_api.TekmarResponse(400, b"missing session")

        return tekmar_api.TekmarResponse(404, b"not found")

    def __call__(
        self,
        method: str,
        url_or_path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> tekmar_api.TekmarResponse:
        body_text = body.decode("utf-8", errors="replace") if body is not None else None
        with self.lock:
            self.requests.append((method, url_or_path, body_text))

            if url_or_path.startswith(tekmar_api.AUTH_ORIGIN + "/"):
                return self._handle_b2c(method, url_or_path, headers, body)

            path_part = url_or_path.removeprefix(tekmar_api.ORIGIN) if url_or_path.startswith(tekmar_api.ORIGIN + "/") else url_or_path
            split = urllib.parse.urlsplit(path_part)
            path = split.path

            if method == "GET" and path == "/refresh":
                auth_url = (
                    f"{tekmar_api.AUTH_ORIGIN}/{tekmar_api.B2C_TENANT}/oauth2/v2.0/authorize"
                    f"?p={tekmar_api.B2C_POLICY}&client_id={tekmar_api.B2C_CLIENT_ID}"
                    f"&response_type=id_token+token&prompt=none"
                )
                return tekmar_api.TekmarResponse(302, b"", {"Location": auth_url})

            # Enforce Bearer auth on gateway REST endpoints.
            if self.expire_auth_once:
                self.expire_auth_once = False
                self._issue_bearer()
                return tekmar_api.TekmarResponse(401, b'{"error":"expired"}')
            if self.expected_bearer is not None:
                if headers.get("Authorization") != "Bearer " + self.expected_bearer:
                    return tekmar_api.TekmarResponse(401, b'{"error":"unauthorized"}')

            if method == "GET":
                fault = self.next_read_fault
                self.next_read_fault = None
                if fault == "timeout":
                    raise TimeoutError("simulated tekmar read timeout")
                if fault == "http_503":
                    return tekmar_api.TekmarResponse(503, b"service unavailable")
                if fault == "http_401":
                    return tekmar_api.TekmarResponse(401, b"unauthorized")
                if fault == "http_429":
                    return tekmar_api.TekmarResponse(429, b"rate limited", {"Retry-After": "15"})

                if path == "/account":
                    return tekmar_api.TekmarResponse(
                        200,
                        json.dumps({"units": self.units, "country": self.country}).encode("utf-8"),
                    )
                if path == "/buildings":
                    rows = [bldg.summary_payload() for bldg in self.buildings.values()]
                    return tekmar_api.TekmarResponse(200, json.dumps(rows).encode("utf-8"))

                parts = path.strip("/").split("/")
                if len(parts) >= 3 and parts[0] == "buildings":
                    bldg = self._building_by_uuid(parts[1])
                    if bldg is None:
                        return tekmar_api.TekmarResponse(404, b"not found")
                    if parts[2:] == ["system"]:
                        return tekmar_api.TekmarResponse(200, json.dumps(bldg.system_payload()).encode("utf-8"))
                    if parts[2:] == ["system", "settings"]:
                        return tekmar_api.TekmarResponse(
                            200,
                            json.dumps(bldg.system_settings_payload(self.units)).encode("utf-8"),
                        )
                    if parts[2:] == ["devices"]:
                        return tekmar_api.TekmarResponse(
                            200,
                            json.dumps([z.summary_payload() for z in bldg.zones.values()]).encode("utf-8"),
                        )
                    if len(parts) == 4 and parts[2] == "devices":
                        zone = bldg.zones.get(parts[3])
                        if zone is None:
                            return tekmar_api.TekmarResponse(404, b"not found")
                        return tekmar_api.TekmarResponse(
                            200,
                            json.dumps(zone.detail_payload(self.units)).encode("utf-8"),
                        )
                    if parts[2:] == ["errors"]:
                        return tekmar_api.TekmarResponse(200, json.dumps(bldg.errors).encode("utf-8"))
                    if parts[2:] == ["alerts"]:
                        if bldg.alerts_401 or bldg.status not in ("Okay", "Ok", "Alert"):
                            return tekmar_api.TekmarResponse(401, b"unauthorized")
                        return tekmar_api.TekmarResponse(200, json.dumps(bldg.alerts).encode("utf-8"))
                    if parts[2:] == ["system", "graph"] or (len(parts) == 5 and parts[2] == "devices" and parts[4] == "graph"):
                        return tekmar_api.TekmarResponse(
                            200,
                            json.dumps({"series": [{"name": "temp", "units": self.units.upper(), "data": [69.0, 69.5]}]}).encode("utf-8"),
                        )
                return tekmar_api.TekmarResponse(404, b"not found")

            if method == "PUT":
                parts = path.strip("/").split("/")
                if len(parts) < 4 or parts[0] != "buildings":
                    return tekmar_api.TekmarResponse(404, b"not found")
                bldg = self._building_by_uuid(parts[1])
                if bldg is None:
                    return tekmar_api.TekmarResponse(404, b"not found")
                val_text = (body_text or "").strip()

                apply_fn: Callable[[], None] | None = None
                if parts[2:] == ["system", "settings", "scene"]:
                    def _apply_scene() -> None:
                        bldg.scene = val_text
                    apply_fn = _apply_scene
                elif len(parts) == 6 and parts[2] == "devices" and parts[4] == "settings":
                    zone = bldg.zones.get(parts[3])
                    if zone is None:
                        return tekmar_api.TekmarResponse(404, b"not found")
                    field_name = parts[5]

                    def _apply_zone() -> None:
                        if field_name == "mode":
                            zone.mode = next((m for m in zone.modes if m.lower() == val_text.lower()), val_text)
                        elif field_name == "heat":
                            zone.heat_setpoint = float(val_text)
                        elif field_name == "cool":
                            zone.cool_setpoint = float(val_text)
                        elif field_name == "floor":
                            zone.floor_setpoint = float(val_text)
                        elif field_name == "fan":
                            low = val_text.lower()
                            zone.fan = "On" if low in ("100", "on") else "Auto" if low in ("0", "auto", "off") else val_text
                    apply_fn = _apply_zone
                else:
                    return tekmar_api.TekmarResponse(404, b"not found")

                fault = self.next_write_fault
                self.next_write_fault = None
                if fault == "timeout":
                    if self.apply_on_indeterminate:
                        apply_fn()
                    raise TimeoutError("simulated tekmar write timeout")
                if fault == "http_500":
                    if self.apply_on_indeterminate:
                        apply_fn()
                    return tekmar_api.TekmarResponse(500, b"internal error")
                if fault == "response_too_large":
                    if self.apply_on_indeterminate:
                        apply_fn()
                    return tekmar_api.TekmarResponse(200, b"x" * (tekmar_api.MAX_BODY + 1))
                if fault == "http_401":
                    return tekmar_api.TekmarResponse(401, b"unauthorized")
                if fault == "http_429":
                    return tekmar_api.TekmarResponse(429, b"rate limited", {"Retry-After": "30"})
                if fault == "http_400":
                    return tekmar_api.TekmarResponse(400, b"invalid request")
                apply_fn()
                return tekmar_api.TekmarResponse(200, b'{"ok":true}')

            return tekmar_api.TekmarResponse(404, b"not found")


class TekmarServer:
    """Real oh_climate.daemon.ClimateService on 127.0.0.1:0 backed by FakeTekmarCloud."""

    def __init__(
        self,
        buildings: Mapping[str, TekmarSimBuilding] | None = None,
        contracts: Mapping[str, tekmar_api.TekmarBuildingContract] | None = None,
        *,
        secrets: Path | None = None,
        writes_enabled: bool = False,
        units: str = "f",
        bearer: str | None = None,
        email: str | None = None,
        credential: str | None = None,
        sso_cookie: str | None = None,
        write_auth_file: bool = True,
        nuheat_thermostats: Mapping[str, Thermostat] | None = None,
        nuheat_contracts: Mapping[str, nuheat_api.DeviceContract] | None = None,
        now: Callable[[], datetime] | None = None,
        log: Callable[[str], None] | None = None,
        **options: Any,
    ) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))
        sim_buildings = dict(buildings if buildings is not None else default_tekmar_buildings())
        default_bearer = bearer if bearer is not None else "-".join(("sim", "tekmar", "bearer", "1"))
        default_email = email or "demo@example.invalid"
        default_cred = credential or "-".join(("sim", "tekmar", "cred"))
        default_sso = sso_cookie or "-".join(("sim", "sso", "cookie", "1"))

        self.cloud = FakeTekmarCloud(
            sim_buildings,
            units=units,
            expected_bearer=default_bearer,
            valid_email=default_email,
            valid_credential=default_cred,
            valid_sso_cookie=default_sso,
        )
        self.nuheat_cloud = FakeNuheat(nuheat_thermostats or {}) if nuheat_thermostats is not None else None

        self._temp = tempfile.TemporaryDirectory(prefix="oh-tekmar-") if secrets is None else None
        if self._temp is not None:
            self.secrets = Path(self._temp.name) / "climate"
        else:
            assert secrets is not None
            self.secrets = Path(secrets)

        if write_auth_file:
            daemon.write_tekmar_auth(
                self.secrets,
                email=default_email,
                password=default_cred,
                access_value=default_bearer,
                sso_cookies={"x-ms-cpim-sso": default_sso},
            )

        selected_contracts = (
            contracts
            if contracts is not None
            else default_tekmar_contracts(sim_buildings, writes_enabled=writes_enabled)
        )
        for contract in selected_contracts.values():
            daemon.write_tekmar_building(self.secrets, contract)

        for ident, n_contract in (nuheat_contracts or {}).items():
            daemon.write_contract(self.secrets, ident, n_contract)
        if nuheat_contracts:
            daemon.write_oauth(self.secrets, "-".join(("sim", "nuheat", "access")))

        self._log = log
        self._lines: list[str] = []
        self._lines_lock = threading.Lock()
        self._closed = False
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="oh-tekmar-sim", daemon=True)
        self.thread.start()
        try:
            asyncio.run_coroutine_threadsafe(self._start(options), self.loop).result(10)
        except BaseException:
            self.close()
            raise

    async def _start(self, options: dict[str, Any]) -> None:
        self.service = daemon.ClimateService(
            self.secrets,
            transport=self.nuheat_cloud,
            tekmar_transport=self.cloud,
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

    def start(self) -> TekmarServer:
        return self

    def stop(self) -> None:
        self.close()

    def __enter__(self) -> TekmarServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
