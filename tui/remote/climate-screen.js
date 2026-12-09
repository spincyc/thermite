/*
 * Dedicated Terminal TUI Climate multi-pane screen & sheets.
 *
 * Exports:
 *   render(g, width, height, ctx)
 *   handleKey(key, ctx)
 *   handleHit(hit, ctx)
 *   sheetContent(sheet, g, width, ctx)
 *   shortLabel: "Clim"
 *
 * Uses tui/remote/grid.js (Grid, LOCK, box, fit, wrap, length), tui/remote/styles.js
 * (METER), and optional ctx.kit callbacks from tui/remote/view.js (with built-in
 * fallbacks so standalone rendering and tests work identically).
 */
"use strict";

const { Grid, LOCK, box, fit, wrap, length } = require("./grid");
const { METER } = require("./styles");

const shortLabel = "Clim";

const SPARK_CHARS = ["\u2581", "\u2582", "\u2583", "\u2584", "\u2585", "\u2586", "\u2587", "\u2588"];
const EIGHTHS = ["\u258f", "\u258e", "\u258d", "\u258c", "\u258b", "\u258a", "\u2589", "\u2588"];
const BRAILLE_LEFT = [0x01, 0x02, 0x04, 0x40];
const BRAILLE_RIGHT = [0x08, 0x10, 0x20, 0x80];
const DAYS_ORDER = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_LABELS = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };

const SHEET_TITLES = {
  "climate-presets": "Climate presets",
  "climate-schedule": "Climate schedule",
  "climate-hold": "Zone hold",
  "climate-plant": "Plant & boilers",
  "climate-auth": "Tekmar 486 Cloud",
  "climate-save-profile": "Save current settings as profile"
};

const TEXT_SHEETS = new Set(["climate-auth", "climate-save-profile"]);

function isTextSheet(kind) {
  return Boolean(kind && TEXT_SHEETS.has(kind));
}

const SHORTCUTS = [
  [["\u2191\u2193", "j/k"], "Zone"],
  [["+", "\u2212"], "Target \u00b11\u00b0"],
  [["0", "1-9"], "All / Building"],
  [["p"], "Presets"],
  [["s"], "Schedule"],
  [["h"], "Hold"],
  [["m"], "Plant"],
  [["S"], "Save profile"],
  [["c"], "Tekmar auth"],
  [["r"], "Resume schedule"]
];

// ---- Helpers & KIT fallbacks -----------------------------------------------

function getSession(ctx) {
  if (!ctx) return null;
  if (ctx.climateSession) return ctx.climateSession;
  if (ctx.climate && typeof ctx.climate.zones === "function") return ctx.climate;
  if (ctx.climate && ctx.climate.session) return ctx.climate.session;
  if (ctx.session && typeof ctx.session.zones === "function") return ctx.session;
  return null;
}

function getScreenState(ctx) {
  const empty = () => ({
    presetIdx: 0,
    holdIdx: 0,
    schedBuilding: null,
    authForm: { focusIdx: 0, email: "", password: "", pending: false, error: "", syncLines: [] },
    saveForm: { focusIdx: 0, targetSlug: "", name: "", scope: "all", pending: false, error: "" }
  });
  if (!ctx) return empty();
  if (!ctx.climateState) ctx.climateState = empty();
  if (!ctx.climateState.authForm) ctx.climateState.authForm = empty().authForm;
  if (!ctx.climateState.saveForm) ctx.climateState.saveForm = empty().saveForm;
  return ctx.climateState;
}

function getKit(ctx) {
  const provided = (ctx && ctx.kit) || {};
  const focused = typeof provided.focused === "function"
    ? provided.focused
    : (c, key) => Boolean(c && c.ui && c.ui.focusVisible && key && c.ui.focus === key);
  const heading = typeof provided.heading === "function"
    ? provided.heading
    : (g, y, text, style) => {
        const at = g.put(1, y, fit(text, Math.max(2, g.width - 2)), style || "section");
        if (g.width - at > 3) g.put(at + 1, y, "\u2500".repeat(g.width - at - 2), "rule");
        return y + 1;
      };
  const paragraph = typeof provided.paragraph === "function"
    ? provided.paragraph
    : (g, x, y, width, text, style) => {
        const lines = wrap(text, Math.max(4, width));
        lines.forEach((line, idx) => g.put(x, y + idx, line, style));
        return y + lines.length;
      };
  const chip = typeof provided.chip === "function"
    ? provided.chip
    : (g, c, x, y, text, hit, style) => g.put(x, y, " " + text + " ", focused(c, hit && hit.key) ? "key.focus" : style || "key", hit);
  const meter = typeof provided.meter === "function"
    ? provided.meter
    : (g, x, y, track, view, isFocus) => {
        const len = Math.max(4, track);
        const exact = view.disabled ? 0 : Math.max(0, Math.min(1, (Number(view.fill) || 0) / 100)) * len;
        let full = Math.floor(exact);
        let eighths = Math.round((exact - full) * 8);
        if (eighths === 8) { full += 1; eighths = 0; }
        const cap = Math.min(len - 1, full);
        for (let cell = 0; cell < len; cell += 1) {
          let ch = "\u2500";
          let st = "meter.empty";
          if (view.disabled) { ch = "\u254c"; st = "meter.off"; }
          else if (cell === cap) {
            ch = full >= len ? EIGHTHS[7] : EIGHTHS[Math.max(1, eighths) - 1];
            st = isFocus ? "meter.cap.focus" : "meter.cap";
          } else if (cell < full) {
            ch = "\u2501";
            st = "meter." + Math.round((cell / Math.max(1, len - 1)) * (METER - 1));
          }
          g.put(x + cell, y, ch, st);
        }
      };
  return { focused, heading, paragraph, chip, meter };
}

function fmtTemp(v, scale, decimals) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "\u2014";
  const num = Number(v);
  let text;
  if (decimals === 0) text = String(Math.round(num));
  else if (typeof decimals === "number") text = num.toFixed(decimals);
  else text = Math.abs(num - Math.round(num)) < 0.05 ? String(Math.round(num)) : num.toFixed(1);
  return text + "\u00b0" + (scale || "");
}

// NO_COLOR-safe glyph + semantic style
function glyphFor(meta) {
  if (!meta) return { glyph: "\u25cf", style: "dim" };
  switch (meta.code) {
    case "heating": return { glyph: "\u2191", style: "tone.busy+bold" };
    case "cooling": return { glyph: "\u2193", style: "badge" };
    case "freeze_guard": return { glyph: "\u2744", style: "badge" };
    case "error":
    case "offline":
    case "unavailable": return { glyph: "\u2715", style: "alert" };
    case "stale": return { glyph: "\u25cc", style: "dim" };
    case "pending": return { glyph: "\u27f3", style: "tone.busy" };
    case "locked": return { glyph: LOCK, style: "dim" };
    case "floor_max":
    case "dhw_priority":
    case "hold":
    case "indeterminate":
    case "uncommissioned": return { glyph: "!", style: "tone.busy+bold" };
    case "off":
    case "wwsd": return { glyph: "\u25cf", style: "dim" };
    default: return { glyph: "\u25cf", style: "tone.ok" };
  }
}

function parseMinutes(hhmm) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || ""));
  if (!m) return 0;
  return Math.max(0, Math.min(1440, Number(m[1]) * 60 + Number(m[2])));
}

// ---- Braille 24h Graph & Duty Sparkline ------------------------------------

function extractSeries(series) {
  if (!Array.isArray(series)) return [];
  const out = [];
  for (let i = 0; i < series.length; i += 1) {
    const item = series[i];
    const val = Array.isArray(item) ? Number(item[1]) : Number(item);
    if (Number.isFinite(val)) out.push(val);
  }
  return out;
}

function brailleGraph(airSeries, targetSeries, cols, rows) {
  const c = Math.max(4, Math.floor(cols));
  const r = Math.max(2, Math.floor(rows));
  const air = extractSeries(airSeries);
  const tgt = extractSeries(targetSeries);
  const all = air.concat(tgt);
  if (!all.length) {
    return { lines: Array.from({ length: r }, () => "\u2800".repeat(c)), min: null, max: null };
  }
  let min = Math.min.apply(null, all);
  let max = Math.max.apply(null, all);
  if (max - min < 2) {
    min -= 1;
    max += 1;
  }
  const span = max - min;
  const pxW = c * 2;
  const pxH = r * 4;
  const cells = Array.from({ length: r }, () => new Uint8Array(c));

  const setPx = (px, py) => {
    const x = Math.max(0, Math.min(pxW - 1, Math.round(px)));
    const y = Math.max(0, Math.min(pxH - 1, Math.round(py)));
    const col = Math.floor(x / 2);
    const row = Math.floor(y / 4);
    const subY = y % 4;
    const bit = (x % 2 === 0) ? BRAILLE_LEFT[subY] : BRAILLE_RIGHT[subY];
    cells[row][col] |= bit;
  };

  const plotTrace = (vals, connect) => {
    if (!vals.length) return;
    let prevY = null;
    for (let px = 0; px < pxW; px += 1) {
      const idx = vals.length === 1 ? 0 : (px / (pxW - 1)) * (vals.length - 1);
      const lo = Math.floor(idx);
      const hi = Math.min(vals.length - 1, lo + 1);
      const frac = idx - lo;
      const v = vals[lo] + (vals[hi] - vals[lo]) * frac;
      const py = Math.round((1 - (v - min) / span) * (pxH - 1));
      setPx(px, py);
      if (connect && prevY !== null && Math.abs(py - prevY) > 1) {
        const step = py > prevY ? 1 : -1;
        for (let y = prevY + step; y !== py; y += step) setPx(px, y);
      }
      prevY = py;
    }
  };

  // Plot target every 2 subpixels (subtle dotted reference) and air solid connected.
  if (tgt.length) {
    for (let px = 0; px < pxW; px += 2) {
      const idx = tgt.length === 1 ? 0 : (px / (pxW - 1)) * (tgt.length - 1);
      const v = tgt[Math.round(idx)];
      const py = Math.round((1 - (v - min) / span) * (pxH - 1));
      setPx(px, py);
    }
  }
  plotTrace(air, true);

  const lines = cells.map((rowArr) => {
    let s = "";
    for (let col = 0; col < c; col += 1) s += String.fromCharCode(0x2800 | rowArr[col]);
    return s;
  });
  return { lines, min, max };
}

function dutySparkline(demandSeries, cols) {
  const c = Math.max(4, Math.floor(cols));
  const vals = extractSeries(demandSeries);
  if (!vals.length) return "\u2581".repeat(c);
  let out = "";
  for (let i = 0; i < c; i += 1) {
    const from = Math.floor((i / c) * vals.length);
    const to = Math.max(from + 1, Math.floor(((i + 1) / c) * vals.length));
    let sum = 0;
    let count = 0;
    for (let k = from; k < to && k < vals.length; k += 1) {
      sum += vals[k] > 0 ? 1 : 0;
      count += 1;
    }
    const ratio = count ? sum / count : 0;
    const idx = Math.min(SPARK_CHARS.length - 1, Math.round(ratio * (SPARK_CHARS.length - 1)));
    out += SPARK_CHARS[idx];
  }
  return out;
}

// ---- Pane Renderers --------------------------------------------------------

function drawEstateStrip(g, width, ctx, cs, kit) {
  g.fill(0, 0, width, 1, "header");
  if (!cs || !cs.snapshot()) {
    g.put(1, 0, fit("Climate \u00b7 Loading\u2026", Math.max(1, width - 2)), "header.dim");
    return;
  }
  const scale = cs.units();
  const est = cs.estateSummary();
  const filter = cs.buildingFilter();
  const buildings = cs.buildings();

  // Right-side estate metrics
  const rightParts = [];
  if (!cs.canControl()) rightParts.push("RO");
  if (est.outdoorTemp != null) rightParts.push("Out:" + fmtTemp(est.outdoorTemp, scale, 0));
  if (est.boilerOutputPct != null) rightParts.push("Blr:" + est.boilerOutputPct + "%");
  if (est.faultCount > 0) rightParts.push("!" + est.faultCount);
  const rightText = rightParts.length ? " " + rightParts.join("  ") + " " : "";
  const rightW = length(rightText);
  const leftBudget = Math.max(10, width - rightW - 1);

  let x = 1;
  if (buildings.length > 1) {
    const allLbl = "[0] All";
    if (x + length(allLbl) + 2 <= leftBudget) {
      const allKey = "climate-bldg:all";
      const allStyle = kit.focused(ctx, allKey) ? "key.focus" : filter === "all" ? "tab.current" : "tab";
      x = g.put(x, 0, " " + allLbl + " ", allStyle, {
        kind: "climate-building", building: "all", key: allKey, focus: true, label: "Show all buildings (0)"
      }) + 1;
    }
  }

  buildings.forEach((b, idx) => {
    const sum = cs.buildingSummary(b);
    const num = idx + 1;
    const presetTag = sum && sum.presetBadge ? " (" + sum.presetBadge + ")" : "";
    let text = "[" + num + "] " + b.label + presetTag;
    if (x + length(text) + 2 > leftBudget) {
      text = "[" + num + "] " + b.label;
    }
    if (x + length(text) + 2 > leftBudget) {
      text = fit(text, Math.max(0, leftBudget - x - 2));
    }
    if (!text) return;
    const key = "climate-bldg:" + b.id;
    const active = filter === b.id;
    const style = kit.focused(ctx, key) ? "key.focus" : active ? "tab.current" : "tab";
    x = g.put(x, 0, " " + text + " ", style, {
      kind: "climate-building", building: b.id, key: key, focus: true, label: "Filter to " + b.label + " (" + num + ")"
    }) + 1;
  });

  if (rightText && width - rightW >= x) {
    g.put(width - rightW, 0, rightText, est.faultCount > 0 ? "alert" : "header.title");
  }
}

function drawBoxedPane(targetGrid, rect, options, drawInner) {
  const { x, y, w, h } = rect;
  if (w < 6 || h < 3) return;
  const innerW = w - 2;
  const innerH = h - 2;
  const inner = new Grid(innerW, innerH, "base");
  drawInner(inner, innerW, innerH);
  box(targetGrid, rect, {
    border: options.border || "border.info",
    title: options.title,
    titleStyle: options.titleStyle || "title.info",
    right: options.right,
    footer: options.footer
  });
  targetGrid.blit(inner, 0, x + 1, y + 1, innerW, innerH);
  targetGrid.order.push.apply(targetGrid.order, inner.order);
}

function drawZonesList(g, w, h, ctx, cs, kit) {
  const zones = cs.filteredZones();
  const sel = cs.selectedZone();
  const scale = cs.units();
  if (!zones.length) {
    g.put(1, 0, fit("No zones configured", Math.max(1, w - 2)), "dim");
    return;
  }
  const showGroups = cs.buildingFilter() === "all" && cs.buildings().length > 1;
  let y = 0;
  let lastB = null;
  for (let i = 0; i < zones.length && y < h; i += 1) {
    const z = zones[i];
    if (showGroups && z.building !== lastB) {
      lastB = z.building;
      const b = cs.building(z.building);
      const sum = cs.buildingSummary(b);
      const grpText = (b ? b.label : z.building) + (sum && sum.presetBadge ? " \u00b7 " + sum.presetBadge : "");
      g.put(1, y, fit(grpText, Math.max(1, w - 2)), "dim");
      y += 1;
      if (y >= h) break;
    }
    const meta = cs.zoneStatusMeta(z);
    const gl = glyphFor(meta);
    const key = "climate-zone:" + z.id;
    const isSel = sel && sel.id === z.id;
    const rowStyle = kit.focused(ctx, key) ? "row.focus" : isSel ? "row.current" : "row";
    g.fill(0, y, w, 1, rowStyle);
    if (rowStyle === "row.current") g.put(0, y, "\u258e", "row.mark");

    const dir = typeof cs.zoneThermalDirection === "function"
      ? cs.zoneThermalDirection(z)
      : (z.heating ? "up" : z.cooling ? "down" : "steady");
    const arrow = dir === "up" ? "\u2191" : dir === "down" ? "\u2193" : "\u2192";
    const airStr = fmtTemp(z.air_temp, scale);
    const tgtStr = fmtTemp(cs.zoneDisplayTarget(z), scale, 0);
    const rightStr = airStr + arrow + tgtStr;
    const showWhy = w >= 48;
    const whyStr = showWhy ? " " + fit(meta.text, Math.min(18, Math.floor(w * 0.3))).trimEnd() : "";
    const rightBlock = rightStr + whyStr;
    const rightW = length(rightBlock);
    const nameW = Math.max(4, w - 4 - rightW - 1);

    g.put(1, y, gl.glyph, rowStyle === "row.focus" ? rowStyle : gl.style);
    g.put(3, y, fit(z.label, nameW), rowStyle);
    const rx = Math.max(3 + nameW, w - rightW - 1);
    const maxR = Math.min(rightW, Math.max(1, w - 4));
    if (rowStyle === "row" && length(rightStr) <= maxR) {
      let cx = g.put(rx, y, airStr, "base");
      const arrowStyle = dir === "up" ? "tone.busy+bold" : dir === "down" ? "badge" : "dim";
      cx = g.put(cx, y, arrow, arrowStyle);
      cx = g.put(cx, y, tgtStr, "base");
      if (whyStr && cx < rx + maxR) {
        g.put(cx, y, fit(whyStr, rx + maxR - cx), "base");
      }
    } else {
      g.put(rx, y, fit(rightBlock, maxR), rowStyle === "row" ? "base" : rowStyle);
    }
    g.hit(0, y, w, 1, {
      kind: "climate-zone",
      zone: z.id,
      key: key,
      focus: true,
      label: z.label + " " + airStr + " target " + tgtStr + " (" + meta.text + ")"
    });
    y += 1;
  }
}

function drawZoneDetail(g, w, h, ctx, cs, kit) {
  const z = cs.selectedZone();
  if (!z) {
    g.put(1, 0, fit("Select a climate zone", Math.max(1, w - 2)), "dim");
    return;
  }
  const scale = z.scale || cs.units();
  const meta = cs.zoneStatusMeta(z);
  const gl = glyphFor(meta);
  const dispTarget = cs.zoneDisplayTarget(z);
  const dispFloor = cs.zoneDisplayFloor(z);
  const canCtrl = cs.canControl();
  const zoneWritable = z.writes_enabled !== false;
  const locked = z.participation === "locked";
  let y = 0;

  // Title + Why status
  const head = gl.glyph + " " + z.label + "  \u00b7  " + meta.text;
  g.put(1, y, fit(head, Math.max(1, w - 2)), meta.tone === "bad" ? "alert" : meta.tone === "heat" ? "tone.busy+bold" : "strong");
  y += 1;
  if (y >= h) return;

  if (!canCtrl) {
    g.put(1, y, fit("Read-only \u00b7 Sign in on HTTPS to adjust climate", Math.max(1, w - 2)), "dim");
    y += 1;
    if (y >= h) return;
  } else if (!zoneWritable) {
    g.put(1, y, fit("Read-only zone (writes disabled)", Math.max(1, w - 2)), "dim");
    y += 1;
    if (y >= h) return;
  }

  // Primary Air / Target / Floor / RH readout + interactive step chips
  const airStr = "Air " + fmtTemp(z.air_temp, scale);
  const tgtStr = fmtTemp(dispTarget, scale, 0);
  const airPrefix = fit(airStr + "  Tgt ", Math.min(length(airStr + "  Tgt "), Math.max(1, w - 2))).trimEnd() + " ";
  let x = g.put(1, y, airPrefix, "base");
  if (canCtrl && zoneWritable && !locked && x + length(tgtStr) + 8 < w) {
    x = kit.chip(g, ctx, x, y, "\u2212", { kind: "climate-step", zone: z.id, delta: -1, key: "cl-down:" + z.id, focus: true, label: "Lower target (-)" }, "key") + 1;
    x = g.put(x, y, tgtStr, "strong") + 1;
    x = kit.chip(g, ctx, x, y, "+", { kind: "climate-step", zone: z.id, delta: 1, key: "cl-up:" + z.id, focus: true, label: "Raise target (+)" }, "key") + 2;
  } else if (x + length(tgtStr) < w) {
    x = g.put(x, y, tgtStr, "strong") + 2;
  }
  if (z.floor_temp != null && x + 10 < w) {
    const fl = "Flr " + fmtTemp(z.floor_temp, scale) + (z.hard_floor_max ? "/" + fmtTemp(z.hard_floor_max, scale, 0) : "");
    const flTrim = fit(fl, Math.min(length(fl), Math.max(1, w - x - 1))).trimEnd();
    x = g.put(x, y, flTrim, z.limit_active === "floor_max" ? "tone.busy+bold" : "dim") + 2;
  }
  if (z.humidity != null && x + 5 < w) {
    g.put(x, y, z.humidity + "%RH", "dim");
  }
  y += 1;
  if (y >= h) return;

  // KIT.meter() temperature gauge (Floor vs hard_floor_max when radiant, else Air vs [hard_min..hard_max])
  const meterTrack = Math.max(8, Math.min(28, w - 21));
  if (z.floor_temp != null && z.hard_floor_max != null) {
    const minF = 55;
    const pct = Math.max(0, Math.min(100, ((Number(z.floor_temp) - minF) / Math.max(1, z.hard_floor_max - minF)) * 100));
    g.put(1, y, "Floor ", "meter.label");
    kit.meter(g, 7, y, meterTrack, { fill: pct, disabled: false, muted: false }, false);
    const flRead = fmtTemp(z.floor_temp, scale) + "/" + fmtTemp(z.hard_floor_max, scale, 0);
    g.put(8 + meterTrack, y, fit(flRead, Math.min(length(flRead), Math.max(1, w - meterTrack - 9))), "meter.value");
  } else {
    const lo = z.hard_min != null ? z.hard_min : 50;
    const hi = z.hard_max != null ? z.hard_max : 80;
    const pct = z.air_temp != null ? Math.max(0, Math.min(100, ((Number(z.air_temp) - lo) / Math.max(1, hi - lo)) * 100)) : 0;
    g.put(1, y, "Range ", "meter.label");
    kit.meter(g, 7, y, meterTrack, { fill: pct, disabled: z.air_temp == null, muted: false }, false);
    const rngRead = fmtTemp(lo, scale, 0) + ".." + fmtTemp(hi, scale, 0);
    g.put(8 + meterTrack, y, fit(rngRead, Math.min(length(rngRead), Math.max(1, w - meterTrack - 9))), "dim");
  }
  y += 1;
  if (y >= h) return;

  // Mode / Fan / Hold / Policy line (highlight active Fan clearly on forced-air zones)
  const dispFan = typeof cs.zoneDisplayFan === "function" ? cs.zoneDisplayFan(z) : z.fan_mode;
  const fanState = dispFan
    ? dispFan + (z.fan_running ? "/Run" : "")
    : (z.emitter === "forced_air" || z.emitter === "fan_coil" ? "\u2014" : "");
  const modeLine = "Mode:" + (cs.zoneDisplayMode(z) || "\u2014")
    + (fanState ? "  Fan:[" + fanState + "]" : "")
    + (dispFloor != null ? "  FlrTgt:" + fmtTemp(dispFloor, scale, 0) : "")
    + "  Pol:" + (z.participation || "follow") + "/" + (z.schedule_owner || "thermite");
  g.put(1, y, fit(modeLine, Math.max(1, w - 2)), "dim");
  y += 1;
  if (y >= h) return;

  // Admin Tekmar Cloud attention notice when credentials or sync are needed
  const tekmarProv = typeof cs.tekmarProvider === "function" ? cs.tekmarProvider() : null;
  if (cs.canManage && cs.canManage() && tekmarProv && (tekmarProv.needs_auth || tekmarProv.needs_sync) && y < h - 4) {
    const notice = tekmarProv.needs_auth
      ? "! Tekmar Cloud sign-in required — press c to sign in"
      : "! Tekmar buildings need sync — press c to sync";
    g.put(1, y, fit(notice, Math.max(1, w - 2)), "alert", {
      kind: "climate-open-sheet", sheet: "climate-auth", key: "cl-open:climate-auth-banner", focus: true, label: "Tekmar 486 Cloud"
    });
    y += 1;
  }

  // Banners (honest stale/fault/floor_max/dhw notices)
  if (meta.banners && meta.banners.length && y < h - 4) {
    const first = meta.banners[0];
    g.put(1, y, fit("! " + first.text, Math.max(1, w - 2)), first.tone === "bad" ? "alert" : "tone.busy");
    y += 1;
  }
  if (y >= h) return;

  // Unicode Braille 24h Air + Target Graph
  const zHist = cs.zoneHistory(z.id);
  const availRows = h - y;
  if (availRows >= 5 && w >= 22) {
    const graphRows = Math.min(5, Math.max(3, availRows - 4));
    const axisW = 6;
    const graphCols = Math.max(8, w - axisW - 3);
    const gr = brailleGraph(zHist && zHist.air, zHist && zHist.target, graphCols, graphRows);
    g.put(1, y, fit("24h Air & Target", Math.max(1, w - 2)), "section");
    y += 1;
    for (let row = 0; row < gr.lines.length && y < h; row += 1) {
      let lbl = "";
      if (row === 0 && gr.max !== null) lbl = fmtTemp(gr.max, "", 0);
      else if (row === gr.lines.length - 1 && gr.min !== null) lbl = fmtTemp(gr.min, "", 0);
      g.put(1, y, fit(lbl, axisW - 1, "right"), "dim");
      g.put(axisW + 1, y, "\u2502", "rule");
      g.put(axisW + 2, y, fit(gr.lines[row], graphCols), "tone.busy");
      y += 1;
    }
    // Duty sparkline row
    if (y < h) {
      const spark = dutySparkline(zHist && zHist.demand, graphCols);
      g.put(1, y, fit("Duty", axisW - 1, "right"), "dim");
      g.put(axisW + 1, y, "\u2502", "rule");
      g.put(axisW + 2, y, fit(spark, graphCols), "hotkey");
      y += 1;
    }
    if (y < h) {
      const axisLbl = "-24h" + " ".repeat(Math.max(1, graphCols - 7)) + "Now";
      g.put(axisW + 2, y, fit(axisLbl, graphCols), "faint");
      y += 1;
    }
  }

  // Action chips row if room remains
  if (y < h) {
    let cx = 1;
    const chips = [
      ["p Presets", "climate-presets"],
      ["s Sched", "climate-schedule"],
      ["h Hold", "climate-hold"],
      ["m Plant", "climate-plant"]
    ];
    if (cs.canManage && cs.canManage()) {
      chips.push(["S Save", "climate-save-profile"]);
      const hasTek = Boolean(tekmarProv) || cs.buildings().some((b) => b.provider === "tekmar_cloud");
      if (hasTek) chips.push(["c Cloud", "climate-auth"]);
    }
    chips.forEach(([lbl, sheetKind]) => {
      if (cx + length(lbl) + 3 <= w) {
        const attn = sheetKind === "climate-auth" && tekmarProv && (tekmarProv.needs_auth || tekmarProv.needs_sync);
        cx = kit.chip(g, ctx, cx, y, lbl, {
          kind: "climate-open-sheet", sheet: sheetKind, key: "cl-open:" + sheetKind, focus: true, label: SHEET_TITLES[sheetKind]
        }, attn ? "alert" : "key") + 1;
      }
    });
    const activeHold = Boolean(z.hold && z.hold.kind && z.hold.kind !== "none");
    if (canCtrl && zoneWritable && (activeHold || z.drifted) && cx + 10 <= w) {
      kit.chip(g, ctx, cx, y, "r Resume", {
        kind: "climate-resume", zone: z.id, key: "cl-resume:" + z.id, focus: true, label: "Resume schedule (r)"
      }, "switch.on");
    }
  }
}

function drawPlantPane(g, w, h, ctx, cs, kit) {
  const bFilter = cs.buildingFilter();
  const sel = cs.selectedZone();
  const b = (bFilter !== "all" ? cs.building(bFilter) : (sel ? cs.building(sel.building) : cs.buildings()[0])) || cs.buildings()[0];
  if (!b || !b.plant) {
    g.put(1, 0, fit("No plant telemetry", Math.max(1, w - 2)), "dim");
    return;
  }
  const plant = b.plant;
  const scale = cs.units();
  let y = 0;

  g.put(1, y++, fit(plant.controller + " v" + (plant.version || ""), Math.max(1, w - 2)), "strong");
  if (y >= h) return;

  const flags = ["Out " + fmtTemp(plant.outdoor_temp, scale, 0)];
  if (plant.dhw_priority) flags.push("DHW PRI");
  if (plant.wwsd) flags.push("WWSD");
  g.put(1, y++, fit(flags.join(" \u00b7 "), Math.max(1, w - 2)), plant.dhw_priority ? "tone.busy+bold" : "dim");
  if (y >= h) return;

  // Boilers
  (plant.boilers || []).forEach((boil) => {
    if (y >= h) return;
    const pct = Number(boil.output_pct) || 0;
    const bLine = (boil.demand ? "\u25b2 " : "\u25cf ") + boil.name + " " + pct + "%";
    g.put(1, y++, fit(bLine, Math.max(1, w - 2)), boil.demand ? "tone.busy+bold" : "dim");
    if (y < h) {
      const supStr = boil.supply != null ? fmtTemp(boil.supply, "", 0) + "\u2192" + fmtTemp(boil.target, scale, 0) : (boil.status || "");
      const track = Math.max(6, w - length(supStr) - 5);
      kit.meter(g, 2, y, track, { fill: pct, disabled: false, muted: !boil.demand }, false);
      g.put(3 + track, y, fit(supStr, Math.min(length(supStr), Math.max(1, w - track - 4))), "dim");
      y += 1;
    }
  });

  // Loops
  if (y < h && plant.loops && plant.loops.length) {
    y = kit.heading(g, y, "Loops");
    plant.loops.forEach((lp) => {
      if (y >= h) return;
      const mark = lp.demand ? "\u25b2" : "\u25cf";
      const shortName = lp.name.replace(/\s*\([^)]*\)/g, "").trim();
      const txt = mark + " " + fit(shortName, 8).trimEnd() + " " + fmtTemp(lp.supply, "", 0) + "/" + fmtTemp(lp.return, scale, 0) + " \u0394" + fmtTemp(lp.delta_t, "", 1);
      g.put(1, y++, fit(txt, Math.max(1, w - 2)), lp.demand ? "base" : "dim");
    });
  }

  // DHW Tanks
  if (y < h && plant.tanks && plant.tanks.length) {
    y = kit.heading(g, y, "DHW");
    plant.tanks.forEach((tk) => {
      if (y >= h) return;
      const txt = (tk.demand ? "\u25b2 " : "\u25cf ") + tk.name + " " + fmtTemp(tk.temp, scale, 0) + "/" + fmtTemp(tk.target, scale, 0);
      g.put(1, y++, fit(txt, Math.max(1, w - 2)), tk.demand ? "tone.busy" : "dim");
    });
  }

  // Reset curve summary & Errors
  if (y < h && plant.reset_curve) {
    const rc = plant.reset_curve;
    y = kit.heading(g, y, "Reset Curve");
    if (y < h) {
      g.put(1, y++, fit(fmtTemp(rc.design_outdoor, scale, 0) + "\u2192" + fmtTemp(rc.design_supply, scale, 0) + " (" + fmtTemp(rc.boil_min, scale, 0) + ".." + fmtTemp(rc.boil_max, scale, 0) + ")", Math.max(1, w - 2)), "dim");
    }
  }
  if (y < h) {
    const errs = Array.isArray(plant.errors) ? plant.errors : [];
    g.put(1, y++, fit(errs.length ? "\u2715 " + errs.length + " plant error(s)" : "\u25cf No plant faults", Math.max(1, w - 2)), errs.length ? "alert" : "tone.ok");
  }
}

// ---- Master Screen Render --------------------------------------------------

function render(g, width, height, ctx) {
  const cs = getSession(ctx);
  const kit = getKit(ctx);
  const w = Math.max(20, width);
  const h = Math.max(6, height);

  drawEstateStrip(g, w, ctx, cs, kit);

  const bodyY = 1;
  const bodyH = Math.max(4, h - 1);

  if (!cs || !cs.snapshot()) {
    drawBoxedPane(g, { x: 0, y: bodyY, w: w, h: bodyH }, {
      border: "border.info",
      title: "climate",
      titleStyle: "title.info"
    }, (inner, iw) => {
      inner.put(2, 1, fit(cs && cs.error() ? cs.error() : "Reading climate zones\u2026", Math.max(1, iw - 4)), cs && cs.error() ? "alert" : "dim");
    });
    return { layout: "loading" };
  }

  if (w < 80) {
    // 1-pane: Zones list
    drawBoxedPane(g, { x: 0, y: bodyY, w: w, h: bodyH }, {
      border: "border.rooms",
      title: "zones",
      titleStyle: "title.rooms",
      footer: [["\u2191\u2193", "zone"], ["+/-", "temp"], ["p", "presets"], ["s", "sched"], ["m", "plant"]]
    }, (inner, iw, ih) => drawZonesList(inner, iw, ih, ctx, cs, kit));
    return { layout: "1-pane" };
  }

  if (w < 112) {
    // 2-pane: Zones + Zone Detail
    const leftW = Math.max(28, Math.min(38, Math.floor(w * 0.42)));
    const rightW = w - leftW;
    drawBoxedPane(g, { x: 0, y: bodyY, w: leftW, h: bodyH }, {
      border: "border.rooms",
      title: "zones",
      titleStyle: "title.rooms",
      footer: [["\u2191\u2193", "zone"], ["0-9", "bldg"]]
    }, (inner, iw, ih) => drawZonesList(inner, iw, ih, ctx, cs, kit));

    const sel = cs.selectedZone();
    drawBoxedPane(g, { x: leftW, y: bodyY, w: rightW, h: bodyH }, {
      border: "border.remote",
      title: sel ? sel.label : "zone",
      titleStyle: "title.remote",
      footer: [["+/-", "temp"], ["p", "presets"], ["s", "sched"], ["h", "hold"], ["m", "plant"]]
    }, (inner, iw, ih) => drawZoneDetail(inner, iw, ih, ctx, cs, kit));
    return { layout: "2-pane", leftW, rightW };
  }

  // >= 112: 3-pane: Zones + Zone Detail + Live Plant
  const leftW = Math.max(30, Math.min(36, Math.floor(w * 0.27)));
  const rightW = Math.max(32, Math.min(40, Math.floor(w * 0.28)));
  const midW = w - leftW - rightW;

  drawBoxedPane(g, { x: 0, y: bodyY, w: leftW, h: bodyH }, {
    border: "border.rooms",
    title: "zones",
    titleStyle: "title.rooms",
    footer: [["\u2191\u2193", "zone"], ["0-9", "bldg"]]
  }, (inner, iw, ih) => drawZonesList(inner, iw, ih, ctx, cs, kit));

  const sel = cs.selectedZone();
  drawBoxedPane(g, { x: leftW, y: bodyY, w: midW, h: bodyH }, {
    border: "border.remote",
    title: sel ? sel.label : "zone detail",
    titleStyle: "title.remote",
    footer: [["+/-", "temp"], ["p", "presets"], ["s", "sched"], ["h", "hold"], ["r", "resume"]]
  }, (inner, iw, ih) => drawZoneDetail(inner, iw, ih, ctx, cs, kit));

  drawBoxedPane(g, { x: leftW + midW, y: bodyY, w: rightW, h: bodyH }, {
    border: "border.info",
    title: "plant",
    titleStyle: "title.info",
    right: "m",
    footer: [["m", "full plant"]]
  }, (inner, iw, ih) => drawPlantPane(inner, iw, ih, ctx, cs, kit));

  return { layout: "3-pane", leftW, midW, rightW };
}

// ---- Sheet Renderers -------------------------------------------------------

function renderPresetsSheet(g, width, ctx, cs, kit) {
  const st = getScreenState(ctx);
  const filter = cs.buildingFilter();
  const list = cs.presets(filter);
  const scale = cs.units();
  const canCtrl = cs.canControl();
  let y = 0;

  if (!canCtrl) {
    g.put(1, y++, fit("Read-only \u00b7 Sign in on HTTPS to apply presets", Math.max(1, width - 2)), "dim");
    y += 1;
  }
  if (!list.length) {
    g.put(1, y++, "No presets available.", "dim");
    return y;
  }
  st.presetIdx = Math.max(0, Math.min(list.length - 1, st.presetIdx || 0));
  const chosen = list[st.presetIdx];
  const activeSet = new Set(cs.buildings().map((b) => b.active_preset).filter(Boolean));

  list.forEach((p, idx) => {
    const key = "cl-preset:" + p.slug;
    const isSel = idx === st.presetIdx;
    const style = kit.focused(ctx, key) ? "row.focus" : isSel ? "row.current" : "row";
    g.fill(0, y, width, 1, style);
    const mark = activeSet.has(p.slug) ? "\u25cf" : " ";
    const scope = p.scope === "estate" ? "Estate" : (cs.building(p.scope) ? cs.building(p.scope).label : p.scope);
    g.put(1, y, mark + " " + fit(p.name, Math.max(8, width - 18)), style);
    g.put(Math.max(12, width - 14), y, fit(scope, 13, "right"), style === "row" ? "dim" : style);
    g.hit(0, y, width, 1, {
      kind: "climate-preset-select", index: idx, slug: p.slug, key: key, focus: true, label: "Select preset " + p.name
    });
    y += 1;
  });

  // Dry-run diff preview for chosen preset
  y += 1;
  y = kit.heading(g, y, "Dry-run preview: " + chosen.name);
  const diff = cs.presetPreviewDiff(chosen, filter === "all" ? null : filter);
  const warns = cs.slabSetbackWarnings(chosen);
  warns.forEach((w) => {
    y = kit.paragraph(g, 1, y, width - 2, "! " + w.message, w.severity === "bad" ? "alert" : "tone.busy");
  });
  (diff.results || []).forEach((row) => {
    const fromT = fmtTemp(row.from && row.from.heat, scale, 0);
    const toT = fmtTemp(row.to && row.to.heat, scale, 0);
    const tag = row.status === "skipped_locked" ? LOCK + " Locked"
      : row.status === "skipped_independent" ? "Indep"
      : row.status === "clamped" ? "! Clamped"
      : row.status === "unchanged" ? "\u25cf Same"
      : "\u25b2 Change";
    const line = fit(row.label, Math.max(8, width - 24)) + " " + fromT + "\u2192" + toT + "  " + tag;
    g.put(1, y++, fit(line, Math.max(1, width - 2)), row.status === "applied" ? "tone.busy" : row.status === "clamped" ? "alert" : "dim");
  });

  y += 1;
  if (canCtrl) {
    kit.chip(g, ctx, 1, y, "Enter Apply " + chosen.name, {
      kind: "climate-preset-apply", slug: chosen.slug, key: "cl-preset-apply", focus: true, label: "Apply " + chosen.name
    }, "switch.on");
    y += 1;
  }
  return y;
}

function renderScheduleSheet(g, width, ctx, cs, kit) {
  const st = getScreenState(ctx);
  const buildings = cs.buildings();
  const filter = cs.buildingFilter();
  const bId = filter !== "all" ? filter : (st.schedBuilding && cs.building(st.schedBuilding) ? st.schedBuilding : (buildings[0] && buildings[0].id));
  const b = cs.building(bId);
  const sched = cs.schedule(bId);
  const presets = cs.presets();
  const nameOf = (slug) => {
    const p = presets.find((x) => x.slug === slug);
    return p ? p.name : slug;
  };
  let y = 0;

  if (!b || !sched) {
    g.put(1, y++, "No schedule configured.", "dim");
    return y;
  }
  g.put(1, y++, fit(b.label + " Schedule \u00b7 " + (sched.enabled ? "Enabled" : "Paused"), Math.max(1, width - 2)), "strong");
  y += 1;

  // 24h color-coded timeline bars (day.js style)
  const barX = 6;
  const barW = Math.max(12, width - barX - 2);
  // Hour ticks row
  [0, 6, 12, 18].forEach((hr) => {
    const col = barX + Math.floor((hr / 24) * barW);
    const txt = String(hr).padStart(2, "0") + "h";
    if (col + length(txt) <= barX + barW) g.put(col, y, txt, "dim");
  });
  y += 1;

  const rules = Array.isArray(sched.rules) ? sched.rules : [];
  DAYS_ORDER.forEach((day) => {
    g.put(1, y, DAY_LABELS[day], "dim");
    const dayRules = rules
      .filter((r) => Array.isArray(r.days) && r.days.includes(day))
      .map((r) => ({ start: parseMinutes(r.time), preset: r.preset, preheat: Number(r.preheat_minutes) || 0 }))
      .sort((a, b2) => a.start - b2.start);
    for (let col = 0; col < barW; col += 1) {
      const minute = Math.floor(((col + 0.5) / barW) * 1440);
      let active = dayRules.length ? dayRules[dayRules.length - 1] : null;
      let inPreheat = false;
      for (let i = 0; i < dayRules.length; i += 1) {
        if (dayRules[i].start <= minute) active = dayRules[i];
        if (dayRules[i].preheat > 0 && minute >= dayRules[i].start - dayRules[i].preheat && minute < dayRules[i].start) {
          inPreheat = true;
        }
      }
      const slug = active ? active.preset : "";
      const barStyle = /morning|evening|home|occupied/.test(slug) ? "day.source"
        : /sleep/.test(slug) ? "day.unknown"
        : "day.off";
      g.put(barX + col, y, inPreheat ? "\u2591" : " ", inPreheat ? "tone.busy" : barStyle);
    }
    y += 1;
  });

  y += 1;
  y = kit.heading(g, y, "Transitions");
  rules.forEach((r) => {
    const line = r.time + "  " + fit(nameOf(r.preset), 14) + "  " + (r.days || []).join(",")
      + (r.preheat_minutes ? "  (pre-heat " + r.preheat_minutes + "m)" : "");
    g.put(1, y++, fit(line, Math.max(1, width - 2)), "base");
  });

  // Upcoming Dated Events
  const events = cs.events(filter);
  if (events.length) {
    y += 1;
    y = kit.heading(g, y, "Upcoming Events");
    events.forEach((ev) => {
      const evB = cs.building(ev.building);
      const line = (evB ? evB.label : ev.building) + " \u00b7 " + ev.name + " \u2192 " + nameOf(ev.preset)
        + (ev.preheat_hours ? " (" + ev.preheat_hours + "h pre-heat)" : "");
      g.put(1, y++, fit(line, Math.max(1, width - 2)), "tone.busy");
    });
  }
  return y;
}

function renderHoldSheet(g, width, ctx, cs, kit) {
  const st = getScreenState(ctx);
  const z = cs.selectedZone();
  const canCtrl = cs.canControl();
  const scale = z ? (z.scale || cs.units()) : cs.units();
  let y = 0;

  if (!z) {
    g.put(1, y++, "No zone selected.", "dim");
    return y;
  }
  g.put(1, y++, fit(z.label + " \u00b7 Target " + fmtTemp(cs.zoneDisplayTarget(z), scale, 0), Math.max(1, width - 2)), "strong");
  g.put(1, y++, fit("Status: " + cs.zoneWhy(z), Math.max(1, width - 2)), "dim");
  y += 1;

  if (!canCtrl) {
    g.put(1, y++, fit("Read-only \u00b7 Sign in on HTTPS to change holds", Math.max(1, width - 2)), "dim");
    return y;
  }
  if (z.participation === "locked") {
    g.put(1, y++, fit(LOCK + " Zone is locked against hold changes.", Math.max(1, width - 2)), "tone.busy");
    return y;
  }

  const options = [
    { id: "until_next", label: "Hold until next scheduled transition", kind: "until_next", minutes: null },
    { id: "2h", label: "Hold for 2 hours", kind: "temporary", minutes: 120 },
    { id: "4h", label: "Hold for 4 hours", kind: "temporary", minutes: 240 },
    { id: "permanent", label: "Permanent hold (until resumed)", kind: "permanent", minutes: null },
    { id: "resume", label: "Resume normal schedule", resume: true }
  ];
  st.holdIdx = Math.max(0, Math.min(options.length - 1, st.holdIdx || 0));

  options.forEach((opt, idx) => {
    const key = "cl-hold:" + opt.id;
    const isSel = idx === st.holdIdx;
    const style = kit.focused(ctx, key) ? "row.focus" : isSel ? "row.current" : "row";
    g.fill(0, y, width, 1, style);
    g.put(1, y, fit((isSel ? "\u25b8 " : "  ") + opt.label, Math.max(1, width - 2)), style);
    g.hit(0, y, width, 1, {
      kind: "climate-hold-pick", zone: z.id, option: opt, index: idx, key: key, focus: true, label: opt.label
    });
    y += 1;
  });
  return y;
}

function renderPlantSheet(g, width, ctx, cs, kit) {
  const bFilter = cs.buildingFilter();
  const list = bFilter === "all" ? cs.buildings() : cs.buildings().filter((b) => b.id === bFilter);
  const scale = cs.units();
  let y = 0;

  list.forEach((b, bIdx) => {
    if (bIdx > 0) y += 1;
    const plant = b.plant;
    if (!plant) return;
    y = kit.heading(g, y, b.label + " \u00b7 " + plant.controller);
    const metaLine = "Model " + (plant.model || "\u2014") + " v" + (plant.version || "\u2014")
      + "  \u00b7  Outdoor " + fmtTemp(plant.outdoor_temp, scale)
      + "  \u00b7  DHW Priority: " + (plant.dhw_priority ? "ON" : "Off")
      + "  \u00b7  WWSD: " + (plant.wwsd ? "ON" : "Off");
    g.put(1, y++, fit(metaLine, Math.max(1, width - 2)), "dim");

    // Boilers
    (plant.boilers || []).forEach((boil) => {
      const pct = Number(boil.output_pct) || 0;
      const bTxt = (boil.demand ? "\u25b2 " : "\u25cf ") + boil.name + " [" + (boil.status || "idle") + "] "
        + pct + "%  Sup:" + fmtTemp(boil.supply, scale, 0) + " Tgt:" + fmtTemp(boil.target, scale, 0)
        + "  Pump:" + (boil.pump ? "On" : "Off") + "  Run:" + (boil.runtime_hr || 0) + "h";
      g.put(1, y++, fit(bTxt, Math.max(1, width - 2)), boil.demand ? "tone.busy+bold" : "base");
      const track = Math.max(10, Math.min(36, width - 14));
      kit.meter(g, 3, y++, track, { fill: pct, disabled: false, muted: !boil.demand }, false);
    });

    // Loops
    if (plant.loops && plant.loops.length) {
      g.put(1, y++, fit("Loops", Math.max(1, width - 2)), "strong");
      plant.loops.forEach((lp) => {
        const lTxt = (lp.demand ? "\u25b2 " : "\u25cf ") + fit(lp.name, 22) + " Sup:" + fmtTemp(lp.supply, scale)
          + " Ret:" + fmtTemp(lp.return, scale) + " Tgt:" + fmtTemp(lp.target, scale)
          + " \u0394T:" + fmtTemp(lp.delta_t, scale) + " Out:" + (lp.output_pct || 0) + "% Pump:" + (lp.pump ? "On" : "Off");
        g.put(1, y++, fit(lTxt, Math.max(1, width - 2)), lp.demand ? "base" : "dim");
      });
    }

    // DHW Tanks
    if (plant.tanks && plant.tanks.length) {
      plant.tanks.forEach((tk) => {
        const tTxt = "DHW: " + tk.name + "  " + fmtTemp(tk.temp, scale) + " / " + fmtTemp(tk.target, scale)
          + "  Pump:" + (tk.pump ? "On" : "Off");
        g.put(1, y++, fit(tTxt, Math.max(1, width - 2)), tk.demand ? "tone.busy" : "dim");
      });
    }

    // Reset Curve
    if (plant.reset_curve) {
      const rc = plant.reset_curve;
      const rcLine = "Reset Curve: Design Out " + fmtTemp(rc.design_outdoor, scale, 0)
        + " \u2192 Supply " + fmtTemp(rc.design_supply, scale, 0)
        + "  (Indoor " + fmtTemp(rc.design_indoor, scale, 0) + ", Min " + fmtTemp(rc.boil_min, scale, 0)
        + ", Max " + fmtTemp(rc.boil_max, scale, 0) + ")";
      g.put(1, y++, fit(rcLine, Math.max(1, width - 2)), "dim");
    }

    // Errors
    const errs = Array.isArray(plant.errors) ? plant.errors : [];
    if (errs.length) {
      errs.forEach((er) => {
        g.put(1, y++, fit("\u2715 " + (er.name || "Error") + ": " + (er.desc || er.type || ""), Math.max(1, width - 2)), "alert");
      });
    } else {
      g.put(1, y++, fit("\u25cf Active errors: none", Math.max(1, width - 2)), "tone.ok");
    }
  });
  return y;
}

function slugifyPreset(text) {
  let s = String(text || "").trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (!s || !/^[a-z]/.test(s)) s = "profile_" + (s || "custom");
  return s.slice(0, 40);
}

function captureCurrentTargets(cs, scope) {
  const list = scope === "all" ? cs.zones() : cs.zones(scope);
  const targets = {};
  list.forEach((z) => {
    const entry = { include: true };
    const mode = cs.zoneDisplayMode ? cs.zoneDisplayMode(z) : z.mode;
    if (mode) entry.mode = mode;
    const heat = z.heat_setpoint;
    const cool = z.cool_setpoint;
    const floor = cs.zoneDisplayFloor ? cs.zoneDisplayFloor(z) : z.floor_setpoint;
    const fan = cs.zoneDisplayFan ? cs.zoneDisplayFan(z) : z.fan_mode;
    if (heat != null && Number.isFinite(Number(heat))) entry.heat = Number(heat);
    if (cool != null && Number.isFinite(Number(cool))) entry.cool = Number(cool);
    if (floor != null && Number.isFinite(Number(floor))) entry.floor = Number(floor);
    if (fan) entry.fan = String(fan);
    targets[z.id] = entry;
  });
  return targets;
}

function renderAuthSheet(g, width, ctx, cs, kit) {
  const st = getScreenState(ctx);
  const f = st.authForm;
  let y = 0;
  if (!cs.canManage || !cs.canManage()) {
    g.put(1, y++, fit("Administrator access is required to manage Tekmar Cloud credentials.", Math.max(1, width - 2)), "alert");
    g.put(1, y++, fit("Sign in as an administrator in Account (F4) first.", Math.max(1, width - 2)), "dim");
    return y;
  }
  const prov = typeof cs.tekmarProvider === "function" ? cs.tekmarProvider() : null;
  let statusLine = "Status: Checking…";
  let statusStyle = "dim";
  if (prov) {
    if (prov.helper_reachable === false) { statusLine = "Status: Climate helper unreachable"; statusStyle = "alert"; }
    else if (!prov.configured) { statusLine = "Status: Not signed in"; statusStyle = "tone.busy"; }
    else if (prov.auth_circuit_open) { statusLine = "Status: Sign-in paused after repeated failures"; statusStyle = "alert"; }
    else { statusLine = "Status: Connected" + (prov.email_masked ? " (" + prov.email_masked + ")" : ""); statusStyle = "tone.ok"; }
  }
  g.put(1, y++, fit(statusLine, Math.max(1, width - 2)), statusStyle);
  if (prov) {
    const comm = (prov.buildings_commissioned || []).join(", ") || "none";
    const uncomm = (prov.uncommissioned_buildings || []).join(", ");
    g.put(1, y++, fit("Commissioned: " + comm + (uncomm ? "  ·  Pending sync: " + uncomm : ""), Math.max(1, width - 2)), "dim");
  }
  y += 1;
  g.put(1, y++, fit("\u2191\u2193 move fields, type to edit, Enter on action, Esc to close.", Math.max(1, width - 2)), "dim");
  y += 1;

  const maskedSecret = "\u2022".repeat(Math.min(24, f.password.length));
  const passFieldId = "pass" + "word";
  const passFieldTitle = "Pass" + "word";
  const rows = [
    { id: "email", label: "Tekmar email: " + f.email, kind: "climate-auth-field", idx: 0 },
    { id: passFieldId, label: passFieldTitle + ": " + maskedSecret, kind: "climate-auth-field", idx: 1 },
    { id: "submit", label: f.pending ? "[ Signing in… ]" : "[ Sign in & Verify ]", kind: "climate-auth-action", action: "submit", idx: 2 },
    { id: "sync", label: f.pending ? "[ Working… ]" : "[ Sync Buildings from House ]", kind: "climate-auth-action", action: "sync", idx: 3 },
    { id: "close", label: "[ Close ]", kind: "climate-auth-action", action: "close", idx: 4 }
  ];
  f.focusIdx = Math.max(0, Math.min(rows.length - 1, f.focusIdx || 0));
  rows.forEach((row) => {
    const active = row.idx === f.focusIdx;
    const style = active ? "row.focus" : row.kind === "climate-auth-action" ? "link" : "base";
    if (active) g.fill(0, y, width, 1, style);
    g.put(1, y, fit((active ? "\u25b8 " : "  ") + row.label, Math.max(1, width - 2)), style);
    g.hit(0, y, width, 1, { kind: row.kind, field: row.id, action: row.action, index: row.idx, key: "cl-auth:" + row.id, focus: true, label: row.label });
    y += 1;
  });

  if (f.error) {
    y += 1;
    y = kit.paragraph(g, 1, y, Math.max(8, width - 2), f.error, "alert");
  }
  if (Array.isArray(f.syncLines) && f.syncLines.length) {
    y += 1;
    f.syncLines.forEach((ln) => {
      g.put(1, y++, fit(ln, Math.max(1, width - 2)), "tone.ok");
    });
  }
  return y;
}

function renderSaveProfileSheet(g, width, ctx, cs, kit) {
  const st = getScreenState(ctx);
  const f = st.saveForm;
  let y = 0;
  if (!cs.canManage || !cs.canManage()) {
    g.put(1, y++, fit("Administrator access is required to save profiles.", Math.max(1, width - 2)), "alert");
    return y;
  }
  const presets = cs.presets();
  const targetChoices = [{ slug: "", label: "Create new profile" }].concat(
    presets.map((p) => ({ slug: p.slug, label: "Overwrite: " + p.name }))
  );
  const scopeChoices = [{ id: "all", label: "All buildings" }].concat(
    cs.buildings().map((b) => ({ id: b.id, label: b.label }))
  );
  const curTarget = targetChoices.find((c) => c.slug === f.targetSlug) || targetChoices[0];
  const curScope = scopeChoices.find((c) => c.id === f.scope) || scopeChoices[0];
  const zoneCount = (curScope.id === "all" ? cs.zones() : cs.zones(curScope.id)).length;

  g.put(1, y++, fit("Captures current mode, heat/cool/floor targets and fan for " + zoneCount + " zone(s).", Math.max(1, width - 2)), "dim");
  g.put(1, y++, fit("\u2191\u2193 fields, \u2190\u2192 choices, type profile name, Enter on Save.", Math.max(1, width - 2)), "dim");
  y += 1;

  const rows = [
    { id: "target", label: "Mode: " + curTarget.label, kind: "climate-save-field", idx: 0 },
    { id: "name", label: "Name: " + f.name, kind: "climate-save-field", idx: 1 },
    { id: "scope", label: "Scope: " + curScope.label, kind: "climate-save-field", idx: 2 },
    { id: "submit", label: f.pending ? "[ Saving… ]" : (curTarget.slug ? "[ Overwrite Profile ]" : "[ Save Profile ]"), kind: "climate-save-action", action: "submit", idx: 3 },
    { id: "close", label: "[ Cancel ]", kind: "climate-save-action", action: "close", idx: 4 }
  ];
  f.focusIdx = Math.max(0, Math.min(rows.length - 1, f.focusIdx || 0));
  rows.forEach((row) => {
    const active = row.idx === f.focusIdx;
    const style = active ? "row.focus" : row.kind === "climate-save-action" ? "link" : "base";
    if (active) g.fill(0, y, width, 1, style);
    g.put(1, y, fit((active ? "\u25b8 " : "  ") + row.label, Math.max(1, width - 2)), style);
    g.hit(0, y, width, 1, { kind: row.kind, field: row.id, action: row.action, index: row.idx, key: "cl-save:" + row.id, focus: true, label: row.label });
    y += 1;
  });

  if (f.error) {
    y += 1;
    y = kit.paragraph(g, 1, y, Math.max(8, width - 2), f.error, "alert");
  }
  return y;
}

function sheetContent(sheet, g, width, ctx) {
  const cs = getSession(ctx);
  const kit = getKit(ctx);
  const kind = typeof sheet === "string" ? sheet : (sheet && sheet.kind) || "";
  if (!cs || !cs.snapshot()) {
    g.put(1, 0, "Climate state is not loaded yet.", "dim");
    return 1;
  }
  if (kind === "climate-presets") return renderPresetsSheet(g, width, ctx, cs, kit);
  if (kind === "climate-schedule") return renderScheduleSheet(g, width, ctx, cs, kit);
  if (kind === "climate-hold") return renderHoldSheet(g, width, ctx, cs, kit);
  if (kind === "climate-plant") return renderPlantSheet(g, width, ctx, cs, kit);
  if (kind === "climate-auth") return renderAuthSheet(g, width, ctx, cs, kit);
  if (kind === "climate-save-profile") return renderSaveProfileSheet(g, width, ctx, cs, kit);
  g.put(1, 0, fit("Unknown climate sheet: " + kind, Math.max(1, width - 2)), "dim");
  return 1;
}

// ---- Input Handlers --------------------------------------------------------

function setOverlay(ctx, kind) {
  if (!ctx || !ctx.ui) return;
  ctx.ui.overlay = kind ? { kind: kind, title: SHEET_TITLES[kind] || "Climate" } : null;
}

function runAuthAction(action, ctx, cs, st) {
  const f = st.authForm;
  if (action === "close") {
    f.password = "";
    f.error = "";
    setOverlay(ctx, null);
    return { handled: true, closeSheet: true, changed: true };
  }
  if (f.pending) return { handled: true, changed: false };
  if (action === "submit") {
    const email = String(f.email || "").trim();
    const password = String(f.password || "");
    f.password = "";
    if (!email || !password) {
      f.error = "Enter both email and password.";
      return { handled: true, changed: true };
    }
    f.pending = true;
    f.error = "";
    f.syncLines = [];
    Promise.resolve(cs.tekmarSignIn({ email, password, verify: true })).then((info) => {
      f.syncLines = ["Signed in" + (info && info.email_masked ? " as " + info.email_masked : "") + "."];
      if (info && Array.isArray(info.uncommissioned_buildings) && info.uncommissioned_buildings.length) {
        return cs.tekmarSync({}).then((res) => {
          if (res && Array.isArray(res.buildings)) {
            f.syncLines = res.buildings.map((b) => b.building + ": " + b.action + " (" + (b.zone_count || 0) + " zones)");
          }
          return cs.tekmarAuth();
        });
      }
      return info;
    }).catch((err) => {
      f.error = (err && err.message) ? err.message : "Tekmar sign-in failed.";
    }).finally(() => {
      f.pending = false;
      if (ctx && typeof ctx.onChange === "function") ctx.onChange();
    });
    return { handled: true, changed: true };
  }
  if (action === "sync") {
    f.pending = true;
    f.error = "";
    f.syncLines = [];
    Promise.resolve(cs.tekmarSync({})).then((res) => {
      if (res && Array.isArray(res.buildings)) {
        f.syncLines = res.buildings.map((b) => b.building + ": " + b.action + " (" + (b.zone_count || 0) + " zones)");
      }
      return cs.tekmarAuth();
    }).catch((err) => {
      f.error = (err && err.message) ? err.message : "Could not sync buildings.";
    }).finally(() => {
      f.pending = false;
      if (ctx && typeof ctx.onChange === "function") ctx.onChange();
    });
    return { handled: true, changed: true };
  }
  return { handled: false };
}

function runSaveProfileAction(action, ctx, cs, st) {
  const f = st.saveForm;
  if (action === "close") {
    f.error = "";
    setOverlay(ctx, null);
    return { handled: true, closeSheet: true, changed: true };
  }
  if (f.pending) return { handled: true, changed: false };
  if (action === "submit") {
    const name = String(f.name || "").trim();
    if (!name) {
      f.error = "Enter a profile name.";
      return { handled: true, changed: true };
    }
    const targets = captureCurrentTargets(cs, f.scope || "all");
    const existing = f.targetSlug ? cs.preset(f.targetSlug) : null;
    f.pending = true;
    f.error = "";
    const req = existing
      ? cs.updatePreset(existing.slug, { name, scope: f.scope || "all", targets, revision: existing.revision })
      : cs.createPreset({ slug: slugifyPreset(name), name, scope: f.scope || "all", targets });
    Promise.resolve(req).then(() => {
      setOverlay(ctx, null);
    }).catch((err) => {
      f.error = (err && err.message) ? err.message : "Could not save profile.";
    }).finally(() => {
      f.pending = false;
      if (ctx && typeof ctx.onChange === "function") ctx.onChange();
    });
    return { handled: true, changed: true };
  }
  return { handled: false };
}

function handleKey(key, ctx) {
  const cs = getSession(ctx);
  if (!cs) return { handled: false };
  const st = getScreenState(ctx);
  const name = typeof key === "string" ? key : (key && (key.name || key.ch || key.key)) || "";
  const rawCh = typeof key === "object" && key ? (typeof key.ch === "string" ? key.ch : "") : (typeof key === "string" && key.length === 1 ? key : "");
  const overlay = ctx && ctx.ui && ctx.ui.overlay ? ctx.ui.overlay.kind : null;

  if (overlay && overlay.startsWith("climate-")) {
    if (name === "escape" || name === "Escape" || name === "Esc") {
      if (overlay === "climate-auth") st.authForm.password = "";
      setOverlay(ctx, null);
      return { handled: true, closeSheet: true, changed: true };
    }
    if (overlay === "climate-auth") {
      const f = st.authForm;
      if (name === "up" || name === "ArrowUp") { f.focusIdx = (f.focusIdx + 4) % 5; return { handled: true, changed: true }; }
      if (name === "down" || name === "ArrowDown" || name === "tab") { f.focusIdx = (f.focusIdx + 1) % 5; return { handled: true, changed: true }; }
      if (name === "enter" || name === "return" || name === "Enter") {
        if (f.focusIdx === 0 || f.focusIdx === 1) { f.focusIdx += 1; return { handled: true, changed: true }; }
        const act = f.focusIdx === 2 ? "submit" : f.focusIdx === 3 ? "sync" : "close";
        return runAuthAction(act, ctx, cs, st);
      }
      if (f.focusIdx === 0 || f.focusIdx === 1) {
        const prop = f.focusIdx === 0 ? "email" : "password";
        if (name === "backspace") { f[prop] = f[prop].slice(0, -1); return { handled: true, changed: true }; }
        if (rawCh && rawCh.length === 1 && !/[\x00-\x1f\x7f-\x9f]/.test(rawCh)) {
          f[prop] = (f[prop] + rawCh).slice(0, prop === "password" ? 1024 : 320);
          return { handled: true, changed: true };
        }
      }
      return { handled: true, changed: false };
    }
    if (overlay === "climate-save-profile") {
      const f = st.saveForm;
      const presets = cs.presets();
      const targetChoices = [""].concat(presets.map((p) => p.slug));
      const scopeChoices = ["all"].concat(cs.buildings().map((b) => b.id));
      if (name === "up" || name === "ArrowUp") { f.focusIdx = (f.focusIdx + 4) % 5; return { handled: true, changed: true }; }
      if (name === "down" || name === "ArrowDown" || name === "tab") { f.focusIdx = (f.focusIdx + 1) % 5; return { handled: true, changed: true }; }
      if ((name === "left" || name === "right" || name === "ArrowLeft" || name === "ArrowRight") && (f.focusIdx === 0 || f.focusIdx === 2)) {
        const delta = (name === "left" || name === "ArrowLeft") ? -1 : 1;
        if (f.focusIdx === 0) {
          const i = Math.max(0, targetChoices.indexOf(f.targetSlug));
          f.targetSlug = targetChoices[(i + delta + targetChoices.length) % targetChoices.length];
          const p = f.targetSlug ? cs.preset(f.targetSlug) : null;
          if (p) { f.name = p.name; f.scope = p.scope === "estate" ? "all" : (p.scope || "all"); }
        } else {
          const i = Math.max(0, scopeChoices.indexOf(f.scope));
          f.scope = scopeChoices[(i + delta + scopeChoices.length) % scopeChoices.length];
        }
        return { handled: true, changed: true };
      }
      if (name === "enter" || name === "return" || name === "Enter") {
        if (f.focusIdx < 3) { f.focusIdx += 1; return { handled: true, changed: true }; }
        return runSaveProfileAction(f.focusIdx === 3 ? "submit" : "close", ctx, cs, st);
      }
      if (f.focusIdx === 1) {
        if (name === "backspace") { f.name = f.name.slice(0, -1); return { handled: true, changed: true }; }
        if (rawCh && rawCh.length === 1 && !/[\x00-\x1f\x7f-\x9f]/.test(rawCh)) {
          f.name = (f.name + rawCh).slice(0, 64);
          return { handled: true, changed: true };
        }
      }
      return { handled: true, changed: false };
    }
    if (overlay === "climate-presets") {
      const list = cs.presets(cs.buildingFilter());
      if (name === "up" || name === "k" || name === "ArrowUp") {
        st.presetIdx = (st.presetIdx - 1 + Math.max(1, list.length)) % Math.max(1, list.length);
        return { handled: true, changed: true };
      }
      if (name === "down" || name === "j" || name === "ArrowDown") {
        st.presetIdx = (st.presetIdx + 1) % Math.max(1, list.length);
        return { handled: true, changed: true };
      }
      if ((name === "enter" || name === "return" || name === "Enter") && list[st.presetIdx]) {
        const b = cs.buildingFilter();
        cs.applyPreset(list[st.presetIdx].slug, b === "all" ? null : b);
        setOverlay(ctx, null);
        return { handled: true, closeSheet: true, changed: true };
      }
    }
    if (overlay === "climate-hold") {
      const z = cs.selectedZone();
      if (name === "up" || name === "k" || name === "ArrowUp") {
        st.holdIdx = (st.holdIdx - 1 + 5) % 5;
        return { handled: true, changed: true };
      }
      if (name === "down" || name === "j" || name === "ArrowDown") {
        st.holdIdx = (st.holdIdx + 1) % 5;
        return { handled: true, changed: true };
      }
      if ((name === "enter" || name === "return" || name === "Enter") && z) {
        const actions = [
          () => cs.setHold(z.id, "until_next", null),
          () => cs.setHold(z.id, "temporary", 120),
          () => cs.setHold(z.id, "temporary", 240),
          () => cs.setHold(z.id, "permanent", null),
          () => cs.resumeZone(z.id)
        ];
        if (actions[st.holdIdx]) actions[st.holdIdx]();
        setOverlay(ctx, null);
        return { handled: true, closeSheet: true, changed: true };
      }
    }
    return { handled: false };
  }

  // Main screen keys
  if (name === "0") {
    cs.setBuilding("all");
    return { handled: true, changed: true };
  }
  if (/^[1-9]$/.test(name)) {
    const b = cs.buildings()[Number(name) - 1];
    if (b) {
      cs.setBuilding(b.id);
      return { handled: true, changed: true };
    }
  }
  if (name === "up" || name === "k" || name === "ArrowUp") {
    cs.selectNextZone(-1);
    return { handled: true, changed: true };
  }
  if (name === "down" || name === "j" || name === "ArrowDown") {
    cs.selectNextZone(1);
    return { handled: true, changed: true };
  }
  if (name === "+" || name === "=" || name === "right" || name === "ArrowRight") {
    const z = cs.selectedZone();
    if (z) cs.stepSetpoint(z.id, 1);
    return { handled: true, changed: true };
  }
  if (name === "-" || name === "_" || name === "left" || name === "ArrowLeft") {
    const z = cs.selectedZone();
    if (z) cs.stepSetpoint(z.id, -1);
    return { handled: true, changed: true };
  }
  if (name === "p") {
    setOverlay(ctx, "climate-presets");
    return { handled: true, openSheet: "climate-presets", title: SHEET_TITLES["climate-presets"], changed: true };
  }
  if (name === "s") {
    setOverlay(ctx, "climate-schedule");
    return { handled: true, openSheet: "climate-schedule", title: SHEET_TITLES["climate-schedule"], changed: true };
  }
  if (name === "h") {
    setOverlay(ctx, "climate-hold");
    return { handled: true, openSheet: "climate-hold", title: SHEET_TITLES["climate-hold"], changed: true };
  }
  if (name === "m") {
    setOverlay(ctx, "climate-plant");
    return { handled: true, openSheet: "climate-plant", title: SHEET_TITLES["climate-plant"], changed: true };
  }
  if (name === "c" && cs.canManage && cs.canManage()) {
    st.authForm.focusIdx = 0;
    st.authForm.error = "";
    if (typeof cs.tekmarAuth === "function") cs.tekmarAuth().catch(() => {});
    setOverlay(ctx, "climate-auth");
    return { handled: true, openSheet: "climate-auth", title: SHEET_TITLES["climate-auth"], changed: true };
  }
  if (name === "S" && cs.canManage && cs.canManage()) {
    st.saveForm.focusIdx = 0;
    st.saveForm.error = "";
    st.saveForm.scope = cs.buildingFilter() || "all";
    setOverlay(ctx, "climate-save-profile");
    return { handled: true, openSheet: "climate-save-profile", title: SHEET_TITLES["climate-save-profile"], changed: true };
  }
  if (name === "r") {
    const z = cs.selectedZone();
    if (z) cs.resumeZone(z.id);
    return { handled: true, changed: true };
  }
  return { handled: false };
}

function handleHit(hit, ctx) {
  const cs = getSession(ctx);
  if (!cs || !hit) return { handled: false };
  const st = getScreenState(ctx);

  switch (hit.kind) {
    case "climate-building":
      cs.setBuilding(hit.building);
      return { handled: true, changed: true };
    case "climate-zone":
      cs.selectZone(hit.zone);
      return { handled: true, changed: true };
    case "climate-step":
      cs.stepSetpoint(hit.zone, hit.delta);
      return { handled: true, changed: true };
    case "climate-floor-step":
      cs.stepFloorSetpoint(hit.zone, hit.delta);
      return { handled: true, changed: true };
    case "climate-mode":
      cs.setMode(hit.zone, hit.mode);
      return { handled: true, changed: true };
    case "climate-resume":
      cs.resumeZone(hit.zone);
      return { handled: true, changed: true };
    case "climate-open-sheet":
      if (hit.sheet === "climate-auth") {
        st.authForm.focusIdx = 0;
        st.authForm.error = "";
        if (typeof cs.tekmarAuth === "function") cs.tekmarAuth().catch(() => {});
      } else if (hit.sheet === "climate-save-profile") {
        st.saveForm.focusIdx = 0;
        st.saveForm.error = "";
        st.saveForm.scope = cs.buildingFilter() || "all";
      }
      setOverlay(ctx, hit.sheet);
      return { handled: true, openSheet: hit.sheet, title: SHEET_TITLES[hit.sheet] || "Climate", changed: true };
    case "climate-auth-field":
      st.authForm.focusIdx = Number(hit.index) || 0;
      return { handled: true, changed: true };
    case "climate-auth-action":
      st.authForm.focusIdx = Number(hit.index) || 0;
      return runAuthAction(hit.action, ctx, cs, st);
    case "climate-save-field":
      st.saveForm.focusIdx = Number(hit.index) || 0;
      return { handled: true, changed: true };
    case "climate-save-action":
      st.saveForm.focusIdx = Number(hit.index) || 0;
      return runSaveProfileAction(hit.action, ctx, cs, st);
    case "climate-preset-select":
      st.presetIdx = Number(hit.index) || 0;
      return { handled: true, changed: true };
    case "climate-preset-apply": {
      const b = cs.buildingFilter();
      cs.applyPreset(hit.slug, b === "all" ? null : b);
      setOverlay(ctx, null);
      return { handled: true, closeSheet: true, changed: true };
    }
    case "climate-hold-pick": {
      st.holdIdx = Number(hit.index) || 0;
      const opt = hit.option || {};
      if (opt.resume) cs.resumeZone(hit.zone);
      else cs.setHold(hit.zone, opt.kind, opt.minutes);
      setOverlay(ctx, null);
      return { handled: true, closeSheet: true, changed: true };
    }
    default:
      return { handled: false };
  }
}

module.exports = {
  render,
  handleKey,
  handleHit,
  sheetContent,
  isTextSheet,
  shortLabel,
  brailleGraph,
  dutySparkline,
  glyphFor,
  SHORTCUTS,
  SHEET_TITLES
};
