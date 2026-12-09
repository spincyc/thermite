/*
 * Shared DOM-free climate state and domain model for both the Web Climate page
 * (/climate/) and the Terminal TUI Climate screen.
 *
 * Works identically in browser and headless Node (typeof document === "undefined").
 * Load after climate-backend.js (and optionally hold.js).
 */
(function (global) {
  "use strict";

  const VIEWS = ["zones", "schedule", "plant", "history"];
  const HOLD_OPTIMISTIC_MS = 8000;
  const DEBOUNCE_MS = 600;
  const HARDWOOD_FLOOR_MAX_F = 80;
  const SLAB_SWING_MAX_F = 3;

  const EMITTER_LABELS = {
    heavy_slab: "Heavy Slab",
    light_radiant: "Light Radiant",
    baseboard: "Baseboard",
    forced_air: "Forced Air",
    fan_coil: "Fan Coil",
    radiator: "Radiator"
  };

  const FLOORING_LABELS = {
    hardwood: "Hardwood",
    tile: "Tile",
    stone: "Stone",
    carpet: "Carpet",
    concrete: "Concrete",
    vinyl: "Vinyl"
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

  function formatClock(iso) {
    if (!iso) return "";
    const text = String(iso);
    if (/^\d{2}:\d{2}$/.test(text)) return text;
    const d = new Date(text);
    if (!Number.isFinite(d.getTime())) return "";
    try {
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      return hh + ":" + mm;
    } catch (_) {
      return d.toISOString().slice(11, 16);
    }
  }

  function formatDateTimeShort(iso) {
    if (!iso) return "";
    const d = new Date(String(iso));
    if (!Number.isFinite(d.getTime())) return String(iso);
    const days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return days[d.getDay()] + " " + months[d.getMonth()] + " " + d.getDate() + " " + hh + ":" + mm;
  }

  function formatCountdown(iso, nowMs) {
    if (!iso) return "";
    const target = new Date(String(iso)).getTime();
    if (!Number.isFinite(target)) return "";
    const now = nowMs !== undefined ? Number(nowMs) : Date.now();
    const diffSec = Math.round((target - now) / 1000);
    if (diffSec <= 30) return diffSec < -60 ? "" : "now";
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return "in " + mins + "m";
    const hours = Math.floor(mins / 60);
    const remMins = mins % 60;
    if (hours < 48) return "in " + hours + "h" + (remMins ? " " + remMins + "m" : "");
    const days = Math.floor(hours / 24);
    const remHours = hours % 24;
    return "in " + days + "d" + (remHours ? " " + remHours + "h" : "");
  }

  function emitterLabel(emitter) {
    if (!emitter) return "";
    return EMITTER_LABELS[emitter] || String(emitter).replace(/_/g, " ");
  }

  function flooringLabel(flooring) {
    if (!flooring || flooring === "none") return "";
    return FLOORING_LABELS[flooring] || String(flooring).replace(/_/g, " ");
  }

  function sparklinePoints(series, width, height, pad) {
    const w = Math.max(4, Number(width) || 120);
    const h = Math.max(4, Number(height) || 28);
    const p = pad !== undefined ? Number(pad) : 2;
    const raw = Array.isArray(series) ? series : [];
    const values = [];
    for (let i = 0; i < raw.length; i += 1) {
      const item = raw[i];
      const val = Array.isArray(item) ? Number(item[1]) : Number(item);
      if (Number.isFinite(val)) values.push(val);
    }
    if (!values.length) {
      return { points: "", coords: [], min: null, max: null, last: null };
    }
    let min = values[0];
    let max = values[0];
    for (let i = 1; i < values.length; i += 1) {
      if (values[i] < min) min = values[i];
      if (values[i] > max) max = values[i];
    }
    const span = Math.max(1, max - min);
    const usableW = Math.max(1, w - p * 2);
    const usableH = Math.max(1, h - p * 2);
    const coords = values.map((v, idx) => {
      const x = values.length === 1 ? w / 2 : p + (idx / (values.length - 1)) * usableW;
      const y = p + (1 - (v - min) / span) * usableH;
      return [Number(x.toFixed(1)), Number(y.toFixed(1))];
    });
    const lastCoord = coords[coords.length - 1];
    return {
      points: coords.map((pt) => pt[0] + "," + pt[1]).join(" "),
      coords: coords,
      min: min,
      max: max,
      last: { x: lastCoord[0], y: lastCoord[1], value: values[values.length - 1] }
    };
  }

  function resetCurveSupplyAt(curve, outdoorTemp) {
    if (!curve || !isFiniteNum(outdoorTemp)) return null;
    const dIn = Number(curve.design_indoor ?? 70);
    const dOut = Number(curve.design_outdoor ?? 5);
    const dSup = Number(curve.design_supply ?? 165);
    const bMin = Number(curve.boil_min ?? 110);
    const bMax = Number(curve.boil_max ?? 180);
    const denom = Math.max(1, dIn - dOut);
    const ratio = (dIn - Number(outdoorTemp)) / denom;
    const raw = bMin + Math.max(0, ratio) * (dSup - bMin);
    return Number(Math.max(bMin, Math.min(bMax, raw)).toFixed(1));
  }

  function resetCurvePoints(curve, outdoorTemp, width, height, pad) {
    const w = Math.max(40, Number(width) || 320);
    const h = Math.max(40, Number(height) || 150);
    const p = pad !== undefined ? Number(pad) : 26;
    const dIn = Number(curve && curve.design_indoor != null ? curve.design_indoor : 70);
    const dOut = Number(curve && curve.design_outdoor != null ? curve.design_outdoor : 5);
    const bMin = Number(curve && curve.boil_min != null ? curve.boil_min : 110);
    const bMax = Number(curve && curve.boil_max != null ? curve.boil_max : 180);
    const minOut = Math.min(-10, dOut - 10);
    const maxOut = Math.max(75, dIn + 5);
    const minSup = Math.max(70, bMin - 20);
    const maxSup = bMax + 15;
    const usableW = Math.max(1, w - p * 2);
    const usableH = Math.max(1, h - p * 2);
    const mapX = (o) => Number((p + ((o - minOut) / Math.max(1, maxOut - minOut)) * usableW).toFixed(1));
    const mapY = (s) => Number((p + (1 - (s - minSup) / Math.max(1, maxSup - minSup)) * usableH).toFixed(1));

    const samples = [];
    for (let o = minOut; o <= maxOut; o += 5) {
      const sup = resetCurveSupplyAt(curve || {}, o);
      samples.push([mapX(o), mapY(sup)]);
    }
    const opOut = isFiniteNum(outdoorTemp) ? Number(outdoorTemp) : 32;
    const opSup = resetCurveSupplyAt(curve || {}, opOut);
    return {
      linePoints: samples.map((pt) => pt[0] + "," + pt[1]).join(" "),
      coords: samples,
      operating: { x: mapX(opOut), y: mapY(opSup), outdoor: opOut, target: opSup },
      minLineY: mapY(bMin),
      maxLineY: mapY(bMax),
      bounds: { minOut, maxOut, minSup, maxSup, pad: p, width: w, height: h },
      mapX: mapX,
      mapY: mapY
    };
  }

  function hasActiveHold(zone) {
    return Boolean(zone && zone.hold && zone.hold.kind && zone.hold.kind !== "none");
  }

  function zoneThermalDirection(zone) {
    if (!zone) return "steady";
    if (zone.online === false) return "steady";
    const statusLow = String(zone.status || "").toLowerCase();
    if (statusLow === "offline" || statusLow === "uncommissioned" || statusLow === "unavailable" || statusLow === "initializing") {
      return "steady";
    }
    if (zone.heating === true) return "up";
    if (zone.cooling === true) return "down";
    const modeLow = String(zone.mode || "").trim().toLowerCase();
    if (modeLow === "off" || !isFiniteNum(zone.air_temp)) return "steady";
    const air = Number(zone.air_temp);
    const canHeat = modeLow === "" || modeLow === "heat" || modeLow === "auto"
      || modeLow === "emergency" || modeLow === "emheat" || modeLow === "emergency_heat"
      || modeLow === "manual" || modeLow === "hold";
    if (canHeat && isFiniteNum(zone.heat_setpoint) && air < Number(zone.heat_setpoint) - 0.1) {
      return "up";
    }
    const canCool = modeLow === "cool" || modeLow === "auto";
    if (canCool && isFiniteNum(zone.cool_setpoint) && air > Number(zone.cool_setpoint) + 0.1) {
      return "down";
    }
    return "steady";
  }

  function zoneStatusMeta(zone, building, opts) {
    const cfg = opts || {};
    const connected = cfg.connected !== false;
    const banners = [];
    if (!connected) {
      banners.push({ kind: "disconnected", tone: "warn", text: "Not connected to thermite \u2014 climate readings may be outdated." });
    }
    if (!zone) {
      return { text: "Unavailable", tone: "bad", glyph: "\u2715", code: "unavailable", banners };
    }
    const scale = zone.scale || "F";
    const presetLabel = (building && building.active_preset_label) || "";
    const dhwPriority = Boolean(building && building.plant && building.plant.dhw_priority);
    const wwsd = Boolean(building && building.plant && building.plant.wwsd);

    if (zone.status === "initializing") {
      return { text: "Connecting\u2026", tone: "muted", glyph: "\u27f3", code: "initializing", banners };
    }
    if (zone.status === "uncommissioned") {
      banners.push({ kind: "uncommissioned", tone: "warn", text: "Not commissioned \u2014 run thermite climate sync on the host." });
    } else if (zone.status === "unavailable") {
      const hErr = String(zone.helper_error || "");
      const msg = (hErr === "auth_circuit_open" || hErr === "authorization_failed" || hErr === "authorization_unavailable")
        ? "Tekmar cloud sign-in failed \u2014 refresh credentials with thermite climate tekmar-auth."
        : (hErr === "transport_unavailable" || hErr === "rate_limited")
          ? "Tekmar cloud temporarily unreachable \u2014 retrying automatically."
          : "Climate service unavailable \u2014 waiting for readings.";
      banners.push({ kind: "unavailable", tone: "warn", text: msg });
    } else if (zone.online === false || zone.status === "offline") {
      const offlineMsg = zone.helper_error === "zone_not_reported"
        ? "Thermostat not reporting on Tekmar bus \u2014 check thermostat power or bus wiring."
        : "Thermostat offline \u2014 no response from controller.";
      banners.push({ kind: "offline", tone: "bad", text: offlineMsg });
    }
    if (zone.has_error || zone.status === "error") {
      banners.push({ kind: "error", tone: "bad", text: "Thermostat reports a fault \u2014 check floor sensor or display." });
    }
    if (zone.stale || zone.status === "stale") {
      banners.push({ kind: "stale", tone: "warn", text: "Reading is stale \u2014 status may be outdated." });
    }
    if (zone.write_state === "indeterminate") {
      banners.push({ kind: "indeterminate", tone: "bad", text: "Last change outcome unknown \u2014 verify on the thermostat before retrying." });
    } else if (zone.write_state === "pending" || zone.write_state === "acknowledged") {
      banners.push({ kind: "pending", tone: "warn", text: "Change sent \u2014 awaiting thermostat confirmation." });
    } else if (zone.write_state === "different") {
      banners.push({ kind: "different", tone: "warn", text: "Thermostat reported a different setpoint than requested." });
    }
    if (zone.limit_active === "floor_max") {
      const cap = zone.hard_floor_max != null ? zone.hard_floor_max : zone.floor_setpoint;
      banners.push({
        kind: "floor_max",
        tone: "warn",
        text: "Floor protection active \u2014 holding slab below " + formatTemp(cap, scale, 0) + " max."
      });
    }
    if (dhwPriority && zone.demand) {
      banners.push({ kind: "dhw_priority", tone: "warn", text: "Space heating paused while domestic hot water has boiler priority." });
    }

    if (zone.status === "uncommissioned") {
      return { text: "Not commissioned", tone: "warn", glyph: "!", code: "uncommissioned", banners };
    }
    if (zone.status === "unavailable") {
      return { text: "Unavailable", tone: "warn", glyph: "!", code: "unavailable", banners };
    }
    if (zone.online === false || zone.status === "offline") {
      return { text: "Offline", tone: "bad", glyph: "\u2715", code: "offline", banners };
    }
    if (zone.has_error || zone.status === "error") {
      return { text: "Fault", tone: "bad", glyph: "\u2715", code: "error", banners };
    }
    if (zone.write_state === "indeterminate") {
      return { text: "Outcome unknown", tone: "bad", glyph: "!", code: "indeterminate", banners };
    }
    if (zone.write_state === "pending" || zone.write_state === "acknowledged" || cfg.pending) {
      return { text: "Pending confirmation\u2026", tone: "warn", glyph: "\u27f3", code: "pending", banners };
    }
    if (zone.stale || zone.status === "stale") {
      const src = zone.provider && /bus|403|local/i.test(zone.provider) ? "bus" : "cloud";
      return { text: "Stale \u00b7 " + src, tone: "warn", glyph: "\u25cc", code: "stale", banners };
    }
    if (zone.participation === "locked") {
      return { text: "Locked", tone: "muted", glyph: "\u26bf", code: "locked", banners };
    }
    if (dhwPriority && zone.demand) {
      return { text: "Paused \u00b7 DHW Priority", tone: "warn", glyph: "!", code: "dhw_priority", banners };
    }
    if (zone.limit_active === "floor_max") {
      const cap = zone.hard_floor_max != null ? zone.hard_floor_max : (zone.floor_setpoint != null ? zone.floor_setpoint : 80);
      return { text: "Floor Max " + formatTemp(cap, scale, 0), tone: "warn", glyph: "!", code: "floor_max", banners };
    }
    const modeLow = String(zone.mode || "").toLowerCase();
    if (zone.limit_active === "wwsd" || (wwsd && modeLow === "heat")) {
      return { text: "Warm Weather Shutdown", tone: "muted", glyph: "\u25cf", code: "wwsd", banners };
    }
    if (hasActiveHold(zone)) {
      if (zone.hold.kind === "permanent") {
        return { text: "Hold \u00b7 Permanent", tone: "warn", glyph: "!", code: "hold", banners };
      }
      const clock = zone.hold.until ? formatClock(zone.hold.until) : "";
      const text = clock ? "Hold until " + clock : ((zone.hold.kind === "until_next" || zone.hold.kind === "until_next_change") ? "Hold until next" : "Hold");
      return { text: text, tone: "warn", glyph: "!", code: "hold", banners };
    }
    if (modeLow === "off") {
      return { text: "Off", tone: "muted", glyph: "\u25cf", code: "off", banners };
    }
    if (zone.heating) {
      return {
        text: "Heating" + (presetLabel ? " \u00b7 " + presetLabel : ""),
        tone: "heat",
        glyph: "\u2191",
        code: "heating",
        banners
      };
    }
    if (zone.cooling) {
      return {
        text: "Cooling" + (presetLabel ? " \u00b7 " + presetLabel : ""),
        tone: "cool",
        glyph: "\u2193",
        code: "cooling",
        banners
      };
    }
    if (zone.heat_setpoint != null && zone.heat_setpoint <= 58 && modeLow === "heat") {
      return {
        text: (presetLabel || "Freeze Guard") + " \u00b7 " + formatTemp(zone.heat_setpoint, scale, 0),
        tone: "cool",
        glyph: "\u2744",
        code: "freeze_guard",
        banners
      };
    }
    return {
      text: "Idle" + (presetLabel ? " \u00b7 " + presetLabel : ""),
      tone: "ok",
      glyph: "\u25cf",
      code: "idle",
      banners
    };
  }

  function zoneWhy(zone, building, opts) {
    return zoneStatusMeta(zone, building, opts).text;
  }

  function slabSetbackWarnings(preset, zones, allPresets) {
    const warnings = [];
    if (!preset || !preset.targets || !Array.isArray(zones)) return warnings;
    const byId = Object.create(null);
    zones.forEach((z) => { byId[z.id] = z; });

    // Compute daily comfort reference for each zone when allPresets are provided.
    const comfortRef = Object.create(null);
    if (Array.isArray(allPresets)) {
      allPresets.forEach((p) => {
        if (!p || !p.targets || p.slug === preset.slug) return;
        if (/away|vacant/i.test(p.slug || "")) return;
        Object.keys(p.targets).forEach((zId) => {
          const entry = p.targets[zId];
          if (entry && entry.include !== false && isFiniteNum(entry.heat)) {
            const val = Number(entry.heat);
            if (comfortRef[zId] === undefined || val > comfortRef[zId]) comfortRef[zId] = val;
          }
        });
      });
    }

    Object.keys(preset.targets).forEach((zId) => {
      const target = preset.targets[zId];
      const zone = byId[zId];
      if (!zone || !target || target.include === false) return;
      const scale = zone.scale || "F";
      const maxSwing = scale === "C" ? 1.7 : SLAB_SWING_MAX_F;
      const hwLimit = scale === "C" ? 26.7 : HARDWOOD_FLOOR_MAX_F;

      if (zone.emitter === "heavy_slab" && isFiniteNum(target.heat)) {
        const baseline = comfortRef[zId] !== undefined
          ? comfortRef[zId]
          : (zone.preset_target && isFiniteNum(zone.preset_target.heat)
            ? Number(zone.preset_target.heat)
            : (isFiniteNum(zone.heat_setpoint) ? Number(zone.heat_setpoint) : null));
        if (baseline !== null) {
          const delta = Math.abs(Number(target.heat) - baseline);
          if (delta > maxSwing + 0.01) {
            warnings.push({
              kind: "slab_swing",
              severity: "warn",
              zone: zone.id,
              label: zone.label,
              delta: Number(delta.toFixed(1)),
              limit: maxSwing,
              message: zone.label + ": " + delta.toFixed(1) + "\u00b0" + scale + " swing on heavy slab exceeds " + maxSwing + "\u00b0" + scale + " daily hydronic guideline (slow thermal recovery)."
            });
          }
        }
      }

      if (zone.flooring === "hardwood" && isFiniteNum(target.floor)) {
        const floorVal = Number(target.floor);
        if (floorVal > hwLimit + 0.01) {
          warnings.push({
            kind: "hardwood_floor_max",
            severity: "bad",
            zone: zone.id,
            label: zone.label,
            floor: floorVal,
            limit: hwLimit,
            message: zone.label + ": " + formatTemp(floorVal, scale) + " floor target exceeds " + formatTemp(hwLimit, scale, 0) + " hardwood safety limit."
          });
        }
      }

      if (isFiniteNum(target.heat)) {
        const hVal = Number(target.heat);
        if (zone.hard_min != null && hVal < zone.hard_min) {
          warnings.push({
            kind: "clamp",
            severity: "warn",
            zone: zone.id,
            label: zone.label,
            message: zone.label + ": " + formatTemp(hVal, scale) + " is below hard minimum (" + formatTemp(zone.hard_min, scale, 0) + ") and will be clamped."
          });
        } else if (zone.hard_max != null && hVal > zone.hard_max) {
          warnings.push({
            kind: "clamp",
            severity: "warn",
            zone: zone.id,
            label: zone.label,
            message: zone.label + ": " + formatTemp(hVal, scale) + " exceeds hard maximum (" + formatTemp(zone.hard_max, scale, 0) + ") and will be clamped."
          });
        }
      }
    });

    return warnings;
  }

  function presetPreviewDiff(preset, zones, buildingId) {
    if (!preset || !Array.isArray(zones)) return { preset: preset ? preset.slug : "", results: [] };
    const results = [];
    zones.forEach((zone) => {
      if (buildingId && buildingId !== "all" && zone.building !== buildingId) return;
      if ((!buildingId || buildingId === "all") && preset.scope && preset.scope !== "estate" && zone.building !== preset.scope) return;
      const entry = preset.targets && preset.targets[zone.id];
      if (!entry || entry.include === false) return;
      const from = { heat: zone.heat_setpoint, cool: zone.cool_setpoint, floor: zone.floor_setpoint, mode: zone.mode };
      if (zone.participation === "locked") {
        results.push({ zone: zone.id, label: zone.label, building: zone.building, status: "skipped_locked", from, to: from, reason: "Zone is locked" });
        return;
      }
      if (zone.participation === "independent") {
        results.push({ zone: zone.id, label: zone.label, building: zone.building, status: "skipped_independent", from, to: from, reason: "Independent zone" });
        return;
      }
      let heat = isFiniteNum(entry.heat) ? Number(entry.heat) : zone.heat_setpoint;
      let floor = isFiniteNum(entry.floor) ? Number(entry.floor) : zone.floor_setpoint;
      const cool = isFiniteNum(entry.cool) ? Number(entry.cool) : zone.cool_setpoint;
      const mode = entry.mode || zone.mode;
      let clamped = false;
      const reasons = [];
      if (zone.hard_min != null && heat != null && heat < zone.hard_min) { heat = zone.hard_min; clamped = true; reasons.push("Clamped to min"); }
      if (zone.hard_max != null && heat != null && heat > zone.hard_max) { heat = zone.hard_max; clamped = true; reasons.push("Clamped to max"); }
      if (zone.hard_floor_max != null && floor != null && floor > zone.hard_floor_max) { floor = zone.hard_floor_max; clamped = true; reasons.push("Floor clamped"); }
      const to = { heat, cool, floor, mode };
      const unchanged = from.heat === to.heat && from.floor === to.floor && from.mode === to.mode && !zone.hold;
      const status = clamped ? "clamped" : unchanged ? "unchanged" : "applied";
      const item = { zone: zone.id, label: zone.label, building: zone.building, status, from, to };
      if (reasons.length) item.reason = reasons.join("; ");
      results.push(item);
    });
    return { preset: preset.slug, results };
  }

  function buildingSummary(building, zones) {
    if (!building) return null;
    const bZones = Array.isArray(zones) ? zones.filter((z) => z.building === building.id) : [];
    const heatingCount = bZones.filter((z) => z.heating).length;
    const coolingCount = bZones.filter((z) => z.cooling).length;
    const faultCount = bZones.filter((z) => z.has_error || z.online === false || z.status === "error" || z.status === "offline").length
      + ((building.plant && Array.isArray(building.plant.errors)) ? building.plant.errors.length : 0);
    const staleCount = bZones.filter((z) => z.stale || z.status === "stale").length + (building.stale ? 1 : 0);
    const driftedCount = building.drifted_count != null ? building.drifted_count : bZones.filter((z) => z.drifted).length;
    const boilers = (building.plant && Array.isArray(building.plant.boilers)) ? building.plant.boilers : [];
    const boilerOutputPct = boilers.length ? Math.max.apply(null, boilers.map((b) => Number(b.output_pct) || 0)) : null;
    const leadBoiler = boilers[0] || null;
    const dhwPriority = Boolean(building.plant && building.plant.dhw_priority);
    const wwsd = Boolean(building.plant && building.plant.wwsd);
    const statusTone = faultCount > 0 || !building.online ? "bad"
      : staleCount > 0 || dhwPriority || driftedCount > 0 ? "warn"
      : heatingCount > 0 ? "heat"
      : "ok";
    const presetText = (building.active_preset_label || building.active_preset || "Custom") + (driftedCount > 0 ? "*" : "");
    return {
      id: building.id,
      label: building.label,
      outdoorTemp: building.outdoor_temp,
      activePreset: building.active_preset,
      activePresetLabel: building.active_preset_label || building.active_preset || "",
      presetBadge: presetText,
      driftedCount: driftedCount,
      heatingCount: heatingCount,
      coolingCount: coolingCount,
      totalZones: bZones.length,
      faultCount: faultCount,
      staleCount: staleCount,
      boilerOutputPct: boilerOutputPct,
      boilerSupply: leadBoiler && isFiniteNum(leadBoiler.supply) ? Number(leadBoiler.supply) : null,
      boilerTarget: leadBoiler && isFiniteNum(leadBoiler.target) ? Number(leadBoiler.target) : null,
      dhwPriority: dhwPriority,
      wwsd: wwsd,
      online: building.online !== false,
      statusTone: statusTone
    };
  }

  function estateSummary(buildings, zones) {
    const list = Array.isArray(buildings) ? buildings : [];
    const allZones = Array.isArray(zones) ? zones : [];
    const summaries = list.map((b) => buildingSummary(b, allZones)).filter(Boolean);
    const outdoor = summaries.find((s) => isFiniteNum(s.outdoorTemp));
    const boilerOutputs = summaries.map((s) => s.boilerOutputPct).filter((v) => v !== null);
    return {
      buildingCount: summaries.length,
      outdoorTemp: outdoor ? outdoor.outdoorTemp : null,
      boilerOutputPct: boilerOutputs.length ? Math.max.apply(null, boilerOutputs) : null,
      heatingCount: allZones.filter((z) => z.heating).length,
      coolingCount: allZones.filter((z) => z.cooling).length,
      totalZones: allZones.length,
      faultCount: summaries.reduce((sum, s) => sum + s.faultCount, 0),
      staleCount: summaries.reduce((sum, s) => sum + s.staleCount, 0),
      driftedCount: summaries.reduce((sum, s) => sum + s.driftedCount, 0)
    };
  }

  function errorMessage(error) {
    if (!error) return "Climate action failed.";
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

    function snapshotSignature(obj) {
      if (!obj || typeof obj !== "object") return "";
      try {
        return JSON.stringify(obj, (key, val) => (
          key === "received_at" || key === "updated_at" || key === "gateway_updated_at" ? undefined : val
        ));
      } catch (_) {
        return String(Date.now());
      }
    }

    let filterBuilding = store.get("climate.building") || "all";
    let currentView = VIEWS.includes(store.get("climate.view")) ? store.get("climate.view") : "zones";
    let selectedZoneId = store.get("climate.zone") || null;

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

    function reconcileOptimistic(nextSnap) {
      if (!nextSnap || !Array.isArray(nextSnap.zones)) return;
      nextSnap.zones.forEach((z) => {
        const h = getOptimistic("heat:" + z.id);
        if (h !== null && Number(z.heat_setpoint) === Number(h)) clearOptimistic("heat:" + z.id);
        const c = getOptimistic("cool:" + z.id);
        if (c !== null && Number(z.cool_setpoint) === Number(c)) clearOptimistic("cool:" + z.id);
        const f = getOptimistic("floor:" + z.id);
        if (f !== null && Number(z.floor_setpoint) === Number(f)) clearOptimistic("floor:" + z.id);
        const m = getOptimistic("mode:" + z.id);
        if (m !== null && String(z.mode || "").toLowerCase() === String(m).toLowerCase()) clearOptimistic("mode:" + z.id);
        const fm = getOptimistic("fan:" + z.id);
        if (fm !== null && String(z.fan_mode || "").toLowerCase() === String(fm).toLowerCase()) clearOptimistic("fan:" + z.id);
      });
    }

    function applySnapshot(next) {
      if (!next || typeof next !== "object") return;
      const prevPerms = snap && snap.permissions ? snap.permissions : null;
      const prevProviders = snap && snap.providers ? snap.providers : null;
      const hadError = Boolean(errorText);
      const prevFilter = filterBuilding;
      const prevSelected = selectedZoneId;
      if (!snap || Array.isArray(next.buildings) && Array.isArray(next.zones)) {
        const merged = Object.assign({}, next);
        if (!next.permissions && prevPerms) merged.permissions = prevPerms;
        if (!next.providers && prevProviders) merged.providers = prevProviders;
        snap = merged;
      } else {
        // Support partial SSE update frames cleanly while keeping per-user permissions & provider status intact.
        snap = Object.assign({}, snap, next);
        if (!next.permissions && prevPerms) snap.permissions = prevPerms;
        if (!next.providers && prevProviders) snap.providers = prevProviders;
        if (next.zone && Array.isArray(snap.zones)) {
          snap.zones = snap.zones.map((z) => (z.id === next.zone.id ? Object.assign({}, z, next.zone) : z));
        }
        if (next.building && Array.isArray(snap.buildings)) {
          snap.buildings = snap.buildings.map((b) => (b.id === next.building.id ? Object.assign({}, b, next.building) : b));
        }
      }
      reconcileOptimistic(snap);
      const allZones = snap.zones || [];
      if (filterBuilding !== "all" && !(snap.buildings || []).some((b) => b.id === filterBuilding)) {
        filterBuilding = "all";
      }
      const visible = filteredZones();
      if (!selectedZoneId || !visible.some((z) => z.id === selectedZoneId)) {
        selectedZoneId = visible.length ? visible[0].id : (allZones.length ? allZones[0].id : null);
      }
      errorText = null;
      const nextSig = snapshotSignature(snap);
      const changed = nextSig !== lastSnapSig || hadError || filterBuilding !== prevFilter || selectedZoneId !== prevSelected;
      lastSnapSig = nextSig;
      if (changed) notifyChange();
    }

    function permissions() {
      const sp = (snap && snap.permissions) || (
        access && !access.native && typeof access.has === "function" && access.current && access.current()
          ? {
              can_read: access.has("climate.read"),
              can_control: access.has("climate.control"),
              can_manage: access.has("climate.manage")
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

    function buildings() {
      return snap && Array.isArray(snap.buildings) ? snap.buildings : [];
    }

    function building(id) {
      return buildings().find((b) => b.id === id) || null;
    }

    function zones(buildingId) {
      const list = snap && Array.isArray(snap.zones) ? snap.zones : [];
      if (!buildingId || buildingId === "all") return list;
      return list.filter((z) => z.building === buildingId);
    }

    function filteredZones() {
      return zones(filterBuilding);
    }

    function zone(id) {
      return zones().find((z) => z.id === id) || null;
    }

    function selectedZone() {
      const z = zone(selectedZoneId);
      if (z) return z;
      const list = filteredZones();
      return list.length ? list[0] : null;
    }

    function setBuilding(id) {
      const next = id && id !== "all" && building(id) ? id : "all";
      if (next === filterBuilding) return;
      filterBuilding = next;
      store.set("climate.building", next);
      const list = filteredZones();
      if (list.length && !list.some((z) => z.id === selectedZoneId)) {
        selectedZoneId = list[0].id;
        store.set("climate.zone", selectedZoneId);
      }
      emit({ type: "change" });
    }

    function setView(next) {
      if (!VIEWS.includes(next) || next === currentView) return;
      currentView = next;
      store.set("climate.view", next);
      emit({ type: "change" });
    }

    function selectZone(id) {
      const target = zone(id);
      if (!target) return;
      selectedZoneId = target.id;
      store.set("climate.zone", target.id);
      emit({ type: "change" });
    }

    function selectNextZone(delta) {
      const list = filteredZones();
      if (!list.length) return null;
      const idx = list.findIndex((z) => z.id === selectedZoneId);
      const nextIdx = idx < 0 ? 0 : (idx + delta + list.length) % list.length;
      selectedZoneId = list[nextIdx].id;
      store.set("climate.zone", selectedZoneId);
      emit({ type: "change" });
      return list[nextIdx];
    }

    function presets(buildingId) {
      const list = snap && Array.isArray(snap.presets) ? snap.presets : [];
      if (!buildingId || buildingId === "all") return list;
      return list.filter((p) => !p.scope || p.scope === "estate" || p.scope === buildingId);
    }

    function preset(slug) {
      return presets().find((p) => p.slug === slug) || null;
    }

    function schedule(buildingId) {
      const map = snap && snap.schedules ? snap.schedules : {};
      const key = buildingId && buildingId !== "all" ? buildingId : (buildings()[0] ? buildings()[0].id : null);
      return key && map[key] ? map[key] : null;
    }

    function events(buildingId) {
      const list = snap && Array.isArray(snap.events) ? snap.events : [];
      if (!buildingId || buildingId === "all") return list;
      return list.filter((e) => e.building === buildingId);
    }

    function zoneDisplayTarget(z) {
      if (!z) return null;
      const modeLow = String(zoneDisplayMode(z) || "").toLowerCase();
      if (modeLow === "cool") {
        const heldCool = getOptimistic("cool:" + z.id);
        if (heldCool !== null) return heldCool;
        if (z.cool_setpoint != null) return z.cool_setpoint;
      }
      const held = getOptimistic("heat:" + z.id);
      if (held !== null) return held;
      return z.heat_setpoint != null ? z.heat_setpoint : z.cool_setpoint;
    }

    function zoneDisplayFloor(z) {
      if (!z) return null;
      const held = getOptimistic("floor:" + z.id);
      return held !== null ? held : z.floor_setpoint;
    }

    function zoneDisplayMode(z) {
      if (!z) return null;
      const held = getOptimistic("mode:" + z.id);
      return held !== null ? held : z.mode;
    }

    function zoneDisplayFan(z) {
      if (!z) return null;
      const held = getOptimistic("fan:" + z.id);
      return held !== null ? held : z.fan_mode;
    }

    function zoneStatusMetaOf(z) {
      if (!z) return zoneStatusMeta(null, null, { connected });
      const b = building(z.building);
      const pending = getOptimistic("heat:" + z.id) !== null || getOptimistic("cool:" + z.id) !== null || getOptimistic("floor:" + z.id) !== null || getOptimistic("mode:" + z.id) !== null || getOptimistic("fan:" + z.id) !== null;
      return zoneStatusMeta(z, b, { connected, pending });
    }

    function zoneWhyOf(z) {
      return zoneStatusMetaOf(z).text;
    }

    function zoneThermalDirectionOf(z) {
      if (!z) return "steady";
      const heldHeat = getOptimistic("heat:" + z.id);
      const heldCool = getOptimistic("cool:" + z.id);
      const heldMode = getOptimistic("mode:" + z.id);
      if (heldHeat === null && heldCool === null && heldMode === null) {
        return zoneThermalDirection(z);
      }
      const nextMode = heldMode !== null ? heldMode : z.mode;
      const turnedOff = String(nextMode || "").trim().toLowerCase() === "off";
      return zoneThermalDirection(Object.assign({}, z, {
        mode: nextMode,
        heat_setpoint: heldHeat !== null ? heldHeat : z.heat_setpoint,
        cool_setpoint: heldCool !== null ? heldCool : z.cool_setpoint,
        heating: turnedOff ? false : z.heating,
        cooling: turnedOff ? false : z.cooling
      }));
    }

    function zoneHistory(zoneId) {
      return (hist && hist.zones && hist.zones[zoneId]) || null;
    }

    function plantHistory(buildingId) {
      return (hist && hist.plant && hist.plant[buildingId]) || null;
    }

    // ---- Commands & Mutations -----------------------------------------------

    function requireControl(label) {
      if (canControl()) return true;
      toast(label || "Read-only", "Sign in on HTTPS to adjust climate.", "muted");
      return false;
    }

    function requireManage(label) {
      if (canManage()) return true;
      toast(label || "Restricted", "Administrator access is required.", "muted");
      return false;
    }

    function zoneCanControl(z) {
      return Boolean(
        canControl()
        && z
        && z.writes_enabled !== false
        && z.participation !== "locked"
        && z.online !== false
        && z.status !== "uncommissioned"
      );
    }

    function requireZoneWritable(z) {
      if (!requireControl(z.label)) return false;
      if (z.writes_enabled === false) {
        toast(z.label, "Zone is read-only.", "muted");
        return false;
      }
      if (z.participation === "locked") {
        toast(z.label, "Zone is locked.", "muted");
        return false;
      }
      return true;
    }

    function sendSetpoint(zoneId, nextVal, holdOpts) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      if (!requireZoneWritable(z)) return Promise.resolve(null);
      let target = Number(nextVal);
      if (!Number.isFinite(target)) return Promise.resolve(null);
      if (z.hard_min != null && target < z.hard_min) target = z.hard_min;
      if (z.hard_max != null && target > z.hard_max) target = z.hard_max;
      target = Math.round(target * 10) / 10;

      const isCool = String(zoneDisplayMode(z) || "").toLowerCase() === "cool";
      const optKey = (isCool ? "cool:" : "heat:") + z.id;
      setOptimistic(optKey, target);
      emit({ type: "change" });
      const payload = Object.assign(isCool ? { cool_setpoint: target } : { heat_setpoint: target }, holdOpts || {});
      const runner = typeof backend.commandZoneDebounced === "function"
        ? backend.commandZoneDebounced(z.id, payload, debounceMs)
        : backend.commandZone(z.id, payload);
      return Promise.resolve(runner).then((res) => {
        announce(z.label + " target set to " + formatTemp(target, z.scale));
        return res;
      }).catch((err) => {
        clearOptimistic(optKey);
        emit({ type: "change" });
        toast(z.label, errorMessage(err), "bad");
        return null;
      });
    }

    function stepSetpoint(zoneId, delta, holdOpts) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      const current = zoneDisplayTarget(z);
      if (!isFiniteNum(current)) return Promise.resolve(null);
      const step = isFiniteNum(z.step) && Number(z.step) > 0 && Number(z.step) < 10 ? Number(z.step) : 1;
      return sendSetpoint(zoneId, Number(current) + Number(delta) * step, holdOpts);
    }

    function setFloorSetpoint(zoneId, nextVal) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      if (!requireZoneWritable(z)) return Promise.resolve(null);
      let target = Number(nextVal);
      if (!Number.isFinite(target)) return Promise.resolve(null);
      if (z.hard_floor_max != null && target > z.hard_floor_max) target = z.hard_floor_max;
      if (target < 50) target = 50;
      target = Math.round(target * 10) / 10;

      setOptimistic("floor:" + z.id, target);
      emit({ type: "change" });
      const runner = typeof backend.commandZoneDebounced === "function"
        ? backend.commandZoneDebounced(z.id, { floor_setpoint: target }, debounceMs)
        : backend.commandZone(z.id, { floor_setpoint: target });
      return Promise.resolve(runner).then((res) => {
        announce(z.label + " floor target set to " + formatTemp(target, z.scale));
        return res;
      }).catch((err) => {
        clearOptimistic("floor:" + z.id);
        emit({ type: "change" });
        toast(z.label, errorMessage(err), "bad");
        return null;
      });
    }

    function stepFloorSetpoint(zoneId, delta) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      const current = zoneDisplayFloor(z);
      if (!isFiniteNum(current)) return Promise.resolve(null);
      return setFloorSetpoint(zoneId, Number(current) + Number(delta));
    }

    function setMode(zoneId, mode) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      if (!requireZoneWritable(z)) return Promise.resolve(null);
      setOptimistic("mode:" + z.id, mode);
      emit({ type: "change" });
      return Promise.resolve(backend.commandZone(z.id, { mode: mode })).then((res) => {
        announce(z.label + " mode set to " + mode);
        return res;
      }).catch((err) => {
        clearOptimistic("mode:" + z.id);
        emit({ type: "change" });
        toast(z.label, errorMessage(err), "bad");
        return null;
      });
    }

    function setFanMode(zoneId, fanMode) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      if (!requireZoneWritable(z)) return Promise.resolve(null);
      setOptimistic("fan:" + z.id, fanMode);
      emit({ type: "change" });
      return Promise.resolve(backend.commandZone(z.id, { fan_mode: fanMode })).then((res) => {
        announce(z.label + " fan set to " + fanMode);
        return res;
      }).catch((err) => {
        clearOptimistic("fan:" + z.id);
        emit({ type: "change" });
        toast(z.label, errorMessage(err), "bad");
        return null;
      });
    }

    function setHold(zoneId, holdKind, holdMinutes) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      if (!requireZoneWritable(z)) return Promise.resolve(null);
      const payload = { hold_kind: holdKind };
      if (holdMinutes !== undefined && holdMinutes !== null) payload.hold_minutes = Number(holdMinutes);
      const displayed = zoneDisplayTarget(z);
      if (isFiniteNum(displayed)) {
        const isCool = String(zoneDisplayMode(z) || "").toLowerCase() === "cool";
        if (isCool) payload.cool_setpoint = Number(displayed);
        else payload.heat_setpoint = Number(displayed);
      }
      return Promise.resolve(backend.commandZone(z.id, payload)).then((res) => {
        toast(z.label, "Hold updated", "");
        return res;
      }).catch((err) => {
        toast(z.label, errorMessage(err), "bad");
        return null;
      });
    }

    function resumeZone(zoneId) {
      const z = zone(zoneId);
      if (!z) return Promise.resolve(null);
      if (!requireControl(z.label)) return Promise.resolve(null);
      if (z.writes_enabled === false) {
        toast(z.label, "Zone is read-only.", "muted");
        return Promise.resolve(null);
      }
      clearOptimistic("heat:" + z.id);
      clearOptimistic("cool:" + z.id);
      clearOptimistic("floor:" + z.id);
      clearOptimistic("mode:" + z.id);
      clearOptimistic("fan:" + z.id);
      return Promise.resolve(backend.commandZone(z.id, { resume: true })).then((res) => {
        toast(z.label, "Resumed schedule", "");
        return res;
      }).catch((err) => {
        toast(z.label, errorMessage(err), "bad");
        return null;
      });
    }

    function previewPreset(slug, buildingId) {
      const opts = { dry_run: true };
      if (buildingId && buildingId !== "all") opts.building = buildingId;
      return Promise.resolve(backend.applyPreset(slug, opts)).catch((err) => {
        toast("Preset preview", errorMessage(err), "bad");
        return null;
      });
    }

    function applyPreset(slug, buildingId) {
      if (!requireControl("Presets")) return Promise.resolve(null);
      const opts = { dry_run: false };
      if (buildingId && buildingId !== "all") opts.building = buildingId;
      return Promise.resolve(backend.applyPreset(slug, opts)).then((res) => {
        const p = preset(slug);
        toast("Preset applied", (p ? p.name : slug) + " active", "");
        return res;
      }).catch((err) => {
        toast("Apply preset", errorMessage(err), "bad");
        return null;
      });
    }

    function createPreset(presetObj) {
      if (!requireManage("Create preset")) return Promise.resolve(null);
      return Promise.resolve(backend.createPreset(presetObj)).then((res) => {
        toast("Preset created", res && res.name ? res.name : "Saved", "");
        return res;
      }).catch((err) => {
        toast("Create preset", errorMessage(err), "bad");
        return null;
      });
    }

    function updatePreset(slug, presetObj) {
      if (!requireManage("Update preset")) return Promise.resolve(null);
      return Promise.resolve(backend.updatePreset(slug, presetObj)).then((res) => {
        toast("Preset saved", res && res.name ? res.name : slug, "");
        return res;
      }).catch((err) => {
        toast("Update preset", errorMessage(err), "bad");
        return null;
      });
    }

    function deletePreset(slug) {
      if (!requireManage("Delete preset")) return Promise.resolve(null);
      return Promise.resolve(backend.deletePreset(slug)).then((res) => {
        toast("Preset deleted", slug, "");
        return res;
      }).catch((err) => {
        toast("Delete preset", errorMessage(err), "bad");
        return null;
      });
    }

    function saveSchedule(buildingId, sched) {
      if (!requireManage("Save schedule")) return Promise.resolve(null);
      return Promise.resolve(backend.saveSchedule(buildingId, sched)).then((res) => {
        const b = building(buildingId);
        toast("Schedule saved", b ? b.label : buildingId, "");
        return res;
      }).catch((err) => {
        toast("Save schedule", errorMessage(err), "bad");
        return null;
      });
    }

    function createEvent(eventObj) {
      if (!requireManage("Add event")) return Promise.resolve(null);
      return Promise.resolve(backend.createEvent(eventObj)).then((res) => {
        toast("Event scheduled", res && res.name ? res.name : "Saved", "");
        return res;
      }).catch((err) => {
        toast("Add event", errorMessage(err), "bad");
        return null;
      });
    }

    function deleteEvent(eventId) {
      if (!requireManage("Delete event")) return Promise.resolve(null);
      return Promise.resolve(backend.deleteEvent(eventId)).then((res) => {
        toast("Event removed", "", "");
        return res;
      }).catch((err) => {
        toast("Delete event", errorMessage(err), "bad");
        return null;
      });
    }

    function saveZonePolicy(zoneId, policy) {
      if (!requireManage("Zone policy")) return Promise.resolve(null);
      return Promise.resolve(backend.saveZonePolicy(zoneId, policy)).then((res) => {
        const z = zone(zoneId);
        toast(z ? z.label : zoneId, "Policy updated", "");
        return res;
      }).catch((err) => {
        toast("Zone policy", errorMessage(err), "bad");
        return null;
      });
    }

    // ---- Lifecycle ----------------------------------------------------------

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
            applySnapshot(event.climate);
            if (wasConnected !== true) notifyChange();
          } else if (event.type === "unavailable") {
            connected = false;
            errorText = "Climate service unavailable.";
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

    function tekmarProvider() {
      return (snap && snap.providers && snap.providers.tekmar_cloud) || null;
    }

    function needsTekmarAuth() {
      const p = tekmarProvider();
      return Boolean(p && p.needs_auth);
    }

    function needsTekmarSync() {
      const p = tekmarProvider();
      return Boolean(p && p.needs_sync);
    }

    function tekmarAuth() {
      if (!canManage() || !backend || typeof backend.tekmarAuth !== "function") {
        return Promise.resolve(tekmarProvider());
      }
      return Promise.resolve(backend.tekmarAuth()).then((info) => {
        if (snap && info) {
          snap = Object.assign({}, snap, { providers: Object.assign({}, snap.providers || {}, { tekmar_cloud: info }) });
          lastSnapSig = snapshotSignature(snap);
          notifyChange();
        }
        return info;
      });
    }

    function tekmarSignIn(payload) {
      if (!requireManage("Tekmar Cloud")) return Promise.resolve(null);
      if (!backend || typeof backend.tekmarSignIn !== "function") return Promise.resolve(null);
      return Promise.resolve(backend.tekmarSignIn(payload)).then((info) => {
        if (snap && info) {
          snap = Object.assign({}, snap, { providers: Object.assign({}, snap.providers || {}, { tekmar_cloud: info }) });
          lastSnapSig = snapshotSignature(snap);
          notifyChange();
        }
        toast("Tekmar Cloud", info && info.verified ? "Signed in and verified." : "Credentials saved.", "ok");
        announce("Signed in to Tekmar Cloud.");
        refresh().catch(() => {});
        return info;
      }).catch((err) => {
        toast("Tekmar Cloud", err && err.message ? err.message : "Sign-in failed.", "bad");
        throw err;
      });
    }

    function tekmarSync(opts) {
      if (!requireManage("Tekmar Sync")) return Promise.resolve(null);
      if (!backend || typeof backend.tekmarSync !== "function") return Promise.resolve(null);
      return Promise.resolve(backend.tekmarSync(opts || {})).then((res) => {
        const changed = (res && Array.isArray(res.changed)) ? res.changed : [];
        if (!(opts && opts.dry_run)) {
          toast("Tekmar Sync", changed.length ? "Updated " + changed.join(", ") + "." : "All buildings already up to date.", "ok");
          announce(changed.length ? "Synced Tekmar buildings." : "Tekmar buildings already up to date.");
          refresh().catch(() => {});
        }
        return res;
      }).catch((err) => {
        toast("Tekmar Sync", err && err.message ? err.message : "Could not sync buildings.", "bad");
        throw err;
      });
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
      units: () => (snap && snap.units) || "F",
      permissions,
      canRead,
      canControl,
      canManage,
      isReadOnly,
      zoneCanControl,
      buildingFilter: () => filterBuilding,
      setBuilding,
      activeView: () => currentView,
      setView,
      selectedZoneId: () => selectedZoneId,
      selectZone,
      selectedZone,
      selectNextZone,
      buildings,
      building,
      buildingSummary: (b) => buildingSummary(typeof b === "string" ? building(b) : b, zones()),
      estateSummary: () => estateSummary(buildings(), zones()),
      zones,
      filteredZones,
      zone,
      zoneHistory,
      plantHistory,
      presets,
      preset,
      schedule,
      events,
      zoneDisplayTarget,
      zoneDisplayFloor,
      zoneDisplayMode,
      zoneDisplayFan,
      zoneWhy: zoneWhyOf,
      zoneStatusMeta: zoneStatusMetaOf,
      zoneThermalDirection: zoneThermalDirectionOf,
      slabSetbackWarnings: (p) => slabSetbackWarnings(p, zones(), presets()),
      presetPreviewDiff: (p, bId) => presetPreviewDiff(typeof p === "string" ? preset(p) : p, zones(), bId),
      stepSetpoint,
      setSetpoint: sendSetpoint,
      stepFloorSetpoint,
      setFloorSetpoint,
      setMode,
      setFanMode,
      setHold,
      resumeZone,
      previewPreset,
      applyPreset,
      createPreset,
      updatePreset,
      deletePreset,
      saveSchedule,
      createEvent,
      deleteEvent,
      saveZonePolicy,
      tekmarProvider,
      needsTekmarAuth,
      needsTekmarSync,
      tekmarAuth,
      tekmarSignIn,
      tekmarSync
    };
  }

  const api = {
    VIEWS,
    DEBOUNCE_MS,
    HARDWOOD_FLOOR_MAX_F,
    SLAB_SWING_MAX_F,
    create,
    memoryStore,
    formatTemp,
    formatClock,
    formatDateTimeShort,
    formatCountdown,
    emitterLabel,
    flooringLabel,
    hasActiveHold,
    sparklinePoints,
    resetCurveSupplyAt,
    resetCurvePoints,
    zoneStatusMeta,
    zoneThermalDirection,
    zoneWhy,
    slabSetbackWarnings,
    presetPreviewDiff,
    buildingSummary,
    estateSummary
  };

  global.ClimateSession = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
