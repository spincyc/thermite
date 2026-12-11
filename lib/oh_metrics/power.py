"""Power & smart-plug observability: Prometheus scrape config, recording rules,
alert rules, and the Power Grafana dashboard.

Active only when the house uses a power / smart-plug integration (checked
generically via oh_units.POWER or oh_integrations.defining("power"); never
imports any integration module by name). Metric names and labels align directly
with the localhost power helper's /metrics exporter (lib/oh_power/daemon.py).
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

#: Prometheus scrape job name for the localhost power helper's /metrics endpoint.
JOB = "thermite_power"
METRICS_PATH = "/metrics"
SCRAPE_INTERVAL = "30s"
LOOPBACK = "127.0.0.1"

#: Fixed Grafana dashboard uid and title.
DASHBOARD_UID = "thermite-power"
DASHBOARD_TITLE = "Power"
#: Prometheus rule group names.
RECORDING_GROUP = "thermite-power-recording"
RULE_GROUP = "thermite-power"

#: Dashboard template variable and label matchers.
DEVICE = "device"
_JOB_MATCH = f'job="{JOB}"'
_BY_DEVICE = f'{_JOB_MATCH},device=~"${DEVICE}"'

#: Grid tile height for Overview stat panels.
_TILE = 4

#: Supported power device kinds when reading an exporter map directly.
_POWER_KINDS = frozenset({"smart_plug", "power"})

#: Finite static alert catalog: alert name -> (summary title, actionable detail).
#: Matches oh_metrics.alerts.CATALOG format (ASCII-only, finite text, <= 500 chars).
ALERT_CATALOG: dict[str, tuple[str, str]] = {
    "ThermitePowerLoadUnexpected": (
        "Smart plug load outside expected range",
        "A smart plug has been switched ON for five minutes while its measured wattage stayed outside "
        "its configured expected load bounds (possible tripped GFCI, dead pump, or stalled motor). "
        "Inspect the device and load telemetry on the Power dashboard.",
    ),
    "ThermitePowerDeviceOffline": (
        "Smart plug offline",
        "A commissioned smart plug has not answered local LAN polls for five minutes. "
        "Check Wi-Fi connectivity, power, and local key custody on the Power dashboard.",
    ),
    "ThermitePowerDeviceStale": (
        "Smart plug reading is stale",
        "A commissioned smart plug has reported stale telemetry for ten minutes. "
        "Check local LAN reachability and poll errors on the Power dashboard.",
    ),
    "ThermitePowerIndeterminateWrite": (
        "Smart plug switch outcome indeterminate",
        "A smart plug ON/OFF write ended with an indeterminate outcome in the last ten minutes "
        "and was not retried automatically. Confirm the live relay state on the Power dashboard.",
    ),
}

#: Critical power alerts; every other entry in ALERT_CATALOG is a warning.
ALERT_CRITICAL: frozenset[str] = frozenset({
    "ThermitePowerLoadUnexpected",
})

#: Subject label mapping in oh_identity.alerts.ABOUT format.
ALERT_ABOUT: dict[str, tuple[str, frozenset[str] | None, str | None]] = {
    "ThermitePowerLoadUnexpected": ("device", None, "power"),
    "ThermitePowerDeviceOffline": ("device", None, "power"),
    "ThermitePowerDeviceStale": ("device", None, "power"),
    "ThermitePowerIndeterminateWrite": ("device", None, "power"),
}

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
_ON_OFF = value_map({0: ("Off", OFF), 1: ("On", IN_USE)})
_POLL_STATUS_NAMES: dict[str, tuple[str, str]] = {
    "ok": ("OK", OK),
    "timeout": ("Timeout", WARN),
    "auth_error": ("Auth error", FAIL),
    "unreachable": ("Unreachable", FAIL),
    "error": ("Error", FAIL),
}
_WRITE_OUTCOME_NAMES: dict[str, tuple[str, str]] = {
    "confirmed": ("Confirmed", OK),
    "different": ("Different", WARN),
    "indeterminate": ("Indeterminate", FAIL),
    "refused": ("Refused", WARN),
    "failed": ("Failed", FAIL),
}


def has_power(house: House | Mapping[str, Any] | None) -> bool:
    """Whether `house` (a House, house-file mapping, or exporter map) uses any
    power helper integration, checked generically via oh_units.POWER or the
    `power` hook."""
    if house is None:
        return False
    if isinstance(house, Mapping):
        helpers = house.get("helpers")
        if isinstance(helpers, (list, tuple, set, frozenset)) and oh_units.POWER in helpers:
            return True
    import oh_integrations

    if isinstance(house, Mapping):
        devices_obj = house.get("devices")
        if isinstance(devices_obj, list):
            if oh_units.POWER in oh_integrations.helper_services(dict(house)):
                return True
            providers = oh_integrations.defining("power")
            return any(
                isinstance(device, dict) and any(module.power(device) for module in providers)
                for device in devices_obj
            )
        return False

    if oh_units.POWER in oh_integrations.helper_services(house):
        return True
    providers = oh_integrations.defining("power")
    return any(
        any(module.power(cast(dict[str, Any], device)) for module in providers)
        for device in house.devices
    )


def scrape_job(house: House | Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Prometheus scrape job for the localhost power helper when active."""
    if not has_power(house):
        return None
    return {
        "job_name": JOB,
        "metrics_path": METRICS_PATH,
        "scrape_interval": SCRAPE_INTERVAL,
        "static_configs": [{"targets": [f"{LOOPBACK}:{oh_ports.POWER_PORT}"]}],
    }


def recording_rules() -> list[dict[str, Any]]:
    """PromQL recording rules for plug availability, total load, and 24h duty cycle."""
    return [
        {
            "record": "thermite:power_online_ratio",
            "expr": f"avg(thermite_power_device_online{{{_JOB_MATCH}}})",
        },
        {
            "record": "thermite:power_on_count",
            "expr": f"sum(thermite_power_switch_on{{{_JOB_MATCH}}} == 1) or vector(0)",
        },
        {
            "record": "thermite:power_total_watts",
            "expr": f"sum(thermite_power_watts{{{_JOB_MATCH}}}) or vector(0)",
        },
        {
            "record": "thermite:power_duty_ratio_24h",
            "expr": f"avg by (device) (avg_over_time(thermite_power_switch_on{{{_JOB_MATCH}}}[24h]))",
        },
    ]


def recording_group() -> dict[str, Any]:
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
    """Prometheus alert rules (`thermite-power`) for load anomalies, availability,
    freshness, and switch write integrity."""
    return {
        "name": RULE_GROUP,
        "rules": [
            _alert(
                "ThermitePowerLoadUnexpected",
                (
                    f"((thermite_power_switch_on{{{_JOB_MATCH}}} == 1) and on(provider, device) "
                    f"(thermite_power_watts{{{_JOB_MATCH}}} < on(provider, device) "
                    f"thermite_power_expected_min_watts{{{_JOB_MATCH}}})) "
                    f"or ((thermite_power_switch_on{{{_JOB_MATCH}}} == 1) and on(provider, device) "
                    f"(thermite_power_watts{{{_JOB_MATCH}}} > on(provider, device) "
                    f"thermite_power_expected_max_watts{{{_JOB_MATCH}}}))"
                ),
                "5m",
            ),
            _alert(
                "ThermitePowerDeviceOffline",
                f"thermite_power_device_online{{{_JOB_MATCH}}} == 0",
                "5m",
            ),
            _alert(
                "ThermitePowerDeviceStale",
                f"thermite_power_device_stale{{{_JOB_MATCH}}} == 1",
                "10m",
            ),
            _alert(
                "ThermitePowerIndeterminateWrite",
                f'increase(thermite_power_write_outcomes_total{{{_JOB_MATCH},outcome="indeterminate"}}[10m]) > 0',
                "0m",
            ),
        ],
    }


def rule_groups() -> list[dict[str, Any]]:
    return [recording_group(), alert_rules()]


def _template_labels(house: House | Mapping[str, Any] | None) -> dict[str, str]:
    plugs: dict[str, str] = {}
    if house is None:
        return plugs

    if isinstance(house, Mapping):
        raw_devices = house.get("devices")
        if isinstance(raw_devices, Mapping):
            for ident, entry in raw_devices.items():
                if not isinstance(ident, str) or not isinstance(entry, Mapping):
                    continue
                if entry.get("kind") in _POWER_KINDS:
                    plugs[ident] = str(entry.get("label") or ident)
            return plugs
        devices_list = raw_devices if isinstance(raw_devices, list) else []
    else:
        devices_list = list(house.devices)

    import oh_integrations

    providers = oh_integrations.defining("power")
    for raw_device in devices_list:
        if not isinstance(raw_device, Mapping):
            continue
        device = cast(dict[str, Any], raw_device)
        ident = device.get("id")
        if not isinstance(ident, str) or not ident:
            continue
        desc = next((d for module in providers if (d := module.power(device))), None)
        if desc is not None:
            plugs[ident] = str(desc.get("label") or ident)
    return plugs


def dashboard(house: House | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Grafana classic dashboard JSON for Power (`thermite-power`), built strictly
    through oh_metrics.builders."""
    plugs = _template_labels(house)
    variables = (_choice(DEVICE, "Device", plugs),)

    board = Board()
    helper_up = f"(max(thermite_power_helper_up{{{_JOB_MATCH}}}) == 1)"

    # 1. Overview stats (4 tiles summing to 24 columns)
    board.row("Overview")
    board.add(
        stat(
            "Plugs Online",
            f"(sum(thermite_power_device_online{{{_BY_DEVICE}}} == 1) or vector(0)) and on() {helper_up}",
            unit="none",
            steps=((OFF, None), (OK, 1)),
            description="Commissioned smart plugs currently answering local LAN polls. Reads Unknown when the power helper is down.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Powered On",
            f"(sum(thermite_power_switch_on{{{_BY_DEVICE}}} == 1) or vector(0)) and on() {helper_up}",
            unit="none",
            steps=((OFF, None), (IN_USE, 1)),
            description="Selected smart plugs currently switched ON.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Total Load",
            f"sum(thermite_power_watts{{{_BY_DEVICE}}})",
            unit="watt",
            steps=((IN_USE, None),),
            description="Combined active power draw in watts across selected metering smart plugs.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Active Alerts",
            f'(count(ALERTS{{alertstate="firing",alertname=~"ThermitePower.*"}}) or vector(0)) and on() {helper_up}',
            unit="none",
            steps=((OK, None), (FAIL, 1)),
            description="Firing power and smart-plug alerts. Reads Unknown when the power helper is down.",
        ),
        6,
        _TILE,
    )

    # 2. Switch State & Runtime Duty
    board.row("Switch State & Duty Cycle")
    board.add(
        state_timeline(
            "Power Switch State",
            [(f"thermite_power_switch_on{{{_BY_DEVICE}}}", "{{device}}")],
            _ON_OFF,
            "Relay state through the day: On in tan, Off in slate, gap when unknown or uncommissioned.",
            show_values=True,
            none="No commissioned smart plug reporting switch state",
        ),
        16,
        7,
    )
    board.add(
        bar_gauge(
            "24h Runtime Duty",
            f"avg by (device) (avg_over_time(thermite_power_switch_on{{{_BY_DEVICE}}}[24h])) * 100",
            "device",
            IN_USE,
            "Percentage of the last 24 hours each selected plug was switched ON.",
            full="vector(100)",
            unit="percent",
            none="No 24h runtime data yet",
        ),
        8,
        7,
    )

    # 3. Electrical Telemetry (metering plugs)
    board.row("Electrical Telemetry")
    board.add(
        timeseries(
            "Active Power (W)",
            [
                Series(f"thermite_power_watts{{{_BY_DEVICE}}}", "{{device}} W", IN_USE),
                Series(f"thermite_power_expected_min_watts{{{_BY_DEVICE}}}", "{{device}} min expected", WARN, line="dashed"),
                Series(f"thermite_power_expected_max_watts{{{_BY_DEVICE}}}", "{{device}} max expected", FAIL, line="dashed"),
            ],
            unit="watt",
            minimum=0,
            none="No power metering data reported by selected plugs",
            description="Real-time active power draw in watts (when supported by the plug) with configured load bounds.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "Current (A) & Voltage (V)",
            [
                Series(f"thermite_power_current_amps{{{_BY_DEVICE}}}", "{{device}} A", IN_USE),
                Series(f"thermite_power_voltage_volts{{{_BY_DEVICE}}}", "{{device}} V", OK, line="dashed"),
            ],
            unit="short",
            none="No current or voltage metering data reported",
            description="Real-time current (A) and line voltage (V) reported by metering smart plugs.",
        ),
        12,
        8,
    )
    board.add(
        timeseries(
            "Cumulative Energy (kWh)",
            [Series(f"thermite_power_energy_kwh{{{_BY_DEVICE}}}", "{{device}} kWh", IN_USE)],
            unit="kwatth",
            minimum=0,
            none="No energy counter reported by selected plugs",
            description="Cumulative energy counter in kilowatt-hours reported by metering plugs.",
        ),
        24,
        7,
    )

    # 4. Helper & Local LAN Health
    board.row("Local Control & Helper Health")
    board.add(
        stat(
            "Power Helper",
            f"max(thermite_power_helper_up{{{_JOB_MATCH}}})",
            mappings=_UP_DOWN,
            description="Whether the localhost power helper daemon is answering Prometheus scrapes.",
        ),
        6,
        _TILE,
    )
    board.add(
        stat(
            "Poll Freshness",
            f"max(time() - thermite_power_device_last_update_timestamp_seconds{{{_BY_DEVICE}}})",
            unit="s",
            steps=((OK, None), (WARN, 90), (FAIL, 300)),
            description="Seconds since the oldest successful local LAN poll across selected commissioned plugs.",
        ),
        6,
        _TILE,
    )
    board.add(
        timeseries(
            "Mean Poll Duration (ms)",
            [
                Series(
                    f"(rate(thermite_power_poll_duration_seconds_sum{{{_BY_DEVICE}}}[5m]) "
                    f"/ clamp_min(rate(thermite_power_poll_duration_seconds_count{{{_BY_DEVICE}}}[5m]), 1e-9)) * 1000",
                    "{{device}}",
                    IN_USE,
                ),
            ],
            unit="ms",
            minimum=0,
            none="No local poll timing samples yet",
            description="Average local TCP 6668 handshake and status query duration in milliseconds.",
        ),
        12,
        7,
    )
    board.add(
        events(
            "Local Poll Outcomes",
            [Count("thermite_power_poll_requests_total", "{{status}}", UNKNOWN, by="status", where=_BY_DEVICE)],
            "Local LAN poll attempts by status over the selected range.",
            none="No poll requests recorded",
            names=_POLL_STATUS_NAMES,
        ),
        12,
        7,
    )
    board.add(
        events(
            "Switch Write Outcomes",
            [Count("thermite_power_write_outcomes_total", "{{outcome}}", UNKNOWN, by="outcome", where=_BY_DEVICE)],
            "Smart-plug ON/OFF command outcomes by final confirmation status over the selected range.",
            none="No switch writes recorded",
            names=_WRITE_OUTCOME_NAMES,
        ),
        12,
        7,
    )

    return build_dashboard(
        DASHBOARD_UID,
        DASHBOARD_TITLE,
        board,
        "Smart-plug switch state, 24h runtime duty, electrical load telemetry, and local LAN helper health.",
        tag=TAG,
        refresh="30s",
        time_from="now-24h",
        annotations=_ANNOTATIONS,
        variables=variables,
    )
