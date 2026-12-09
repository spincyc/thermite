/*
 * Dedicated Terminal TUI Appliances screen & sheets, mirroring
 * tui/remote/climate-screen.js.
 *
 * Exports:
 *   shortLabel: "Appl"
 *   SHORTCUTS
 *   SHEET_TITLES
 *   isTextSheet(kind)
 *   render(g, width, height, ctx)
 *   sheetContent(sheet, g, width, ctx)
 *   handleHit(hit, ctx)
 *   handleKey(key, ctx)
 *   brailleGraph(tempSeries, targetSeries, cols, rows)
 *   glyphFor(meta)
 */
"use strict";

const { Grid, box, fit, wrap, length } = require("./grid");
const { METER } = require("./styles");

const shortLabel = "Appl";

const EIGHTHS = ["\u258f", "\u258e", "\u258d", "\u258c", "\u258b", "\u258a", "\u2589", "\u2588"];
const BRAILLE_LEFT = [0x01, 0x02, 0x04, 0x40];
const BRAILLE_RIGHT = [0x08, 0x10, 0x20, 0x80];

const SHEET_TITLES = {
  "appliances-modes": "Appliance modes",
  "appliances-auth": "Liebherr Cloud"
};

const TEXT_SHEETS = new Set(["appliances-auth"]);

function isTextSheet(kind) {
  return Boolean(kind && TEXT_SHEETS.has(kind));
}

const SHORTCUTS = [
  [["\u2191\u2193", "j/k"], "Zone"],
  [["+", "\u2212"], "Target \u00b11\u00b0"],
  [["1-9"], "Appliance"],
  [["s"], "SuperCool / SuperFrost"],
  [["i"], "IceMaker"],
  [["m"], "Modes"],
  [["c"], "Liebherr auth"],
  [["r"], "Refresh"]
];

// ---- Helpers & KIT fallbacks -----------------------------------------------

function getSession(ctx) {
  if (!ctx) return null;
  if (ctx.appliancesSession) return ctx.appliancesSession;
  if (ctx.appliances && typeof ctx.appliances.appliances === "function") return ctx.appliances;
  if (ctx.appliances && ctx.appliances.session) return ctx.appliances.session;
  if (ctx.session && typeof ctx.session.appliances === "function") return ctx.session;
  return null;
}

function getScreenState(ctx) {
  const empty = () => ({
    modeIdx: 0,
    authForm: { focusIdx: 0, apiKey: "", pending: false, error: "", syncLines: [] }
  });
  if (!ctx) return empty();
  if (!ctx.appliancesState) ctx.appliancesState = empty();
  if (!ctx.appliancesState.authForm) ctx.appliancesState.authForm = empty().authForm;
  return ctx.appliancesState;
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

function modeText(val, scale) {
  if (val === null || val === undefined || val === "") return "\u2014";
  const sharedSession = globalThis.AppliancesSession;
  if (sharedSession && typeof sharedSession.modeLabel === "function") {
    return sharedSession.modeLabel(val, scale);
  }
  const raw = String(val).trim();
  const useF = String(scale || "").replace("\u00b0", "").trim().toUpperCase().startsWith("F");
  const bio = useF
    ? { ZERO_ZERO: "32\u00b0 / 32\u00b0F", MINUS_TWO_ZERO: "28\u00b0 / 32\u00b0F", ZERO_MINUS_TWO: "32\u00b0 / 28\u00b0F", MINUS_TWO_MINUS_TWO: "28\u00b0 / 28\u00b0F" }
    : { ZERO_ZERO: "0\u00b0 / 0\u00b0C", MINUS_TWO_ZERO: "-2\u00b0 / 0\u00b0C", ZERO_MINUS_TWO: "0\u00b0 / -2\u00b0C", MINUS_TWO_MINUS_TWO: "-2\u00b0 / -2\u00b0C" };
  const map = Object.assign({ OFF: "Off", ON: "On", LOW: "Low", MEDIUM: "Medium", HIGH: "High", MAX_ICE: "Max Ice" }, bio);
  return map[raw.toUpperCase()] || raw.replace(/_/g, " ");
}

function glyphFor(meta) {
  if (!meta) return { glyph: "\u25cf", style: "dim" };
  switch (meta.code) {
    case "boost": return { glyph: "\u2744", style: "badge" };
    case "alarm":
    case "error":
    case "offline":
    case "unavailable": return { glyph: "\u2715", style: "alert" };
    case "stale": return { glyph: "\u25cc", style: "dim" };
    case "pending":
    case "initializing": return { glyph: "\u27f3", style: "tone.busy" };
    case "uncommissioned":
    case "indeterminate": return { glyph: "!", style: "tone.busy+bold" };
    default: return { glyph: "\u25cf", style: "tone.ok" };
  }
}

// ---- Braille 24h Trend Graph -----------------------------------------------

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

function brailleGraph(tempSeries, targetSeries, cols, rows) {
  const c = Math.max(4, Math.floor(cols));
  const r = Math.max(2, Math.floor(rows));
  const temp = extractSeries(tempSeries);
  const tgt = extractSeries(targetSeries);
  const all = temp.concat(tgt);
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

  if (tgt.length) {
    for (let px = 0; px < pxW; px += 2) {
      const idx = tgt.length === 1 ? 0 : (px / (pxW - 1)) * (tgt.length - 1);
      const v = tgt[Math.round(idx)];
      const py = Math.round((1 - (v - min) / span) * (pxH - 1));
      setPx(px, py);
    }
  }
  if (temp.length) {
    let prevY = null;
    for (let px = 0; px < pxW; px += 1) {
      const idx = temp.length === 1 ? 0 : (px / (pxW - 1)) * (temp.length - 1);
      const lo = Math.floor(idx);
      const hi = Math.min(temp.length - 1, lo + 1);
      const frac = idx - lo;
      const v = temp[lo] + (temp[hi] - temp[lo]) * frac;
      const py = Math.round((1 - (v - min) / span) * (pxH - 1));
      setPx(px, py);
      if (prevY !== null && Math.abs(py - prevY) > 1) {
        const step = py > prevY ? 1 : -1;
        for (let y = prevY + step; y !== py; y += step) setPx(px, y);
      }
      prevY = py;
    }
  }

  const lines = cells.map((rowArr) => {
    let s = "";
    for (let col = 0; col < c; col += 1) s += String.fromCharCode(0x2800 | rowArr[col]);
    return s;
  });
  return { lines, min, max };
}

// ---- Pane Renderers --------------------------------------------------------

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

function drawSummaryStrip(g, width, ctx, s) {
  g.fill(0, 0, width, 1, "header");
  if (!s || !s.snapshot()) {
    g.put(1, 0, fit("Appliances \u00b7 Loading\u2026", Math.max(1, width - 2)), "header.dim");
    return;
  }
  const sum = s.summary();
  const left = "Appliances \u00b7 " + sum.applianceCount + " unit" + (sum.applianceCount === 1 ? "" : "s")
    + " \u00b7 " + sum.zoneCount + " zone" + (sum.zoneCount === 1 ? "" : "s")
    + (sum.boostCount > 0 ? " \u00b7 " + sum.boostCount + " boost" : "");

  const rightParts = [];
  if (!s.canControl()) rightParts.push("RO");
  const prov = typeof s.liebherrProvider === "function" ? s.liebherrProvider() : null;
  if (s.canManage && s.canManage() && prov && (prov.needs_auth || prov.needs_sync)) {
    rightParts.push("Cloud!");
  }
  if (sum.offlineCount > 0) rightParts.push("Off:" + sum.offlineCount);
  if (sum.faultCount > 0) rightParts.push("!" + sum.faultCount);
  const rightText = rightParts.length ? " " + rightParts.join("  ") + " " : "";
  const rightW = length(rightText);

  g.put(1, 0, fit(left, Math.max(4, width - rightW - 2)), "header.title");
  if (rightText && width - rightW >= 2) {
    g.put(width - rightW, 0, rightText, (sum.faultCount > 0 || sum.offlineCount > 0) ? "alert" : "header.title");
  }
}

function drawCompartmentTable(g, w, h, ctx, s, kit) {
  const entries = s.flatZones();
  const sel = s.selectedEntry();
  if (!entries.length) {
    g.put(1, 0, fit("No appliances configured (run: thermite appliances setup)", Math.max(1, w - 2)), "dim");
    return;
  }
  let y = 0;
  let lastAppId = null;
  for (let i = 0; i < entries.length && y < h; i += 1) {
    const entry = entries[i];
    const app = entry.appliance;
    const z = entry.zone;
    if (app.id !== lastAppId) {
      lastAppId = app.id;
      const appMeta = s.applianceStatusMeta(app);
      const gl = glyphFor(appMeta);
      const headerTxt = gl.glyph + " " + (app.label || app.id)
        + (app.model ? " \u00b7 " + app.model : "")
        + " [" + appMeta.text + "]";
      g.put(1, y, fit(headerTxt, Math.max(1, w - 2)), appMeta.tone === "bad" ? "alert" : "dim");
      y += 1;
      if (y >= h) break;
    }

    const scale = z.unit || app.scale || s.units();
    const zMeta = s.zoneStatusMeta(app, z);
    const gl = glyphFor(zMeta);
    const dir = s.zoneThermalDirection(app, z);
    const arrow = dir === "down" ? "\u2193" : dir === "up" ? "\u2191" : "\u2192";
    const tempStr = fmtTemp(z.temp, scale);
    const tgtStr = fmtTemp(s.zoneDisplayTarget(app, z), scale, 0);
    const pairStr = tempStr + arrow + tgtStr;
    const showStatus = w >= 42;
    const stStr = showStatus ? " " + fit(zMeta.text, Math.min(14, Math.floor(w * 0.28))).trimEnd() : "";
    const rightBlock = pairStr + stStr;
    const rightW = length(rightBlock);
    const nameW = Math.max(5, w - 4 - rightW - 1);

    const hitKey = "appliances-zone:" + entry.key;
    const isSel = sel && sel.key === entry.key;
    const rowStyle = kit.focused(ctx, hitKey) ? "row.focus" : isSel ? "row.current" : "row";
    g.fill(0, y, w, 1, rowStyle);
    if (rowStyle === "row.current") g.put(0, y, "\u258e", "row.mark");

    const zName = z.label || z.name || ("Zone " + z.zone_id);
    g.put(1, y, gl.glyph, rowStyle === "row.focus" ? rowStyle : gl.style);
    g.put(3, y, fit(zName, nameW), rowStyle);
    const rx = Math.max(3 + nameW, w - rightW - 1);
    const maxR = Math.min(rightW, Math.max(1, w - 4));
    if (rowStyle === "row" && length(pairStr) <= maxR) {
      let cx = g.put(rx, y, tempStr, "base");
      const arrowStyle = dir === "down" ? "badge" : dir === "up" ? "tone.busy+bold" : "dim";
      cx = g.put(cx, y, arrow, arrowStyle);
      cx = g.put(cx, y, tgtStr, "base");
      if (stStr && cx < rx + maxR) {
        g.put(cx, y, fit(stStr, rx + maxR - cx), zMeta.tone === "bad" ? "alert" : zMeta.tone === "cool" ? "badge" : "dim");
      }
    } else {
      g.put(rx, y, fit(rightBlock, maxR), rowStyle === "row" ? "base" : rowStyle);
    }

    g.hit(0, y, w, 1, {
      kind: "appliances-zone",
      zoneKey: entry.key,
      key: hitKey,
      focus: true,
      label: (app.label || app.id) + " " + zName + " " + tempStr + " target " + tgtStr
    });
    y += 1;
  }
}

function drawDetailPane(g, w, h, ctx, s, kit) {
  const entry = s.selectedEntry();
  if (!entry) {
    g.put(1, 0, fit("Select an appliance compartment", Math.max(1, w - 2)), "dim");
    return;
  }
  const app = entry.appliance;
  const z = entry.zone;
  const scale = z.unit || app.scale || s.units();
  const appMeta = s.applianceStatusMeta(app);
  const zMeta = s.zoneStatusMeta(app, z);
  const gl = glyphFor(appMeta);
  const dispTarget = s.zoneDisplayTarget(app, z);
  const writable = s.applianceCanControl(app);
  let y = 0;

  // Title + status
  const head = gl.glyph + " " + (app.label || app.id) + " \u00b7 " + (z.label || z.name || ("Zone " + z.zone_id)) + "  [" + zMeta.text + "]";
  g.put(1, y++, fit(head, Math.max(1, w - 2)), appMeta.tone === "bad" ? "alert" : "strong");
  if (y >= h) return;

  const metaLine = [app.room_label || app.room, app.model, app.device_type].filter(Boolean).join(" \u00b7 ");
  if (metaLine) {
    g.put(1, y++, fit(metaLine, Math.max(1, w - 2)), "dim");
    if (y >= h) return;
  }

  if (!s.canControl()) {
    g.put(1, y++, fit("Read-only \u00b7 Sign in on HTTPS to adjust appliances", Math.max(1, w - 2)), "dim");
    if (y >= h) return;
  } else if (app.writes_enabled === false) {
    g.put(1, y++, fit("Read-only appliance (writes disabled)", Math.max(1, w - 2)), "dim");
    if (y >= h) return;
  }

  // Temp + interactive target stepper chips
  const curStr = "Now " + fmtTemp(z.temp, scale) + "  Tgt ";
  const tgtStr = fmtTemp(dispTarget, scale, 0);
  let x = g.put(1, y, fit(curStr, Math.min(length(curStr), Math.max(1, w - 2))), "base");
  if (writable && x + length(tgtStr) + 8 < w) {
    x = kit.chip(g, ctx, x, y, "\u2212", {
      kind: "appliances-step", applianceId: app.id, zoneId: z.zone_id, delta: -1,
      key: "ap-down:" + entry.key, focus: true, label: "Lower target (-)"
    }, "key") + 1;
    x = g.put(x, y, tgtStr, "strong") + 1;
    x = kit.chip(g, ctx, x, y, "+", {
      kind: "appliances-step", applianceId: app.id, zoneId: z.zone_id, delta: 1,
      key: "ap-up:" + entry.key, focus: true, label: "Raise target (+)"
    }, "key");
  } else if (x + length(tgtStr) < w) {
    g.put(x, y, tgtStr, "strong");
  }
  y += 1;
  if (y >= h) return;

  // Range meter
  const lo = z.min != null ? Number(z.min) : 0;
  const hi = z.max != null ? Number(z.max) : 65;
  const pct = z.temp != null ? Math.max(0, Math.min(100, ((Number(z.temp) - lo) / Math.max(1, hi - lo)) * 100)) : 0;
  const meterTrack = Math.max(8, Math.min(26, w - 22));
  g.put(1, y, "Range ", "meter.label");
  kit.meter(g, 7, y, meterTrack, { fill: pct, disabled: z.temp == null, muted: false }, false);
  const rngRead = fmtTemp(lo, scale, 0) + ".." + fmtTemp(hi, scale, 0);
  g.put(8 + meterTrack, y, fit(rngRead, Math.min(length(rngRead), Math.max(1, w - meterTrack - 9))), "dim");
  y += 1;
  if (y >= h) return;

  // Modes summary line
  const caps = s.applianceCapabilities(app);
  if (caps.length) {
    const modeParts = caps.map((c) => {
      if (c.kind === "toggle") return c.label + ":" + (c.value ? "ON" : "Off");
      if (c.kind === "select") return c.label + ":" + modeText(c.value, scale);
      return c.label + ":" + c.value + "/" + c.max;
    });
    y = kit.paragraph(g, 1, y, Math.max(8, w - 2), modeParts.join("  \u00b7  "), "dim");
    if (y >= h) return;
  }

  // Admin Liebherr Cloud notice
  const prov = typeof s.liebherrProvider === "function" ? s.liebherrProvider() : null;
  if (s.canManage && s.canManage() && prov && (prov.needs_auth || prov.needs_sync) && y < h - 3) {
    const notice = prov.needs_auth
      ? "! Liebherr Cloud HomeAPI key required \u2014 press c"
      : "! Liebherr appliances need sync \u2014 press c";
    g.put(1, y++, fit(notice, Math.max(1, w - 2)), "alert", {
      kind: "appliances-open-sheet", sheet: "appliances-auth", key: "ap-open:auth-banner", focus: true, label: "Liebherr Cloud"
    });
  }

  // Appliance fault/stale banners
  if (appMeta.banners && appMeta.banners.length && y < h - 3) {
    const first = appMeta.banners[0];
    g.put(1, y++, fit("! " + first.text, Math.max(1, w - 2)), first.tone === "bad" ? "alert" : "tone.busy");
  }
  if (y >= h) return;

  // 24h Braille temperature trend
  const appHist = s.applianceHistory(app.id);
  const zHist = appHist && appHist.zones && appHist.zones[String(z.zone_id)];
  const availRows = h - y;
  if (availRows >= 5 && w >= 22) {
    const graphRows = Math.min(5, Math.max(3, availRows - 3));
    const axisW = 6;
    const graphCols = Math.max(8, w - axisW - 3);
    const gr = brailleGraph(zHist && zHist.temp, zHist && zHist.target, graphCols, graphRows);
    g.put(1, y++, fit("24h Temp & Target", Math.max(1, w - 2)), "section");
    for (let row = 0; row < gr.lines.length && y < h; row += 1) {
      let lbl = "";
      if (row === 0 && gr.max !== null) lbl = fmtTemp(gr.max, "", 0);
      else if (row === gr.lines.length - 1 && gr.min !== null) lbl = fmtTemp(gr.min, "", 0);
      g.put(1, y, fit(lbl, axisW - 1, "right"), "dim");
      g.put(axisW + 1, y, "\u2502", "rule");
      g.put(axisW + 2, y, fit(gr.lines[row], graphCols), "badge");
      y += 1;
    }
    if (y < h) {
      const axisLbl = "-24h" + " ".repeat(Math.max(1, graphCols - 7)) + "Now";
      g.put(axisW + 2, y++, fit(axisLbl, graphCols), "faint");
    }
  }

  // Action chips row
  if (y < h) {
    let cx = 1;
    const chips = [
      ["m Modes", { kind: "appliances-open-sheet", sheet: "appliances-modes", key: "ap-open:modes", focus: true, label: "Appliance modes (m)" }, "key"],
      ["r Refresh", { kind: "appliances-refresh", applianceId: app.id, key: "ap-refresh:" + app.id, focus: true, label: "Refresh appliance (r)" }, "key"]
    ];
    if (s.canManage && s.canManage()) {
      const attn = Boolean(prov && (prov.needs_auth || prov.needs_sync));
      chips.push(["c Cloud", { kind: "appliances-open-sheet", sheet: "appliances-auth", key: "ap-open:auth", focus: true, label: "Liebherr Cloud (c)" }, attn ? "alert" : "key"]);
    }
    chips.forEach(([lbl, hit, style]) => {
      if (cx + length(lbl) + 3 <= w) {
        cx = kit.chip(g, ctx, cx, y, lbl, hit, style) + 1;
      }
    });
  }
}

// ---- Master Screen Render --------------------------------------------------

function render(g, width, height, ctx) {
  const s = getSession(ctx);
  const kit = getKit(ctx);
  const w = Math.max(20, width);
  const h = Math.max(6, height);

  drawSummaryStrip(g, w, ctx, s);

  const bodyY = 1;
  const bodyH = Math.max(4, h - 1);

  if (!s || !s.snapshot()) {
    drawBoxedPane(g, { x: 0, y: bodyY, w: w, h: bodyH }, {
      border: "border.info",
      title: "appliances",
      titleStyle: "title.info"
    }, (inner, iw) => {
      inner.put(2, 1, fit(s && s.error() ? s.error() : "Reading appliances\u2026", Math.max(1, iw - 4)), s && s.error() ? "alert" : "dim");
    });
    return { layout: "loading" };
  }

  if (w < 80) {
    drawBoxedPane(g, { x: 0, y: bodyY, w: w, h: bodyH }, {
      border: "border.rooms",
      title: "appliances",
      titleStyle: "title.rooms",
      footer: [["\u2191\u2193", "zone"], ["+/-", "temp"], ["m", "modes"], ["r", "refresh"]]
    }, (inner, iw, ih) => drawCompartmentTable(inner, iw, ih, ctx, s, kit));
    return { layout: "1-pane" };
  }

  const leftW = Math.max(34, Math.min(48, Math.floor(w * 0.46)));
  const rightW = w - leftW;

  drawBoxedPane(g, { x: 0, y: bodyY, w: leftW, h: bodyH }, {
    border: "border.rooms",
    title: "compartments",
    titleStyle: "title.rooms",
    footer: [["\u2191\u2193", "zone"], ["r", "refresh"]]
  }, (inner, iw, ih) => drawCompartmentTable(inner, iw, ih, ctx, s, kit));

  const sel = s.selectedEntry();
  drawBoxedPane(g, { x: leftW, y: bodyY, w: rightW, h: bodyH }, {
    border: "border.remote",
    title: sel ? (sel.appliance.label || sel.appliance.id) : "appliance",
    titleStyle: "title.remote",
    footer: [["+/-", "temp"], ["m", "modes"], ["c", "cloud"], ["r", "refresh"]]
  }, (inner, iw, ih) => drawDetailPane(inner, iw, ih, ctx, s, kit));

  return { layout: "2-pane", leftW, rightW };
}

// ---- Sheet Renderers -------------------------------------------------------

function renderModesSheet(g, width, ctx, s, kit) {
  const st = getScreenState(ctx);
  const entry = s.selectedEntry();
  let y = 0;

  if (!entry) {
    g.put(1, y++, "No appliance selected.", "dim");
    return y;
  }
  const app = entry.appliance;
  const appScale = (entry.zone && entry.zone.unit) || app.scale || s.units();
  const writable = s.applianceCanControl(app);
  const caps = s.applianceCapabilities(app);

  g.put(1, y++, fit((app.label || app.id) + (app.model ? " \u00b7 " + app.model : ""), Math.max(1, width - 2)), "strong");
  if (!s.canControl()) {
    g.put(1, y++, fit("Read-only \u00b7 Sign in on HTTPS to change modes", Math.max(1, width - 2)), "dim");
  } else if (!writable) {
    g.put(1, y++, fit("Appliance is currently read-only or offline.", Math.max(1, width - 2)), "tone.busy");
  } else {
    g.put(1, y++, fit("\u2191\u2193 select, Enter/Space/\u2190\u2192 adjust, Esc close.", Math.max(1, width - 2)), "dim");
  }
  y += 1;

  if (!caps.length) {
    g.put(1, y++, "No adjustable modes reported on this appliance.", "dim");
    return y;
  }

  st.modeIdx = Math.max(0, Math.min(caps.length - 1, st.modeIdx || 0));

  caps.forEach((cap, idx) => {
    const key = "ap-mode:" + idx;
    const isSel = idx === st.modeIdx;
    const style = kit.focused(ctx, key) ? "row.focus" : isSel ? "row.current" : "row";
    g.fill(0, y, width, 1, style);

    let valText;
    if (cap.kind === "toggle") valText = cap.value ? "[ON]" : "[Off]";
    else if (cap.kind === "select") valText = "< " + modeText(cap.value, appScale) + " >";
    else valText = "[ " + cap.value + " / " + cap.max + " ]";

    const valW = length(valText);
    const lblW = Math.max(6, width - valW - 5);
    g.put(1, y, (isSel ? "\u25b8 " : "  ") + fit(cap.label, lblW), style);
    const valStyle = style !== "row" ? style : (cap.kind === "toggle" && cap.value ? "switch.on" : "base");
    g.put(Math.max(4, width - valW - 1), y, valText, valStyle);

    g.hit(0, y, width, 1, {
      kind: "appliances-mode-row",
      index: idx,
      key: key,
      focus: true,
      label: cap.label + " " + valText
    });
    y += 1;
  });

  return y;
}

function renderAuthSheet(g, width, ctx, s, kit) {
  const st = getScreenState(ctx);
  const f = st.authForm;
  let y = 0;

  if (!s.canManage || !s.canManage()) {
    g.put(1, y++, fit("Administrator access is required to manage Liebherr Cloud.", Math.max(1, width - 2)), "alert");
    g.put(1, y++, fit("Sign in as an administrator in Account first.", Math.max(1, width - 2)), "dim");
    return y;
  }

  const prov = typeof s.liebherrProvider === "function" ? s.liebherrProvider() : null;
  let statusLine = "Status: Checking\u2026";
  let statusStyle = "dim";
  if (prov) {
    if (prov.helper_reachable === false) { statusLine = "Status: Appliances helper unreachable"; statusStyle = "alert"; }
    else if (!prov.configured) { statusLine = "Status: API key not configured"; statusStyle = "tone.busy"; }
    else if (prov.auth_circuit_open) { statusLine = "Status: Auth paused after repeated failures"; statusStyle = "alert"; }
    else { statusLine = "Status: Connected" + (prov.key_hint ? " (" + prov.key_hint + ")" : ""); statusStyle = "tone.ok"; }
  }
  g.put(1, y++, fit(statusLine, Math.max(1, width - 2)), statusStyle);
  if (prov) {
    const comm = (prov.devices_commissioned || []).join(", ") || "none";
    const uncomm = (prov.uncommissioned_devices || []).join(", ");
    g.put(1, y++, fit("Commissioned: " + comm + (uncomm ? "  \u00b7  Pending: " + uncomm : ""), Math.max(1, width - 2)), "dim");
  }
  y += 1;
  y = kit.paragraph(g, 1, y, Math.max(10, width - 2),
    "SmartDevice app: Settings \u2192 Become a beta tester \u2192 HomeAPI \u2192 Generate new key (shown once; invalidates prior key).", "dim");
  y += 1;

  const maskedKey = "\u2022".repeat(Math.min(28, f.apiKey.length));
  const rows = [
    { id: "api_key", label: "HomeAPI key: " + maskedKey, kind: "appliances-auth-field", idx: 0 },
    { id: "submit", label: f.pending ? "[ Verifying\u2026 ]" : "[ Save & Verify ]", kind: "appliances-auth-action", action: "submit", idx: 1 },
    { id: "sync", label: f.pending ? "[ Syncing\u2026 ]" : "[ Discover & Sync ]", kind: "appliances-auth-action", action: "sync", idx: 2 },
    { id: "close", label: "[ Close ]", kind: "appliances-auth-action", action: "close", idx: 3 }
  ];
  f.focusIdx = Math.max(0, Math.min(rows.length - 1, f.focusIdx || 0));

  rows.forEach((row) => {
    const active = row.idx === f.focusIdx;
    const style = active ? "row.focus" : row.kind === "appliances-auth-action" ? "link" : "base";
    if (active) g.fill(0, y, width, 1, style);
    g.put(1, y, fit((active ? "\u25b8 " : "  ") + row.label, Math.max(1, width - 2)), style);
    g.hit(0, y, width, 1, {
      kind: row.kind, field: row.id, action: row.action, index: row.idx, key: "ap-auth:" + row.id, focus: true, label: row.label
    });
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

function sheetContent(sheet, g, width, ctx) {
  const s = getSession(ctx);
  const kit = getKit(ctx);
  const kind = typeof sheet === "string" ? sheet : (sheet && sheet.kind) || "";
  if (!s || !s.snapshot()) {
    g.put(1, 0, "Appliances state is not loaded yet.", "dim");
    return 1;
  }
  if (kind === "appliances-modes") return renderModesSheet(g, width, ctx, s, kit);
  if (kind === "appliances-auth") return renderAuthSheet(g, width, ctx, s, kit);
  g.put(1, 0, fit("Unknown appliances sheet: " + kind, Math.max(1, width - 2)), "dim");
  return 1;
}

// ---- Input Handlers --------------------------------------------------------

function setOverlay(ctx, kind) {
  if (!ctx || !ctx.ui) return;
  ctx.ui.overlay = kind ? { kind: kind, title: SHEET_TITLES[kind] || "Appliances" } : null;
}

function adjustCapability(s, app, cap, delta, wrapLevel) {
  if (!s || !app || !cap || !s.applianceCanControl(app)) return false;
  if (cap.kind === "toggle") {
    if (cap.scope === "zone") s.setZoneToggle(app.id, cap.zone_id, cap.action, !cap.value);
    else s.setApplianceToggle(app.id, cap.action, !cap.value);
    return true;
  }
  if (cap.kind === "select") {
    const opts = Array.isArray(cap.options) ? cap.options : [];
    if (!opts.length) return false;
    const curIdx = Math.max(0, opts.indexOf(cap.value));
    const step = delta < 0 ? -1 : 1;
    const next = opts[(curIdx + step + opts.length) % opts.length];
    s.setZoneMode(app.id, cap.zone_id, cap.action, next);
    return true;
  }
  if (cap.kind === "level") {
    const max = Number(cap.max || 4);
    const cur = Number(cap.value || 0);
    let next = cur + (delta < 0 ? -1 : 1);
    if (wrapLevel && next > max) next = 0;
    else next = Math.max(0, Math.min(max, next));
    s.setPresentationLight(app.id, next);
    return true;
  }
  return false;
}

function runAuthAction(action, ctx, s, st) {
  const f = st.authForm;
  if (action === "close") {
    f.apiKey = "";
    f.error = "";
    setOverlay(ctx, null);
    return { handled: true, closeSheet: true, changed: true };
  }
  if (f.pending) return { handled: true, changed: false };
  if (action === "submit") {
    const apiKey = String(f.apiKey || "").trim();
    f.apiKey = "";
    if (apiKey.length < 8) {
      f.error = "Enter a Liebherr HomeAPI key (at least 8 characters).";
      return { handled: true, changed: true };
    }
    f.pending = true;
    f.error = "";
    f.syncLines = [];
    Promise.resolve(s.liebherrSaveAuth({ api_key: apiKey, verify: true })).then((info) => {
      f.syncLines = ["Saved" + (info && info.key_hint ? " (" + info.key_hint + ")" : "") + "."];
      const hasUncomm = info && ((Array.isArray(info.uncommissioned_devices) && info.uncommissioned_devices.length > 0) || info.needs_sync);
      if (hasUncomm) {
        return s.liebherrSync({}).then((res) => {
          if (res && Array.isArray(res.devices)) {
            f.syncLines = res.devices.map((d) => (d.label || d.appliance || d.id) + ": " + (d.action || "synced"));
          }
          return s.liebherrAuth();
        });
      }
      return info;
    }).catch((err) => {
      f.error = (err && err.message) ? err.message : "Liebherr Cloud authentication failed.";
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
    Promise.resolve(s.liebherrSync({})).then((res) => {
      if (res && Array.isArray(res.devices)) {
        f.syncLines = res.devices.map((d) => (d.label || d.appliance || d.id) + ": " + (d.action || "synced"));
      }
      return s.liebherrAuth();
    }).catch((err) => {
      f.error = (err && err.message) ? err.message : "Could not sync appliances.";
    }).finally(() => {
      f.pending = false;
      if (ctx && typeof ctx.onChange === "function") ctx.onChange();
    });
    return { handled: true, changed: true };
  }
  return { handled: false };
}

function handleKey(key, ctx) {
  const s = getSession(ctx);
  if (!s) return { handled: false };
  const st = getScreenState(ctx);
  const name = typeof key === "string" ? key : (key && (key.name || key.ch || key.key)) || "";
  const rawCh = typeof key === "object" && key ? (typeof key.ch === "string" ? key.ch : "") : (typeof key === "string" && key.length === 1 ? key : "");
  const overlay = ctx && ctx.ui && ctx.ui.overlay ? ctx.ui.overlay.kind : null;

  if (overlay && overlay.startsWith("appliances-")) {
    if (name === "escape" || name === "Escape" || name === "Esc") {
      if (overlay === "appliances-auth") st.authForm.apiKey = "";
      setOverlay(ctx, null);
      return { handled: true, closeSheet: true, changed: true };
    }
    if (overlay === "appliances-auth") {
      const f = st.authForm;
      if (name === "up" || name === "ArrowUp") { f.focusIdx = (f.focusIdx + 3) % 4; return { handled: true, changed: true }; }
      if (name === "down" || name === "ArrowDown" || name === "tab") { f.focusIdx = (f.focusIdx + 1) % 4; return { handled: true, changed: true }; }
      if (name === "enter" || name === "return" || name === "Enter") {
        if (f.focusIdx === 0) { f.focusIdx = 1; return { handled: true, changed: true }; }
        const act = f.focusIdx === 1 ? "submit" : f.focusIdx === 2 ? "sync" : "close";
        return runAuthAction(act, ctx, s, st);
      }
      if (f.focusIdx === 0) {
        if (name === "backspace" || name === "Backspace") { f.apiKey = f.apiKey.slice(0, -1); return { handled: true, changed: true }; }
        if (rawCh && rawCh.length === 1 && !/[\x00-\x1f\x7f-\x9f]/.test(rawCh)) {
          f.apiKey = (f.apiKey + rawCh).slice(0, 512);
          return { handled: true, changed: true };
        }
      }
      return { handled: true, changed: false };
    }
    if (overlay === "appliances-modes") {
      const entry = s.selectedEntry();
      const caps = entry ? s.applianceCapabilities(entry.appliance) : [];
      if (!caps.length) return { handled: true, changed: false };
      if (name === "up" || name === "k" || name === "ArrowUp") {
        st.modeIdx = (st.modeIdx - 1 + caps.length) % caps.length;
        return { handled: true, changed: true };
      }
      if (name === "down" || name === "j" || name === "ArrowDown") {
        st.modeIdx = (st.modeIdx + 1) % caps.length;
        return { handled: true, changed: true };
      }
      const cap = caps[Math.max(0, Math.min(caps.length - 1, st.modeIdx || 0))];
      if (name === "enter" || name === "return" || name === "Enter" || name === " " || name === "space") {
        adjustCapability(s, entry.appliance, cap, 1, true);
        return { handled: true, changed: true };
      }
      if (name === "right" || name === "ArrowRight" || name === "+" || name === "=") {
        adjustCapability(s, entry.appliance, cap, 1, false);
        return { handled: true, changed: true };
      }
      if (name === "left" || name === "ArrowLeft" || name === "-" || name === "_") {
        adjustCapability(s, entry.appliance, cap, -1, false);
        return { handled: true, changed: true };
      }
      return { handled: false };
    }
    return { handled: false };
  }

  // Main screen keys
  if (/^[1-9]$/.test(name)) {
    const app = s.appliances()[Number(name) - 1];
    if (app && Array.isArray(app.zones) && app.zones.length) {
      s.selectZoneKey(app.id + ":" + app.zones[0].zone_id);
      return { handled: true, changed: true };
    }
  }
  if (name === "up" || name === "k" || name === "ArrowUp") {
    s.selectNextZone(-1);
    return { handled: true, changed: true };
  }
  if (name === "down" || name === "j" || name === "ArrowDown") {
    s.selectNextZone(1);
    return { handled: true, changed: true };
  }
  if (name === "+" || name === "=" || name === "right" || name === "ArrowRight") {
    const entry = s.selectedEntry();
    if (entry) s.stepTarget(entry.appliance.id, entry.zone.zone_id, 1);
    return { handled: true, changed: true };
  }
  if (name === "-" || name === "_" || name === "left" || name === "ArrowLeft") {
    const entry = s.selectedEntry();
    if (entry) s.stepTarget(entry.appliance.id, entry.zone.zone_id, -1);
    return { handled: true, changed: true };
  }
  if (name === "s") {
    const entry = s.selectedEntry();
    if (entry) {
      const caps = s.applianceCapabilities(entry.appliance);
      const zoneCap = caps.find((c) => (c.action === "supercool" || c.action === "superfrost") && String(c.zone_id) === String(entry.zone.zone_id))
        || caps.find((c) => c.action === "supercool" || c.action === "superfrost");
      if (zoneCap) adjustCapability(s, entry.appliance, zoneCap, 1, false);
    }
    return { handled: true, changed: true };
  }
  if (name === "i") {
    const entry = s.selectedEntry();
    if (entry) {
      const caps = s.applianceCapabilities(entry.appliance);
      const iceCap = caps.find((c) => c.action === "icemaker");
      if (iceCap) adjustCapability(s, entry.appliance, iceCap, 1, false);
    }
    return { handled: true, changed: true };
  }
  if (name === "m") {
    st.modeIdx = 0;
    setOverlay(ctx, "appliances-modes");
    return { handled: true, openSheet: "appliances-modes", title: SHEET_TITLES["appliances-modes"], changed: true };
  }
  if (name === "c" && s.canManage && s.canManage()) {
    st.authForm.focusIdx = 0;
    st.authForm.error = "";
    if (typeof s.liebherrAuth === "function") s.liebherrAuth().catch(() => {});
    setOverlay(ctx, "appliances-auth");
    return { handled: true, openSheet: "appliances-auth", title: SHEET_TITLES["appliances-auth"], changed: true };
  }
  if (name === "r") {
    const entry = s.selectedEntry();
    if (entry) s.refreshAppliance(entry.appliance.id);
    else s.refresh();
    return { handled: true, changed: true };
  }
  return { handled: false };
}

function handleHit(hit, ctx) {
  const s = getSession(ctx);
  if (!s || !hit) return { handled: false };
  const st = getScreenState(ctx);

  switch (hit.kind) {
    case "appliances-zone":
      s.selectZoneKey(hit.zoneKey);
      return { handled: true, changed: true };
    case "appliances-step":
      s.stepTarget(hit.applianceId, hit.zoneId, hit.delta);
      return { handled: true, changed: true };
    case "appliances-refresh":
      if (hit.applianceId) s.refreshAppliance(hit.applianceId);
      else s.refresh();
      return { handled: true, changed: true };
    case "appliances-open-sheet":
      if (hit.sheet === "appliances-auth") {
        if (!s.canManage || !s.canManage()) return { handled: true, changed: false };
        st.authForm.focusIdx = 0;
        st.authForm.error = "";
        if (typeof s.liebherrAuth === "function") s.liebherrAuth().catch(() => {});
      } else if (hit.sheet === "appliances-modes") {
        st.modeIdx = 0;
      }
      setOverlay(ctx, hit.sheet);
      return { handled: true, openSheet: hit.sheet, title: SHEET_TITLES[hit.sheet] || "Appliances", changed: true };
    case "appliances-mode-row": {
      const entry = s.selectedEntry();
      const caps = entry ? s.applianceCapabilities(entry.appliance) : [];
      const idx = Math.max(0, Math.min(caps.length - 1, Number(hit.index) || 0));
      st.modeIdx = idx;
      if (entry && caps[idx]) adjustCapability(s, entry.appliance, caps[idx], 1, true);
      return { handled: true, changed: true };
    }
    case "appliances-auth-field":
      st.authForm.focusIdx = Number(hit.index) || 0;
      return { handled: true, changed: true };
    case "appliances-auth-action":
      st.authForm.focusIdx = Number(hit.index) || 0;
      return runAuthAction(hit.action, ctx, s, st);
    default:
      return { handled: false };
  }
}

module.exports = {
  shortLabel,
  SHORTCUTS,
  SHEET_TITLES,
  isTextSheet,
  render,
  sheetContent,
  handleHit,
  handleKey,
  brailleGraph,
  glyphFor
};
