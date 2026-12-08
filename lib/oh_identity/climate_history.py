"""Climate temperature, floor, demand and boiler-plant history from loopback Prometheus.

Mirrors oh_identity.history: no client chooses a PromQL expression or upstream.
Supported windows are fixed (6h, 24h, 7d, 30d), cached per (contract, window, step),
with the cache lock released across blocking HTTP to loopback Prometheus.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any

import httpx

from . import history
from .services import Problem

#: window -> (range_seconds, step_seconds)
WINDOWS: dict[str, tuple[int, int]] = {
    "6h": (6 * 3600, 60),
    "24h": (24 * 3600, 300),
    "7d": (7 * 24 * 3600, 1800),
    "30d": (30 * 24 * 3600, 7200),
}
DEFAULT_WINDOW = "24h"
MAX_SERIES_POINTS = 1024

#: Fixed server-side PromQL queries for climate history (aligned with oh_climate.daemon /metrics).
METRIC_QUERIES: dict[str, tuple[str, ...]] = {
    "outdoor": ("thermite_climate_outdoor_temp_degrees", "thermite_climate_outdoor_temp"),
    "zone_air": ("thermite_climate_air_temp_degrees", "thermite_climate_air_temp", "thermite_climate_temp"),
    "zone_floor": ("thermite_climate_floor_temp_degrees", "thermite_climate_floor_temp"),
    "zone_target": ('thermite_climate_setpoint_degrees{kind="heat"}', "thermite_climate_setpoint_degrees", "thermite_climate_heat_setpoint"),
    "zone_demand": ('thermite_climate_zone_demand{kind="heat"}', "thermite_climate_zone_demand", "thermite_climate_demand"),
    "plant_boiler_supply": ('thermite_climate_plant_water_temp_degrees{sensor="supply",loop=~"boiler.*"}', 'thermite_climate_plant_water_temp_degrees{sensor="supply"}', "thermite_climate_boiler_supply_temp"),
    "plant_boiler_target": ('thermite_climate_plant_water_temp_degrees{sensor="target",loop=~"boiler.*"}', 'thermite_climate_plant_water_temp_degrees{sensor="target"}', "thermite_climate_boiler_target_temp"),
    "plant_boiler_output": ("thermite_climate_plant_boiler_output_ratio * 100", "thermite_climate_boiler_output_pct"),
    "plant_mix_supply": ('thermite_climate_plant_water_temp_degrees{sensor="supply",loop=~"mix.*"}', "thermite_climate_mix_supply_temp"),
}

_lock = threading.Lock()
_cache: dict[tuple[int, str, int], dict[str, Any]] = {}
#: Wall-clock seconds; tests' seam.
clock = time.time


def _parse_points(values: Any, start: int, end: int) -> list[list[Any]]:
    out: list[list[Any]] = []
    if not isinstance(values, list):
        return out
    for row in values[:MAX_SERIES_POINTS]:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        try:
            ts = int(float(row[0]))
            val = float(row[1])
        except (TypeError, ValueError):
            continue
        if start <= ts <= end and math.isfinite(val):
            out.append([ts, round(val, 2)])
    return out


def _first_match(
    fetch: Any,
    port: int,
    candidates: tuple[str, ...],
    start: int,
    end: int,
    step: int,
) -> list[dict[str, Any]]:
    for expr in candidates:
        rows = fetch(port, expr, start, end, step)
        if rows:
            return rows
    return []


def _prometheus_port(contract: Any) -> int | None:
    climate = contract.climate
    if climate and climate.get("history") and climate["history"].get("port"):
        return int(climate["history"]["port"])
    hist = contract.history
    if hist and hist.get("port"):
        return int(hist["port"])
    return None


def _known_ids(contract: Any) -> tuple[set[str], set[str], str]:
    climate = contract.climate
    if climate:
        return (
            set(climate.get("buildings") or ()),
            set(climate.get("zones") or ()),
            str(climate.get("units") or "F"),
        )
    devices = (contract.house or {}).get("devices") or ()
    zones = {
        dev["id"]
        for dev in devices
        if isinstance(dev, dict) and isinstance(dev.get("id"), str) and dev.get("kind") == "thermostat"
    }
    return {"house"}, zones, "F"


def read(contract: Any, window: str = DEFAULT_WINDOW, *, now: float | None = None, fetch: Any = None) -> dict[str, Any]:
    """Return bounded climate history series for the given window."""
    if window not in WINDOWS:
        raise Problem("invalid_query")
    port = _prometheus_port(contract)
    if port is None:
        raise Problem("history_unavailable", 503)
    range_seconds, step = WINDOWS[window]
    end = int((clock() if now is None else now) // step * step)
    start = end - range_seconds
    cache_key = (id(contract), window, end)
    with _lock:
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached

    known_buildings, known_zones, units = _known_ids(contract)
    ask = fetch or history.query
    outdoor: list[list[Any]] = []
    zones: dict[str, dict[str, list[list[Any]]]] = {
        zid: {"air": [], "floor": [], "target": [], "demand": []} for zid in sorted(known_zones)
    }
    plant: dict[str, dict[str, list[list[Any]]]] = {
        bid: {"boiler_supply": [], "boiler_target": [], "boiler_output": [], "mix_supply": []}
        for bid in sorted(known_buildings)
    }
    try:
        outdoor_rows = _first_match(ask, port, METRIC_QUERIES["outdoor"], start, end, step)
        if outdoor_rows:
            outdoor = _parse_points(outdoor_rows[0].get("values"), start, end)

        for field, key in (
            ("air", "zone_air"),
            ("floor", "zone_floor"),
            ("target", "zone_target"),
            ("demand", "zone_demand"),
        ):
            for entry in _first_match(ask, port, METRIC_QUERIES[key], start, end, step):
                metric = entry.get("metric") or {}
                zid = metric.get("zone") or metric.get("device")
                if not isinstance(zid, str):
                    continue
                if known_zones and zid not in known_zones:
                    continue
                bucket = zones.setdefault(zid, {"air": [], "floor": [], "target": [], "demand": []})
                if not bucket[field]:
                    bucket[field] = _parse_points(entry.get("values"), start, end)

        for field, key in (
            ("boiler_supply", "plant_boiler_supply"),
            ("boiler_target", "plant_boiler_target"),
            ("boiler_output", "plant_boiler_output"),
            ("mix_supply", "plant_mix_supply"),
        ):
            for entry in _first_match(ask, port, METRIC_QUERIES[key], start, end, step):
                metric = entry.get("metric") or {}
                bid = metric.get("building") or metric.get("site") or "house"
                if not isinstance(bid, str):
                    continue
                if known_buildings and bid not in known_buildings:
                    continue
                bucket = plant.setdefault(
                    bid,
                    {"boiler_supply": [], "boiler_target": [], "boiler_output": [], "mix_supply": []},
                )
                if not bucket[field]:
                    bucket[field] = _parse_points(entry.get("values"), start, end)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise Problem("history_unavailable", 503) from None

    answer = {
        "version": 1,
        "window": window,
        "start": start,
        "end": end,
        "step": step,
        "units": units,
        "outdoor": outdoor,
        "zones": zones,
        "plant": plant,
    }
    with _lock:
        if len(_cache) > 16:
            _cache.clear()
        _cache[cache_key] = answer
    return answer
