"""Appliance zone temperature and target history from loopback Prometheus.

Mirrors oh_identity.climate_history: no client chooses a PromQL expression or
upstream. Supported windows are fixed (6h, 24h, 7d, 30d), cached per
(contract, window, step), with the cache lock released across blocking HTTP
to loopback Prometheus.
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

#: Fixed server-side PromQL queries for appliance history (aligned with oh_appliances.daemon /metrics).
METRIC_QUERIES: dict[str, tuple[str, ...]] = {
    "zone_temp": ("thermite_appliances_zone_temp_degrees", "thermite_appliances_zone_temp"),
    "zone_target": ("thermite_appliances_zone_target_degrees", "thermite_appliances_zone_target"),
}

_APPLIANCE_KINDS = frozenset({"refrigerator", "freezer", "wine_cooler"})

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
    appliances = getattr(contract, "appliances", None)
    if appliances and appliances.get("history") and appliances["history"].get("port"):
        return int(appliances["history"]["port"])
    hist = contract.history
    if hist and hist.get("port"):
        return int(hist["port"])
    return None


def _known_ids(contract: Any) -> tuple[set[str], str]:
    appliances = getattr(contract, "appliances", None)
    if appliances:
        return (
            set(appliances.get("devices") or ()),
            str(appliances.get("units") or "F"),
        )
    devices = (contract.house or {}).get("devices") or ()
    known = {
        dev["id"]
        for dev in devices
        if isinstance(dev, dict) and isinstance(dev.get("id"), str) and dev.get("kind") in _APPLIANCE_KINDS
    }
    return known, "F"


def read(contract: Any, window: str = DEFAULT_WINDOW, *, now: float | None = None, fetch: Any = None) -> dict[str, Any]:
    """Return bounded appliance temperature/target history series for the given window."""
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

    known_devices, units = _known_ids(contract)
    ask = fetch or history.query
    devices: dict[str, dict[str, dict[str, list[list[Any]]]]] = {
        did: {} for did in sorted(known_devices)
    }
    try:
        for field, key in (("temp", "zone_temp"), ("target", "zone_target")):
            for entry in _first_match(ask, port, METRIC_QUERIES[key], start, end, step):
                metric = entry.get("metric") or {}
                did = metric.get("device") or metric.get("appliance")
                if not isinstance(did, str):
                    continue
                if known_devices and did not in known_devices:
                    continue
                zone_key = str(metric.get("zone") or metric.get("zone_id") or metric.get("compartment") or "0")
                dev_bucket = devices.setdefault(did, {})
                zone_bucket = dev_bucket.setdefault(zone_key, {"temp": [], "target": []})
                if not zone_bucket[field]:
                    zone_bucket[field] = _parse_points(entry.get("values"), start, end)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise Problem("history_unavailable", 503) from None

    answer = {
        "version": 1,
        "window": window,
        "start": start,
        "end": end,
        "step": step,
        "units": units,
        "devices": devices,
    }
    with _lock:
        if len(_cache) > 16:
            _cache.clear()
        _cache[cache_key] = answer
    return answer
