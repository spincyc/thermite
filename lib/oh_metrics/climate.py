"""Climate and hydronics observability: Prometheus scrape config, recording
rules, Alertmanager alert rules, and the Climate & Hydronics Grafana dashboard.

Active only when the house uses a climate integration (checked generically via
oh_units.CLIMATE or oh_integrations.defining("climate"); never imports any
integration module by name). Metric names and labels align directly with the
localhost climate helper's /metrics exporter (lib/oh_climate/daemon.py).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

import oh_ports
import oh_units

from .builders import (
    FAIL,
    IN_USE,
    OFF,
    OK,
    TAG,
    UNKNOWN,
    WARN,
    Board,
    Count,
    Series,
    _choice,
    bar_gauge,
    build_dashboard,
    events,
    stat,
    state_timeline,
    timeseries,
    value_map,
)

if TYPE_CHECKING:
    from oh_conf import House

#: Prometheus scrape job name for the localhost climate helper's /metrics endpoint.
JOB = "thermite_climate"
METRICS_PATH = "/metrics"
SCRAPE_INTERVAL = "30s"
LOOPBACK = "127.0.0.1"

#: Fixed Grafana dashboard uid and title.
DASHBOARD_UID = "thermite-climate"
DASHBOARD_TITLE = "Climate & Hydronics"
#: Prometheus rule group names.
RECORDING_GROUP = "thermite-climate-recording"
RULE_GROUP = "thermite-climate"

#: Dashboard template variables and label matchers.
BUILDING = "building"
ZONE = "zone"
_JOB_MATCH = f'job="{JOB}"'
_BY_BUILDING = f'{_JOB_MATCH},building=~"${BUILDING}"'
_BY_ZONE = f'{_JOB_MATCH},building=~"${BUILDING}",zone=~"${ZONE}"'

#: Grid tile height for Estate Overview stat panels.
_TILE = 4

#: Finite static alert catalog: alert name -> (summary title, actionable detail).
#: Matches oh_metrics.alerts.CATALOG format (ASCII-only, finite text, <= 500 chars).
ALERT_CATALOG: dict[str, tuple[str, str]] = {
    "ThermiteClimateFreezeRisk": (
        "Climate zone freeze risk",
        "A monitored climate zone has reported air temperature below 50 F for ten minutes. "
        "Check the heating plant, zone valve, and thermostat status on the Climate & Hydronics dashboard.",
    ),
    "ThermiteClimateOverheat": (
        "Climate zone overheating",
        "A monitored climate zone has reported air temperature above 88 F for ten minutes. "
        "Check for a stuck zone valve, runaway heating call, or sensor fault on the Climate & Hydronics dashboard.",
    ),
    "ThermiteClimateGatewayDown": (
        "Climate gateway unreachable",
        "A building climate gateway has been reported down for five minutes. "
        "Check gateway power, network connectivity, and cloud freshness on the Climate & Hydronics dashboard.",
    ),
    "ThermiteClimateAuthFailed": (
        "Climate cloud authentication circuit open",
        "The localhost climate helper opened its authentication circuit breaker for two minutes after "
        "repeated upstream auth failures. Inspect thermite-climate.service and refresh credentials.",
    ),
    "ThermiteClimateZoneStale": (
        "Climate zone reading is stale",
        "A climate zone has reported stale telemetry for fifteen minutes. "
        "Check cloud freshness, gateway connectivity, and cloud request errors on the Climate & Hydronics dashboard.",
    ),
    "ThermiteClimateZoneFault": (
        "Climate zone hardware fault",
        "A climate zone has reported an active device fault for five minutes. "
        "Inspect sensor wiring, thermostat error indicators, and plant status on the Climate & Hydronics dashboard.",
    ),
    "ThermiteClimateRunawayCall": (
        "Climate zone failing to reach setpoint",
        "A zone has called for heat while remaining more than 3 F below setpoint for three hours. "
        "Check boiler output, mixing supply temperature, circulator pumps, and zone valve operation.",
    ),
    "ThermiteClimateLeakingValve": (
        "Possible leaking hydronic zone valve",
        "A zone has remained more than 3 F above setpoint with no heating demand for two hours. "
        "Inspect the zone valve or actuator for bypass flow on the Climate & Hydronics dashboard.",
    ),
    "ThermiteClimateIndeterminateWrite": (
        "Climate command outcome indeterminate",
        "A climate setpoint or mode write ended with an indeterminate cloud outcome in the last ten minutes "
        "and was not retried. Confirm the live thermostat state on the Climate & Hydronics dashboard.",
    ),
}

#: Critical climate alerts; every other entry in ALERT_CATALOG is a warning.
ALERT_CRITICAL: frozenset[str] = frozenset({
    "ThermiteClimateFreezeRisk",
    "ThermiteClimateOverheat",
    "ThermiteClimateGatewayDown",
    "ThermiteClimateAuthFailed",
    "ThermiteClimateZoneFault",
})

#: Subject label mapping in oh_identity.alerts.ABOUT format:
#: alert -> (prometheus_label, finite_allowlist_or_None_for_house_devices, fallback_service_or_None).
ALERT_ABOUT: dict[str, tuple[str, frozenset[str] | None, str | None]] = {
    "ThermiteClimateFreezeRisk": ("device", None, "climate"),
    "ThermiteClimateOverheat": ("device", None, "climate"),
    "ThermiteClimateGatewayDown": ("device", None, "climate"),
    "ThermiteClimateAuthFailed": ("service", frozenset({"climate"}), "climate"),
    "ThermiteClimateZoneStale": ("device", None, "climate"),
    "ThermiteClimateZoneFault": ("device", None, "climate"),
    "ThermiteClimateRunawayCall": ("device", None, "climate"),
    "ThermiteClimateLeakingValve": ("device", None, "climate"),
    "ThermiteClimateIndeterminateWrite": ("device", None, "climate"),
}

#: Built-in Grafana annotation descriptor (avoids importing oh_metrics.dashboards).
_ANNOTATIONS: list[dict[str, Any]] = [
    {
        "builtIn": 1,
        "datasource": {"type": "grafana", "uid": "-- Grafana --"},
        "enable": True,
        "hide": True,
        "iconColor": "rgba(0, 211, 255, 1)",
        "name": "Annotations & Alerts",
        "type": "dashboard",
    },
]

_UP_DOWN = value_map({0: ("Down", FAIL), 1: ("Up", OK)})
_CALL_STATE = value_map({0: ("Idle", OFF), 1: ("Heating", IN_USE)})
_RELAY_STATE = value_map({0: ("Off", OFF), 1: ("On", IN_USE)})
#: Matches oh_climate.daemon.WRITE_OUTCOMES verbatim.
_WRITE_OUTCOME_NAMES: dict[str, tuple[str, str]] = {
    "confirmed": ("Confirmed", OK),
    "different": ("Different", WARN),
    "indeterminate": ("Indeterminate", FAIL),
    "refused": ("Refused", WARN),
    "clamped": ("Clamped", WARN),
    "failed": ("Failed", FAIL),
}


def has_climate(house: House | Mapping[str, Any] | None) -> bool:
    """Whether `house` (a House, house-file mapping, or exporter map) uses any
    climate integration, checked generically via oh_units.CLIMATE or the
    `climate` hook."""
    if house is None:
        return False
    if isinstance(house, Mapping):
        helpers = house.get("helpers")
        if isinstance(helpers, (list, tuple, set, frozenset)) and oh_units.CLIMATE in helpers:
            return True
    import oh_integrations

    if isinstance(house, Mapping):
        devices_obj = house.get("devices")
        if isinstance(devices_obj, list):
            if oh_units.CLIMATE in oh_integrations.helper_services(dict(house)):
                return True
            providers = oh_integrations.defining("climate")
            return any(
                isinstance(device, dict) and any(module.climate(device) for module in providers)
                for device in devices_obj
            )
        return False

    if oh_units.CLIMATE in oh_integrations.helper_services(house):
        return True
    providers = oh_integrations.defining("climate")
    return any(any(module.climate(cast(dict[str, Any], device)) for module in providers) for device in house.devices)


def scrape_job(house: House | Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Prometheus scrape job for the localhost climate helper when active."""
    if not has_climate(house):
        return None
    return {
        "job_name": JOB,
        "metrics_path": METRICS_PATH,
        "scrape_interval": SCRAPE_INTERVAL,
        "static_configs": [{"targets": [f"{LOOPBACK}:{oh_ports.CLIMATE_PORT}"]}],
    }


def recording_rules() -> list[dict[str, Any]]:
    """PromQL recording rules for 24h HDD, zone heating duty cycle, and boiler
    runtime per heating degree day."""
    return [
        {
            "record": "thermite:climate_hdd_24h",
            "expr": (
                f"clamp_min(65 - avg by (building) "
                f"(avg_over_time(thermite_climate_outdoor_temp_degrees{{{_JOB_MATCH}}}[24h])), 0)"
            ),
        },
        {
            "record": "thermite:climate_zone_duty_24h",
            "expr": (
                f'avg by (building, zone) '
                f'(avg_over_time(thermite_climate_zone_demand{{{_JOB_MATCH},call="heat"}}[24h]))'
            ),
        },
        {
            "record": "thermite:climate_boiler_runtime_per_hdd_24h",
            "expr": (
                f"(sum by (building) "
                f"(increase(thermite_climate_plant_boiler_runtime_hours{{{_JOB_MATCH}}}[24h]))) "
                f"/ (thermite:climate_hdd_24h >= 1)"
            ),
        },
    ]


def recording_group() -> dict[str, Any]:
    """Prometheus rule group carrying the climate recording rules."""
    return {"name": RECORDING_GROUP, "rules": recording_rules()}


def _with_zone_device(expr: str) -> str:
    """Copy a valid snake_case zone device id to the `device` label so
    oh_identity.alerts can map zone alerts to house devices cleanly while
    leaving synthetic labels like `_scene` untouched for the `climate` fallback."""
    return f'label_replace({expr}, "device", "$1", "zone", "([a-z][a-z0-9_]*)")'


def _alert(name: str, expr: str, duration: str) -> dict[str, Any]:
    title, detail = ALERT_CATALOG[name]
    severity = "critical" if name in ALERT_CRITICAL else "warning"
    return {
        "alert": name,
        "expr": expr,
        "for": duration,
        "labels": {"severity": severity},
        "annotations": {"summary": title, "description": detail},
    }


def alert_rules() -> dict[str, Any]:
    """Prometheus/Alertmanager rule group `thermite-climate` for climate health,
    freeze/overheat safety, hydronic diagnostics, and write integrity."""
    return {
        "name": RULE_GROUP,
        "rules": [
            _alert(
                "ThermiteClimateFreezeRisk",
                _with_zone_device(f"thermite_climate_air_temp_degrees{{{_JOB_MATCH}}} < 50"),
                "10m",
            ),
            _alert(
                "ThermiteClimateOverheat",
                _with_zone_device(f"thermite_climate_air_temp_degrees{{{_JOB_MATCH}}} > 88"),
                "10m",
            ),
            _alert(
                "ThermiteClimateGatewayDown",
                f"thermite_climate_building_up{{{_JOB_MATCH}}} == 0",
                "5m",
            ),
            _alert(
                "ThermiteClimateAuthFailed",
                f"thermite_climate_auth_circuit_open{{{_JOB_MATCH}}} == 1",
                "2m",
            ),
            _alert(
                "ThermiteClimateZoneStale",
                _with_zone_device(f"thermite_climate_zone_stale{{{_JOB_MATCH}}} == 1"),
                "15m",
            ),
            _alert(
                "ThermiteClimateZoneFault",
                _with_zone_device(f"thermite_climate_zone_fault{{{_JOB_MATCH}}} == 1"),
                "5m",
            ),
            _alert(
                "ThermiteClimateRunawayCall",
                _with_zone_device(
                    f'(thermite_climate_zone_demand{{{_JOB_MATCH},call="heat"}} == 1) '
                    f"and on(building, zone) (thermite_climate_tracking_error_degrees{{{_JOB_MATCH}}} < -3)"
                ),
                "3h",
            ),
            _alert(
                "ThermiteClimateLeakingValve",
                _with_zone_device(
                    f'(thermite_climate_zone_demand{{{_JOB_MATCH},call="heat"}} == 0) '
                    f"and on(building, zone) (thermite_climate_tracking_error_degrees{{{_JOB_MATCH}}} > 3)"
                ),
                "2h",
            ),
            _alert(
                "ThermiteClimateIndeterminateWrite",
                _with_zone_device(
                    f'increase(thermite_climate_write_outcomes_total{{{_JOB_MATCH},outcome="indeterminate"}}[10m]) > 0'
                ),
                "0m",
            ),
        ],
    }


def rule_groups() -> list[dict[str, Any]]:
    """Both climate Prometheus rule groups (recording rules first, then alerts)."""
    return [recording_group(), alert_rules()]


def _room_building(room_id: object, rooms: Mapping[str, Any]) -> tuple[str, str] | None:
    current = room_id if isinstance(room_id, str) else None
    visited: set[str] = set()
    while current and current not in visited:
        visited.add(current)
        entry = rooms.get(current)
        if not isinstance(entry, Mapping):
            break
        if entry.get("tag") == "Building":
            label = entry.get("label")
            return current, str(label) if isinstance(label, str) and label else current
        parent = entry.get("in")
        current = parent if isinstance(parent, str) else None
    return None


def _template_labels(house: House | Mapping[str, Any] | None) -> tuple[dict[str, str], dict[str, str]]:
    """Derive ({building_id: label}, {zone_id: label}) generically from a House,
    house-file dict, or exporter map."""
    buildings: dict[str, str] = {}
    zones: dict[str, str] = {}
    if house is None:
        return buildings, zones

    if isinstance(house, Mapping):
        raw_rooms = house.get("rooms")
        rooms: Mapping[str, Any] = raw_rooms if isinstance(raw_rooms, Mapping) else {}
        raw_devices = house.get("devices")
        if isinstance(raw_devices, Mapping):
            # Exporter map shape: {device_id: {room, kind, label}}
            for ident, entry in raw_devices.items():
                if not isinstance(ident, str) or not isinstance(entry, Mapping):
                    continue
                kind = entry.get("kind")
                label = str(entry.get("label") or ident)
                if kind == "climate_gateway":
                    buildings.setdefault(ident, label)
                elif kind == "thermostat":
                    zones.setdefault(ident, label)
            return buildings, zones
        devices_list = raw_devices if isinstance(raw_devices, list) else []
    else:
        rooms = house.rooms
        devices_list = list(house.devices)

    import oh_integrations

    climate_providers = oh_integrations.defining("climate")
    for raw_device in devices_list:
        if not isinstance(raw_device, Mapping):
            continue
        device = cast(dict[str, Any], raw_device)
        ident = device.get("id")
        if not isinstance(ident, str) or not ident:
            continue
        desc = next((d for module in climate_providers if (d := module.climate(device))), None)
        kind = device.get("kind")
        if kind != "climate_gateway" and desc is None:
            continue

        found_building = _room_building(device.get("room"), rooms)
        if found_building is not None:
            buildings.setdefault(*found_building)
        elif isinstance(desc, Mapping) and isinstance(desc.get("building"), str) and desc["building"]:
            buildings.setdefault(desc["building"], desc["building"])
        elif kind == "climate_gateway":
            label = str(device.get("name") or device.get("model") or ident)
            buildings.setdefault(ident, label)

        if desc is not None:
            zones[ident] = str(desc.get("label") or ident)
    return buildings, zones


def dashboard(house: House | Mapping[str, Any] | None) -> dict[str, Any]:
    """Grafana classic dashboard JSON for Climate & Hydronics (`thermite-climate`),
    built strictly through oh_metrics.builders."""
    buildings, zones = _template_labels(house)
    variables = (
        _choice(BUILDING, "Building", buildings),
        _choice(ZONE, "Zone", zones),
    )

    board = Board()
    helper_up = f"(max(thermite_climate_helper_up{{{_JOB_MATCH}}}) == 1)"

    # 1. Estate Overview stats (5 tiles summing to 24 columns)
    board.row("Estate Overview")
    board.add(
        stat(
            "Outdoor Temperature",
            f"avg(thermite_climate_outdoor_temp_degrees{{{_BY_BUILDING}}})",
            unit="fahrenheit",
            steps=((WARN, None), (OK, 32), (WARN, 95)),
            description="Average outdoor temperature reported by selected building gateways.",
        ),
        5,
        _TILE,
    )
    board.add(
        stat(
            "Active Heating Zones",
            f'(sum(thermite_climate_zone_demand{{{_BY_ZONE},call="heat"}} == 1) or vector(0)) and on() {helper_up}',
            unit="none",
            steps=((OFF, None), (IN_USE, 1)),
            description="Number of selected zones currently calling for heat. Reads Unknown when the climate helper is down.",
        ),
        5,
        _TILE,
    )
    board.add(
        stat(
            "Boiler Output",
            f"max(thermite_climate_plant_boiler_output_ratio{{{_BY_BUILDING}}})",
            unit="percentunit",
            steps=((OFF, None), (IN_USE, 0.01), (WARN, 0.85)),
            description="Highest current boiler firing output across selected buildings.",
        ),
        5,
        _TILE,
    )
    board.add(
        stat(
            "Active Alerts & Faults",
            f'((count(ALERTS{{alertstate="firing",alertname=~"ThermiteClimate.*"}}) or vector(0)) '
            f"+ (sum(thermite_climate_zone_fault{{{_BY_ZONE}}} == 1) or vector(0))) and on() {helper_up}",
            unit="none",
            steps=((OK, None), (FAIL, 1)),
            description="Firing climate alerts plus active zone hardware faults. Reads Unknown when the climate helper is down.",
        ),
        5,
        _TILE,
    )
    board.add(
        stat(
            "Cloud Freshness",
            f'max(time() - thermite_climate_building_last_update_timestamp_seconds{{{_BY_BUILDING},time_basis="cloud_receipt"}})',
            unit="s",
            steps=((OK, None), (WARN, 180), (FAIL, 600)),
            description="Seconds since the oldest cloud receipt timestamp across selected buildings.",
        ),
        4,
        _TILE,
    )

    # 2. Zone Temperatures, Floor Temps, Setpoints & Heating Calls
    board.row("Zone Temperatures & Calls")
    board.add(
        timeseries(
            "Zone Air Temperatures & Setpoints",
            [
                Series(f"thermite_climate_air_temp_degrees{{{_BY_ZONE}}}", "{{zone}} air", IN_USE),
                Series(
                    f'thermite_climate_setpoint_degrees{{{_BY_ZONE},kind="heat"}}',
                    "{{zone}} heat setpoint",
                    WARN,
                    line="dashed",
                ),
                Series(
                    f'thermite_climate_setpoint_degrees{{{_BY_ZONE},kind="cool"}}',
                    "{{zone}} cool setpoint",
                    OFF,
                    line="dotted",
                ),
            ],
            unit="fahrenheit",
            description="Measured zone air temperatures against active heat and cool setpoints.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "Floor Temperatures & Setpoints",
            [
                Series(f"thermite_climate_floor_temp_degrees{{{_BY_ZONE}}}", "{{zone}} floor", IN_USE),
                Series(
                    f'thermite_climate_setpoint_degrees{{{_BY_ZONE},kind="floor"}}',
                    "{{zone}} floor setpoint",
                    WARN,
                    line="dashed",
                ),
            ],
            unit="fahrenheit",
            description="Radiant slab or floor surface temperatures against floor target setpoints.",
        ),
        12,
        8,
    )
    board.add(
        state_timeline(
            "Zone Heating Calls",
            [(f'thermite_climate_zone_demand{{{_BY_ZONE},call="heat"}}', "{{building}} · {{zone}}")],
            _CALL_STATE,
            description="Active heating demand calls by zone.",
            show_values=True,
            none="No zone data",
        ),
        12,
        7,
    )
    board.add(
        timeseries(
            "Zone Tracking Error",
            [
                Series(f"thermite_climate_tracking_error_degrees{{{_BY_ZONE}}}", "{{zone}}", IN_USE),
            ],
            unit="fahrenheit",
            description="Air temperature minus active setpoint. Sustained negative error during a call suggests insufficient heat delivery; positive error with no call suggests a leaking valve.",
        ),
        12,
        7,
    )

    # 3. Hydronic Plant
    board.row("Hydronic Plant")
    board.add(
        timeseries(
            "Plant Loop Water Temperatures (Supply, Return & Target)",
            [
                Series(
                    f'thermite_climate_plant_water_temp_degrees{{{_BY_BUILDING},point="supply"}}',
                    "{{building}} {{loop}} supply",
                    FAIL,
                ),
                Series(
                    f'thermite_climate_plant_water_temp_degrees{{{_BY_BUILDING},point="return"}}',
                    "{{building}} {{loop}} return",
                    IN_USE,
                ),
                Series(
                    f'thermite_climate_plant_water_temp_degrees{{{_BY_BUILDING},point="target"}}',
                    "{{building}} {{loop}} target",
                    WARN,
                    line="dashed",
                ),
            ],
            unit="fahrenheit",
            description="Primary boiler and secondary mixing loop supply, return, and outdoor-reset target temperatures.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "DHW Tank Temperature & Loop Delta-T",
            [
                Series(
                    f'thermite_climate_plant_water_temp_degrees{{{_BY_BUILDING},point="tank"}}',
                    "{{building}} {{loop}} DHW tank",
                    WARN,
                ),
                Series(
                    f"thermite_climate_plant_delta_t_degrees{{{_BY_BUILDING}}}",
                    "{{building}} {{loop}} delta-T",
                    IN_USE,
                    line="dashed",
                ),
            ],
            unit="fahrenheit",
            description="Domestic hot water tank temperature and supply-minus-return loop delta-T.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "Boiler & Mixing Output %",
            [
                Series(
                    f"thermite_climate_plant_boiler_output_ratio{{{_BY_BUILDING}}}",
                    "{{building}} {{boiler}} boiler",
                    FAIL,
                ),
                Series(
                    f"thermite_climate_plant_output_ratio{{{_BY_BUILDING}}}",
                    "{{building}} {{loop}} loop",
                    IN_USE,
                    line="dashed",
                ),
            ],
            unit="percentunit",
            minimum=0,
            maximum=1,
            description="Firing and mixing valve modulation output ratio (0..100%).",
        ),
        12,
        7,
    )
    board.add(
        state_timeline(
            "Plant Pump & DHW Relays",
            [
                (f"thermite_climate_plant_pump_running{{{_BY_BUILDING}}}", "{{building}} {{pump}} pump"),
                (f"thermite_climate_plant_dhw_active{{{_BY_BUILDING}}}", "{{building}} DHW active"),
            ],
            _RELAY_STATE,
            description="Hydronic plant pump relay commands (basis=relay_command, not proven flow) and DHW calls.",
            show_values=True,
            none="No plant relay data",
        ),
        12,
        7,
    )

    # 4. Efficiency & Weather
    board.row("Efficiency & Weather")
    board.add(
        timeseries(
            "Outdoor Temperature vs Boiler & Mix Supply",
            [
                Series(f"thermite_climate_outdoor_temp_degrees{{{_BY_BUILDING}}}", "{{building}} outdoor", OFF),
                Series(
                    f'thermite_climate_plant_water_temp_degrees{{{_BY_BUILDING},point="supply"}}',
                    "{{building}} {{loop}} supply",
                    IN_USE,
                ),
            ],
            unit="fahrenheit",
            description="Outdoor reset response comparing outdoor air temperature to boiler and mixing supply temperatures.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "24h Heating Degree Days & Boiler Runtime / HDD",
            [
                Series(f'thermite:climate_hdd_24h{{building=~"${BUILDING}"}}', "{{building}} HDD (24h)", IN_USE),
                Series(
                    f'thermite:climate_boiler_runtime_per_hdd_24h{{building=~"${BUILDING}"}}',
                    "{{building}} boiler hours / HDD",
                    WARN,
                    line="dashed",
                ),
            ],
            unit="short",
            minimum=0,
            description="24-hour heating degree days (base 65 F) and boiler runtime hours normalized per HDD.",
        ),
        6,
        8,
    )
    board.add(
        bar_gauge(
            "24h Zone Heating Duty Cycle",
            f'thermite:climate_zone_duty_24h{{building=~"${BUILDING}",zone=~"${ZONE}"}}',
            "zone",
            IN_USE,
            description="Fraction of the last 24 hours each zone called for heat; a full bar is 100%.",
            full="vector(1)",
            unit="percentunit",
            none="No duty cycle data",
        ),
        6,
        8,
    )

    # 5. Cloud Gateway, Write Outcomes & Scheduler Health
    board.row("Cloud Gateway, Writes & Scheduler")
    board.add(
        state_timeline(
            "Cloud Gateway, Auth & Scheduler Health",
            [
                (f"thermite_climate_building_up{{{_BY_BUILDING}}}", "{{building}} gateway"),
                (f"1 - thermite_climate_auth_circuit_open{{{_JOB_MATCH}}}", "{{provider}} auth"),
                (f"thermite_climate_helper_up{{{_JOB_MATCH}}}", "Climate helper"),
                ("(time() - thermite_policy_loop_timestamp_seconds) < bool 120", "Scheduler worker"),
            ],
            _UP_DOWN,
            description="Building gateway availability, auth circuit breaker status, helper liveness, and scheduler worker heartbeat.",
            show_values=True,
            none="No gateway status",
        ),
        8,
        7,
    )
    board.add(
        events(
            "Climate Write Outcomes",
            [
                Count(
                    "thermite_climate_write_outcomes_total",
                    "{{outcome}}",
                    UNKNOWN,
                    by="outcome",
                    where=_BY_ZONE,
                ),
            ],
            description="Thermostat and scene write outcomes per hour. Indeterminate writes are never auto-retried.",
            none="No climate writes",
            names=_WRITE_OUTCOME_NAMES,
        ),
        8,
        7,
    )
    board.add(
        events(
            "Cloud API Requests",
            [
                Count(
                    "thermite_climate_cloud_requests_total",
                    "{{provider}} ok",
                    OK,
                    by="provider",
                    where=f'{_JOB_MATCH},outcome="ok"',
                ),
                Count(
                    "thermite_climate_cloud_requests_total",
                    "{{provider}} auth refresh",
                    WARN,
                    by="provider",
                    where=f'{_JOB_MATCH},outcome="auth_refresh"',
                ),
                Count(
                    "thermite_climate_cloud_requests_total",
                    "{{provider}} error",
                    FAIL,
                    by="provider",
                    where=f'{_JOB_MATCH},outcome="error"',
                ),
            ],
            description="Upstream cloud API requests by provider and outcome per hour.",
            none="No cloud requests",
        ),
        8,
        7,
    )

    return build_dashboard(
        DASHBOARD_UID,
        DASHBOARD_TITLE,
        board,
        "Estate climate, radiant zones, hydronic boiler/mixing/DHW plant, outdoor reset efficiency, "
        "and cloud gateway health.",
        tag=TAG,
        refresh="30s",
        time_from="now-24h",
        annotations=_ANNOTATIONS,
        variables=variables,
    )
