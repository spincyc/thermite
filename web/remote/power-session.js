/*
 * Shared DOM-free power state and domain model for both the Web Power page
 * (/power/) and the Terminal TUI Power screen.
 *
 * Works identically in browser and headless Node (typeof document === "undefined").
 * Load after power-backend.js (and optionally hold.js).
 */
(function (global) {
  "use strict";

  const HOLD_OPTIMISTIC_MS = 8000;

  function memoryStore() {
    const map = Object.create(null);
    return {
      get: (key) => (Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null),
      set: (key, value) => { map[key] = value; }
    };
  }

  function isFiniteNum(v) {
    return v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));
  }

  function formatWatts(v) {
    if (!isFiniteNum(v)) return "\u2014";
    const num = Number(v);
    return (num >= 100 ? num.toFixed(0) : num.toFixed(1)) + " W";
  }

  function formatAmps(v) {
    if (!isFiniteNum(v)) return "\u2014";
    return Number(v).toFixed(2) + " A";
  }

  function formatVolts(v) {
    if (!isFiniteNum(v)) return "\u2014";
    return Number(v).toFixed(1) + " V";
  }

  function formatKwh(v) {
    if (!isFiniteNum(v)) return "\u2014";
    return Number(v).toFixed(2) + " kWh";
  }

  function statusMeta(device, opts) {
    const cfg = opts || {};
    const connected = cfg.connected !== false;
    const banners = [];
    if (!connected) {
      banners.push({ kind: "disconnected", tone: "warn", text: "Not connected to thermite \u2014 plug readings may be outdated." });
    }
    if (!device) {
      return { text: "Unavailable", tone: "bad", glyph: "\u2715", code: "unavailable", banners };
    }
    const status = String(device.status || "").toLowerCase();
    if (status === "uncommissioned" || device.commissioned === false) {
      banners.push({ kind: "uncommissioned", tone: "warn", text: "Not commissioned \u2014 enter the Tuya local key via Tuya Local or thermite power commission." });
    } else if (device.error === "auth_error") {
      banners.push({ kind: "auth", tone: "bad", text: "Local key rejected \u2014 verify the 16-character Tuya local key." });
    } else if (status === "unavailable") {
      banners.push({ kind: "unavailable", tone: "warn", text: "Power helper unavailable \u2014 waiting for readings." });
    } else if (device.online === false || status === "offline") {
      banners.push({ kind: "offline", tone: "bad", text: "Smart plug unreachable on the LAN." });
    }

    if (device.load_warning === "below_expected_load") {
      banners.push({ kind: "load_low", tone: "bad", text: "Load below expected minimum while ON \u2014 check GFCI, breaker, or unplugged load." });
    } else if (device.load_warning === "above_expected_load") {
      banners.push({ kind: "load_high", tone: "bad", text: "Load above expected maximum while ON \u2014 check for stalled or overloaded motor." });
    }

    if (device.stale || status === "stale") {
      banners.push({ kind: "stale", tone: "warn", text: "Reading is stale \u2014 switch state may be outdated." });
    }
    if (device.write_state === "indeterminate") {
      banners.push({ kind: "indeterminate", tone: "bad", text: "Last switch command outcome unknown \u2014 verify physically or refresh before retrying." });
    } else if (device.write_state === "different") {
      banners.push({ kind: "different", tone: "warn", text: "Plug reported a different state than requested." });
    } else if (device.write_state === "acknowledged") {
      banners.push({ kind: "pending", tone: "warn", text: "Switch command sent \u2014 awaiting state confirmation." });
    }

    if (status === "uncommissioned" || device.commissioned === false) {
      return { text: "Needs key", tone: "warn", glyph: "!", code: "uncommissioned", banners };
    }
    if (device.error === "auth_error") {
      return { text: "Auth error", tone: "bad", glyph: "\u2715", code: "error", banners };
    }
    if (status === "unavailable") {
      return { text: "Unavailable", tone: "warn", glyph: "!", code: "unavailable", banners };
    }
    if (device.online === false || status === "offline") {
      return { text: "Offline", tone: "bad", glyph: "\u2715", code: "offline", banners };
    }
    if (device.load_warning) {
      return { text: "Load fault", tone: "bad", glyph: "!", code: "load_fault", banners };
    }
    if (device.write_state === "indeterminate") {
      return { text: "Outcome unknown", tone: "bad", glyph: "!", code: "indeterminate", banners };
    }
    if (cfg.pending || device.write_state === "acknowledged") {
      return { text: "Pending\u2026", tone: "warn", glyph: "\u27f3", code: "pending", banners };
    }
    if (device.stale || status === "stale") {
      return { text: "Stale", tone: "warn", glyph: "\u25cc", code: "stale", banners };
    }
    return { text: "OK", tone: "ok", glyph: "\u25cf", code: "ok", banners };
  }

  function summary(devicesList) {
    const list = Array.isArray(devicesList) ? devicesList : [];
    let onCount = 0;
    let onlineCount = 0;
    let offlineCount = 0;
    let faultCount = 0;
    let totalWatts = 0;
    let hasWatts = false;
    list.forEach((d) => {
      if (!d) return;
      if (d.switch_on === true) onCount += 1;
      if (d.online === true) onlineCount += 1;
      else if (d.commissioned !== false) offlineCount += 1;
      if (d.has_error || d.load_warning || d.write_state === "indeterminate") faultCount += 1;
      if (isFiniteNum(d.power_watts)) {
        totalWatts += Number(d.power_watts);
        hasWatts = true;
      }
    });
    return {
      deviceCount: list.length,
      onCount,
      onlineCount,
      offlineCount,
      faultCount,
      totalWatts: hasWatts ? Number(totalWatts.toFixed(1)) : null
    };
  }

  function errorMessage(error) {
    if (!error) return "Power action failed.";
    if (error.message) return String(error.message);
    return String(error);
  }

  function create(options) {
    const cfg = options || {};
    const backend = cfg.backend;
    const access = cfg.access || null;
    const store = cfg.store || memoryStore();
    const now = cfg.now || (() => Date.now());
    const later = cfg.setTimeout || ((fn, ms) => global.setTimeout(fn, ms));
    const cancel = cfg.clearTimeout || ((id) => global.clearTimeout(id));

    const listeners = [];
    const unsubs = [];
    let snap = null;
    let hist = null;
    let lastSnapSig = "";
    let lastHistSig = "";
    let connected = null;
    let loading = false;
    let errorText = null;
    let started = false;
    let pendingNotify = 0;
    let selectedId = store.get("power.device") || null;

    function snapshotSignature(obj) {
      if (!obj || typeof obj !== "object") return "";
      try {
        return JSON.stringify(obj, (key, val) => (
          key === "received_at" || key === "last_attempt_at" || key === "generated_at" ? undefined : val
        ));
      } catch (_) {
        return String(Date.now());
      }
    }

    const holdStore = global.ThermiteHold && typeof global.ThermiteHold.createHold === "function"
      ? global.ThermiteHold.createHold({
          now: now,
          setTimeout: later,
          clearTimeout: cancel,
          duration: HOLD_OPTIMISTIC_MS,
          onExpire: () => notifyChange()
        })
      : null;
    const fallbackHolds = Object.create(null);

    function setOptimistic(key, value) {
      if (holdStore) holdStore.set(key, value, HOLD_OPTIMISTIC_MS);
      else fallbackHolds[key] = { value: value, until: now() + HOLD_OPTIMISTIC_MS };
    }

    function getOptimistic(key) {
      if (holdStore) {
        const entry = holdStore.get(key);
        return entry ? entry.value : null;
      }
      const entry = fallbackHolds[key];
      if (!entry) return null;
      if (now() >= entry.until) {
        delete fallbackHolds[key];
        return null;
      }
      return entry.value;
    }

    function clearOptimistic(key) {
      if (holdStore) holdStore.clear(key);
      delete fallbackHolds[key];
    }

    function emit(event) {
      listeners.slice().forEach((fn) => {
        try { fn(event); } catch (err) { if (global.console) console.error(err); }
      });
    }

    function notifyChange() {
      if (pendingNotify) return;
      pendingNotify = later(() => {
        pendingNotify = 0;
        emit({ type: "change" });
      }, 0);
      if (pendingNotify && pendingNotify.unref) pendingNotify.unref();
    }

    function toast(title, body, tone) {
      emit({ type: "toast", title: title, body: body || "", tone: tone || "" });
    }

    function announce(message) {
      emit({ type: "announce", message: message });
    }

    function listFromSnap(obj) {
      if (!obj || typeof obj !== "object") return [];
      return Array.isArray(obj.devices) ? obj.devices : [];
    }

    function reconcileOptimistic(nextSnap) {
      listFromSnap(nextSnap).forEach((dev) => {
        if (!dev) return;
        const key = "switch:" + dev.id;
        const held = getOptimistic(key);
        if (held !== null && typeof dev.switch_on === "boolean" && dev.switch_on === Boolean(held)) {
          clearOptimistic(key);
        }
      });
    }

    function applySnapshot(next) {
      if (!next || typeof next !== "object") return;
      const prevPerms = snap && snap.permissions ? snap.permissions : null;
      const prevProviders = snap && snap.providers ? snap.providers : null;
      const hadError = Boolean(errorText);
      const prevSelected = selectedId;

      if (!snap || Array.isArray(next.devices)) {
        const merged = Object.assign({}, next);
        if (!next.permissions && prevPerms) merged.permissions = prevPerms;
        if (!next.providers && prevProviders) merged.providers = prevProviders;
        snap = merged;
      } else {
        snap = Object.assign({}, snap, next);
        if (!next.permissions && prevPerms) snap.permissions = prevPerms;
        if (!next.providers && prevProviders) snap.providers = prevProviders;
      }

      reconcileOptimistic(snap);
      const list = listFromSnap(snap);
      if (!selectedId || !list.some((d) => d.id === selectedId)) {
        selectedId = list.length ? list[0].id : null;
      }
      errorText = null;
      const nextSig = snapshotSignature(snap);
      const changed = nextSig !== lastSnapSig || hadError || selectedId !== prevSelected;
      lastSnapSig = nextSig;
      if (changed) notifyChange();
    }

    function permissions() {
      const sp = (snap && snap.permissions) || (
        access && !access.native && typeof access.has === "function" && access.current && access.current()
          ? {
              can_read: access.has("power.read"),
              can_control: access.has("power.control"),
              can_manage: access.has("power.manage")
            }
          : { can_read: true, can_control: false, can_manage: false }
      );
      const guestAccess = Boolean(access && (access.guestOnly || (access.current && access.current() && access.current().is_guest)));
      if (guestAccess) {
        return { can_read: sp.can_read !== false, can_control: false, can_manage: false };
      }
      return {
        can_read: sp.can_read !== false,
        can_control: Boolean(sp.can_control),
        can_manage: Boolean(sp.can_manage)
      };
    }

    function canRead() { return permissions().can_read; }
    function canControl() { return permissions().can_control; }
    function canManage() { return permissions().can_manage; }
    function isReadOnly() { return !canControl(); }

    function devices() { return listFromSnap(snap); }
    function device(id) { return devices().find((d) => d.id === id) || null; }

    function selectedDevice() {
      const list = devices();
      if (!list.length) return null;
      return list.find((d) => d.id === selectedId) || list[0];
    }

    function selectDevice(id) {
      const hit = device(id);
      if (!hit) return null;
      if (selectedId !== hit.id) {
        selectedId = hit.id;
        store.set("power.device", hit.id);
        emit({ type: "change" });
      }
      return hit;
    }

    function selectNext(delta) {
      const list = devices();
      if (!list.length) return null;
      const idx = list.findIndex((d) => d.id === selectedId);
      const nextIdx = idx < 0 ? 0 : (idx + delta + list.length) % list.length;
      selectedId = list[nextIdx].id;
      store.set("power.device", selectedId);
      emit({ type: "change" });
      return list[nextIdx];
    }

    function deviceCanControl(dev) {
      if (!canControl() || !dev) return false;
      if (dev.writes_enabled === false) return false;
      if (dev.commissioned === false) return false;
      if (dev.online === false) return false;
      const st = String(dev.status || "").toLowerCase();
      if (st === "offline" || st === "uncommissioned" || st === "unavailable") return false;
      return true;
    }

    function displaySwitchOn(dev) {
      if (!dev) return null;
      const held = getOptimistic("switch:" + dev.id);
      return held !== null ? Boolean(held) : dev.switch_on;
    }

    function hasPending(dev) {
      return Boolean(dev && getOptimistic("switch:" + dev.id) !== null);
    }

    function statusMetaOf(dev) {
      if (!dev) return statusMeta(null, { connected });
      return statusMeta(dev, { connected, pending: hasPending(dev) });
    }

    function tuyaProvider() {
      return (snap && snap.providers && snap.providers.tuya_local) || null;
    }

    function historyFor(deviceId) {
      if (!hist || !hist.devices) return null;
      return hist.devices[deviceId] || null;
    }

    function loadHistory(windowSpec) {
      if (!backend || typeof backend.history !== "function") return Promise.resolve(null);
      return backend.history(windowSpec || "24h").then((data) => {
        if (data && typeof data === "object") {
          const sig = JSON.stringify(data);
          hist = data;
          if (sig !== lastHistSig) {
            lastHistSig = sig;
            notifyChange();
          }
        }
        return data;
      }).catch(() => null);
    }

    function refresh() {
      if (!backend || typeof backend.overview !== "function") return Promise.resolve(null);
      loading = true;
      return backend.overview().then((data) => {
        loading = false;
        connected = true;
        applySnapshot(data);
        loadHistory("24h");
        return data;
      }).catch((err) => {
        loading = false;
        errorText = errorMessage(err);
        notifyChange();
        return null;
      });
    }

    function setSwitch(deviceId, nextOn) {
      const dev = device(deviceId);
      if (!dev || !deviceCanControl(dev)) return Promise.resolve(null);
      const desired = Boolean(nextOn);
      const holdKey = "switch:" + dev.id;
      setOptimistic(holdKey, desired);
      notifyChange();
      return backend.command(dev.id, { state: desired ? "ON" : "OFF" }).then((res) => {
        if (res && res.state && snap && Array.isArray(snap.devices)) {
          snap.devices = snap.devices.map((d) => (d.id === dev.id ? Object.assign({}, d, res.state) : d));
          reconcileOptimistic(snap);
          lastSnapSig = snapshotSignature(snap);
        }
        const label = dev.label || dev.id;
        announce(label + " turned " + (desired ? "ON" : "OFF"));
        notifyChange();
        return res;
      }).catch((err) => {
        clearOptimistic(holdKey);
        toast("Power", errorMessage(err), "bad");
        notifyChange();
        throw err;
      });
    }

    function toggleSwitch(deviceId) {
      const dev = device(deviceId);
      if (!dev) return Promise.resolve(null);
      const cur = displaySwitchOn(dev);
      return setSwitch(dev.id, cur !== true);
    }

    function refreshDevice(deviceId) {
      if (!backend || typeof backend.refresh !== "function") return refresh();
      if (!canControl()) return refresh();
      return backend.refresh(deviceId).then((res) => {
        if (res && res.state && snap && Array.isArray(snap.devices)) {
          snap.devices = snap.devices.map((d) => (d.id === deviceId ? Object.assign({}, d, res.state) : d));
          reconcileOptimistic(snap);
          lastSnapSig = snapshotSignature(snap);
          notifyChange();
        }
        toast("Power", "Refreshed " + ((device(deviceId) && device(deviceId).label) || deviceId));
        return res;
      }).catch((err) => {
        toast("Power", errorMessage(err), "bad");
        return null;
      });
    }

    function tuyaDiscover(payload) {
      if (!backend || typeof backend.tuyaDiscover !== "function") return Promise.reject(new Error("Unsupported"));
      return backend.tuyaDiscover(payload || {});
    }

    function tuyaCommission(payload) {
      if (!backend || typeof backend.tuyaCommission !== "function") return Promise.reject(new Error("Unsupported"));
      return backend.tuyaCommission(payload || {}).then((res) => {
        refresh();
        toast("Tuya Local", "Smart plug commissioned.");
        return res;
      });
    }

    function tuyaSync(payload) {
      if (!backend || typeof backend.tuyaSync !== "function") return Promise.reject(new Error("Unsupported"));
      return backend.tuyaSync(payload || {}).then((res) => {
        refresh();
        toast("Tuya Local", "Synced house smart plug specs.");
        return res;
      });
    }

    function start() {
      if (started) return refresh();
      started = true;
      if (backend && typeof backend.subscribe === "function") {
        unsubs.push(backend.subscribe((ev) => {
          if (!ev) return;
          if (ev.type === "connection") {
            const nextConn = Boolean(ev.connected);
            if (connected !== nextConn) {
              connected = nextConn;
              notifyChange();
            }
          } else if ((ev.type === "snapshot" || ev.type === "update") && ev.power) {
            connected = true;
            applySnapshot(ev.power);
          } else if (ev.type === "unavailable") {
            errorText = "Smart plug service unavailable.";
            notifyChange();
          }
        }));
      }
      if (backend && typeof backend.open === "function") backend.open();
      return refresh();
    }

    function setActive(active) {
      if (backend && typeof backend.setActive === "function") backend.setActive(active);
    }

    function stop() {
      started = false;
      if (pendingNotify) {
        cancel(pendingNotify);
        pendingNotify = 0;
      }
      if (holdStore && typeof holdStore.clearAll === "function") holdStore.clearAll();
      while (unsubs.length) {
        try { unsubs.pop()(); } catch (_) { /* ignore */ }
      }
      if (backend && typeof backend.stop === "function") backend.stop();
    }

    function subscribe(fn) {
      if (typeof fn !== "function") return () => {};
      listeners.push(fn);
      return () => {
        const idx = listeners.indexOf(fn);
        if (idx >= 0) listeners.splice(idx, 1);
      };
    }

    return {
      subscribe,
      start,
      stop,
      setActive,
      refresh,
      loadHistory,
      devices,
      device,
      selectedDevice,
      selectDevice,
      selectNext,
      permissions,
      canRead,
      canControl,
      canManage,
      isReadOnly,
      deviceCanControl,
      displaySwitchOn,
      hasPending,
      statusMeta: statusMetaOf,
      summary: () => summary(devices()),
      tuyaProvider,
      historyFor,
      setSwitch,
      toggleSwitch,
      refreshDevice,
      tuyaDiscover,
      tuyaCommission,
      tuyaSync,
      connected: () => connected,
      loading: () => loading,
      error: () => errorText
    };
  }

  const api = {
    HOLD_OPTIMISTIC_MS,
    formatWatts,
    formatAmps,
    formatVolts,
    formatKwh,
    statusMeta,
    summary,
    create
  };

  global.PowerSession = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
