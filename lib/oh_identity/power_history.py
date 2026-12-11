"""Smart plug switch state and power draw history from loopback Prometheus.

Mirrors oh_identity.appliances_history: no client chooses a PromQL expression
or upstream. Supported windows are fixed (6h, 24h, 7d, 30d), cached per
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

#: Fixed server-side PromQL queries for power history (aligned with oh_power.daemon /metrics).
METRIC_QUERIES: dict[str, tuple[str, ...]] = {
    "switch_on": ("thermite_power_switch_on",),
    "power_watts": ("thermite_power_watts",),
}

_POWER_KINDS = frozenset({"smart_plug"})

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
    power = contract.power
    if power and power.get("history") and power["history"].get("port"):
        return int(power["history"]["port"])
    hist = contract.history
    if hist and hist.get("port"):
        return int(hist["port"])
    return None


def _known_ids(contract: Any) -> set[str]:
    power = contract.power
    if power:
        return set(power.get("devices") or ())
    devices = (contract.house or {}).get("devices") or ()
    return {
        dev["id"]
        for dev in devices
        if isinstance(dev, dict) and isinstance(dev.get("id"), str) and dev.get("kind") in _POWER_KINDS
    }


def read(contract: Any, window: str = DEFAULT_WINDOW, *, now: float | None = None, fetch: Any = None) -> dict[str, Any]:
    """Return bounded smart plug switch/power history series for the given window."""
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

    known_devices = _known_ids(contract)
    ask = fetch or history.query
    devices: dict[str, dict[str, list[list[Any]]]] = {
        did: {"switch_on": [], "power_watts": []} for did in sorted(known_devices)
    }
    try:
        for field in ("switch_on", "power_watts"):
            for entry in _first_match(ask, port, METRIC_QUERIES[field], start, end, step):
                metric = entry.get("metric") or {}
                did = metric.get("device")
                if not isinstance(did, str):
                    continue
                if known_devices and did not in known_devices:
                    continue
                bucket = devices.setdefault(did, {"switch_on": [], "power_watts": []})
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
        "devices": devices,
    }
    with _lock:
        if len(_cache) > 16:
            _cache.clear()
        _cache[cache_key] = answer
    return answer
