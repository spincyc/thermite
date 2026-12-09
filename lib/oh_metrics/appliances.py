"""Appliances observability: Prometheus scrape config, recording rules,
Alertmanager alert rules, and the Appliances Grafana dashboard.

Active only when the house uses an appliances integration (checked generically
via oh_units.APPLIANCES or oh_integrations.defining("appliance"); never imports
any integration module by name). Metric names and labels align directly with
the localhost appliances helper's /metrics exporter (lib/oh_appliances/daemon.py).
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

#: Prometheus scrape job name for the localhost appliances helper's /metrics endpoint.
JOB = "thermite_appliances"
METRICS_PATH = "/metrics"
SCRAPE_INTERVAL = "30s"
LOOPBACK = "127.0.0.1"

#: Fixed Grafana dashboard uid and title.
DASHBOARD_UID = "thermite-appliances"
DASHBOARD_TITLE = "Appliances"
#: Prometheus rule group names.
RECORDING_GROUP = "thermite-appliances-recording"
RULE_GROUP = "thermite-appliances"

#: Dashboard template variable and label matchers.
DEVICE = "device"
_JOB_MATCH = f'job="{JOB}"'
_BY_DEVICE = f'{_JOB_MATCH},device=~"${DEVICE}"'

#: Grid tile height for Overview stat panels.
_TILE = 4

#: Supported appliance kinds when reading an exporter map directly.
_APPLIANCE_KINDS = frozenset({"refrigerator", "freezer", "wine_cooler"})

#: Finite static alert catalog: alert name -> (summary title, actionable detail).
#: Matches oh_metrics.alerts.CATALOG format (ASCII-only, finite text, <= 500 chars).
ALERT_CATALOG: dict[str, tuple[str, str]] = {
    "ThermiteApplianceTempAlarm": (
        "Appliance temperature alarm active",
        "A monitored refrigeration appliance has reported an active temperature alarm for two minutes. "
        "Check compartment temperatures, door seals, and power on the Appliances dashboard.",
    ),
    "ThermiteApplianceDoorAlarm": (
        "Appliance door alarm active",
        "A monitored appliance has reported an active door-open alarm for two minutes. "
        "Check that refrigerator and freezer doors are closed on the Appliances dashboard.",
    ),
    "ThermiteApplianceUnsafeTemp": (
        "Appliance compartment temperature unsafe",
        "A refrigerator or freezer compartment has stayed above its food-safety temperature threshold for thirty minutes. "
        "Check door seals, power, and cooling status on the Appliances dashboard.",
    ),
    "ThermiteApplianceAuthFailed": (
        "Appliances cloud authentication circuit open",
        "The localhost appliances helper opened its authentication circuit breaker for two minutes after "
        "repeated upstream auth failures. Inspect thermite-appliances.service and refresh credentials.",
    ),
    "ThermiteApplianceWarmExcursion": (
        "Appliance sustained warming above target",
        "A monitored compartment has stayed significantly warmer than its target setpoint for forty-five minutes. "
        "Check for an ajar door, heavy loading, or cooling trouble on the Appliances dashboard.",
    ),
    "ThermiteApplianceOffline": (
        "Appliance offline",
        "A monitored appliance has been reported offline for five minutes. "
        "Check appliance power, Wi-Fi connectivity, and cloud freshness on the Appliances dashboard.",
    ),
    "ThermiteApplianceStale": (
        "Appliance reading is stale",
        "A monitored appliance has reported stale telemetry for fifteen minutes. "
        "Check cloud freshness, helper connectivity, and cloud request errors on the Appliances dashboard.",
    ),
    "ThermiteApplianceIndeterminateWrite": (
        "Appliance command outcome indeterminate",
        "An appliance setpoint or mode write ended with an indeterminate cloud outcome in the last ten minutes "
        "and was not retried. Confirm the live appliance state on the Appliances dashboard.",
    ),
}

#: Critical appliance alerts; every other entry in ALERT_CATALOG is a warning.
ALERT_CRITICAL: frozenset[str] = frozenset({
    "ThermiteApplianceTempAlarm",
    "ThermiteApplianceDoorAlarm",
    "ThermiteApplianceUnsafeTemp",
    "ThermiteApplianceAuthFailed",
})

#: Subject label mapping in oh_identity.alerts.ABOUT format:
#: alert -> (prometheus_label, finite_allowlist_or_None_for_house_devices, fallback_service_or_None).
ALERT_ABOUT: dict[str, tuple[str, frozenset[str] | None, str | None]] = {
    "ThermiteApplianceTempAlarm": ("device", None, "appliances"),
    "ThermiteApplianceDoorAlarm": ("device", None, "appliances"),
    "ThermiteApplianceUnsafeTemp": ("device", None, "appliances"),
    "ThermiteApplianceAuthFailed": ("service", frozenset({"appliances"}), "appliances"),
    "ThermiteApplianceWarmExcursion": ("device", None, "appliances"),
    "ThermiteApplianceOffline": ("device", None, "appliances"),
    "ThermiteApplianceStale": ("device", None, "appliances"),
    "ThermiteApplianceIndeterminateWrite": ("device", None, "appliances"),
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
_ALARM_STATE = value_map({0: ("Clear", OK), 1: ("Alarm", FAIL)})
_MODE_STATE = value_map({0: ("Off", OFF), 1: ("Active", IN_USE)})
#: Matches oh_appliances.daemon.WRITE_OUTCOMES verbatim.
_WRITE_OUTCOME_NAMES: dict[str, tuple[str, str]] = {
    "confirmed": ("Confirmed", OK),
    "different": ("Different", WARN),
    "indeterminate": ("Indeterminate", FAIL),
    "refused": ("Refused", WARN),
    "failed": ("Failed", FAIL),
}


def has_appliances(house: House | Mapping[str, Any] | None) -> bool:
    """Whether `house` (a House, house-file mapping, or exporter map) uses any
    appliances integration, checked generically via oh_units.APPLIANCES or the
    `appliance` hook."""
    if house is None:
        return False
    if isinstance(house, Mapping):
        helpers = house.get("helpers")
        if isinstance(helpers, (list, tuple, set, frozenset)) and oh_units.APPLIANCES in helpers:
            return True
    import oh_integrations

    if isinstance(house, Mapping):
        devices_obj = house.get("devices")
        if isinstance(devices_obj, list):
            if oh_units.APPLIANCES in oh_integrations.helper_services(dict(house)):
                return True
            providers = oh_integrations.defining("appliance")
            return any(
                isinstance(device, dict) and any(module.appliance(device) for module in providers)
                for device in devices_obj
            )
        return False

    if oh_units.APPLIANCES in oh_integrations.helper_services(house):
        return True
    providers = oh_integrations.defining("appliance")
    return any(
        any(module.appliance(cast(dict[str, Any], device)) for module in providers)
        for device in house.devices
    )


def scrape_job(house: House | Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Prometheus scrape job for the localhost appliances helper when active."""
    if not has_appliances(house):
        return None
    return {
        "job_name": JOB,
        "metrics_path": METRICS_PATH,
        "scrape_interval": SCRAPE_INTERVAL,
        "static_configs": [{"targets": [f"{LOOPBACK}:{oh_ports.APPLIANCES_PORT}"]}],
    }


def recording_rules() -> list[dict[str, Any]]:
    """PromQL recording rules for online ratio, temperature deviation from
    target, 24h min/max thermal envelopes, warm excursion exposure, and 24h
    door/temperature alarm exposure."""
    return [
        {
            "record": "thermite:appliances_online_ratio",
            "expr": f"avg(thermite_appliances_device_online{{{_JOB_MATCH}}})",
        },
        {
            "record": "thermite:appliances_temp_deviation_degrees",
            "expr": (
                f"thermite_appliances_zone_temp_degrees{{{_JOB_MATCH}}} "
                f"- on(device, zone) thermite_appliances_zone_target_degrees{{{_JOB_MATCH}}}"
            ),
        },
        {
            "record": "thermite:appliances_zone_temp_min_24h",
            "expr": f"min_over_time(thermite_appliances_zone_temp_degrees{{{_JOB_MATCH}}}[24h])",
        },
        {
            "record": "thermite:appliances_zone_temp_max_24h",
            "expr": f"max_over_time(thermite_appliances_zone_temp_degrees{{{_JOB_MATCH}}}[24h])",
        },
        {
            "record": "thermite:appliances_warm_excursion_ratio_24h",
            "expr": (
                "avg by (device) (avg_over_time(("
                f'((thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},unit="F"}} '
                f'- on(device, zone) thermite_appliances_zone_target_degrees{{{_JOB_MATCH},unit="F"}}) >= bool 5) '
                f'or ((thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},unit="C"}} '
                f'- on(device, zone) thermite_appliances_zone_target_degrees{{{_JOB_MATCH},unit="C"}}) >= bool 3)'
                ")[24h:1m]))"
            ),
        },
        {
            "record": "thermite:appliances_door_alarm_ratio_24h",
            "expr": (
                f"avg by (device) "
                f'(avg_over_time(thermite_appliances_alarm_active{{{_JOB_MATCH},alarm="door"}}[24h]))'
            ),
        },
        {
            "record": "thermite:appliances_temp_alarm_ratio_24h",
            "expr": (
                f"avg by (device) "
                f'(avg_over_time(thermite_appliances_alarm_active{{{_JOB_MATCH},alarm="temp"}}[24h]))'
            ),
        },
    ]


def recording_group() -> dict[str, Any]:
    """Prometheus rule group carrying the appliances recording rules."""
    return {"name": RECORDING_GROUP, "rules": recording_rules()}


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
    """Prometheus/Alertmanager rule group `thermite-appliances` for appliance
    alarms, auth circuit health, availability, freshness, and write integrity."""
    return {
        "name": RULE_GROUP,
        "rules": [
            _alert(
                "ThermiteApplianceTempAlarm",
                f'thermite_appliances_alarm_active{{{_JOB_MATCH},alarm="temp"}} == 1',
                "2m",
            ),
            _alert(
                "ThermiteApplianceDoorAlarm",
                f'thermite_appliances_alarm_active{{{_JOB_MATCH},alarm="door"}} == 1',
                "2m",
            ),
            _alert(
                "ThermiteApplianceUnsafeTemp",
                (
                    f'(thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"fridge.*|biofresh.*",unit="F"}} >= 44) '
                    f'or (thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"fridge.*|biofresh.*",unit="C"}} >= 6.7) '
                    f'or (thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"freezer.*",unit="F"}} >= 14) '
                    f'or (thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"freezer.*",unit="C"}} >= -10)'
                ),
                "30m",
            ),
            _alert(
                "ThermiteApplianceAuthFailed",
                f"thermite_appliances_auth_circuit_open{{{_JOB_MATCH}}} == 1",
                "2m",
            ),
            _alert(
                "ThermiteApplianceWarmExcursion",
                (
                    f'((thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},unit="F"}} '
                    f'- on(device, zone) thermite_appliances_zone_target_degrees{{{_JOB_MATCH},unit="F"}}) >= 8) '
                    f'or ((thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},unit="C"}} '
                    f'- on(device, zone) thermite_appliances_zone_target_degrees{{{_JOB_MATCH},unit="C"}}) >= 4.5)'
                ),
                "45m",
            ),
            _alert(
                "ThermiteApplianceOffline",
                f"thermite_appliances_device_online{{{_JOB_MATCH}}} == 0",
                "5m",
            ),
            _alert(
                "ThermiteApplianceStale",
                f"thermite_appliances_device_stale{{{_JOB_MATCH}}} == 1",
                "15m",
            ),
            _alert(
                "ThermiteApplianceIndeterminateWrite",
                f'increase(thermite_appliances_write_outcomes_total{{{_JOB_MATCH},outcome="indeterminate"}}[10m]) > 0',
                "0m",
            ),
        ],
    }


def rule_groups() -> list[dict[str, Any]]:
    """Both appliances Prometheus rule groups (recording rules first, then alerts)."""
    return [recording_group(), alert_rules()]


def _template_labels(house: House | Mapping[str, Any] | None) -> dict[str, str]:
    """Derive {device_id: label} generically from a House, house-file dict, or
    exporter map."""
    appliances: dict[str, str] = {}
    if house is None:
        return appliances

    if isinstance(house, Mapping):
        raw_devices = house.get("devices")
        if isinstance(raw_devices, Mapping):
            # Exporter map shape: {device_id: {room, kind, label}}
            for ident, entry in raw_devices.items():
                if not isinstance(ident, str) or not isinstance(entry, Mapping):
                    continue
                if entry.get("kind") in _APPLIANCE_KINDS:
                    appliances[ident] = str(entry.get("label") or ident)
            return appliances
        devices_list = raw_devices if isinstance(raw_devices, list) else []
    else:
        devices_list = list(house.devices)

    import oh_integrations

    providers = oh_integrations.defining("appliance")
    for raw_device in devices_list:
        if not isinstance(raw_device, Mapping):
            continue
        device = cast(dict[str, Any], raw_device)
        ident = device.get("id")
        if not isinstance(ident, str) or not ident:
            continue
        desc = next((d for module in providers if (d := module.appliance(device))), None)
        if desc is not None:
            appliances[ident] = str(desc.get("label") or ident)
    return appliances


def dashboard(house: House | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Grafana classic dashboard JSON for Appliances (`thermite-appliances`),
    built strictly through oh_metrics.builders."""
    appliances = _template_labels(house)
    variables = (_choice(DEVICE, "Appliance", appliances),)

    board = Board()
    helper_up = f"(max(thermite_appliances_helper_up{{{_JOB_MATCH}}}) == 1)"

    # 1. Overview stats (4 tiles summing to 24 columns)
    board.row("Overview")
    board.add(
        stat(
            "Appliances Online",
            f"(sum(thermite_appliances_device_online{{{_BY_DEVICE}}} == 1) or vector(0)) and on() {helper_up}",
            unit="none",
            steps=((OFF, None), (OK, 1)),
            description="Number of selected appliances currently reporting online. Reads Unknown when the appliances helper is down.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Active Alarms",
            f"(sum(thermite_appliances_alarm_active{{{_BY_DEVICE}}} == 1) or vector(0)) and on() {helper_up}",
            unit="none",
            steps=((OK, None), (FAIL, 1)),
            description="Active temperature and door-open alarms across selected appliances. Reads Unknown when the appliances helper is down.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Active Alerts",
            f'(count(ALERTS{{alertstate="firing",alertname=~"ThermiteAppliance.*"}}) or vector(0)) and on() {helper_up}',
            unit="none",
            steps=((OK, None), (FAIL, 1)),
            description="Firing appliance alerts. Reads Unknown when the appliances helper is down.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Cloud Freshness",
            f"max(time() - thermite_appliances_device_last_update_timestamp_seconds{{{_BY_DEVICE}}})",
            unit="s",
            steps=((OK, None), (WARN, 180), (FAIL, 600)),
            description="Seconds since the oldest cloud receipt timestamp across selected appliances.",
        ),
        6,
        _TILE,
    )

    # 2. Compartment Temperatures, Modes & Alarms
    board.row("Temperatures, Modes & Alarms")
    board.add(
        timeseries(
            "Compartment Temperatures & Targets",
            [
                Series(
                    f"thermite_appliances_zone_temp_degrees{{{_BY_DEVICE}}}",
                    "{{device}} {{zone}} temp",
                    IN_USE,
                ),
                Series(
                    f"thermite_appliances_zone_target_degrees{{{_BY_DEVICE}}}",
                    "{{device}} {{zone}} target",
                    WARN,
                    line="dashed",
                ),
            ],
            unit="short",
            description="Measured compartment temperatures against active target setpoints in each zone's reported unit.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "Temperature Deviation from Target",
            [
                Series(
                    f'thermite:appliances_temp_deviation_degrees{{device=~"${DEVICE}"}}',
                    "{{device}} {{zone}}",
                    IN_USE,
                ),
            ],
            unit="short",
            description="Measured compartment temperature minus target temperature. Sustained positive deviation indicates warming above setpoint.",
        ),
        12,
        8,
    )
    board.add(
        state_timeline(
            "Active Modes",
            [(f"thermite_appliances_mode_active{{{_BY_DEVICE}}}", "{{device}} · {{mode}}")],
            _MODE_STATE,
            description="Active SuperCool, SuperFrost, Party Mode, Night Mode, and feature states by appliance.",
            show_values=True,
            none="No mode data",
        ),
        12,
        7,
    )
    board.add(
        state_timeline(
            "Discrete Feature States",
            [(f"thermite_appliances_mode_state{{{_BY_DEVICE}}}", "{{device}} · {{mode}}={{state}}")],
            _MODE_STATE,
            description="Active discrete presets for IceMaker, BioFreshPlus, and HydroBreeze over time.",
            show_values=True,
            none="No discrete feature data",
        ),
        12,
        7,
    )

    # 3. 24h Thermal Stability, Comparison & Exposure
    board.row("24h Thermal Stability & Exposure")
    board.add(
        timeseries(
            "24h Temperature Envelope (Min / Live / Max)",
            [
                Series(
                    f'thermite:appliances_zone_temp_min_24h{{device=~"${DEVICE}"}}',
                    "{{device}} {{zone}} 24h min",
                    OK,
                    line="dashed",
                ),
                Series(
                    f"thermite_appliances_zone_temp_degrees{{{_BY_DEVICE}}}",
                    "{{device}} {{zone}} live",
                    IN_USE,
                ),
                Series(
                    f'thermite:appliances_zone_temp_max_24h{{device=~"${DEVICE}"}}',
                    "{{device}} {{zone}} 24h max",
                    WARN,
                    line="dashed",
                ),
            ],
            unit="short",
            description="24-hour minimum, live, and maximum compartment temperatures to highlight defrost peaks and thermal drift.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "All Appliances Comparison",
            [
                Series(
                    f'thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"fridge.*|biofresh.*"}}',
                    "{{device}} {{zone}}",
                    IN_USE,
                ),
                Series(
                    f'thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"freezer.*"}}',
                    "{{device}} {{zone}}",
                    OK,
                ),
                Series(
                    f'thermite_appliances_zone_temp_degrees{{{_JOB_MATCH},zone=~"wine.*"}}',
                    "{{device}} {{zone}}",
                    WARN,
                ),
            ],
            unit="short",
            description="Side-by-side compartment temperatures across all monitored appliances regardless of the Appliance filter.",
        ),
        12,
        8,
    )
    board.add(
        bar_gauge(
            "24h Warm Excursion Exposure",
            f'thermite:appliances_warm_excursion_ratio_24h{{device=~"${DEVICE}"}}',
            "device",
            WARN,
            description="Fraction of the last 24 hours each appliance ran >= 5F (3C) warmer than its target setpoint.",
            full="vector(1)",
            unit="percentunit",
            none="No warm excursion data",
        ),
        8,
        6,
    )
    board.add(
        bar_gauge(
            "24h Door Alarm Exposure",
            f'thermite:appliances_door_alarm_ratio_24h{{device=~"${DEVICE}"}}',
            "device",
            FAIL,
            description="Fraction of the last 24 hours each appliance reported an active door alarm; a full bar is 100%.",
            full="vector(1)",
            unit="percentunit",
            none="No door alarm data",
        ),
        8,
        6,
    )
    board.add(
        bar_gauge(
            "24h Temperature Alarm Exposure",
            f'thermite:appliances_temp_alarm_ratio_24h{{device=~"${DEVICE}"}}',
            "device",
            FAIL,
            description="Fraction of the last 24 hours each appliance reported an active temperature alarm; a full bar is 100%.",
            full="vector(1)",
            unit="percentunit",
            none="No temperature alarm data",
        ),
        8,
        6,
    )

    # 4. Alarms, Cloud Helper & Writes
    board.row("Alarms, Cloud Helper & Writes")
    board.add(
        state_timeline(
            "Alarms",
            [(f"thermite_appliances_alarm_active{{{_BY_DEVICE}}}", "{{device}} · {{alarm}}")],
            _ALARM_STATE,
            description="Active door-open and temperature alarm states reported by appliance firmware.",
            show_values=True,
            none="No alarm data",
        ),
        12,
        7,
    )
    board.add(
        state_timeline(
            "Appliance Online, Auth & Helper Health",
            [
                (f"thermite_appliances_device_online{{{_BY_DEVICE}}}", "{{device}} online"),
                (f"1 - thermite_appliances_auth_circuit_open{{{_JOB_MATCH}}}", "{{provider}} auth"),
                (f"thermite_appliances_helper_up{{{_JOB_MATCH}}}", "Appliances helper"),
            ],
            _UP_DOWN,
            description="Appliance online state, cloud auth circuit breaker status, and localhost helper liveness.",
            show_values=True,
            none="No helper status",
        ),
        12,
        7,
    )
    board.add(
        events(
            "Appliance Write Outcomes",
            [
                Count(
                    "thermite_appliances_write_outcomes_total",
                    "{{outcome}}",
                    UNKNOWN,
                    by="outcome",
                    where=_BY_DEVICE,
                ),
            ],
            description="Appliance setpoint and mode write outcomes per hour. Indeterminate writes are never auto-retried.",
            none="No appliance writes",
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
                    "thermite_appliances_cloud_requests_total",
                    "{{provider}} ok",
                    OK,
                    by="provider",
                    where=f'{_JOB_MATCH},status="ok"',
                ),
                Count(
                    "thermite_appliances_cloud_requests_total",
                    "{{provider}} rate limited",
                    WARN,
                    by="provider",
                    where=f'{_JOB_MATCH},status="rate_limited"',
                ),
                Count(
                    "thermite_appliances_cloud_requests_total",
                    "{{provider}} unauthorized",
                    FAIL,
                    by="provider",
                    where=f'{_JOB_MATCH},status="unauthorized"',
                ),
                Count(
                    "thermite_appliances_cloud_requests_total",
                    "{{provider}} error",
                    FAIL,
                    by="provider",
                    where=f'{_JOB_MATCH},status="error"',
                ),
            ],
            description="Upstream cloud API requests by provider and status per hour.",
            none="No cloud requests",
        ),
        8,
        7,
    )
    board.add(
        timeseries(
            "Cloud Request Latency & Backoff",
            [
                Series(
                    (
                        f"rate(thermite_appliances_cloud_request_duration_seconds_sum{{{_JOB_MATCH}}}[5m]) "
                        f"/ clamp_min(rate(thermite_appliances_cloud_request_duration_seconds_count{{{_JOB_MATCH}}}[5m]), 1e-9)"
                    ),
                    "{{provider}} avg latency",
                    IN_USE,
                ),
                Series(
                    f"thermite_appliances_rate_limit_backoff_seconds{{{_JOB_MATCH}}}",
                    "{{provider}} 429 backoff",
                    WARN,
                    line="dashed",
                ),
            ],
            unit="s",
            minimum=0,
            description="Average upstream cloud API request latency over 5 minutes and active HTTP 429 rate-limit backoff duration.",
        ),
        8,
        7,
    )

    return build_dashboard(
        DASHBOARD_UID,
        DASHBOARD_TITLE,
        board,
        "Connected refrigeration appliances: compartment temperatures, targets, modes, door/temp alarms, "
        "write outcomes, and cloud helper health.",
        tag=TAG,
        refresh="30s",
        time_from="now-24h",
        annotations=_ANNOTATIONS,
        variables=variables,
    )
