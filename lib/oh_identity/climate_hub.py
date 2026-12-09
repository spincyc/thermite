"""Shared climate event stream fanout (GET /api/v1/events/climate).

Mirrors oh_identity.music_hub on hub.Fanout's terms: one poll/broadcast loop per
gateway process opens when the first climate stream joins, closes LINGER seconds
after the last leaves, sends a snapshot frame immediately on join, and pushes
update frames whenever climate state, presets, schedules, events or policies
change (either on poll or immediately via notify_changed()).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
import weakref

from .hub import Fanout, encode
from .topics import WITHOUT_TEXT

LOG = logging.getLogger(__name__)
VIEW = "climate"
POLL_SECONDS = 5.0

_hubs: weakref.WeakKeyDictionary[Any, ClimateHub] = weakref.WeakKeyDictionary()


_VOLATILE_KEYS = frozenset({"received_at", "updated_at", "gateway_updated_at"})


def _strip_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_volatile(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def _payload_digest(data: dict[str, Any]) -> str:
    return json.dumps(_strip_volatile(data), sort_keys=True, separators=(",", ":"), allow_nan=False)


class ClimateHub(Fanout):
    """Polls and fans out climate overview snapshots and updates to SSE clients."""

    def __init__(self, adapter: Any, *, poll: float = POLL_SECONDS, queue=None, linger=None, backoff=None):
        super().__init__((VIEW, VIEW + WITHOUT_TEXT), queue=queue, linger=linger, backoff=backoff)
        self.adapter = adapter
        self.poll = poll
        self._state: dict[str, Any] | None = None
        self._digest: str | None = None
        self._snapshot_bytes: bytes | None = None
        self._wake = asyncio.Event()

    def snapshot(self, view: str) -> bytes:
        if self._snapshot_bytes is None:
            frame: dict[str, Any] = {"type": "snapshot", "view": VIEW, "climate": self._state or {}}
            if getattr(self.adapter.contract, "build", None):
                frame["build"] = self.adapter.contract.build
            self._snapshot_bytes = encode(frame)
        return self._snapshot_bytes

    def wake(self) -> None:
        if self.loop is not None and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:
                pass

    def _forget(self) -> None:
        self._state = None
        self._digest = None
        self._snapshot_bytes = None

    def _publish(self, overview: dict[str, Any]) -> None:
        # Shared fanout omits user-specific permissions so every subscriber keeps
        # its own permissions from /api/v1/climate and /api/v1/me.
        shared = {k: v for k, v in overview.items() if k != "permissions"}
        digest = _payload_digest(shared)
        if not self.ready:
            self._state = shared
            self._digest = digest
            self._snapshot_bytes = None
            self.ready = True
            self.counters["resyncs"] += 1
            self._broadcast(self.snapshot)
            return
        if digest != self._digest:
            self._state = shared
            self._digest = digest
            self._snapshot_bytes = None
            self.counters["events"] += 1
            frame = encode({"type": "update", "view": VIEW, "climate": shared})
            self._broadcast(lambda _view: frame)

    async def _session(self) -> None:
        from . import climate_api

        owner = asyncio.current_task()
        self.counters["upstream_connects"] += 1
        while self.task is owner:
            self._wake.clear()
            overview = await asyncio.to_thread(climate_api.build_overview, self.adapter, None)
            if self.task is not owner:
                return
            self._publish(overview)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll)
            except asyncio.TimeoutError:
                pass


def hub_for(adapter: Any) -> ClimateHub:
    """The adapter's ClimateHub on the running event loop, created on first use."""
    loop = asyncio.get_running_loop()
    hub = _hubs.get(adapter)
    if hub is None or hub.loop is not loop:
        hub = _hubs[adapter] = ClimateHub(adapter)
    return hub


def notify_changed(adapter: Any) -> None:
    """Wake any open climate SSE hub on `adapter` to push an immediate update."""
    hub = _hubs.get(adapter)
    if hub is not None:
        hub.wake()
