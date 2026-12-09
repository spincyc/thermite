/*
 * Shared DOM-free appliances state and domain model for both the Web Appliances
 * page (/appliances/) and the Terminal TUI Appliances screen.
 *
 * Works identically in browser and headless Node (typeof document === "undefined").
 * Load after appliances-backend.js (and optionally hold.js).
 */
(function (global) {
  "use strict";

  const HOLD_OPTIMISTIC_MS = 8000;
  const DEBOUNCE_MS = 500;

  const BIOFRESH_LABELS_C = {
    ZERO_ZERO: "0\u00b0 / 0\u00b0C",
    MINUS_TWO_ZERO: "-2\u00b0 / 0\u00b0C",
    ZERO_MINUS_TWO: "0\u00b0 / -2\u00b0C",
    MINUS_TWO_MINUS_TWO: "-2\u00b0 / -2\u00b0C"
  };

  const BIOFRESH_LABELS_F = {
    ZERO_ZERO: "32\u00b0 / 32\u00b0F",
    MINUS_TWO_ZERO: "28\u00b0 / 32\u00b0F",
    ZERO_MINUS_TWO: "32\u00b0 / 28\u00b0F",
    MINUS_TWO_MINUS_TWO: "28\u00b0 / 28\u00b0F"
  };

  const MODE_LABELS = {
    OFF: "Off",
    ON: "On",
    LOW: "Low",
    MEDIUM: "Medium",
    HIGH: "High",
    MAX_ICE: "Max Ice",
    AUTO: "Auto",
    FISH_SEAFOOD: "Fish & Seafood",
    MEAT_DAIRY: "Meat & Dairy",
    FRUIT_VEGETABLES: "Fruit & Veg",
    ZERO_DEGREE: "0\u00b0",
    MINUS_TWO: "-2\u00b0"
  };

  const DEVICE_TYPE_LABELS = {
    COMBI: "Combi",
    FRIDGE: "Fridge",
    FREEZER: "Freezer",
    WINE: "Wine",
    WINE_CABINET: "Wine Cabinet",
    SIDE_BY_SIDE: "Side-by-Side"
  };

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

  function formatTemp(value, scale, decimals) {
    if (!isFiniteNum(value)) return "\u2014";
    const num = Number(value);
    let text;
    if (decimals === 0) text = String(Math.round(num));
    else if (typeof decimals === "number" && decimals > 0) text = num.toFixed(decimals);
    else text = Math.abs(num - Math.round(num)) < 0.05 ? String(Math.round(num)) : num.toFixed(1);
    return text + "\u00b0" + (scale || "");
  }

  function modeLabel(value, scale) {
    if (value === null || value === undefined || value === "") return "\u2014";
    const raw = String(value).trim();
    const upper = raw.toUpperCase();
    const useF = String(scale || "").replace("\u00b0", "").trim().toUpperCase().startsWith("F");
    const bioMap = useF ? BIOFRESH_LABELS_F : BIOFRESH_LABELS_C;
    if (Object.prototype.hasOwnProperty.call(bioMap, upper)) return bioMap[upper];
    if (Object.prototype.hasOwnProperty.call(MODE_LABELS, upper)) return MODE_LABELS[upper];
    return raw.replace(/_/g, " ").toLowerCase().replace(/\b[a-z]/g, (ch) => ch.toUpperCase());
  }

  function deviceTypeLabel(type) {
    if (!type) return "";
    const upper = String(type).trim().toUpperCase();
    if (Object.prototype.hasOwnProperty.call(DEVICE_TYPE_LABELS, upper)) return DEVICE_TYPE_LABELS[upper];
    return String(type).replace(/_/g, " ");
  }

  function zoneLabel(z) {
    if (!z) return "";
    return String(z.label || z.name || ("Zone " + (z.zone_id !== undefined ? z.zone_id : 0)));
  }

  function zoneKey(applianceId, zoneId) {
    return String(applianceId || "") + ":" + String(zoneId !== undefined && zoneId !== null ? zoneId : "0");
  }

  function readApplianceToggle(appliance, prop) {
    if (!appliance) return null;
    if (appliance.toggles && typeof appliance.toggles === "object" && appliance.toggles[prop] !== undefined && appliance.toggles[prop] !== null) {
      return Boolean(appliance.toggles[prop]);
    }
    if (appliance.modes && typeof appliance.modes === "object" && appliance.modes[prop] !== undefined && appliance.modes[prop] !== null) {
      return Boolean(appliance.modes[prop]);
    }
    return null;
  }

  function readPresentationLight(appliance) {
    if (!appliance) return null;
    if (Array.isArray(appliance.lights) && appliance.lights.length > 0 && appliance.lights[0] && typeof appliance.lights[0] === "object") {
      const l0 = appliance.lights[0];
      const rawVal = l0.target !== undefined ? l0.target : l0.value;
      if (isFiniteNum(rawVal)) {
        const maxVal = isFiniteNum(l0.max) ? Math.max(1, Math.round(Number(l0.max))) : 4;
        return { value: Math.max(0, Math.min(maxVal, Math.round(Number(rawVal)))), max: maxVal };
      }
    }
    if (appliance.modes && typeof appliance.modes === "object" && appliance.modes.presentationlight !== null && appliance.modes.presentationlight !== undefined) {
      const raw = appliance.modes.presentationlight;
      if (typeof raw === "object") {
        const rawVal = raw.target !== undefined ? raw.target : raw.value;
        if (isFiniteNum(rawVal)) {
          const maxVal = isFiniteNum(raw.max) ? Math.max(1, Math.round(Number(raw.max))) : 4;
          return { value: Math.max(0, Math.min(maxVal, Math.round(Number(rawVal)))), max: maxVal };
        }
      } else if (isFiniteNum(raw)) {
        const maxVal = isFiniteNum(appliance.modes.presentationlight_max)
          ? Math.max(1, Math.round(Number(appliance.modes.presentationlight_max)))
          : 4;
        return { value: Math.max(0, Math.min(maxVal, Math.round(Number(raw)))), max: maxVal };
      }
    }
    return null;
  }

  function hasCapability(appliance, capName) {
    if (!appliance) return false;
    const wanted = String(capName || "").toLowerCase();
    if (Array.isArray(appliance.capabilities) && appliance.capabilities.length > 0) {
      return appliance.capabilities.some((c) => String(c || "").toLowerCase() === wanted);
    }
    return true;
  }

  function zoneThermalDirection(zone, appliance) {
    if (!zone) return "steady";
    if (appliance) {
      if (appliance.online === false) return "steady";
      const st = String(appliance.status || "").toLowerCase();
      if (st === "offline" || st === "uncommissioned" || st === "unavailable" || st === "initializing") {
        return "steady";
      }
    }
    if (zone.supercool === true || zone.superfrost === true) return "down";
    if (!isFiniteNum(zone.temp) || !isFiniteNum(zone.target)) return "steady";
    const temp = Number(zone.temp);
    const target = Number(zone.target);
    if (temp > target + 0.4) return "down";
    if (temp < target - 0.4) return "up";
    return "steady";
  }

  function applianceStatusMeta(appliance, opts) {
    const cfg = opts || {};
    const connected = cfg.connected !== false;
    const banners = [];
    if (!connected) {
      banners.push({ kind: "disconnected", tone: "warn", text: "Not connected to thermite \u2014 appliance readings may be outdated." });
    }
    if (!appliance) {
      return { text: "Unavailable", tone: "bad", glyph: "\u2715", code: "unavailable", banners };
    }

    const status = String(appliance.status || "").toLowerCase();
    const alarms = Array.isArray(appliance.alarms) ? appliance.alarms : [];
    const zoneAlarms = (Array.isArray(appliance.zones) ? appliance.zones : [])
      .filter((z) => z && (z.alarm || z.temp_alarm))
      .map((z) => ({ zone: zoneLabel(z), alarm: z.alarm || z.temp_alarm }));

    if (status === "initializing") {
      return { text: "Connecting\u2026", tone: "muted", glyph: "\u27f3", code: "initializing", banners };
    }
    if (status === "uncommissioned") {
      banners.push({ kind: "uncommissioned", tone: "warn", text: "Not commissioned \u2014 open Liebherr Cloud or run Discover & Sync." });
    } else if (status === "unavailable") {
      const hErr = String(appliance.helper_error || "");
      const msg = (hErr === "auth_circuit_open" || hErr === "authorization_failed" || hErr === "authorization_unavailable")
        ? "Liebherr Cloud authentication failed \u2014 update the HomeAPI key in Liebherr Cloud."
        : (hErr === "transport_unavailable" || hErr === "rate_limited")
          ? "Liebherr Cloud temporarily unreachable \u2014 retrying automatically."
          : "Appliances service unavailable \u2014 waiting for readings.";
      banners.push({ kind: "unavailable", tone: "warn", text: msg });
    } else if (appliance.online === false || status === "offline") {
      banners.push({ kind: "offline", tone: "bad", text: "Appliance offline \u2014 check SmartDevice Wi-Fi connection." });
    }

    if (appliance.has_error || status === "error") {
      banners.push({ kind: "error", tone: "bad", text: "Appliance reports a fault \u2014 inspect unit display." });
    }
    alarms.forEach((al) => {
      const text = typeof al === "string" ? al : (al && (al.message || al.label || al.code)) || "Active alarm";
      banners.push({ kind: "alarm", tone: "bad", text: "Alarm: " + text });
    });
    zoneAlarms.forEach((entry) => {
      const text = typeof entry.alarm === "string" ? entry.alarm : (entry.alarm && (entry.alarm.message || entry.alarm.label)) || "Alarm";
      banners.push({ kind: "zone_alarm", tone: "bad", text: entry.zone + ": " + text });
    });

    if (appliance.stale || status === "stale") {
      banners.push({ kind: "stale", tone: "warn", text: "Reading is stale \u2014 status may be outdated." });
    }
    if (appliance.write_state === "indeterminate") {
      banners.push({ kind: "indeterminate", tone: "bad", text: "Last command outcome unknown \u2014 verify on the appliance before retrying." });
    } else if (appliance.write_state === "pending" || appliance.write_state === "acknowledged") {
      banners.push({ kind: "pending", tone: "warn", text: "Command sent \u2014 awaiting appliance confirmation." });
    }

    if (status === "uncommissioned") {
      return { text: "Not commissioned", tone: "warn", glyph: "!", code: "uncommissioned", banners };
    }
    if (status === "unavailable") {
      return { text: "Unavailable", tone: "warn", glyph: "!", code: "unavailable", banners };
    }
    if (appliance.online === false || status === "offline") {
      return { text: "Offline", tone: "bad", glyph: "\u2715", code: "offline", banners };
    }
    if (appliance.has_error || status === "error" || alarms.length > 0 || zoneAlarms.length > 0) {
      return { text: "Fault", tone: "bad", glyph: "\u2715", code: "error", banners };
    }
    if (appliance.write_state === "indeterminate") {
      return { text: "Outcome unknown", tone: "bad", glyph: "!", code: "indeterminate", banners };
    }
    if (appliance.write_state === "pending" || appliance.write_state === "acknowledged" || cfg.pending) {
      return { text: "Pending\u2026", tone: "warn", glyph: "\u27f3", code: "pending", banners };
    }
    if (appliance.stale || status === "stale") {
      return { text: "Stale", tone: "warn", glyph: "\u25cc", code: "stale", banners };
    }
    return { text: "OK", tone: "ok", glyph: "\u25cf", code: "ok", banners };
  }

  function zoneStatusMeta(zone, appliance) {
    if (!zone) return { text: "\u2014", tone: "muted", code: "unknown" };
    const zAlarm = zone.alarm || zone.temp_alarm;
    if (zAlarm) {
      const txt = typeof zAlarm === "string" ? zAlarm : (zAlarm.label || zAlarm.message || "Alarm");
      return { text: txt, tone: "bad", code: "alarm" };
    }
    if (appliance) {
      const st = String(appliance.status || "").toLowerCase();
      if (st === "uncommissioned") return { text: "Not commissioned", tone: "warn", code: "uncommissioned" };
      if (st === "initializing") return { text: "Connecting\u2026", tone: "muted", code: "initializing" };
      if (appliance.online === false || st === "offline") return { text: "Offline", tone: "bad", code: "offline" };
      if (appliance.has_error || st === "error") return { text: "Fault", tone: "bad", code: "error" };
      if (appliance.stale || st === "stale") return { text: "Stale", tone: "warn", code: "stale" };
    }
    const tags = [];
    if (zone.supercool === true) tags.push("SuperCool");
    if (zone.superfrost === true) tags.push("SuperFrost");
    if (zone.icemaker === "MAX_ICE") tags.push("Max Ice");
    if (tags.length) {
      return { text: tags.join(" \u00b7 "), tone: "cool", code: "boost" };
    }
    return { text: "Normal", tone: "ok", code: "normal" };
  }

  function applianceCapabilities(appliance) {
    if (!appliance) return [];
    const items = [];
    const zones = Array.isArray(appliance.zones) ? appliance.zones : [];

    const addZoneBool = (cap, prop, baseLabel) => {
      if (!hasCapability(appliance, cap)) return;
      const matching = zones.filter((z) => z && z[prop] !== null && z[prop] !== undefined);
      matching.forEach((z) => {
        const zName = zoneLabel(z);
        const label = matching.length > 1 && zName ? baseLabel + " (" + zName + ")" : baseLabel;
        items.push({
          kind: "toggle",
          scope: "zone",
          action: cap,
          prop: prop,
          zone_id: z.zone_id,
          label: label,
          value: Boolean(z[prop])
        });
      });
    };

    const optionsFor = (z, cap) => {
      if (!z) return [];
      if (cap === "icemaker") {
        if (Array.isArray(z.icemaker_modes) && z.icemaker_modes.length) return z.icemaker_modes.slice();
        if (z.icemaker !== null && z.icemaker !== undefined) {
          return z.has_max_ice === false ? ["OFF", "ON"] : ["OFF", "ON", "MAX_ICE"];
        }
        return [];
      }
      if (cap === "hydrobreeze") {
        if (Array.isArray(z.hydrobreeze_modes) && z.hydrobreeze_modes.length) return z.hydrobreeze_modes.slice();
        if (z.hydrobreeze !== null && z.hydrobreeze !== undefined) return ["OFF", "LOW", "MEDIUM", "HIGH"];
        return [];
      }
      if (cap === "biofreshplus") {
        const list = Array.isArray(z.biofreshplus_modes) && z.biofreshplus_modes.length
          ? z.biofreshplus_modes
          : (Array.isArray(z.supported_modes) && z.supported_modes.length ? z.supported_modes : []);
        return list.slice();
      }
      return [];
    };

    const addZoneSelect = (cap, prop, baseLabel) => {
      if (!hasCapability(appliance, cap)) return;
      const matching = zones.filter((z) => optionsFor(z, cap).length > 0);
      matching.forEach((z) => {
        const opts = optionsFor(z, cap);
        const zName = zoneLabel(z);
        const label = matching.length > 1 && zName ? baseLabel + " (" + zName + ")" : baseLabel;
        items.push({
          kind: "select",
          scope: "zone",
          action: cap,
          prop: prop,
          zone_id: z.zone_id,
          label: label,
          value: z[prop] != null ? String(z[prop]) : String(opts[0]),
          options: opts
        });
      });
    };

    addZoneBool("supercool", "supercool", "SuperCool");
    addZoneBool("superfrost", "superfrost", "SuperFrost");

    const partyVal = readApplianceToggle(appliance, "partymode");
    if (hasCapability(appliance, "partymode") && partyVal !== null) {
      items.push({
        kind: "toggle",
        scope: "appliance",
        action: "partymode",
        prop: "partymode",
        zone_id: null,
        label: "PartyMode",
        value: partyVal
      });
    }
    const nightVal = readApplianceToggle(appliance, "nightmode");
    if (hasCapability(appliance, "nightmode") && nightVal !== null) {
      items.push({
        kind: "toggle",
        scope: "appliance",
        action: "nightmode",
        prop: "nightmode",
        zone_id: null,
        label: "NightMode",
        value: nightVal
      });
    }

    addZoneSelect("icemaker", "icemaker", "IceMaker");
    addZoneSelect("hydrobreeze", "hydrobreeze", "HydroBreeze");
    addZoneSelect("biofreshplus", "biofreshplus", "BioFresh-Plus");
    addZoneBool("autodoor", "autodoor", "AutoDoor");

    const light = readPresentationLight(appliance);
    if (hasCapability(appliance, "presentationlight") && light !== null) {
      items.push({
        kind: "level",
        scope: "appliance",
        action: "presentationlight",
        prop: "presentationlight",
        zone_id: null,
        label: "Light",
        value: light.value,
        min: 0,
        max: light.max
      });
    }

    return items;
  }

  function summary(appliancesList) {
    const list = Array.isArray(appliancesList) ? appliancesList : [];
    let zoneCount = 0;
    let onlineCount = 0;
    let offlineCount = 0;
    let faultCount = 0;
    let staleCount = 0;
    let boostCount = 0;
    let alarmCount = 0;
    list.forEach((a) => {
      if (!a) return;
      const zones = Array.isArray(a.zones) ? a.zones : [];
      zoneCount += zones.length;
      const st = String(a.status || "").toLowerCase();
      if (a.online === false || st === "offline") offlineCount += 1;
      else if (st !== "uncommissioned" && st !== "unavailable") onlineCount += 1;
      const alarms = Array.isArray(a.alarms) ? a.alarms.length : 0;
      const zAlarms = zones.filter((z) => z && (z.alarm || z.temp_alarm)).length;
      alarmCount += alarms + zAlarms;
      if (a.has_error || st === "error" || alarms > 0 || zAlarms > 0) faultCount += 1;
      if (a.stale || st === "stale") staleCount += 1;
      zones.forEach((z) => {
        if (z && (z.supercool === true || z.superfrost === true)) boostCount += 1;
      });
    });
    return {
      applianceCount: list.length,
      zoneCount,
      onlineCount,
      offlineCount,
      faultCount,
      staleCount,
      boostCount,
      alarmCount
    };
  }

  function errorMessage(error) {
    if (!error) return "Appliance action failed.";
    if (error.message) return String(error.message);
    return String(error);
  }

  // ---- Session Factory ------------------------------------------------------

  function create(options) {
    const cfg = options || {};
    const backend = cfg.backend;
    const access = cfg.access || null;
    const store = cfg.store || memoryStore();
    const now = cfg.now || (() => Date.now());
    const later = cfg.setTimeout || ((fn, ms) => global.setTimeout(fn, ms));
    const cancel = cfg.clearTimeout || ((id) => global.clearTimeout(id));
    const debounceMs = cfg.debounceMs !== undefined ? Math.max(0, Number(cfg.debounceMs) || 0) : DEBOUNCE_MS;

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
    let selectedZoneKey = store.get("appliances.zone") || null;

    function snapshotSignature(obj) {
      if (!obj || typeof obj !== "object") return "";
      try {
        return JSON.stringify(obj, (key, val) => (
          key === "received_at" || key === "updated_at" || key === "gateway_updated_at" || key === "last_poll_at" ? undefined : val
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
      if (Array.isArray(obj.devices)) return obj.devices;
      if (Array.isArray(obj.appliances)) return obj.appliances;
      return [];
    }

    function reconcileOptimistic(nextSnap) {
      const list = listFromSnap(nextSnap);
      if (!list.length) return;
      list.forEach((app) => {
        if (!app) return;
        ["partymode", "nightmode"].forEach((prop) => {
          const k = prop + ":" + app.id;
          const held = getOptimistic(k);
          const live = readApplianceToggle(app, prop);
          if (held !== null && live !== null && Boolean(live) === Boolean(held)) clearOptimistic(k);
        });
        const lKey = "presentationlight:" + app.id;
        const heldL = getOptimistic(lKey);
        const liveL = readPresentationLight(app);
        if (heldL !== null && liveL !== null && Number(liveL.value) === Number(heldL)) clearOptimistic(lKey);

        (app.zones || []).forEach((z) => {
          const zk = zoneKey(app.id, z.zone_id);
          const ht = getOptimistic("target:" + zk);
          if (ht !== null && Number(z.target) === Number(ht)) clearOptimistic("target:" + zk);
          ["supercool", "superfrost", "autodoor"].forEach((prop) => {
            const k = prop + ":" + zk;
            const held = getOptimistic(k);
            if (held !== null && Boolean(z[prop]) === Boolean(held)) clearOptimistic(k);
          });
          ["icemaker", "hydrobreeze", "biofreshplus"].forEach((prop) => {
            const k = prop + ":" + zk;
            const held = getOptimistic(k);
            if (held !== null && String(z[prop] || "").toUpperCase() === String(held).toUpperCase()) clearOptimistic(k);
          });
        });
      });
    }

    function applySnapshot(next) {
      if (!next || typeof next !== "object") return;
      const prevPerms = snap && snap.permissions ? snap.permissions : null;
      const prevProviders = snap && snap.providers ? snap.providers : null;
      const hadError = Boolean(errorText);
      const prevSelected = selectedZoneKey;

      if (!snap || Array.isArray(next.devices) || Array.isArray(next.appliances)) {
        const merged = Object.assign({}, next);
        if (!next.permissions && prevPerms) merged.permissions = prevPerms;
        if (!next.providers && prevProviders) merged.providers = prevProviders;
        snap = merged;
      } else {
        snap = Object.assign({}, snap, next);
        if (!next.permissions && prevPerms) snap.permissions = prevPerms;
        if (!next.providers && prevProviders) snap.providers = prevProviders;
        const patchOne = next.device || next.appliance;
        if (patchOne) {
          if (Array.isArray(snap.devices)) {
            snap.devices = snap.devices.map((a) => (a.id === patchOne.id ? Object.assign({}, a, patchOne) : a));
          }
          if (Array.isArray(snap.appliances)) {
            snap.appliances = snap.appliances.map((a) => (a.id === patchOne.id ? Object.assign({}, a, patchOne) : a));
          }
        }
      }

      reconcileOptimistic(snap);
      const entries = flatZones();
      if (!selectedZoneKey || !entries.some((e) => e.key === selectedZoneKey)) {
        selectedZoneKey = entries.length ? entries[0].key : null;
      }
      errorText = null;
      const nextSig = snapshotSignature(snap);
      const changed = nextSig !== lastSnapSig || hadError || selectedZoneKey !== prevSelected;
      lastSnapSig = nextSig;
      if (changed) notifyChange();
    }

    function permissions() {
      const sp = (snap && snap.permissions) || (
        access && !access.native && typeof access.has === "function" && access.current && access.current()
          ? {
              can_read: access.has("appliance.read") || access.has("appliances.read"),
              can_control: access.has("appliance.control") || access.has("appliances.control"),
              can_manage: access.has("appliance.manage") || access.has("appliances.manage")
            }
          : { can_read: true, can_control: false, can_manage: false }
      );
      const guestAccess = Boolean(access && (access.guestOnly || (access.current && access.current() && access.current().is_guest)));
      if (guestAccess) {
        return {
          can_read: sp.can_read !== false,
          can_control: false,
          can_manage: false
        };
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

    function appliances() {
      return listFromSnap(snap);
    }

    function appliance(id) {
      return appliances().find((a) => a.id === id) || null;
    }

    function findZone(app, zoneId) {
      if (!app || !Array.isArray(app.zones)) return null;
      return app.zones.find((z) => String(z.zone_id) === String(zoneId)) || null;
    }

    function flatZones() {
      const list = [];
      appliances().forEach((app) => {
        (app.zones || []).forEach((z) => {
          list.push({ key: zoneKey(app.id, z.zone_id), appliance: app, zone: z });
        });
      });
      return list;
    }

    function selectedEntry() {
      const list = flatZones();
      if (!list.length) return null;
      return list.find((e) => e.key === selectedZoneKey) || list[0];
    }

    function selectZoneKey(key) {
      const list = flatZones();
      const hit = list.find((e) => e.key === key);
      if (!hit) return null;
      if (selectedZoneKey !== hit.key) {
        selectedZoneKey = hit.key;
        store.set("appliances.zone", hit.key);
        emit({ type: "change" });
      }
      return hit;
    }

    function selectNextZone(delta) {
      const list = flatZones();
      if (!list.length) return null;
      const idx = list.findIndex((e) => e.key === selectedZoneKey);
      const nextIdx = idx < 0 ? 0 : (idx + delta + list.length) % list.length;
      selectedZoneKey = list[nextIdx].key;
      store.set("appliances.zone", selectedZoneKey);
      emit({ type: "change" });
      return list[nextIdx];
    }

    function applianceCanControl(app) {
      if (!canControl() || !app) return false;
      if (app.writes_enabled === false) return false;
      if (app.online === false) return false;
      const st = String(app.status || "").toLowerCase();
      if (st === "offline" || st === "uncommissioned" || st === "unavailable") return false;
      return true;
    }

    function zoneDisplayTarget(app, z) {
      if (!app || !z) return null;
      const held = getOptimistic("target:" + zoneKey(app.id, z.zone_id));
      return held !== null ? held : z.target;
    }

    function zoneDisplayBool(app, z, prop) {
      if (!app || !z) return null;
      const held = getOptimistic(prop + ":" + zoneKey(app.id, z.zone_id));
      return held !== null ? Boolean(held) : z[prop];
    }

    function zoneDisplayEnum(app, z, prop) {
      if (!app || !z) return null;
      const held = getOptimistic(prop + ":" + zoneKey(app.id, z.zone_id));
      return held !== null ? String(held) : z[prop];
    }

    function applianceDisplayMode(app, prop) {
      if (!app) return null;
      const held = getOptimistic(prop + ":" + app.id);
      if (held !== null) return held;
      if (prop === "partymode" || prop === "nightmode") return readApplianceToggle(app, prop);
      if (prop === "presentationlight") {
        const l = readPresentationLight(app);
        return l !== null ? l.value : null;
      }
      return app.modes ? app.modes[prop] : null;
    }

    function hasPendingForAppliance(app) {
      if (!app) return false;
      if (getOptimistic("partymode:" + app.id) !== null) return true;
      if (getOptimistic("nightmode:" + app.id) !== null) return true;
      if (getOptimistic("presentationlight:" + app.id) !== null) return true;
      return (app.zones || []).some((z) => {
        const zk = zoneKey(app.id, z.zone_id);
        return getOptimistic("target:" + zk) !== null
          || getOptimistic("supercool:" + zk) !== null
          || getOptimistic("superfrost:" + zk) !== null
          || getOptimistic("icemaker:" + zk) !== null
          || getOptimistic("hydrobreeze:" + zk) !== null
          || getOptimistic("biofreshplus:" + zk) !== null
          || getOptimistic("autodoor:" + zk) !== null;
      });
    }

    function effectiveZone(app, z) {
      if (!app || !z) return z;
      return Object.assign({}, z, {
        target: zoneDisplayTarget(app, z),
        supercool: z.supercool !== null && z.supercool !== undefined ? zoneDisplayBool(app, z, "supercool") : z.supercool,
        superfrost: z.superfrost !== null && z.superfrost !== undefined ? zoneDisplayBool(app, z, "superfrost") : z.superfrost,
        autodoor: z.autodoor !== null && z.autodoor !== undefined ? zoneDisplayBool(app, z, "autodoor") : z.autodoor,
        icemaker: z.icemaker !== null && z.icemaker !== undefined ? zoneDisplayEnum(app, z, "icemaker") : z.icemaker,
        hydrobreeze: z.hydrobreeze !== null && z.hydrobreeze !== undefined ? zoneDisplayEnum(app, z, "hydrobreeze") : z.hydrobreeze,
        biofreshplus: z.biofreshplus !== null && z.biofreshplus !== undefined ? zoneDisplayEnum(app, z, "biofreshplus") : z.biofreshplus
      });
    }

    function effectiveAppliance(app) {
      if (!app) return null;
      const modes = Object.assign({}, app.modes || {});
      const toggles = Object.assign({}, app.toggles || {});
      const lights = Array.isArray(app.lights) ? app.lights.map((item) => Object.assign({}, item)) : [];
      const pm = applianceDisplayMode(app, "partymode");
      if (pm !== null && pm !== undefined) {
        modes.partymode = Boolean(pm);
        toggles.partymode = Boolean(pm);
      }
      const nm = applianceDisplayMode(app, "nightmode");
      if (nm !== null && nm !== undefined) {
        modes.nightmode = Boolean(nm);
        toggles.nightmode = Boolean(nm);
      }
      const pl = applianceDisplayMode(app, "presentationlight");
      if (pl !== null && pl !== undefined) {
        modes.presentationlight = Number(pl);
        if (lights[0]) lights[0].target = Number(pl);
      }
      return Object.assign({}, app, {
        modes: modes,
        toggles: toggles,
        lights: lights,
        zones: (app.zones || []).map((z) => effectiveZone(app, z))
      });
    }

    function applianceStatusMetaOf(app) {
      if (!app) return applianceStatusMeta(null, { connected });
      return applianceStatusMeta(app, { connected, pending: hasPendingForAppliance(app) });
    }

    function zoneStatusMetaOf(app, z) {
      return zoneStatusMeta(effectiveZone(app, z), app);
    }

    function zoneThermalDirectionOf(app, z) {
      return zoneThermalDirection(effectiveZone(app, z), app);
    }

    function applianceCapabilitiesOf(app) {
      return applianceCapabilities(effectiveAppliance(app));
    }

    function applianceHistory(id) {
      if (!hist) return null;
      const fromDevs = hist.devices && hist.devices[id];
      if (fromDevs) return fromDevs.zones ? fromDevs : { zones: fromDevs };
      const fromApps = hist.appliances && hist.appliances[id];
      if (fromApps) return fromApps.zones ? fromApps : { zones: fromApps };
      return null;
    }

    // ---- Commands & Mutations -----------------------------------------------

    function requireControl(label) {
      if (canControl()) return true;
      toast(label || "Read-only", "Sign in on HTTPS to adjust appliances.", "muted");
      return false;
    }

    function requireManage(label) {
      if (canManage()) return true;
      toast(label || "Restricted", "Administrator access is required.", "muted");
      return false;
    }

    function requireApplianceWritable(app) {
      if (!app) return false;
      if (!requireControl(app.label)) return false;
      if (app.writes_enabled === false) {
        toast(app.label, "Appliance is read-only.", "muted");
        return false;
      }
      if (app.online === false || String(app.status || "").toLowerCase() === "offline") {
        toast(app.label, "Appliance is offline.", "muted");
        return false;
      }
      return true;
    }

    function setTarget(applianceId, zoneId, nextVal) {
      const app = appliance(applianceId);
      const z = findZone(app, zoneId);
      if (!app || !z) return Promise.resolve(null);
      if (!requireApplianceWritable(app)) return Promise.resolve(null);
      let target = Number(nextVal);
      if (!Number.isFinite(target)) return Promise.resolve(null);
      if (isFiniteNum(z.min) && target < Number(z.min)) target = Number(z.min);
      if (isFiniteNum(z.max) && target > Number(z.max)) target = Number(z.max);
      target = Math.round(target);

      const optKey = "target:" + zoneKey(app.id, z.zone_id);
      setOptimistic(optKey, target);
      emit({ type: "change" });
      const scale = z.unit || app.scale || units();
      const payload = { control: "temperature", zone_id: Number(z.zone_id), target: target, unit: scale };
      const runner = typeof backend.commandDebounced === "function"
        ? backend.commandDebounced(app.id, payload, debounceMs)
        : backend.command(app.id, payload);
      return Promise.resolve(runner).then((res) => {
        announce(app.label + " " + zoneLabel(z) + " target set to " + formatTemp(target, scale, 0));
        return res;
      }).catch((err) => {
        clearOptimistic(optKey);
        emit({ type: "change" });
        toast(app.label, errorMessage(err), "bad");
        return null;
      });
    }

    function stepTarget(applianceId, zoneId, delta) {
      const app = appliance(applianceId);
      const z = findZone(app, zoneId);
      if (!app || !z) return Promise.resolve(null);
      const current = zoneDisplayTarget(app, z);
      if (!isFiniteNum(current)) return Promise.resolve(null);
      return setTarget(applianceId, zoneId, Number(current) + Number(delta));
    }

    function setZoneToggle(applianceId, zoneId, action, nextVal) {
      const app = appliance(applianceId);
      const z = findZone(app, zoneId);
      if (!app || !z) return Promise.resolve(null);
      if (!requireApplianceWritable(app)) return Promise.resolve(null);
      const act = String(action || "").toLowerCase();
      const val = nextVal !== undefined ? Boolean(nextVal) : !Boolean(zoneDisplayBool(app, z, act));
      const optKey = act + ":" + zoneKey(app.id, z.zone_id);
      setOptimistic(optKey, val);
      emit({ type: "change" });
      const payload = act === "autodoor"
        ? { control: "autodoor", zone_id: Number(z.zone_id), action: val ? "open" : "close" }
        : { control: act, zone_id: Number(z.zone_id), value: val };
      return Promise.resolve(backend.command(app.id, payload)).then((res) => {
        announce(app.label + " " + act + (val ? " enabled" : " disabled"));
        return res;
      }).catch((err) => {
        clearOptimistic(optKey);
        emit({ type: "change" });
        toast(app.label, errorMessage(err), "bad");
        return null;
      });
    }

    function setZoneMode(applianceId, zoneId, action, mode) {
      const app = appliance(applianceId);
      const z = findZone(app, zoneId);
      if (!app || !z) return Promise.resolve(null);
      if (!requireApplianceWritable(app)) return Promise.resolve(null);
      const act = String(action || "").toLowerCase();
      const nextMode = act === "biofreshplus" ? String(mode || "").trim() : String(mode || "").trim().toUpperCase();
      if (!nextMode) return Promise.resolve(null);
      const optKey = act + ":" + zoneKey(app.id, z.zone_id);
      setOptimistic(optKey, nextMode);
      emit({ type: "change" });
      return Promise.resolve(backend.command(app.id, { control: act, zone_id: Number(z.zone_id), mode: nextMode })).then((res) => {
        announce(app.label + " " + act + " set to " + modeLabel(nextMode, app.scale || units()));
        return res;
      }).catch((err) => {
        clearOptimistic(optKey);
        emit({ type: "change" });
        toast(app.label, errorMessage(err), "bad");
        return null;
      });
    }

    function setApplianceToggle(applianceId, action, nextVal) {
      const app = appliance(applianceId);
      if (!app) return Promise.resolve(null);
      if (!requireApplianceWritable(app)) return Promise.resolve(null);
      const act = String(action || "").toLowerCase();
      const val = nextVal !== undefined ? Boolean(nextVal) : !Boolean(applianceDisplayMode(app, act));
      const optKey = act + ":" + app.id;
      setOptimistic(optKey, val);
      emit({ type: "change" });
      return Promise.resolve(backend.command(app.id, { control: act, value: val })).then((res) => {
        announce(app.label + " " + act + (val ? " enabled" : " disabled"));
        return res;
      }).catch((err) => {
        clearOptimistic(optKey);
        emit({ type: "change" });
        toast(app.label, errorMessage(err), "bad");
        return null;
      });
    }

    function setPresentationLight(applianceId, level) {
      const app = appliance(applianceId);
      if (!app) return Promise.resolve(null);
      if (!requireApplianceWritable(app)) return Promise.resolve(null);
      const lightInfo = readPresentationLight(app);
      const maxVal = lightInfo ? lightInfo.max : 4;
      const clamped = Math.max(0, Math.min(maxVal, Math.round(Number(level))));
      if (!Number.isFinite(clamped)) return Promise.resolve(null);
      const optKey = "presentationlight:" + app.id;
      setOptimistic(optKey, clamped);
      emit({ type: "change" });
      const payload = { control: "presentationlight", target: clamped };
      const runner = typeof backend.commandDebounced === "function"
        ? backend.commandDebounced(app.id, payload, debounceMs)
        : backend.command(app.id, payload);
      return Promise.resolve(runner).then((res) => {
        announce(app.label + " light set to " + clamped + " of " + maxVal);
        return res;
      }).catch((err) => {
        clearOptimistic(optKey);
        emit({ type: "change" });
        toast(app.label, errorMessage(err), "bad");
        return null;
      });
    }

    function stepPresentationLight(applianceId, delta) {
      const app = appliance(applianceId);
      if (!app) return Promise.resolve(null);
      const current = Number(applianceDisplayMode(app, "presentationlight") || 0);
      return setPresentationLight(applianceId, current + Number(delta));
    }

    function refreshAppliance(applianceId) {
      const app = appliance(applianceId);
      if (!app || !backend || typeof backend.refresh !== "function") return refresh();
      return Promise.resolve(backend.refresh(app.id)).then((res) => {
        toast(app.label, "Refreshed", "");
        return res;
      }).catch((err) => {
        toast(app.label, errorMessage(err), "bad");
        return null;
      });
    }

    // ---- Liebherr Cloud Provider Admin APIs ---------------------------------

    function liebherrProvider() {
      return (snap && snap.providers && snap.providers.liebherr_cloud) || null;
    }

    function needsLiebherrAuth() {
      const p = liebherrProvider();
      return Boolean(p && p.needs_auth);
    }

    function needsLiebherrSync() {
      const p = liebherrProvider();
      return Boolean(p && p.needs_sync);
    }

    function liebherrAuth() {
      if (!canManage() || !backend || typeof backend.liebherrAuth !== "function") {
        return Promise.resolve(liebherrProvider());
      }
      return Promise.resolve(backend.liebherrAuth()).then((info) => {
        if (snap && info) {
          snap = Object.assign({}, snap, { providers: Object.assign({}, snap.providers || {}, { liebherr_cloud: info }) });
          lastSnapSig = snapshotSignature(snap);
          notifyChange();
        }
        return info;
      });
    }

    function liebherrSaveAuth(payload) {
      if (!requireManage("Liebherr Cloud")) return Promise.resolve(null);
      if (!backend || typeof backend.liebherrSaveAuth !== "function") return Promise.resolve(null);
      return Promise.resolve(backend.liebherrSaveAuth(payload)).then((info) => {
        if (snap && info) {
          snap = Object.assign({}, snap, { providers: Object.assign({}, snap.providers || {}, { liebherr_cloud: info }) });
          lastSnapSig = snapshotSignature(snap);
          notifyChange();
        }
        toast("Liebherr Cloud", info && info.verified ? "API key saved and verified." : "API key saved.", "ok");
        announce("Saved Liebherr Cloud API key.");
        refresh().catch(() => {});
        return info;
      }).catch((err) => {
        toast("Liebherr Cloud", errorMessage(err), "bad");
        throw err;
      });
    }

    function liebherrDiscover(payload) {
      if (!requireManage("Liebherr Discover")) return Promise.resolve(null);
      if (!backend || typeof backend.liebherrDiscover !== "function") return Promise.resolve(null);
      return Promise.resolve(backend.liebherrDiscover(payload || {})).catch((err) => {
        toast("Liebherr Discover", errorMessage(err), "bad");
        throw err;
      });
    }

    function liebherrSync(opts) {
      if (!requireManage("Liebherr Sync")) return Promise.resolve(null);
      if (!backend || typeof backend.liebherrSync !== "function") return Promise.resolve(null);
      const raw = opts && typeof opts === "object" ? opts : {};
      const req = {};
      if (raw.dry_run !== undefined) req.dry_run = Boolean(raw.dry_run);
      if (raw.read_only !== undefined) req.read_only = Boolean(raw.read_only);
      if (raw.device_map && typeof raw.device_map === "object") req.device_map = raw.device_map;
      return Promise.resolve(backend.liebherrSync(req)).then((res) => {
        const changed = (res && Array.isArray(res.changed)) ? res.changed : [];
        if (!req.dry_run) {
          toast("Liebherr Sync", changed.length ? "Commissioned " + changed.join(", ") + "." : "All appliances already up to date.", "ok");
          announce(changed.length ? "Synced Liebherr appliances." : "Liebherr appliances already up to date.");
          refresh().catch(() => {});
        }
        return res;
      }).catch((err) => {
        toast("Liebherr Sync", errorMessage(err), "bad");
        throw err;
      });
    }

    // ---- Lifecycle ----------------------------------------------------------

    function units() {
      return (snap && snap.units) || "F";
    }

    function loadHistory(windowSpec) {
      if (!backend || typeof backend.history !== "function") return Promise.resolve(null);
      return Promise.resolve(backend.history(windowSpec || "24h")).then((data) => {
        hist = data;
        const nextSig = snapshotSignature(data);
        if (nextSig !== lastHistSig) {
          lastHistSig = nextSig;
          notifyChange();
        }
        return data;
      }).catch(() => null);
    }

    function refresh() {
      if (!backend || typeof backend.overview !== "function") return Promise.resolve(null);
      const cold = snap === null;
      loading = true;
      if (cold) notifyChange();
      return Promise.resolve(backend.overview()).then((data) => {
        const wasConnected = connected;
        loading = false;
        connected = true;
        applySnapshot(data);
        if (wasConnected !== true) notifyChange();
        return data;
      }).catch((err) => {
        loading = false;
        errorText = errorMessage(err);
        connected = false;
        notifyChange();
        return null;
      });
    }

    function start() {
      if (started) return refresh();
      started = true;
      if (backend && typeof backend.subscribe === "function") {
        unsubs.push(backend.subscribe((event) => {
          if (!event) return;
          if (event.type === "connection") {
            const nextConn = Boolean(event.connected);
            if (connected !== nextConn) {
              connected = nextConn;
              notifyChange();
            }
          } else if (event.type === "snapshot" || event.type === "update") {
            const wasConnected = connected;
            connected = true;
            applySnapshot(event.appliances);
            if (wasConnected !== true) notifyChange();
          } else if (event.type === "unavailable") {
            connected = false;
            errorText = "Appliances service unavailable.";
            notifyChange();
          }
        }));
      }
      if (access && typeof access.subscribe === "function") {
        unsubs.push(access.subscribe(() => notifyChange()));
      }
      if (backend && typeof backend.open === "function") backend.open();
      return Promise.all([refresh(), loadHistory("24h")]).then(([ov]) => ov);
    }

    function setActive(on) {
      if (backend && typeof backend.setActive === "function") backend.setActive(on);
    }

    function stop() {
      started = false;
      if (pendingNotify) {
        cancel(pendingNotify);
        pendingNotify = 0;
      }
      if (holdStore) holdStore.stop();
      while (unsubs.length) {
        const fn = unsubs.pop();
        try { fn(); } catch (_) { /* ignore */ }
      }
      if (backend && typeof backend.stop === "function") backend.stop();
    }

    return {
      start,
      stop,
      refresh,
      loadHistory,
      setActive,
      subscribe(fn) {
        if (typeof fn !== "function") return () => {};
        listeners.push(fn);
        return () => {
          const i = listeners.indexOf(fn);
          if (i >= 0) listeners.splice(i, 1);
        };
      },
      snapshot: () => snap,
      history: () => hist,
      connected: () => connected,
      loading: () => loading,
      error: () => errorText,
      units,
      permissions,
      canRead,
      canControl,
      canManage,
      isReadOnly,
      applianceCanControl,
      appliances,
      appliance,
      flatZones,
      selectedZoneKey: () => selectedZoneKey,
      selectedEntry,
      selectZoneKey,
      selectNextZone,
      zoneDisplayTarget,
      zoneDisplayBool,
      zoneDisplayEnum,
      applianceDisplayMode,
      applianceStatusMeta: applianceStatusMetaOf,
      zoneStatusMeta: zoneStatusMetaOf,
      zoneThermalDirection: zoneThermalDirectionOf,
      applianceCapabilities: applianceCapabilitiesOf,
      applianceHistory,
      summary: () => summary(appliances()),
      setTarget,
      stepTarget,
      setZoneToggle,
      setZoneMode,
      setApplianceToggle,
      setPresentationLight,
      stepPresentationLight,
      refreshAppliance,
      liebherrProvider,
      needsLiebherrAuth,
      needsLiebherrSync,
      liebherrAuth,
      liebherrSaveAuth,
      liebherrDiscover,
      liebherrSync
    };
  }

  const api = {
    DEBOUNCE_MS,
    HOLD_OPTIMISTIC_MS,
    create,
    memoryStore,
    formatTemp,
    modeLabel,
    deviceTypeLabel,
    zoneLabel,
    zoneKey,
    zoneThermalDirection,
    applianceStatusMeta,
    zoneStatusMeta,
    applianceCapabilities,
    summary
  };

  global.AppliancesSession = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
