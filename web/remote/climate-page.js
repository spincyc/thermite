/*
 * Dedicated Climate web page controller (/climate/): mounts into .thermite-shell
 * using ClimateBackend + ClimateSession + ThermiteDom + ThermiteHold.
 *
 * Strict CSP compliant: DOM node construction only, pure SVG geometry attributes,
 * CSS custom properties and classes for all presentation.
 */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const DAYS_ORDER = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  const DAY_LABELS = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };

  function clean(text, maxLen) {
    if (global.ThermiteDom && typeof global.ThermiteDom.cleanText === "function") {
      return global.ThermiteDom.cleanText(text, maxLen);
    }
    const s = String(text == null ? "" : text).trim();
    return maxLen && s.length > maxLen ? s.slice(0, maxLen) : s;
  }

  function el(tag, attrs) {
    const children = [];
    for (let i = 2; i < arguments.length; i += 1) children.push(arguments[i]);
    if (global.ThermiteDom && typeof global.ThermiteDom.el === "function") {
      return global.ThermiteDom.el.apply(null, [tag, attrs].concat(children));
    }
    const doc = global.document;
    const node = doc.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach((k) => {
        const v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "text" || k === "textContent") node.textContent = String(v);
        else if (k === "className") node.className = String(v);
        else if (v === true) {
          if (k === "disabled" || k === "hidden" || k === "checked" || k === "selected") node[k] = true;
          node.setAttribute(k, "");
        } else {
          if (k === "value" && "value" in node) node.value = String(v);
          node.setAttribute(k, String(v));
        }
      });
    }
    const append = (c) => {
      if (c === null || c === undefined || c === false || c === true) return;
      if (Array.isArray(c)) { c.forEach(append); return; }
      node.appendChild(typeof c === "string" || typeof c === "number" ? doc.createTextNode(String(c)) : c);
    };
    children.forEach(append);
    return node;
  }

  function svgEl(tag, attrs) {
    const doc = global.document;
    const node = doc.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach((k) => {
        const v = attrs[k];
        if (v !== null && v !== undefined && v !== false) {
          node.setAttribute(k, String(v));
        }
      });
    }
    for (let i = 2; i < arguments.length; i += 1) {
      const c = arguments[i];
      if (c === null || c === undefined || c === false) continue;
      if (Array.isArray(c)) {
        c.forEach((item) => { if (item) node.appendChild(item); });
      } else if (typeof c === "string" || typeof c === "number") {
        node.appendChild(doc.createTextNode(String(c)));
      } else {
        node.appendChild(c);
      }
    }
    return node;
  }

  function icon(id, ariaLabel) {
    if (global.ThermiteDom && typeof global.ThermiteDom.svgIcon === "function") {
      return global.ThermiteDom.svgIcon("climate-icon", id, ariaLabel);
    }
    return svgEl("svg", { class: "climate-icon", "aria-hidden": "true", focusable: "false" },
      svgEl("use", { href: "#" + id }));
  }

  function parseMinutes(hhmm) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || ""));
    if (!m) return 0;
    return Math.max(0, Math.min(1440, Number(m[1]) * 60 + Number(m[2])));
  }

  function presetTone(slug) {
    const s = String(slug || "").toLowerCase();
    if (/morning|evening|home|occupied/.test(s)) return "warm";
    if (/sleep/.test(s)) return "mild";
    if (/vacant|freeze/.test(s)) return "cool";
    return "setback";
  }

  function formatDaysGroup(days) {
    const list = Array.isArray(days) ? days : [];
    const set = new Set(list);
    if (DAYS_ORDER.every((d) => set.has(d))) return "Every day";
    if (["mon", "tue", "wed", "thu", "fri"].every((d) => set.has(d)) && !set.has("sat") && !set.has("sun")) return "Mon\u2013Fri";
    if (set.has("sat") && set.has("sun") && list.length === 2) return "Sat\u2013Sun";
    return list.map((d) => DAY_LABELS[d] || d).join(", ");
  }

  // ---- Pure-SVG Renderers --------------------------------------------------

  function buildMeterSvg(pct, modifier) {
    const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
    const fillClass = "climate-meter-svg__fill" + (modifier ? " climate-meter-svg__fill--" + modifier : "");
    return svgEl("svg", {
      class: "climate-meter-svg",
      viewBox: "0 0 100 8",
      preserveAspectRatio: "none",
      "aria-hidden": "true",
      focusable: "false"
    },
    svgEl("rect", { class: "climate-meter-svg__track", x: 0, y: 0.5, width: 100, height: 7, rx: 3.5 }),
    clamped > 0 ? svgEl("rect", { class: fillClass, x: 0, y: 0.5, width: clamped.toFixed(1), height: 7, rx: 3.5 }) : null);
  }

  function buildZoneDetailChartSvg(zone, zoneHist, outdoorSeries, Session) {
    const w = 440;
    const h = 148;
    const padL = 36;
    const padR = 36;
    const padT = 14;
    const padB = 24;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    const air = (zoneHist && Array.isArray(zoneHist.air)) ? zoneHist.air : [];
    const floor = (zoneHist && Array.isArray(zoneHist.floor)) ? zoneHist.floor : [];
    const target = (zoneHist && Array.isArray(zoneHist.target)) ? zoneHist.target : [];
    const demand = (zoneHist && Array.isArray(zoneHist.demand)) ? zoneHist.demand : [];
    const out = Array.isArray(outdoorSeries) ? outdoorSeries : [];

    const indoorVals = [];
    [air, floor, target].forEach((arr) => arr.forEach((p) => {
      const v = Number(Array.isArray(p) ? p[1] : p);
      if (Number.isFinite(v)) indoorVals.push(v);
    }));
    const inMin = indoorVals.length ? Math.floor(Math.min.apply(null, indoorVals) - 2) : 55;
    const inMax = indoorVals.length ? Math.ceil(Math.max.apply(null, indoorVals) + 2) : 82;
    const inSpan = Math.max(4, inMax - inMin);

    const outVals = out.map((p) => Number(Array.isArray(p) ? p[1] : p)).filter(Number.isFinite);
    const outMin = outVals.length ? Math.floor(Math.min.apply(null, outVals) - 3) : 10;
    const outMax = outVals.length ? Math.ceil(Math.max.apply(null, outVals) + 3) : 45;
    const outSpan = Math.max(4, outMax - outMin);

    const mapSeries = (arr, minV, spanV) => {
      if (!arr.length) return "";
      return arr.map((pt, idx) => {
        const val = Number(Array.isArray(pt) ? pt[1] : pt);
        const x = arr.length === 1 ? padL + plotW / 2 : padL + (idx / (arr.length - 1)) * plotW;
        const y = padT + (1 - (val - minV) / spanV) * plotH;
        return x.toFixed(1) + "," + Math.max(padT, Math.min(padT + plotH, y)).toFixed(1);
      }).join(" ");
    };

    const grid = [];
    for (let i = 0; i <= 3; i += 1) {
      const frac = i / 3;
      const y = (padT + frac * plotH).toFixed(1);
      const inVal = Math.round(inMax - frac * inSpan);
      const outVal = Math.round(outMax - frac * outSpan);
      grid.push(svgEl("line", { class: "climate-svg__grid", x1: padL, y1: y, x2: padL + plotW, y2: y }));
      grid.push(svgEl("text", { class: "climate-svg__label", x: padL - 4, y: Number(y) + 3, "text-anchor": "end" }, inVal + "\u00b0"));
      if (outVals.length) {
        grid.push(svgEl("text", { class: "climate-svg__label", x: padL + plotW + 4, y: Number(y) + 3, "text-anchor": "start" }, outVal + "\u00b0"));
      }
    }

    const xTicks = [
      [padL, "-24h"],
      [padL + plotW * 0.25, "-18h"],
      [padL + plotW * 0.5, "-12h"],
      [padL + plotW * 0.75, "-6h"],
      [padL + plotW, "Now"]
    ].map(([tx, label]) => svgEl("text", {
      class: "climate-svg__label",
      x: tx.toFixed(1),
      y: h - 6,
      "text-anchor": label === "-24h" ? "start" : label === "Now" ? "end" : "middle"
    }, label));

    const calls = [];
    if (demand.length > 1) {
      const bw = plotW / demand.length;
      for (let i = 0; i < demand.length; i += 1) {
        const val = Number(Array.isArray(demand[i]) ? demand[i][1] : demand[i]);
        if (val > 0) {
          calls.push(svgEl("rect", {
            class: "climate-svg__call",
            x: (padL + i * bw).toFixed(1),
            y: (padT + plotH - 22).toFixed(1),
            width: Math.max(1.5, bw).toFixed(1),
            height: 22
          }));
        }
      }
    }

    const airPts = mapSeries(air, inMin, inSpan);
    const floorPts = mapSeries(floor, inMin, inSpan);
    const targetPts = mapSeries(target, inMin, inSpan);
    const outPts = mapSeries(out, outMin, outSpan);

    return svgEl("svg", {
      class: "climate-svg",
      viewBox: "0 0 " + w + " " + h,
      role: "img",
      "aria-label": clean(zone.label) + " 24 hour climate history"
    },
    grid,
    calls,
    outPts ? svgEl("polyline", { class: "climate-svg__outdoor", points: outPts }) : null,
    targetPts ? svgEl("polyline", { class: "climate-svg__target", points: targetPts }) : null,
    floorPts ? svgEl("polyline", { class: "climate-svg__floor", points: floorPts }) : null,
    airPts ? svgEl("polyline", { class: "climate-svg__air", points: airPts }) : null,
    xTicks);
  }

  function buildResetCurveSvg(curve, outdoorTemp, scale, Session) {
    const w = 420;
    const h = 176;
    const rc = Session.resetCurvePoints(curve, outdoorTemp, w, h, 32);
    const b = rc.bounds;
    const grid = [];
    const outTicks = [-10, 5, 25, 45, 70];
    outTicks.forEach((o) => {
      if (o < b.minOut || o > b.maxOut) return;
      const x = rc.mapX(o);
      grid.push(svgEl("line", { class: "climate-svg__grid", x1: x, y1: b.pad, x2: x, y2: h - b.pad }));
      grid.push(svgEl("text", { class: "climate-svg__label", x: x, y: h - 10, "text-anchor": "middle" }, o + "\u00b0" + scale));
    });
    const supTicks = [100, 130, 160, 180];
    supTicks.forEach((s) => {
      if (s < b.minSup || s > b.maxSup) return;
      const y = rc.mapY(s);
      grid.push(svgEl("line", { class: "climate-svg__grid", x1: b.pad, y1: y, x2: w - b.pad, y2: y }));
      grid.push(svgEl("text", { class: "climate-svg__label", x: b.pad - 4, y: y + 3, "text-anchor": "end" }, s + "\u00b0"));
    });
    const op = rc.operating;
    const labelAnchor = op.x > w * 0.65 ? "end" : "start";
    const labelX = op.x > w * 0.65 ? op.x - 8 : op.x + 8;

    return svgEl("svg", {
      class: "climate-svg",
      viewBox: "0 0 " + w + " " + h,
      role: "img",
      "aria-label": "Outdoor reset curve"
    },
    grid,
    svgEl("line", { class: "climate-svg__curve-limit", x1: b.pad, y1: rc.minLineY, x2: w - b.pad, y2: rc.minLineY }),
    svgEl("line", { class: "climate-svg__curve-limit", x1: b.pad, y1: rc.maxLineY, x2: w - b.pad, y2: rc.maxLineY }),
    svgEl("polyline", { class: "climate-svg__curve", points: rc.linePoints }),
    svgEl("line", { class: "climate-svg__op-guide", x1: op.x, y1: op.y, x2: op.x, y2: h - b.pad }),
    svgEl("line", { class: "climate-svg__op-guide", x1: b.pad, y1: op.y, x2: op.x, y2: op.y }),
    svgEl("circle", { class: "climate-svg__op-dot", cx: op.x, cy: op.y, r: 5 }),
    svgEl("text", { class: "climate-svg__label", x: labelX, y: Math.max(14, op.y - 8), "text-anchor": labelAnchor },
      "Now: " + Session.formatTemp(op.outdoor, scale, 0) + " out \u2192 " + Session.formatTemp(op.target, scale, 0) + " supply"));
  }

  function buildWeeklyGanttSvg(sched, presetsList) {
    const w = 780;
    const rowH = 26;
    const padL = 44;
    const padR = 14;
    const padT = 22;
    const padB = 12;
    const plotW = w - padL - padR;
    const h = padT + DAYS_ORDER.length * rowH + padB;

    const presetName = Object.create(null);
    (presetsList || []).forEach((p) => { presetName[p.slug] = p.name; });
    const rules = (sched && Array.isArray(sched.rules)) ? sched.rules : [];

    const defs = svgEl("defs", {},
      svgEl("pattern", {
        id: "climate-preheat-hatch",
        width: 6,
        height: 6,
        patternUnits: "userSpaceOnUse",
        patternTransform: "rotate(45)"
      }, svgEl("line", { class: "climate-gantt__hatch", x1: 0, y1: 0, x2: 0, y2: 6 })));

    const ticks = [];
    [0, 3, 6, 9, 12, 15, 18, 21, 24].forEach((hr) => {
      const x = (padL + (hr / 24) * plotW).toFixed(1);
      ticks.push(svgEl("line", { class: "climate-svg__grid", x1: x, y1: padT, x2: x, y2: padT + DAYS_ORDER.length * rowH }));
      ticks.push(svgEl("text", {
        class: "climate-svg__label",
        x: x,
        y: 14,
        "text-anchor": hr === 0 ? "start" : hr === 24 ? "end" : "middle"
      }, String(hr).padStart(2, "0") + ":00"));
    });

    const rows = [];
    DAYS_ORDER.forEach((day, rowIdx) => {
      const y = padT + rowIdx * rowH;
      rows.push(svgEl("text", { class: "climate-svg__label", x: 4, y: y + 17 }, DAY_LABELS[day]));
      const dayRules = rules
        .filter((r) => Array.isArray(r.days) && r.days.includes(day))
        .map((r) => ({ start: parseMinutes(r.time), preset: r.preset, preheat: Number(r.preheat_minutes) || 0 }))
        .sort((a, b) => a.start - b.start);

      if (!dayRules.length) {
        rows.push(svgEl("rect", { class: "climate-gantt__block", "data-tone": "setback", x: padL, y: y + 3, width: plotW, height: rowH - 6, rx: 4 }));
        return;
      }

      // Carry overnight preset from last rule of the schedule if first rule starts after 00:00.
      const segments = [];
      if (dayRules[0].start > 0) {
        const prev = dayRules[dayRules.length - 1];
        segments.push({ from: 0, to: dayRules[0].start, preset: prev.preset, preheat: 0 });
      }
      dayRules.forEach((rule, idx) => {
        const nextStart = idx + 1 < dayRules.length ? dayRules[idx + 1].start : 1440;
        segments.push({ from: rule.start, to: nextStart, preset: rule.preset, preheat: rule.preheat });
      });

      segments.forEach((seg) => {
        const x = padL + (seg.from / 1440) * plotW;
        const segW = Math.max(2, ((seg.to - seg.from) / 1440) * plotW);
        rows.push(svgEl("rect", {
          class: "climate-gantt__block",
          "data-tone": presetTone(seg.preset),
          x: x.toFixed(1),
          y: y + 3,
          width: segW.toFixed(1),
          height: rowH - 6,
          rx: 4
        }));
        if (seg.preheat > 0 && seg.from > 0) {
          const preFrom = Math.max(0, seg.from - seg.preheat);
          const px = padL + (preFrom / 1440) * plotW;
          const pw = Math.max(2, ((seg.from - preFrom) / 1440) * plotW);
          rows.push(svgEl("rect", {
            class: "climate-gantt__preheat",
            x: px.toFixed(1),
            y: y + 3,
            width: pw.toFixed(1),
            height: rowH - 6,
            rx: 3
          }));
        }
        const label = presetName[seg.preset] || seg.preset;
        if (segW >= label.length * 6.5 + 10) {
          rows.push(svgEl("text", {
            class: "climate-gantt__text",
            x: (x + 6).toFixed(1),
            y: y + 16
          }, label));
        }
      });
    });

    return svgEl("svg", {
      class: "climate-svg",
      viewBox: "0 0 " + w + " " + h,
      role: "img",
      "aria-label": "Weekly 7 day by 24 hour climate schedule"
    }, defs, ticks, rows);
  }

  function buildMultiZoneHistorySvg(zonesList, hist, Session) {
    const w = 720;
    const h = 210;
    const padL = 38;
    const padR = 38;
    const padT = 16;
    const padB = 26;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const allVals = [];
    zonesList.forEach((z) => {
      const zh = hist && hist.zones && hist.zones[z.id];
      if (zh && Array.isArray(zh.air)) {
        zh.air.forEach((pt) => {
          const v = Number(Array.isArray(pt) ? pt[1] : pt);
          if (Number.isFinite(v)) allVals.push(v);
        });
      }
    });
    const minV = allVals.length ? Math.floor(Math.min.apply(null, allVals) - 2) : 50;
    const maxV = allVals.length ? Math.ceil(Math.max.apply(null, allVals) + 2) : 78;
    const span = Math.max(4, maxV - minV);

    const out = (hist && Array.isArray(hist.outdoor)) ? hist.outdoor : [];
    const outVals = out.map((p) => Number(Array.isArray(p) ? p[1] : p)).filter(Number.isFinite);
    const outMin = outVals.length ? Math.floor(Math.min.apply(null, outVals) - 3) : 10;
    const outMax = outVals.length ? Math.ceil(Math.max.apply(null, outVals) + 3) : 45;
    const outSpan = Math.max(4, outMax - outMin);

    const mapArr = (arr, lo, sp) => arr.map((pt, idx) => {
      const val = Number(Array.isArray(pt) ? pt[1] : pt);
      const x = arr.length === 1 ? padL + plotW / 2 : padL + (idx / (arr.length - 1)) * plotW;
      const y = padT + (1 - (val - lo) / sp) * plotH;
      return x.toFixed(1) + "," + Math.max(padT, Math.min(padT + plotH, y)).toFixed(1);
    }).join(" ");

    const grid = [];
    for (let i = 0; i <= 4; i += 1) {
      const frac = i / 4;
      const y = (padT + frac * plotH).toFixed(1);
      grid.push(svgEl("line", { class: "climate-svg__grid", x1: padL, y1: y, x2: padL + plotW, y2: y }));
      grid.push(svgEl("text", { class: "climate-svg__label", x: padL - 5, y: Number(y) + 3, "text-anchor": "end" }, Math.round(maxV - frac * span) + "\u00b0"));
      if (outVals.length) {
        grid.push(svgEl("text", { class: "climate-svg__label", x: padL + plotW + 5, y: Number(y) + 3, "text-anchor": "start" }, Math.round(outMax - frac * outSpan) + "\u00b0"));
      }
    }
    const ticks = ["-24h", "-18h", "-12h", "-6h", "Now"].map((label, idx) => svgEl("text", {
      class: "climate-svg__label",
      x: (padL + (idx / 4) * plotW).toFixed(1),
      y: h - 6,
      "text-anchor": idx === 0 ? "start" : idx === 4 ? "end" : "middle"
    }, label));

    const lines = [];
    if (out.length) {
      lines.push(svgEl("polyline", { class: "climate-svg__outdoor", points: mapArr(out, outMin, outSpan) }));
    }
    zonesList.forEach((z, idx) => {
      const zh = hist && hist.zones && hist.zones[z.id];
      if (!zh || !Array.isArray(zh.air) || !zh.air.length) return;
      lines.push(svgEl("polyline", {
        class: "climate-svg__series-" + (idx % 7),
        points: mapArr(zh.air, minV, span)
      }));
    });

    return svgEl("svg", {
      class: "climate-svg",
      viewBox: "0 0 " + w + " " + h,
      role: "img",
      "aria-label": "24 hour multi-zone climate history"
    }, grid, lines, ticks);
  }

  // ---- Controller ----------------------------------------------------------

  function mount(options) {
    const cfg = options || {};
    const doc = cfg.document || global.document;
    const win = cfg.window || global;
    const root = cfg.root || (doc && doc.querySelector("[data-climate-app]"));
    if (!root) return null;
    if (root.__climateInstance && typeof root.__climateInstance.stop === "function") {
      root.__climateInstance.stop();
    }

    const Session = cfg.ClimateSession || global.ClimateSession;
    const Backend = cfg.ClimateBackend || global.ClimateBackend;
    const Hold = cfg.ThermiteHold || global.ThermiteHold;
    const access = cfg.access || (global.ThermiteAccess && global.ThermiteAccess.client) || null;

    const backend = cfg.backend || Backend.create({ access: access });
    const session = cfg.session || Session.create({ backend: backend, access: access });

    const $ = (sel) => root.querySelector(sel);
    const barTitleEl = doc.querySelector("[data-climate-bar-title]");
    const estateStripEl = $("[data-climate-estate]");
    const readOnlyEl = $("[data-climate-readonly]");
    const alertEl = $("[data-climate-alert]");
    const providerBannerEl = $("[data-climate-provider-banner]");
    const buildingsEl = $("[data-climate-buildings]");
    const quickPresetsWrapEl = $("[data-climate-presets-wrap]");
    const quickPresetsEl = $("[data-climate-quick-presets]");
    const tekmarAuthBtn = $("[data-climate-tekmar-auth]");
    const saveProfileBtn = $("[data-climate-save-profile]");
    const tabsEl = $("[data-climate-tabs]");
    const zonesListEl = $("[data-climate-zones]");
    const detailPaneEl = $("[data-climate-detail]");
    const schedulePanelEl = $('[data-climate-panel="schedule"]');
    const plantPanelEl = $('[data-climate-panel="plant"]');
    const historyPanelEl = $('[data-climate-panel="history"]');
    const zoneSheet = $("[data-climate-zone-sheet]");
    const zoneSheetTitle = $("[data-climate-sheet-title]");
    const zoneSheetBody = $("[data-climate-sheet-body]");
    const presetDialog = $("[data-climate-preset-dialog]");
    const presetDialogTitle = $("[data-climate-preset-dialog-title]");
    const presetDialogBody = $("[data-climate-preset-dialog-body]");
    const toastEl = $("[data-climate-toast]");
    const announceEl = $("[data-climate-announce]");

    let scheduleBuildingId = null;
    let toastTimer = 0;
    let rafId = 0;
    let pointerHandled = false;
    let stopped = false;

    // In-place reconciliation caches (eliminates full-DOM flashing on SSE/poll refreshes).
    let lastBuildingsSig = "";
    let lastPresetsSig = "";
    let lastProviderBannerSig = "";
    let lastZonesStructureSig = "";
    let lastScheduleSig = "";
    let lastPlantSig = "";
    let lastHistorySig = "";
    const zoneRowRefs = new Map();
    const buildingHeadingMetaRefs = new Map();
    const detailState = new WeakMap();
    const openErrorDetails = new Set();

    function setText(node, value) {
      if (node && node.textContent !== value) node.textContent = value;
    }

    function setAttr(node, name, value) {
      if (!node) return;
      const str = String(value);
      if (node.getAttribute(name) !== str) node.setAttribute(name, str);
    }

    function setHidden(node, flag) {
      const next = Boolean(flag);
      if (node && node.hidden !== next) node.hidden = next;
    }

    function clearAttr(node, name) {
      if (node && node.hasAttribute(name)) node.removeAttribute(name);
    }

    function syncDirectionEl(dirEl, dir, opts) {
      if (!dirEl) return;
      const cfg = opts || {};
      const nextDir = dir === "up" || dir === "down" ? dir : "steady";
      setAttr(dirEl, "data-dir", nextDir);
      if (nextDir === "up") {
        setText(dirEl, "\u2191");
        setAttr(dirEl, "aria-label", "Heating toward target");
        setAttr(dirEl, "title", "Trying to warm up");
        clearAttr(dirEl, "aria-hidden");
        setHidden(dirEl, false);
      } else if (nextDir === "down") {
        setText(dirEl, "\u2193");
        setAttr(dirEl, "aria-label", "Cooling toward target");
        setAttr(dirEl, "title", "Trying to cool down");
        clearAttr(dirEl, "aria-hidden");
        setHidden(dirEl, false);
      } else {
        clearAttr(dirEl, "aria-label");
        clearAttr(dirEl, "title");
        setAttr(dirEl, "aria-hidden", "true");
        if (cfg.showSteadyArrow) {
          setText(dirEl, "\u2192");
          setHidden(dirEl, false);
        } else {
          setText(dirEl, "");
          setHidden(dirEl, Boolean(cfg.hideSteady));
        }
      }
    }

    function replaceContent(parent, content) {
      if (!parent) return;
      const items = Array.isArray(content)
        ? content.filter(Boolean)
        : (content ? [content] : []);
      if (typeof parent.replaceChildren === "function") {
        parent.replaceChildren.apply(parent, items);
        return;
      }
      parent.textContent = "";
      items.forEach((node) => parent.appendChild(node));
    }

    function syncBanners(host, banners) {
      if (!host) return;
      const list = Array.isArray(banners) ? banners : [];
      if (!list.length) {
        replaceContent(host, []);
        setHidden(host, true);
        return;
      }
      replaceContent(host, list.map((bn) =>
        el("p", { class: "climate-card-banner climate-card-banner--" + bn.tone }, bn.text)
      ));
      setHidden(host, false);
    }

    function historySigOf(zHist, outdoor) {
      const air = (zHist && Array.isArray(zHist.air)) ? zHist.air : [];
      const fl = (zHist && Array.isArray(zHist.floor)) ? zHist.floor : [];
      const dm = (zHist && Array.isArray(zHist.demand)) ? zHist.demand : [];
      const out = Array.isArray(outdoor) ? outdoor : [];
      const tail = (arr) => (arr.length ? arr.length + ":" + JSON.stringify(arr[arr.length - 1]) : "0");
      return tail(air) + "|" + tail(fl) + "|" + tail(dm) + "|" + tail(out);
    }

    const repeater = Hold && typeof Hold.createRepeater === "function"
      ? Hold.createRepeater({
          window: win,
          document: doc,
          isValid: (item) => Boolean(item && item.btn && !item.btn.disabled && session.canControl()),
          onFire: (item) => {
            if (item.kind === "floor") session.stepFloorSetpoint(item.zoneId, item.delta);
            else session.stepSetpoint(item.zoneId, item.delta);
          }
        })
      : null;

    function updateScrollCue(node) {
      if (!node) return;
      const overflow = node.scrollWidth > node.clientWidth + 1;
      if (!overflow) {
        setAttr(node, "data-more", "");
        return;
      }
      const left = node.scrollLeft > 2 ? "left" : "";
      const right = node.scrollLeft + node.clientWidth < node.scrollWidth - 2 ? "right" : "";
      setAttr(node, "data-more", left && right ? "both" : (left || right));
    }

    function updateAllScrollCues() {
      root.querySelectorAll("[data-scroll-cue]").forEach(updateScrollCue);
    }

    function scheduleScrollCueUpdate() {
      if (typeof win.requestAnimationFrame === "function") {
        if (rafId) return;
        rafId = win.requestAnimationFrame(() => {
          rafId = 0;
          updateAllScrollCues();
        });
      } else {
        updateAllScrollCues();
      }
    }

    function showToast(title, body, tone) {
      if (!toastEl) return;
      toastEl.textContent = body ? title + " \u00b7 " + body : title;
      toastEl.setAttribute("data-tone", tone || "");
      toastEl.hidden = false;
      if (toastTimer) win.clearTimeout(toastTimer);
      toastTimer = win.setTimeout(() => {
        toastTimer = 0;
        toastEl.hidden = true;
      }, 3200);
    }

    function openDialog(dlg) {
      if (!dlg) return;
      if (typeof dlg.showModal === "function") {
        if (!dlg.open) dlg.showModal();
      } else {
        dlg.setAttribute("open", "");
      }
    }

    function closeDialog(dlg) {
      if (!dlg) return;
      if (typeof dlg.close === "function" && dlg.open) dlg.close();
      else dlg.removeAttribute("open");
    }

    function bindStepperButton(btn, zoneId, delta, kind) {
      btn.addEventListener("pointerdown", (ev) => {
        if (btn.disabled) return;
        pointerHandled = true;
        if (repeater) {
          repeater.start({ btn, zoneId, delta, kind: kind || "heat" });
        } else {
          if (kind === "floor") session.stepFloorSetpoint(zoneId, delta);
          else session.stepSetpoint(zoneId, delta);
        }
        ev.preventDefault();
      });
      const stopRep = () => { if (repeater) repeater.stop(); };
      btn.addEventListener("pointerup", stopRep);
      btn.addEventListener("pointercancel", stopRep);
      btn.addEventListener("pointerleave", stopRep);
      btn.addEventListener("click", (ev) => {
        if (pointerHandled && ev && ev.detail !== 0) {
          pointerHandled = false;
          return;
        }
        pointerHandled = false;
        if (btn.disabled) return;
        if (kind === "floor") session.stepFloorSetpoint(zoneId, delta);
        else session.stepSetpoint(zoneId, delta);
      });
    }

    // ---- Preset Preview / Apply & Editor Dialogs ---------------------------

    function openTekmarAuthDialog() {
      if (!presetDialog || !presetDialogBody || !session.canManage()) return;
      presetDialogTitle.textContent = "Tekmar 486 Cloud";
      presetDialogBody.textContent = "";

      const statusBox = el("div", { class: "climate-provider-status" });
      const errorBox = el("p", { class: "climate-notice climate-notice--alert", hidden: true });
      const syncOut = el("div", { class: "climate-provider-sync-out" });

      function drawStatus(info) {
        statusBox.textContent = "";
        if (!info) {
          statusBox.appendChild(el("p", { class: "climate-muted" }, "Checking Tekmar Cloud status\u2026"));
          return;
        }
        let stateText = "Connected";
        let tone = "ok";
        if (info.helper_reachable === false) {
          stateText = "Climate helper unreachable";
          tone = "bad";
        } else if (!info.configured) {
          stateText = "Not signed in";
          tone = "warn";
        } else if (info.auth_circuit_open) {
          stateText = "Sign-in paused after repeated failures";
          tone = "bad";
        } else if (info.last_error) {
          stateText = "Needs attention (" + clean(info.last_error) + ")";
          tone = "warn";
        }
        const metaParts = [];
        if (info.email_masked) metaParts.push("Account: " + clean(info.email_masked));
        const comm = Array.isArray(info.buildings_commissioned) ? info.buildings_commissioned : [];
        const uncomm = Array.isArray(info.uncommissioned_buildings) ? info.uncommissioned_buildings : [];
        if (comm.length) metaParts.push("Commissioned: " + comm.join(", "));
        if (uncomm.length) metaParts.push("Not synced yet: " + uncomm.join(", "));
        statusBox.appendChild(el("div", { class: "climate-provider-status__row" },
          el("span", { class: "climate-badge climate-badge--" + tone }, stateText),
          metaParts.length ? el("span", { class: "climate-muted" }, metaParts.join(" \u00b7 ")) : null
        ));
      }

      drawStatus(session.tekmarProvider());
      if (typeof session.tekmarAuth === "function") {
        session.tekmarAuth().then((fresh) => { if (fresh) drawStatus(fresh); }).catch(() => {});
      }

      const emailInput = el("input", {
        type: "email",
        class: "climate-input",
        autocomplete: "username",
        placeholder: "name@example.com",
        required: true
      });
      const passInput = el("input", {
        type: "password",
        class: "climate-input",
        autocomplete: "current-password",
        placeholder: "Tekmar Cloud password",
        required: true
      });
      const submitBtn = el("button", { type: "submit", class: "climate-btn climate-btn--primary" }, "Sign in & Verify");
      const syncBtn = el("button", { type: "button", class: "climate-btn climate-btn--ghost" }, "Sync Buildings");
      const closeBtn = el("button", { type: "button", class: "climate-btn climate-btn--ghost" }, "Close");
      closeBtn.addEventListener("click", () => closeDialog(presetDialog));

      function renderSyncResult(res) {
        syncOut.textContent = "";
        if (!res || !Array.isArray(res.buildings)) return;
        const list = el("ul", { class: "climate-provider-sync-list" });
        res.buildings.forEach((item) => {
          const wCount = Array.isArray(item.writable_zones) ? item.writable_zones.length : 0;
          const modeTxt = item.writes_enabled ? ("writes enabled (" + wCount + " writable)") : "read-only";
          const line = clean(item.building) + ": " + clean(item.action) + " \u00b7 " + (item.zone_count || 0) + " zones \u00b7 " + modeTxt;
          list.appendChild(el("li", {}, line));
        });
        syncOut.appendChild(list);
      }

      syncBtn.addEventListener("click", () => {
        errorBox.hidden = true;
        syncBtn.disabled = true;
        syncBtn.textContent = "Syncing\u2026";
        session.tekmarSync({}).then((res) => {
          renderSyncResult(res);
          return session.tekmarAuth();
        }).then((fresh) => {
          if (fresh) drawStatus(fresh);
        }).catch((err) => {
          errorBox.textContent = (err && err.message) ? err.message : "Could not sync buildings.";
          errorBox.hidden = false;
        }).finally(() => {
          syncBtn.disabled = false;
          syncBtn.textContent = "Sync Buildings";
        });
      });

      const form = el("form", { class: "climate-form" },
        statusBox,
        el("p", { class: "climate-muted" }, "Credentials are verified live and stored in private 0600 service custody. Never written to devices.yaml or Git."),
        errorBox,
        el("label", { class: "climate-field" }, "Tekmar account email", emailInput),
        el("label", { class: "climate-field" }, "Password", passInput),
        syncOut,
        el("div", { class: "climate-dialog__actions" }, closeBtn, syncBtn, submitBtn)
      );

      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        errorBox.hidden = true;
        const email = emailInput.value.trim();
        const password = passInput.value;
        passInput.value = "";
        if (!email || !password) {
          errorBox.textContent = "Enter both email and password.";
          errorBox.hidden = false;
          return;
        }
        submitBtn.disabled = true;
        submitBtn.textContent = "Signing in\u2026";
        session.tekmarSignIn({ email, password, verify: true }).then((info) => {
          drawStatus(info);
          // If any house buildings still need initial commissioning, sync them automatically!
          if (info && Array.isArray(info.uncommissioned_buildings) && info.uncommissioned_buildings.length) {
            return session.tekmarSync({}).then((res) => {
              renderSyncResult(res);
              return session.tekmarAuth().then((fresh) => { if (fresh) drawStatus(fresh); });
            });
          }
          return info;
        }).catch((err) => {
          errorBox.textContent = (err && err.message) ? err.message : "Tekmar sign-in failed.";
          errorBox.hidden = false;
        }).finally(() => {
          submitBtn.disabled = false;
          submitBtn.textContent = "Sign in & Verify";
        });
      });

      presetDialogBody.appendChild(form);
      openDialog(presetDialog);
    }

    function openPresetPreview(slug) {
      const preset = session.preset(slug);
      if (!preset || !presetDialog) return;
      const bFilter = session.buildingFilter();
      const targetBuilding = bFilter === "all" ? null : bFilter;
      presetDialogTitle.textContent = "Apply " + clean(preset.name);
      presetDialogBody.textContent = "";
      presetDialogBody.appendChild(el("p", { class: "climate-detail__sub" }, "Calculating per-zone preview\u2026"));
      openDialog(presetDialog);

      session.previewPreset(slug, targetBuilding).then((preview) => {
        if (!presetDialog.open) return;
        presetDialogBody.textContent = "";
        const data = preview || session.presetPreviewDiff(preset, targetBuilding);
        const warnings = session.slabSetbackWarnings(preset);
        if (warnings.length) {
          const warnBox = el("div", { class: "climate-card-banners" });
          warnings.forEach((w) => {
            warnBox.appendChild(el("p", {
              class: "climate-card-banner climate-card-banner--" + (w.severity === "bad" ? "bad" : "warn")
            }, w.message));
          });
          presetDialogBody.appendChild(warnBox);
        }

        const list = el("div", { class: "climate-diff-list" });
        const results = (data && Array.isArray(data.results)) ? data.results : [];
        if (!results.length) {
          list.appendChild(el("p", { class: "climate-detail__sub" }, "No zones match this preset in the selected scope."));
        } else {
          results.forEach((row) => {
            const scale = session.units();
            const fromText = Session.formatTemp(row.from && row.from.heat, scale, 0);
            const toText = Session.formatTemp(row.to && row.to.heat, scale, 0);
            const statusLabel = row.status === "skipped_locked" ? "Skipped (Locked)"
              : row.status === "skipped_independent" ? "Skipped (Independent)"
              : row.status === "clamped" ? "Clamped"
              : row.status === "unchanged" ? "Unchanged"
              : "Will change";
            const tone = row.status === "applied" ? "heat"
              : row.status === "clamped" ? "warn"
              : row.status === "unchanged" ? "ok"
              : "muted";
            list.appendChild(el("div", { class: "climate-diff-row" },
              el("div", {},
                el("strong", {}, clean(row.label)),
                row.reason ? el("div", { class: "climate-detail__sub" }, clean(row.reason)) : null
              ),
              el("div", {},
                el("span", {}, fromText + " \u2192 " + toText + " "),
                el("span", { class: "climate-why-pill", "data-tone": tone }, statusLabel)
              )
            ));
          });
        }
        presetDialogBody.appendChild(list);

        const cancelBtn = el("button", { type: "button", class: "climate-btn climate-btn--ghost" }, "Cancel");
        cancelBtn.addEventListener("click", () => closeDialog(presetDialog));

        const footChildren = [cancelBtn];
        if (session.canControl()) {
          const applyBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary" }, "Apply Preset");
          applyBtn.addEventListener("click", () => {
            applyBtn.disabled = true;
            session.applyPreset(slug, targetBuilding).then(() => closeDialog(presetDialog));
          });
          footChildren.push(applyBtn);
        }
        presetDialogBody.appendChild(el("div", { class: "climate-dialog__foot" }, footChildren));
      });
    }

    function slugifyName(name) {
      let slug = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 64);
      if (slug && !/^[a-z]/.test(slug)) slug = "p_" + slug.slice(0, 62);
      return slug;
    }

    function captureCurrentTargets(scope) {
      const allZones = session.zones();
      const scoped = scope === "all" || scope === "estate" ? allZones : allZones.filter((z) => z.building === scope);
      const targets = {};
      scoped.forEach((z) => {
        const entry = { include: true };
        const mode = session.zoneDisplayMode(z);
        if (mode) entry.mode = mode;
        const isCool = String(mode || "").toLowerCase() === "cool";
        const dispTarget = session.zoneDisplayTarget(z);
        if (isCool) {
          if (dispTarget != null) entry.cool = Number(dispTarget);
          else if (z.cool_setpoint != null) entry.cool = Number(z.cool_setpoint);
          if (z.heat_setpoint != null && (entry.cool == null || Number(z.heat_setpoint) <= entry.cool)) {
            entry.heat = Number(z.heat_setpoint);
          }
        } else {
          if (dispTarget != null) entry.heat = Number(dispTarget);
          else if (z.heat_setpoint != null) entry.heat = Number(z.heat_setpoint);
          if (z.cool_setpoint != null && (entry.heat == null || entry.heat <= Number(z.cool_setpoint))) {
            entry.cool = Number(z.cool_setpoint);
          }
        }
        const dispFloor = session.zoneDisplayFloor(z);
        if (dispFloor != null) entry.floor = Number(dispFloor);
        const dispFan = typeof session.zoneDisplayFan === "function" ? session.zoneDisplayFan(z) : z.fan_mode;
        if (dispFan) entry.fan = String(dispFan);
        targets[z.id] = entry;
      });
      return { scoped, targets };
    }

    function openSaveCurrentProfileDialog() {
      if (!session.canManage() || !presetDialog) return;
      const bFilter = session.buildingFilter();
      let scope = bFilter === "all" ? "all" : bFilter;
      const existing = session.presets();
      const activeSet = new Set(session.buildings().map((b) => b.active_preset).filter(Boolean));
      const defaultOverwrite = existing.find((p) => activeSet.has(p.slug)) || null;
      let targetSlug = defaultOverwrite ? defaultOverwrite.slug : "__new__";

      presetDialogTitle.textContent = "Save Current Settings as Profile";
      presetDialogBody.textContent = "";

      const modeSelect = el("select", { "aria-label": "Save as new or overwrite existing profile", "data-save-profile-target": "" },
        el("option", { value: "__new__", selected: targetSlug === "__new__" }, "New profile\u2026"),
        existing.map((p) => el("option", { value: p.slug, selected: targetSlug === p.slug }, "Overwrite: " + clean(p.name)))
      );
      const nameInput = el("input", {
        type: "text",
        value: defaultOverwrite ? defaultOverwrite.name : "",
        placeholder: "e.g. Winter Evening",
        "aria-label": "Profile name",
        "data-save-profile-name": ""
      });
      const scopeSelect = el("select", { "aria-label": "Profile scope", "data-save-profile-scope": "" },
        el("option", { value: "all", selected: scope === "all" }, "All buildings"),
        session.buildings().map((b) => el("option", { value: b.id, selected: scope === b.id }, clean(b.label)))
      );

      const warningsBox = el("div", { class: "climate-card-banners" });
      const summaryEl = el("p", { class: "climate-detail__sub" }, "");
      const previewList = el("div", { class: "climate-diff-list" });
      const saveBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary", "data-save-profile-submit": "" }, "Save Profile");

      const refreshPreview = () => {
        const isOverwrite = targetSlug !== "__new__";
        saveBtn.textContent = isOverwrite ? "Overwrite Profile" : "Save Profile";
        const { scoped, targets } = captureCurrentTargets(scope);
        const scale = session.units();
        const scopeLabel = scope === "all" ? "All buildings" : (session.building(scope) ? session.building(scope).label : scope);
        summaryEl.textContent = scoped.length + " zone" + (scoped.length === 1 ? "" : "s") + " captured \u00b7 " + clean(scopeLabel);

        warningsBox.textContent = "";
        const warns = session.slabSetbackWarnings({ slug: isOverwrite ? targetSlug : slugifyName(nameInput.value), targets });
        warns.forEach((w) => {
          warningsBox.appendChild(el("p", {
            class: "climate-card-banner climate-card-banner--" + (w.severity === "bad" ? "bad" : "warn")
          }, w.message));
        });

        previewList.textContent = "";
        scoped.forEach((z) => {
          const t = targets[z.id] || {};
          const parts = [];
          if (t.mode) parts.push(clean(t.mode));
          if (String(t.mode || "").toLowerCase() === "cool" && t.cool != null) parts.push(Session.formatTemp(t.cool, scale, 0));
          else if (t.heat != null) parts.push(Session.formatTemp(t.heat, scale, 0));
          else if (t.cool != null) parts.push(Session.formatTemp(t.cool, scale, 0));
          if (t.floor != null) parts.push("Fl " + Session.formatTemp(t.floor, scale, 0));
          if (t.fan) parts.push("Fan " + clean(t.fan));
          previewList.appendChild(el("div", { class: "climate-diff-row" },
            el("strong", {}, clean(z.label)),
            el("span", { class: "climate-detail__sub" }, parts.join(" \u00b7 ") || "\u2014")
          ));
        });
      };

      modeSelect.addEventListener("change", () => {
        targetSlug = modeSelect.value;
        if (targetSlug !== "__new__") {
          const found = session.preset(targetSlug);
          if (found) {
            nameInput.value = found.name || "";
            const nextScope = found.scope === "estate" ? "all" : (found.scope || "all");
            scope = nextScope;
            scopeSelect.value = nextScope;
          }
        } else {
          nameInput.value = "";
        }
        refreshPreview();
      });
      scopeSelect.addEventListener("change", () => {
        scope = scopeSelect.value;
        refreshPreview();
      });

      const cancelBtn = el("button", { type: "button", class: "climate-btn climate-btn--ghost" }, "Cancel");
      cancelBtn.addEventListener("click", () => closeDialog(presetDialog));
      saveBtn.addEventListener("click", () => {
        const cleanName = nameInput.value.trim();
        if (!cleanName) {
          showToast("Profile name required", "Enter a name for this climate profile.", "bad");
          return;
        }
        const { targets } = captureCurrentTargets(scope);
        saveBtn.disabled = true;
        const isOverwrite = targetSlug !== "__new__";
        let work;
        if (isOverwrite) {
          const found = session.preset(targetSlug);
          const payload = { name: cleanName, scope: scope, targets: targets };
          if (found && found.revision != null) payload.revision = found.revision;
          work = session.updatePreset(targetSlug, payload);
        } else {
          const slug = slugifyName(cleanName);
          if (!slug) {
            saveBtn.disabled = false;
            showToast("Profile name invalid", "Use letters or numbers in the profile name.", "bad");
            return;
          }
          const existingSame = session.preset(slug);
          if (existingSame) {
            const payload = { name: cleanName, scope: scope, targets: targets };
            if (existingSame.revision != null) payload.revision = existingSame.revision;
            work = session.updatePreset(slug, payload);
          } else {
            work = session.createPreset({ slug: slug, name: cleanName, scope: scope, targets: targets });
          }
        }
        Promise.resolve(work).then((res) => {
          saveBtn.disabled = false;
          if (res) closeDialog(presetDialog);
        });
      });

      presetDialogBody.appendChild(el("div", { class: "climate-policy-grid" },
        el("label", { class: "climate-field" }, "Target profile", modeSelect),
        el("label", { class: "climate-field" }, "Scope", scopeSelect)
      ));
      presetDialogBody.appendChild(el("label", { class: "climate-field" }, "Profile name", nameInput));
      presetDialogBody.appendChild(summaryEl);
      presetDialogBody.appendChild(warningsBox);
      presetDialogBody.appendChild(previewList);
      presetDialogBody.appendChild(el("div", { class: "climate-dialog__foot" }, cancelBtn, saveBtn));
      refreshPreview();
      openDialog(presetDialog);
    }

    function openPresetEditor(existingPreset) {
      if (!session.canManage() || !presetDialog) return;
      const editing = Boolean(existingPreset);
      const draft = existingPreset
        ? JSON.parse(JSON.stringify(existingPreset))
        : {
            name: "",
            scope: session.buildingFilter() === "all" ? "main_house" : session.buildingFilter(),
            targets: {}
          };
      const allZones = session.zones();
      allZones.forEach((z) => {
        if (!draft.targets[z.id]) {
          draft.targets[z.id] = {
            heat: z.heat_setpoint != null ? z.heat_setpoint : 68,
            floor: z.floor_setpoint,
            mode: z.mode || "heat",
            include: draft.scope === "estate" || z.building === draft.scope
          };
        }
      });

      presetDialogTitle.textContent = editing ? "Edit " + clean(existingPreset.name) : "New Climate Preset";
      presetDialogBody.textContent = "";

      const nameInput = el("input", { type: "text", value: draft.name, placeholder: "e.g. Cozy Evening", "aria-label": "Preset name" });
      const scopeSelect = el("select", { "aria-label": "Preset scope" },
        el("option", { value: "all", selected: draft.scope === "all" || draft.scope === "estate" }, "All buildings (Estate)"),
        session.buildings().map((b) => el("option", { value: b.id, selected: draft.scope === b.id }, clean(b.label)))
      );

      const warningsBox = el("div", { class: "climate-card-banners" });
      const rowsBox = el("div", { class: "climate-diff-list" });

      const refreshWarnings = () => {
        warningsBox.textContent = "";
        const warns = session.slabSetbackWarnings(draft);
        warns.forEach((w) => {
          warningsBox.appendChild(el("p", {
            class: "climate-card-banner climate-card-banner--" + (w.severity === "bad" ? "bad" : "warn")
          }, w.message));
        });
      };

      const renderRows = () => {
        rowsBox.textContent = "";
        const scopedZones = draft.scope === "all" || draft.scope === "estate" ? allZones : allZones.filter((z) => z.building === draft.scope);
        scopedZones.forEach((z) => {
          const t = draft.targets[z.id] || (draft.targets[z.id] = { heat: z.heat_setpoint || 68, floor: z.floor_setpoint, mode: "heat", include: true });
          const incCheck = el("input", { type: "checkbox", checked: t.include !== false });
          incCheck.addEventListener("change", () => { t.include = incCheck.checked; refreshWarnings(); });
          const heatInput = el("input", { type: "number", value: t.heat != null ? t.heat : 68, step: 1, "aria-label": z.label + " heat target" });
          heatInput.addEventListener("input", () => { t.heat = Number(heatInput.value); refreshWarnings(); });

          const floorControl = z.floor_setpoint != null || z.hard_floor_max != null
            ? (() => {
                const inp = el("input", { type: "number", value: t.floor != null ? t.floor : 76, step: 1, "aria-label": z.label + " floor target" });
                inp.addEventListener("input", () => { t.floor = Number(inp.value); refreshWarnings(); });
                return inp;
              })()
            : el("span", { class: "climate-detail__sub" }, "No floor");

          const modeSel = el("select", { "aria-label": z.label + " mode" },
            (z.modes || ["heat", "off"]).map((m) => el("option", { value: m, selected: t.mode === m }, m))
          );
          modeSel.addEventListener("change", () => { t.mode = modeSel.value; });

          rowsBox.appendChild(el("div", { class: "climate-editor-row" },
            el("label", { class: "climate-check-label" }, incCheck, el("span", {}, clean(z.label))),
            el("label", { class: "climate-field" }, "Heat", heatInput),
            el("label", { class: "climate-field" }, "Floor", floorControl),
            el("label", { class: "climate-field" }, "Mode", modeSel)
          ));
        });
        refreshWarnings();
      };

      nameInput.addEventListener("input", () => { draft.name = nameInput.value; });
      scopeSelect.addEventListener("change", () => {
        draft.scope = scopeSelect.value;
        renderRows();
      });

      const cancelBtn = el("button", { type: "button", class: "climate-btn climate-btn--ghost" }, "Cancel");
      cancelBtn.addEventListener("click", () => closeDialog(presetDialog));
      const saveBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary" }, editing ? "Save Preset" : "Create Preset");
      saveBtn.addEventListener("click", () => {
        if (!String(draft.name || "").trim()) {
          showToast("Preset name", "Enter a name before saving.", "bad");
          return;
        }
        saveBtn.disabled = true;
        const scopedTargets = {};
        const scopedZones = draft.scope === "all" || draft.scope === "estate" ? allZones : allZones.filter((z) => z.building === draft.scope);
        scopedZones.forEach((z) => {
          if (draft.targets[z.id]) scopedTargets[z.id] = draft.targets[z.id];
        });
        const cleanName = draft.name.trim();
        const payload = {
          name: cleanName,
          scope: draft.scope === "estate" ? "all" : draft.scope,
          targets: scopedTargets
        };
        if (editing && existingPreset && existingPreset.revision != null) {
          payload.revision = existingPreset.revision;
        } else if (!editing) {
          payload.slug = slugifyName(cleanName);
        }
        const call = editing
          ? session.updatePreset(existingPreset.slug, payload)
          : session.createPreset(payload);
        Promise.resolve(call).then((res) => {
          saveBtn.disabled = false;
          if (res) closeDialog(presetDialog);
        });
      });

      presetDialogBody.appendChild(el("div", { class: "climate-policy-grid" },
        el("label", { class: "climate-field" }, "Preset name", nameInput),
        el("label", { class: "climate-field" }, "Scope", scopeSelect)
      ));
      presetDialogBody.appendChild(warningsBox);
      presetDialogBody.appendChild(rowsBox);
      presetDialogBody.appendChild(el("div", { class: "climate-dialog__foot" }, cancelBtn, saveBtn));
      renderRows();
      openDialog(presetDialog);
    }

    // ---- Detail Renderer (Desktop right pane & Phone dialog) ---------------

    function renderZoneDetailInto(container, zone) {
      if (!container) return;
      if (!zone) {
        const prevEmpty = detailState.get(container);
        if (prevEmpty && prevEmpty.zoneId === null) return;
        replaceContent(container, el("p", { class: "climate-detail__sub" }, "Select a zone to inspect temperatures, 24h history, and policy."));
        detailState.set(container, { zoneId: null, detailSig: "empty" });
        return;
      }
      const b = session.building(zone.building);
      const meta = session.zoneStatusMeta(zone);
      const dir = typeof session.zoneThermalDirection === "function"
        ? session.zoneThermalDirection(zone)
        : (Session.zoneThermalDirection ? Session.zoneThermalDirection(zone) : "steady");
      const scale = zone.scale || session.units();
      const canCtrl = session.canControl();
      const canMng = session.canManage();
      const locked = zone.participation === "locked";
      const zoneWritable = zone.writes_enabled !== false;
      const controlsDisabled = !canCtrl || !zoneWritable || locked || zone.online === false || zone.status === "uncommissioned";
      const hist = session.history();
      const zHist = session.zoneHistory(zone.id);
      const dispTarget = session.zoneDisplayTarget(zone);
      const dispFloor = session.zoneDisplayFloor(zone);
      const dispMode = session.zoneDisplayMode(zone);
      const dispFan = typeof session.zoneDisplayFan === "function" ? session.zoneDisplayFan(zone) : zone.fan_mode;
      const isForcedAir = zone.emitter === "forced_air" || zone.emitter === "fan_coil";
      const fanModes = Array.isArray(zone.fan_modes) && zone.fan_modes.length
        ? zone.fan_modes
        : (isForcedAir ? ["Off", "Auto", "On"] : []);
      const showFan = isForcedAir || fanModes.length > 0 || dispFan != null;
      const showFloor = dispFloor != null || zone.floor_temp != null || zone.hard_floor_max != null;
      const activeHold = Session.hasActiveHold ? Session.hasActiveHold(zone) : Boolean(zone.hold && zone.hold.kind && zone.hold.kind !== "none");
      const bannerSig = JSON.stringify(meta.banners);
      const holdCountdown = activeHold && zone.hold.until ? Session.formatCountdown(zone.hold.until) : "";
      const holdStatusText = activeHold
        ? "Active hold: " + (zone.hold.kind === "permanent" ? "Permanent" : "Until " + (Session.formatClock(zone.hold.until) || "next")) + (holdCountdown ? " (" + holdCountdown + ")" : "")
        : (zone.next_transition
          ? "Next transition: " + clean(zone.next_transition.preset_label || zone.next_transition.preset) + " at " + clean(zone.next_transition.local_time || Session.formatClock(zone.next_transition.at))
          : "");
      const showHoldBar = Boolean(canCtrl && zoneWritable && !locked);
      const holdBarSig = showHoldBar
        ? JSON.stringify([zone.id, activeHold, activeHold ? zone.hold.kind : "none", Boolean(zone.drifted)])
        : "";
      const chartSig = [
        zone.id, scale, zone.floor_temp != null,
        historySigOf(zHist, hist && hist.outdoor)
      ].join("|");
      const controlsSig = JSON.stringify({
        zoneId: zone.id,
        canCtrl, canMng, zoneWritable, locked, controlsDisabled,
        showFloor, showFan,
        modes: zone.modes || ["heat", "off"],
        fanModes: showFan ? (fanModes.length ? fanModes : ["Off", "Auto", "On"]) : []
      });
      const detailSig = controlsSig + "|" + JSON.stringify({
        label: zone.label,
        bLabel: b ? b.label : "",
        emitter: zone.emitter,
        flooring: zone.flooring,
        tone: meta.tone,
        glyph: meta.glyph,
        why: meta.text,
        bannerSig,
        holdStatusText,
        holdBarSig,
        air: zone.air_temp,
        dir,
        floor: zone.floor_temp,
        hum: zone.humidity,
        dispTarget, dispFloor, dispMode, dispFan,
        fanActive: zone.fan_active,
        part: zone.participation,
        owner: zone.schedule_owner,
        hMin: zone.hard_min,
        hMax: zone.hard_max,
        hFl: zone.hard_floor_max,
        model: zone.model,
        addr: zone.address,
        ws: zone.write_state,
        chartSig
      });

      const prev = detailState.get(container);
      if (prev && prev.detailSig === detailSig) return;

      const subText = [b ? clean(b.label) : "", Session.emitterLabel(zone.emitter), Session.flooringLabel(zone.flooring)].filter(Boolean).join(" \u00b7 ");
      const metaTempText = [
        zone.floor_temp != null ? "Floor " + Session.formatTemp(zone.floor_temp, scale) + (zone.hard_floor_max ? " / " + Session.formatTemp(zone.hard_floor_max, scale, 0) + " Max" : "") : null,
        zone.humidity != null ? zone.humidity + "% RH" : null
      ].filter(Boolean).join(" \u00b7 ");
      const fanHeadParts = ["Fan"];
      if (dispFan) fanHeadParts.push(clean(dispFan));
      if (zone.fan_active === true) fanHeadParts.push("Running");
      else if (zone.fan_active === false) fanHeadParts.push("Idle");
      const fanHead = fanHeadParts.join(" \u00b7 ");
      const wsText = !zoneWritable ? "read-only" : clean(zone.write_state || "confirmed");
      const hardRangeText = Session.formatTemp(zone.hard_min, scale, 0) + " \u2013 " + Session.formatTemp(zone.hard_max, scale, 0);
      const hardFloorText = zone.hard_floor_max != null ? Session.formatTemp(zone.hard_floor_max, scale, 0) : "\u2014";
      const thermostatText = [clean(zone.model), clean(zone.address)].filter(Boolean).join(" \u00b7 ") || "\u2014";

      // Fast in-place patch when staying on the same zone with same structure (zero flash!).
      if (prev && prev.zoneId === zone.id && prev.controlsSig === controlsSig && prev.refs) {
        const r = prev.refs;
        setText(r.titleEl, clean(zone.label));
        setText(r.subEl, subText);
        setAttr(r.whyEl, "data-tone", meta.tone);
        setText(r.whyEl, meta.glyph + " " + meta.text);
        if (prev.bannerSig !== bannerSig) {
          syncBanners(r.bannerHost, meta.banners);
          prev.bannerSig = bannerSig;
        }
        if (prev.chartSig !== chartSig && r.chartHost) {
          const nextSvg = buildZoneDetailChartSvg(zone, zHist, hist && hist.outdoor, Session);
          if (r.chartSvg && typeof r.chartSvg.replaceWith === "function") {
            r.chartSvg.replaceWith(nextSvg);
          } else {
            replaceContent(r.chartHost, nextSvg);
          }
          r.chartSvg = nextSvg;
        }
        setText(r.airEl, Session.formatTemp(zone.air_temp, scale));
        syncDirectionEl(r.airDirEl, dir, { showSteadyArrow: false, hideSteady: true });
        setText(r.airMetaEl, metaTempText);
        setText(r.targetEl, Session.formatTemp(dispTarget, scale, 0));
        if (r.floorNumEl) {
          setText(r.floorNumEl, Session.formatTemp(dispFloor, scale, 0));
          setText(r.floorSubEl, "Current floor: " + Session.formatTemp(zone.floor_temp, scale) + (zone.hard_floor_max ? " (Hard max " + Session.formatTemp(zone.hard_floor_max, scale, 0) + ")" : ""));
        }
        const dispModeLow = String(dispMode || "").toLowerCase();
        r.modeBtns.forEach(({ mode, btn }) => {
          const active = dispModeLow === String(mode || "").toLowerCase();
          const nextClass = "climate-mode-btn" + (active ? " is-active" : "");
          if (btn.className !== nextClass) btn.className = nextClass;
          setAttr(btn, "aria-pressed", active ? "true" : "false");
        });
        if (r.fanHeadEl) {
          setText(r.fanHeadEl, fanHead);
          const dispFanLow = String(dispFan || "").toLowerCase();
          r.fanBtns.forEach(({ fm, btn }) => {
            const active = dispFanLow !== "" && dispFanLow === String(fm || "").toLowerCase();
            const nextClass = "climate-mode-btn" + (active ? " is-active" : "");
            if (btn.className !== nextClass) btn.className = nextClass;
            setAttr(btn, "aria-pressed", active ? "true" : "false");
          });
        }
        if (r.holdSectionEl) {
          setText(r.holdStatusEl, holdStatusText);
          setHidden(r.holdStatusEl, !holdStatusText);
          if (prev.holdBarSig !== holdBarSig) {
            replaceContent(r.holdBarHost, showHoldBar ? buildHoldBar(zone) : []);
            setHidden(r.holdBarHost, !showHoldBar);
            prev.holdBarSig = holdBarSig;
          }
          setHidden(r.holdSectionEl, !holdStatusText && !showHoldBar);
        }
        if (r.partSelect && doc.activeElement !== r.partSelect) {
          r.partSelect.value = zone.participation === "normal" ? "follow" : (zone.participation || "follow");
        }
        if (r.ownerSelect && doc.activeElement !== r.ownerSelect) {
          r.ownerSelect.value = zone.schedule_owner === "observe_only" ? "observe" : (zone.schedule_owner || "observe");
        }
        setText(r.hardRangeEl, hardRangeText);
        setText(r.hardFloorEl, hardFloorText);
        setText(r.thermostatEl, thermostatText);
        setText(r.wsEl, wsText);
        prev.detailSig = detailSig;
        prev.chartSig = chartSig;
        return;
      }

      const wrap = el("div", { class: "climate-detail" });
      const titleEl = el("h2", {}, clean(zone.label));
      const subEl = el("p", { class: "climate-detail__sub" }, subText);
      const whyEl = el("span", { class: "climate-why-pill", "data-tone": meta.tone }, meta.glyph + " " + meta.text);

      wrap.appendChild(el("div", { class: "climate-detail__head" },
        el("div", {}, titleEl, subEl),
        whyEl
      ));

      const bannerHost = el("div", { class: "climate-card-banners", hidden: true });
      syncBanners(bannerHost, meta.banners);
      wrap.appendChild(bannerHost);

      // Dual-axis 24h pure-SVG chart
      const chartSvg = buildZoneDetailChartSvg(zone, zHist, hist && hist.outdoor, Session);
      const chartHost = el("div", {}, chartSvg);
      const chartCard = el("div", { class: "climate-chart-card" },
        chartHost,
        el("div", { class: "climate-chart-legend" },
          el("span", { class: "climate-legend-item" }, el("span", { class: "climate-swatch climate-swatch--air" }), "Air"),
          zone.floor_temp != null ? el("span", { class: "climate-legend-item" }, el("span", { class: "climate-swatch climate-swatch--floor" }), "Floor") : null,
          el("span", { class: "climate-legend-item" }, el("span", { class: "climate-swatch climate-swatch--target" }), "Target"),
          el("span", { class: "climate-legend-item" }, el("span", { class: "climate-swatch climate-swatch--outdoor" }), "Outdoor"),
          el("span", { class: "climate-legend-item" }, el("span", { class: "climate-swatch climate-swatch--call" }), "Heat call")
        )
      );
      wrap.appendChild(chartCard);

      // Air & Floor steppers
      const downAir = el("button", { type: "button", class: "climate-step-btn", "aria-label": "Lower " + clean(zone.label) + " target", disabled: controlsDisabled }, "\u2212");
      const upAir = el("button", { type: "button", class: "climate-step-btn", "aria-label": "Raise " + clean(zone.label) + " target", disabled: controlsDisabled }, "+");
      bindStepperButton(downAir, zone.id, -1, "heat");
      bindStepperButton(upAir, zone.id, 1, "heat");
      const airEl = el("span", { class: "climate-temps__air" }, Session.formatTemp(zone.air_temp, scale));
      const airDirEl = el("span", { class: "climate-dir climate-dir--detail", "data-dir": "steady", "aria-hidden": "true", hidden: true }, "");
      syncDirectionEl(airDirEl, dir, { showSteadyArrow: false, hideSteady: true });
      const airMetaEl = el("span", { class: "climate-temps__meta" }, metaTempText);
      const targetEl = el("span", { class: "climate-stepper__num" }, Session.formatTemp(dispTarget, scale, 0));

      const stepRow = el("div", { class: "climate-zone-card__body" },
        el("div", { class: "climate-temps" },
          el("div", { class: "climate-temps__primary" }, airEl, airDirEl),
          airMetaEl
        ),
        el("div", { class: "climate-stepper", role: "group", "aria-label": clean(zone.label) + " air target" },
          downAir,
          el("div", { class: "climate-stepper__val" },
            el("span", { class: "climate-stepper__label" }, "Air Target"),
            targetEl
          ),
          upAir
        )
      );
      wrap.appendChild(stepRow);

      // Floor setpoint stepper when supported
      let floorNumEl = null;
      let floorSubEl = null;
      if (showFloor) {
        const downFl = el("button", { type: "button", class: "climate-step-btn", "aria-label": "Lower " + clean(zone.label) + " floor target", disabled: controlsDisabled }, "\u2212");
        const upFl = el("button", { type: "button", class: "climate-step-btn", "aria-label": "Raise " + clean(zone.label) + " floor target", disabled: controlsDisabled }, "+");
        bindStepperButton(downFl, zone.id, -1, "floor");
        bindStepperButton(upFl, zone.id, 1, "floor");
        floorSubEl = el("span", { class: "climate-detail__sub" }, "Current floor: " + Session.formatTemp(zone.floor_temp, scale) + (zone.hard_floor_max ? " (Hard max " + Session.formatTemp(zone.hard_floor_max, scale, 0) + ")" : ""));
        floorNumEl = el("span", { class: "climate-stepper__num" }, Session.formatTemp(dispFloor, scale, 0));
        wrap.appendChild(el("div", { class: "climate-detail-section" },
          el("h3", {}, "Floor Setpoint"),
          el("div", { class: "climate-zone-card__body" },
            floorSubEl,
            el("div", { class: "climate-stepper", role: "group", "aria-label": clean(zone.label) + " floor target" },
              downFl,
              el("div", { class: "climate-stepper__val" },
                el("span", { class: "climate-stepper__label" }, "Floor"),
                floorNumEl
              ),
              upFl
            )
          )
        ));
      }

      // Mode selector
      const modeRow = el("div", { class: "climate-modes-row", role: "group", "aria-label": clean(zone.label) + " mode" });
      const dispModeLow = String(dispMode || "").toLowerCase();
      const modeBtns = [];
      (zone.modes || ["heat", "off"]).forEach((m) => {
        const active = dispModeLow === String(m || "").toLowerCase();
        const btn = el("button", {
          type: "button",
          class: "climate-mode-btn" + (active ? " is-active" : ""),
          "aria-pressed": active ? "true" : "false",
          disabled: controlsDisabled
        }, m);
        btn.addEventListener("click", () => session.setMode(zone.id, m));
        modeRow.appendChild(btn);
        modeBtns.push({ mode: m, btn });
      });
      wrap.appendChild(el("div", { class: "climate-detail-section" }, el("h3", {}, "Mode"), modeRow));

      // Fan selector for forced-air / fan-coil zones (or any zone reporting fan settings)
      let fanHeadEl = null;
      const fanBtns = [];
      if (showFan) {
        const fanRow = el("div", { class: "climate-modes-row", role: "group", "aria-label": clean(zone.label) + " fan" });
        const dispFanLow = String(dispFan || "").toLowerCase();
        (fanModes.length ? fanModes : ["Off", "Auto", "On"]).forEach((fm) => {
          const active = dispFanLow !== "" && dispFanLow === String(fm || "").toLowerCase();
          const btn = el("button", {
            type: "button",
            class: "climate-mode-btn" + (active ? " is-active" : ""),
            "aria-pressed": active ? "true" : "false",
            disabled: controlsDisabled
          }, fm);
          btn.addEventListener("click", () => session.setFanMode(zone.id, fm));
          fanRow.appendChild(btn);
          fanBtns.push({ fm, btn });
        });
        fanHeadEl = el("h3", {}, fanHead);
        wrap.appendChild(el("div", { class: "climate-detail-section" }, fanHeadEl, fanRow));
      }

      // Hold & Next Transition (persistent host so live hold/transition changes patch in-place)
      const holdStatusEl = el("p", { class: "climate-detail__sub", hidden: !holdStatusText }, holdStatusText);
      const holdBarHost = el("div", { hidden: !showHoldBar });
      if (showHoldBar) holdBarHost.appendChild(buildHoldBar(zone));
      const holdSectionEl = el("div", { class: "climate-detail-section", hidden: !holdStatusText && !showHoldBar },
        el("h3", {}, "Hold & Schedule"),
        holdStatusEl,
        holdBarHost
      );
      wrap.appendChild(holdSectionEl);

      // Policy (Participation & Schedule Owner)
      const partSelect = el("select", { "aria-label": "Zone participation", disabled: !canMng },
        [["follow", "Follow presets & schedule"], ["independent", "Independent"], ["locked", "Locked"]].map(([v, lbl]) =>
          el("option", { value: v, selected: zone.participation === v || (v === "follow" && zone.participation === "normal") }, lbl)
        )
      );
      partSelect.addEventListener("change", () => session.saveZonePolicy(zone.id, { participation: partSelect.value }));

      const ownerSelect = el("select", { "aria-label": "Schedule owner", disabled: !canMng },
        [["thermite", "Thermite"], ["native", "Native thermostat"], ["observe", "Observe only"]].map(([v, lbl]) =>
          el("option", { value: v, selected: zone.schedule_owner === v || (v === "observe" && zone.schedule_owner === "observe_only") }, lbl)
        )
      );
      ownerSelect.addEventListener("change", () => session.saveZonePolicy(zone.id, { schedule_owner: ownerSelect.value }));

      wrap.appendChild(el("div", { class: "climate-detail-section" },
        el("h3", {}, "Policy"),
        el("div", { class: "climate-policy-grid" },
          el("label", { class: "climate-field" }, "Participation", partSelect),
          el("label", { class: "climate-field" }, "Schedule Owner", ownerSelect)
        )
      ));

      // Hard Safety Clamps & Hardware Facts
      const hardRangeEl = el("dd", {}, hardRangeText);
      const hardFloorEl = el("dd", {}, hardFloorText);
      const thermostatEl = el("dd", {}, thermostatText);
      const wsEl = el("dd", {}, wsText);
      wrap.appendChild(el("div", { class: "climate-detail-section" },
        el("h3", {}, "Safety Clamps & Hardware"),
        el("dl", { class: "climate-facts" },
          el("div", {}, el("dt", {}, "Hard Air Range"), hardRangeEl),
          el("div", {}, el("dt", {}, "Hard Floor Max"), hardFloorEl),
          el("div", {}, el("dt", {}, "Thermostat"), thermostatEl),
          el("div", {}, el("dt", {}, "Write State"), wsEl)
        )
      ));

      replaceContent(container, wrap);
      detailState.set(container, {
        zoneId: zone.id,
        detailSig,
        controlsSig,
        chartSig,
        bannerSig,
        holdBarSig,
        refs: {
          titleEl, subEl, whyEl, bannerHost, chartHost, chartSvg,
          airEl, airDirEl, airMetaEl, targetEl, floorNumEl, floorSubEl,
          modeBtns, fanHeadEl, fanBtns,
          holdSectionEl, holdStatusEl, holdBarHost,
          partSelect, ownerSelect, hardRangeEl, hardFloorEl, thermostatEl, wsEl
        }
      });
    }

    function buildHoldBar(zone) {
      const bar = el("div", { class: "climate-hold-bar", role: "group", "aria-label": clean(zone.label) + " hold duration" });
      const activeHold = Session.hasActiveHold ? Session.hasActiveHold(zone) : Boolean(zone.hold && zone.hold.kind && zone.hold.kind !== "none");
      const activeKind = activeHold ? zone.hold.kind : "";
      const choices = [
        ["until_next", null, "Until next"],
        ["temporary", 120, "2h"],
        ["temporary", 240, "4h"],
        ["permanent", null, "\u221e"]
      ];
      choices.forEach(([kind, mins, label]) => {
        const active = kind === activeKind && (kind !== "temporary" || activeHold);
        const btn = el("button", {
          type: "button",
          class: "climate-hold-btn" + (active ? " is-active" : ""),
          "aria-pressed": active ? "true" : "false"
        }, label);
        btn.addEventListener("click", () => session.setHold(zone.id, kind, mins));
        bar.appendChild(btn);
      });
      if (activeHold || zone.drifted) {
        const resBtn = el("button", { type: "button", class: "climate-hold-btn climate-hold-btn--resume" }, "Resume");
        resBtn.addEventListener("click", () => session.resumeZone(zone.id));
        bar.appendChild(resBtn);
      }
      return bar;
    }

    // ---- View Renderers ----------------------------------------------------

    function buildZoneTargetNode(zone, controlsDisabled, dispTarget, scale) {
      if (!controlsDisabled) {
        const downBtn = el("button", {
          type: "button",
          class: "climate-step-btn climate-step-btn--row",
          "aria-label": "Lower " + clean(zone.label) + " target",
          disabled: false
        }, "\u2212");
        const upBtn = el("button", {
          type: "button",
          class: "climate-step-btn climate-step-btn--row",
          "aria-label": "Raise " + clean(zone.label) + " target",
          disabled: false
        }, "+");
        const numEl = el("span", { class: "climate-stepper__num climate-stepper__num--row" }, Session.formatTemp(dispTarget, scale, 0));
        bindStepperButton(downBtn, zone.id, -1, "heat");
        bindStepperButton(upBtn, zone.id, 1, "heat");
        return {
          node: el("div", { class: "climate-stepper climate-stepper--row", role: "group", "aria-label": clean(zone.label) + " setpoint" }, downBtn, numEl, upBtn),
          numEl,
          roTargetEl: null,
          interactive: true
        };
      }
      const roTargetEl = el("span", { class: "climate-zone-row__target", "aria-label": "Target" },
        Session.formatTemp(dispTarget, scale, 0));
      return { node: roTargetEl, numEl: null, roTargetEl, interactive: false };
    }

    function renderZonesView() {
      const zones = session.filteredZones();
      const sel = session.selectedZone();
      const canCtrl = session.canControl();

      if (!zones.length) {
        const emptyText = session.loading() ? "Reading climate zones\u2026" : "No climate zones configured.";
        if (lastZonesStructureSig !== "empty:" + emptyText) {
          replaceContent(zonesListEl, el("p", { class: "climate-notice" }, emptyText));
          zoneRowRefs.clear();
          buildingHeadingMetaRefs.clear();
          lastZonesStructureSig = "empty:" + emptyText;
        }
        renderZoneDetailInto(detailPaneEl, null);
        return;
      }

      const showGroups = session.buildingFilter() === "all" && session.buildings().length > 1;
      const structureSig = JSON.stringify({
        showGroups,
        rows: zones.map((z) => [z.building, z.id])
      });

      if (structureSig !== lastZonesStructureSig) {
        zoneRowRefs.clear();
        buildingHeadingMetaRefs.clear();
        const groups = [];
        let lastB = null;
        let groupEl = null;
        let rowsWrap = null;

        zones.forEach((zone) => {
          if (!groupEl || (showGroups && zone.building !== lastB)) {
            lastB = zone.building;
            groupEl = el("section", { class: "climate-building-group" });
            if (showGroups) {
              const b = session.building(zone.building);
              const metaSpan = el("span", { class: "climate-building-heading__meta" }, "");
              buildingHeadingMetaRefs.set(zone.building, metaSpan);
              groupEl.appendChild(el("div", { class: "climate-building-heading" },
                el("h2", {}, clean(b ? b.label : zone.building)),
                metaSpan
              ));
            }
            rowsWrap = el("div", { class: "climate-building-rows" });
            groupEl.appendChild(rowsWrap);
            groups.push(groupEl);
          }

          const nameEl = el("span", { class: "climate-zone-card__name" }, clean(zone.label));
          const subEl = el("span", { class: "climate-zone-card__sub", hidden: true }, "");
          const titleBtn = el("button", {
            type: "button",
            class: "climate-zone-card__title-btn",
            "data-climate-select": zone.id
          }, nameEl, subEl);
          titleBtn.addEventListener("click", () => {
            session.selectZone(zone.id);
            const isNarrow = typeof win.matchMedia === "function" && win.matchMedia("(max-width: 999px)").matches;
            if (isNarrow && zoneSheet) {
              const cur = session.zone(zone.id);
              zoneSheetTitle.textContent = clean(cur ? cur.label : zone.label);
              renderZoneDetailInto(zoneSheetBody, cur);
              openDialog(zoneSheet);
            }
          });

          const whyEl = el("span", { class: "climate-why-pill climate-why-pill--compact", "data-tone": "ok" }, "");
          const airEl = el("span", { class: "climate-temps__air climate-temps__air--row" }, "");
          const dirEl = el("span", { class: "climate-dir climate-dir--row", "data-dir": "steady", "aria-hidden": "true" }, "");
          const tgt = buildZoneTargetNode(zone, true, null, zone.scale || session.units());
          const bannerWrap = el("div", { class: "climate-card-banners", hidden: true });
          const rowEl = el("div", { class: "climate-zone-row" }, titleBtn, whyEl, airEl, dirEl, tgt.node);
          const card = el("article", {
            class: "climate-zone-card",
            "data-zone-id": zone.id,
            "data-tone": "ok"
          }, rowEl, bannerWrap);

          rowsWrap.appendChild(card);
          zoneRowRefs.set(zone.id, {
            card, nameEl, subEl, whyEl, airEl, dirEl,
            targetNode: tgt.node, numEl: tgt.numEl, roTargetEl: tgt.roTargetEl, interactive: tgt.interactive,
            bannerWrap, lastSig: "", lastBannerSig: ""
          });
        });
        replaceContent(zonesListEl, groups);
        lastZonesStructureSig = structureSig;
      }

      if (showGroups) {
        buildingHeadingMetaRefs.forEach((metaSpan, bId) => {
          const b = session.building(bId);
          const sum = session.buildingSummary(b);
          const metaParts = [];
          if (b && b.outdoor_temp != null) metaParts.push("Out " + Session.formatTemp(b.outdoor_temp, session.units(), 0));
          if (sum && sum.presetBadge) metaParts.push(sum.presetBadge);
          if (sum) metaParts.push(sum.heatingCount + "/" + sum.totalZones + " heating");
          setText(metaSpan, metaParts.join(" \u00b7 "));
        });
      }

      zones.forEach((zone) => {
        const ref = zoneRowRefs.get(zone.id);
        if (!ref) return;
        const meta = session.zoneStatusMeta(zone);
        const dir = typeof session.zoneThermalDirection === "function"
          ? session.zoneThermalDirection(zone)
          : (Session.zoneThermalDirection ? Session.zoneThermalDirection(zone) : "steady");
        const scale = zone.scale || session.units();
        const isSel = Boolean(sel && sel.id === zone.id);
        const locked = zone.participation === "locked";
        const zoneWritable = zone.writes_enabled !== false;
        const controlsDisabled = !canCtrl || !zoneWritable || locked || zone.online === false || zone.status === "uncommissioned";
        const dispTarget = session.zoneDisplayTarget(zone);

        const inlineMetaParts = [];
        if (zone.floor_temp != null) inlineMetaParts.push("Fl " + Session.formatTemp(zone.floor_temp, scale, 0));
        if (zone.humidity != null) inlineMetaParts.push(zone.humidity + "%");
        const dispFanRow = typeof session.zoneDisplayFan === "function" ? session.zoneDisplayFan(zone) : zone.fan_mode;
        if (zone.emitter === "forced_air" || zone.emitter === "fan_coil") {
          if (dispFanRow) inlineMetaParts.push("Fan " + clean(dispFanRow));
          else if (zone.fan_active === true) inlineMetaParts.push("Fan");
        }
        if (Session.hasActiveHold ? Session.hasActiveHold(zone) : Boolean(zone.hold && zone.hold.kind && zone.hold.kind !== "none")) {
          inlineMetaParts.push("Hold");
        }
        const subText = inlineMetaParts.join(" \u00b7 ");
        const bannerSig = JSON.stringify(meta.banners);
        const rowSig = JSON.stringify([
          isSel, zone.label, subText, meta.tone, meta.glyph, meta.text,
          zone.air_temp, dir, dispTarget, scale, controlsDisabled, bannerSig
        ]);
        if (rowSig === ref.lastSig) return;
        ref.lastSig = rowSig;

        const nextClass = "climate-zone-card" + (isSel ? " is-selected" : "");
        if (ref.card.className !== nextClass) ref.card.className = nextClass;
        setAttr(ref.card, "data-tone", meta.tone);
        setText(ref.nameEl, clean(zone.label));
        setText(ref.subEl, subText);
        setHidden(ref.subEl, subText.length === 0);
        setAttr(ref.whyEl, "data-tone", meta.tone);
        setText(ref.whyEl, meta.glyph + " " + meta.text);
        setText(ref.airEl, Session.formatTemp(zone.air_temp, scale));

        const wantInteractive = !controlsDisabled;
        syncDirectionEl(ref.dirEl, dir, { showSteadyArrow: !wantInteractive, hideSteady: false });
        if (ref.interactive !== wantInteractive) {
          const nextTgt = buildZoneTargetNode(zone, controlsDisabled, dispTarget, scale);
          if (typeof ref.targetNode.replaceWith === "function") ref.targetNode.replaceWith(nextTgt.node);
          ref.targetNode = nextTgt.node;
          ref.numEl = nextTgt.numEl;
          ref.roTargetEl = nextTgt.roTargetEl;
          ref.interactive = nextTgt.interactive;
        } else if (ref.interactive) {
          setText(ref.numEl, Session.formatTemp(dispTarget, scale, 0));
        } else {
          setText(ref.roTargetEl, Session.formatTemp(dispTarget, scale, 0));
        }

        if (bannerSig !== ref.lastBannerSig) {
          ref.lastBannerSig = bannerSig;
          syncBanners(ref.bannerWrap, meta.banners);
        }
      });

      renderZoneDetailInto(detailPaneEl, sel);
      if (zoneSheet && zoneSheet.open && sel) {
        setText(zoneSheetTitle, clean(sel.label));
        renderZoneDetailInto(zoneSheetBody, sel);
      }
    }

    function renderScheduleView() {
      const bFilter = session.buildingFilter();
      const canCtrl = session.canControl();
      const canMng = session.canManage();
      const allBuildings = session.buildings();
      if (!scheduleBuildingId || !session.building(scheduleBuildingId)) {
        scheduleBuildingId = bFilter !== "all" ? bFilter : (allBuildings[0] ? allBuildings[0].id : null);
      } else if (bFilter !== "all" && scheduleBuildingId !== bFilter) {
        scheduleBuildingId = bFilter;
      }
      const schedSig = JSON.stringify({
        bFilter, scheduleBuildingId, canCtrl, canMng,
        units: session.units(),
        activePresets: allBuildings.map((b) => [b.id, b.active_preset]),
        presets: session.presets(bFilter),
        sched: scheduleBuildingId ? session.schedule(scheduleBuildingId) : null,
        events: session.events(bFilter)
      });
      if (schedSig === lastScheduleSig) return;
      lastScheduleSig = schedSig;

      const stack = el("div", { class: "climate-section-stack" });
      const activePresetSet = new Set(allBuildings.map((b) => b.active_preset).filter(Boolean));

      // 1. Presets Section
      const presetHeadChildren = [el("h2", {}, "Presets")];
      if (canMng) {
        const addPresetBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary" }, "+ New Preset");
        addPresetBtn.addEventListener("click", () => openPresetEditor(null));
        presetHeadChildren.push(addPresetBtn);
      }
      const presetGrid = el("div", { class: "climate-presets-grid" });
      session.presets(bFilter).forEach((p) => {
        const isActive = activePresetSet.has(p.slug);
        const scopeLabel = p.scope === "estate" ? "All buildings" : (session.building(p.scope) ? session.building(p.scope).label : p.scope);
        const heats = Object.values(p.targets || {}).filter((t) => t && t.include !== false && t.heat != null).map((t) => Number(t.heat));
        const rangeText = heats.length
          ? Session.formatTemp(Math.min.apply(null, heats), session.units(), 0) + "\u2013" + Session.formatTemp(Math.max.apply(null, heats), session.units(), 0)
          : "\u2014";
        const warns = session.slabSetbackWarnings(p);

        const actions = [];
        const previewBtn = el("button", { type: "button", class: "climate-btn" + (canCtrl ? " climate-btn--primary" : "") }, canCtrl ? "Preview & Apply" : "Preview Targets");
        previewBtn.addEventListener("click", () => openPresetPreview(p.slug));
        actions.push(previewBtn);

        if (canMng) {
          const editBtn = el("button", { type: "button", class: "climate-btn climate-btn--ghost" }, "Edit");
          editBtn.addEventListener("click", () => openPresetEditor(p));
          const delBtn = el("button", { type: "button", class: "climate-btn climate-btn--danger" }, "Delete");
          delBtn.addEventListener("click", () => session.deletePreset(p.slug));
          actions.push(editBtn, delBtn);
        }

        presetGrid.appendChild(el("article", { class: "climate-preset-card" + (isActive ? " is-active" : "") },
          el("div", { class: "climate-preset-card__head" },
            el("strong", {}, clean(p.name)),
            isActive ? el("span", { class: "climate-why-pill", "data-tone": "ok" }, "Active") : null
          ),
          el("p", { class: "climate-preset-card__meta" }, clean(scopeLabel) + " \u00b7 " + rangeText + (warns.length ? " \u00b7 " + warns.length + " advisory" : "")),
          el("div", { class: "climate-preset-card__actions" }, actions)
        ));
      });
      stack.appendChild(el("section", {}, el("div", { class: "climate-section-head" }, presetHeadChildren), presetGrid));

      // 2. Weekly Schedule Section
      if (!scheduleBuildingId || !session.building(scheduleBuildingId)) {
        scheduleBuildingId = bFilter !== "all" ? bFilter : (allBuildings[0] ? allBuildings[0].id : null);
      } else if (bFilter !== "all" && scheduleBuildingId !== bFilter) {
        scheduleBuildingId = bFilter;
      }
      const sched = scheduleBuildingId ? session.schedule(scheduleBuildingId) : null;
      const schedSection = el("section", {});
      const schedTools = [];
      if (bFilter === "all" && allBuildings.length > 1) {
        const bSel = el("select", { "aria-label": "Schedule building" },
          allBuildings.map((b) => el("option", { value: b.id, selected: b.id === scheduleBuildingId }, clean(b.label)))
        );
        bSel.addEventListener("change", () => { scheduleBuildingId = bSel.value; renderScheduleView(); });
        schedTools.push(bSel);
      }
      if (sched && canMng) {
        const enCheck = el("input", { type: "checkbox", checked: Boolean(sched.enabled) });
        enCheck.addEventListener("change", () => {
          session.saveSchedule(scheduleBuildingId, { enabled: enCheck.checked, rules: sched.rules, revision: sched.revision });
        });
        schedTools.push(el("label", { class: "climate-check-label" }, enCheck, el("span", {}, "Schedule enabled")));
      } else if (sched) {
        schedTools.push(el("span", { class: "climate-why-pill", "data-tone": sched.enabled ? "ok" : "muted" }, sched.enabled ? "Enabled" : "Paused"));
      }
      schedSection.appendChild(el("div", { class: "climate-section-head" },
        el("h2", {}, "Weekly Schedule"),
        el("div", { class: "climate-header__actions" }, schedTools)
      ));

      if (sched) {
        schedSection.appendChild(el("div", { class: "climate-gantt-wrap" },
          buildWeeklyGanttSvg(sched, session.presets()),
          el("div", { class: "climate-chart-legend" },
            el("span", { class: "climate-legend-item" }, "Hatched blocks indicate hydronic pre-heat lead time before scheduled transitions.")
          )
        ));

        const ruleCards = el("div", { class: "climate-schedule-cards" });
        const allPresets = session.presets();
        const presetLabelOf = (slug) => {
          const found = allPresets.find((p) => p.slug === slug);
          return found ? found.name : slug;
        };
        (sched.rules || []).forEach((rule) => {
          const delRuleBtn = canMng
            ? (() => {
                const btn = el("button", { type: "button", class: "climate-btn climate-btn--danger" }, "Remove");
                btn.addEventListener("click", () => {
                  const nextRules = sched.rules.filter((r) => r.id !== rule.id);
                  session.saveSchedule(scheduleBuildingId, { enabled: sched.enabled, rules: nextRules, revision: sched.revision });
                });
                return btn;
              })()
            : null;
          ruleCards.appendChild(el("article", { class: "climate-rule-card" },
            el("div", { class: "climate-rule-card__row" },
              el("strong", {}, clean(rule.time) + " \u00b7 " + clean(presetLabelOf(rule.preset))),
              el("span", { class: "climate-why-pill", "data-tone": "muted" }, formatDaysGroup(rule.days))
            ),
            el("div", { class: "climate-rule-card__row" },
              el("span", { class: "climate-detail__sub" }, rule.preheat_minutes ? "Pre-heat lead: " + rule.preheat_minutes + " min" : "No pre-heat lead"),
              delRuleBtn
            )
          ));
        });
        schedSection.appendChild(ruleCards);

        if (canMng) {
          const daysSel = el("select", { "aria-label": "Rule days" },
            el("option", { value: "mon,tue,wed,thu,fri" }, "Mon\u2013Fri"),
            el("option", { value: "sat,sun" }, "Sat\u2013Sun"),
            el("option", { value: "mon,tue,wed,thu,fri,sat,sun" }, "Every day")
          );
          const timeInp = el("input", { type: "time", value: "07:00", "aria-label": "Transition time" });
          const presetSel = el("select", { "aria-label": "Rule preset" },
            session.presets(scheduleBuildingId).map((p) => el("option", { value: p.slug }, clean(p.name)))
          );
          const preInp = el("input", { type: "number", value: "60", min: "0", max: "720", step: "15", "aria-label": "Pre-heat minutes" });
          const addBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary" }, "Add Rule");
          addBtn.addEventListener("click", () => {
            const nextRule = {
              id: "rule_" + Date.now(),
              days: daysSel.value.split(","),
              time: timeInp.value || "07:00",
              preset: presetSel.value,
              preheat_minutes: Math.max(0, Number(preInp.value) || 0)
            };
            session.saveSchedule(scheduleBuildingId, {
              enabled: sched.enabled,
              rules: (sched.rules || []).concat([nextRule]),
              revision: sched.revision
            });
          });
          schedSection.appendChild(el("div", { class: "climate-rule-form" },
            el("label", { class: "climate-field" }, "Days", daysSel),
            el("label", { class: "climate-field" }, "Time", timeInp),
            el("label", { class: "climate-field" }, "Preset", presetSel),
            el("label", { class: "climate-field" }, "Pre-heat (min)", preInp),
            addBtn
          ));
        }
      }
      stack.appendChild(schedSection);

      // 3. Dated Events Section
      const eventsSection = el("section", {});
      eventsSection.appendChild(el("div", { class: "climate-section-head" }, el("h2", {}, "Dated Events & Arrival Pre-Heat")));
      const eventsList = el("div", { class: "climate-events-list" });
      const evs = session.events(bFilter);
      if (!evs.length) {
        eventsList.appendChild(el("p", { class: "climate-detail__sub" }, "No upcoming vacation or guest arrival events."));
      } else {
        evs.forEach((ev) => {
          const b = session.building(ev.building);
          const p = session.preset(ev.preset);
          const cd = Session.formatCountdown(ev.starts_at);
          const delBtn = canMng
            ? (() => {
                const btn = el("button", { type: "button", class: "climate-btn climate-btn--danger" }, "Delete Event");
                btn.addEventListener("click", () => session.deleteEvent(ev.id));
                return btn;
              })()
            : null;
          eventsList.appendChild(el("article", { class: "climate-event-card" },
            el("div", { class: "climate-preset-card__head" },
              el("strong", {}, clean(ev.name)),
              el("span", { class: "climate-why-pill", "data-tone": "heat" }, clean(b ? b.label : ev.building))
            ),
            el("p", { class: "climate-detail__sub" },
              Session.formatDateTimeShort(ev.starts_at) + " \u2192 " + Session.formatDateTimeShort(ev.ends_at) + (cd ? " (" + cd + ")" : "")),
            el("p", { class: "climate-event-card__badge" },
              icon("ic-calendar"),
              el("span", {}, (p ? p.name : ev.preset) + (ev.preheat_hours ? " \u00b7 " + ev.preheat_hours + "h Arrival Pre-Heat" : ""))
            ),
            delBtn ? el("div", { class: "climate-preset-card__actions" }, delBtn) : null
          ));
        });
      }
      eventsSection.appendChild(eventsList);

      if (canMng && allBuildings.length) {
        const evName = el("input", { type: "text", placeholder: "e.g. Holiday Guests", "aria-label": "Event name" });
        const evBldg = el("select", { "aria-label": "Event building" },
          allBuildings.map((b) => el("option", { value: b.id, selected: b.id === (bFilter === "all" ? allBuildings[allBuildings.length - 1].id : bFilter) }, clean(b.label)))
        );
        const evPreset = el("select", { "aria-label": "Event preset" },
          session.presets().map((p) => el("option", { value: p.slug, selected: p.slug === "guest_occupied" }, clean(p.name)))
        );
        const evPreheat = el("input", { type: "number", value: "18", min: "0", max: "72", "aria-label": "Pre-heat hours" });
        const addEvBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary" }, "Schedule Event");
        addEvBtn.addEventListener("click", () => {
          if (!evName.value.trim()) {
            showToast("Event name", "Enter a name for the event.", "bad");
            return;
          }
          const startIso = new Date(Date.now() + 48 * 3600 * 1000).toISOString();
          const endIso = new Date(Date.now() + 96 * 3600 * 1000).toISOString();
          session.createEvent({
            name: evName.value.trim(),
            building: evBldg.value,
            preset: evPreset.value,
            starts_at: startIso,
            ends_at: endIso,
            preheat_hours: Math.max(0, Number(evPreheat.value) || 0)
          });
          evName.value = "";
        });
        eventsSection.appendChild(el("div", { class: "climate-rule-form" },
          el("label", { class: "climate-field" }, "Event name", evName),
          el("label", { class: "climate-field" }, "Building", evBldg),
          el("label", { class: "climate-field" }, "Preset", evPreset),
          el("label", { class: "climate-field" }, "Pre-heat (hrs)", evPreheat),
          addEvBtn
        ));
      }

      stack.appendChild(eventsSection);
      replaceContent(schedulePanelEl, stack);
    }

    function renderPlantView() {
      const bFilter = session.buildingFilter();
      const scale = session.units();
      const bList = bFilter === "all" ? session.buildings() : session.buildings().filter((b) => b.id === bFilter);
      const plantSig = JSON.stringify({
        bFilter, scale,
        plants: bList.map((b) => ({ id: b.id, label: b.label, plant: b.plant }))
      });
      if (plantSig === lastPlantSig) return;
      lastPlantSig = plantSig;
      const stack = el("div", { class: "climate-section-stack" });

      bList.forEach((b) => {
        const plant = b.plant;
        if (!plant) return;
        const card = el("section", { class: "climate-plant-building" });
        const statusBadges = [
          el("span", { class: "climate-why-pill", "data-tone": "cool" }, "Outdoor " + Session.formatTemp(plant.outdoor_temp, scale))
        ];
        if (plant.dhw_priority) statusBadges.push(el("span", { class: "climate-why-pill", "data-tone": "warn" }, "DHW Priority Active"));
        if (plant.wwsd) statusBadges.push(el("span", { class: "climate-why-pill", "data-tone": "muted" }, "Warm Weather Shutdown"));

        card.appendChild(el("div", { class: "climate-section-head" },
          el("div", {},
            el("h2", {}, clean(b.label) + " \u00b7 " + clean(plant.controller)),
            el("p", { class: "climate-detail__sub" }, "Model " + clean(plant.model) + " \u00b7 Firmware " + clean(plant.version))
          ),
          el("div", { class: "climate-header__actions" }, statusBadges)
        ));

        // Boilers
        if (Array.isArray(plant.boilers) && plant.boilers.length) {
          const grid = el("div", { class: "climate-plant-grid" });
          plant.boilers.forEach((boil) => {
            grid.appendChild(el("article", { class: "climate-plant-tile" },
              el("div", { class: "climate-plant-tile__head" },
                el("strong", {}, clean(boil.name)),
                el("span", { class: "climate-why-pill", "data-tone": boil.demand ? "heat" : "muted" }, clean(boil.status || (boil.demand ? "Firing" : "Idle")))
              ),
              buildMeterSvg(boil.output_pct, boil.demand ? "heat" : ""),
              el("div", { class: "climate-plant-tile__nums" },
                el("span", {}, "Output ", el("strong", {}, (boil.output_pct || 0) + "%")),
                boil.supply != null ? el("span", {}, "Supply ", el("strong", {}, Session.formatTemp(boil.supply, scale, 0))) : null,
                boil.target != null ? el("span", {}, "Target ", el("strong", {}, Session.formatTemp(boil.target, scale, 0))) : null,
                el("span", {}, "Pump ", el("strong", {}, boil.pump ? "On" : "Off")),
                boil.runtime_hr != null ? el("span", {}, "Runtime ", el("strong", {}, boil.runtime_hr + " h")) : null
              )
            ));
          });
          card.appendChild(el("div", {}, el("h3", { class: "climate-detail__sub" }, "Boilers"), grid));
        }

        // Loops & Mixing
        if (Array.isArray(plant.loops) && plant.loops.length) {
          const grid = el("div", { class: "climate-plant-grid" });
          plant.loops.forEach((loop) => {
            grid.appendChild(el("article", { class: "climate-plant-tile" },
              el("div", { class: "climate-plant-tile__head" },
                el("strong", {}, clean(loop.name)),
                el("span", { class: "climate-why-pill", "data-tone": loop.demand ? "heat" : "muted" }, loop.demand ? "Demand" : "Idle")
              ),
              buildMeterSvg(loop.output_pct, loop.demand ? "heat" : ""),
              el("div", { class: "climate-plant-tile__nums" },
                el("span", {}, "Supply ", el("strong", {}, Session.formatTemp(loop.supply, scale))),
                el("span", {}, "Return ", el("strong", {}, Session.formatTemp(loop.return, scale))),
                el("span", {}, "Target ", el("strong", {}, Session.formatTemp(loop.target, scale))),
                el("span", {}, "\u0394T ", el("strong", {}, Session.formatTemp(loop.delta_t, scale))),
                el("span", {}, "Pump ", el("strong", {}, loop.pump ? "On" : "Off"))
              )
            ));
          });
          card.appendChild(el("div", {}, el("h3", { class: "climate-detail__sub" }, "Loops & Mixing"), grid));
        }

        // DHW Tanks
        if (Array.isArray(plant.tanks) && plant.tanks.length) {
          const grid = el("div", { class: "climate-plant-grid" });
          plant.tanks.forEach((tank) => {
            grid.appendChild(el("article", { class: "climate-plant-tile" },
              el("div", { class: "climate-plant-tile__head" },
                el("strong", {}, clean(tank.name)),
                el("span", { class: "climate-why-pill", "data-tone": tank.demand ? "warn" : "ok" }, tank.demand ? "Charging" : "Ready")
              ),
              el("div", { class: "climate-plant-tile__nums" },
                el("span", {}, "Temp ", el("strong", {}, Session.formatTemp(tank.temp, scale))),
                el("span", {}, "Target ", el("strong", {}, Session.formatTemp(tank.target, scale))),
                el("span", {}, "Pump ", el("strong", {}, tank.pump ? "On" : "Off"))
              )
            ));
          });
          card.appendChild(el("div", {}, el("h3", { class: "climate-detail__sub" }, "Domestic Hot Water"), grid));
        }

        // Outdoor Reset Curve
        if (plant.reset_curve) {
          const rc = plant.reset_curve;
          card.appendChild(el("div", { class: "climate-chart-card" },
            el("div", { class: "climate-section-head" },
              el("strong", {}, "Outdoor Reset Curve"),
              el("span", { class: "climate-detail__sub" },
                "Design " + Session.formatTemp(rc.design_outdoor, scale, 0) + " \u2192 " + Session.formatTemp(rc.design_supply, scale, 0) +
                " \u00b7 Bounds " + Session.formatTemp(rc.boil_min, scale, 0) + "\u2013" + Session.formatTemp(rc.boil_max, scale, 0))
            ),
            buildResetCurveSvg(rc, plant.outdoor_temp, scale, Session)
          ));
        }

        // Active Errors & Gateway Error History
        const errs = Array.isArray(plant.errors) ? plant.errors : [];
        if (errs.length) {
          card.appendChild(el("div", { class: "climate-card-banners" }, errs.map((er) => {
            const when = er.time ? " (" + Session.formatDateTimeShort(er.time) + ")" : "";
            return el("p", { class: "climate-card-banner climate-card-banner--bad" },
              clean(er.name || "Plant fault") + when + ": " + clean(er.desc || er.type || "Inspect controller"));
          })));
        } else {
          card.appendChild(el("p", { class: "climate-detail__sub" }, "Plant diagnostics: No active errors or alerts."));
        }
        const historyLog = Array.isArray(plant.error_history) ? plant.error_history : [];
        if (historyLog.length) {
          const histList = el("ul", { class: "climate-error-history__list" }, historyLog.map((er) => {
            const when = er.time ? Session.formatDateTimeShort(er.time) : "";
            const meta = [when, clean(er.type), clean(er.name || "Event")].filter(Boolean).join(" \u00b7 ");
            return el("li", { class: "climate-error-history__item" },
              el("strong", {}, meta),
              er.desc ? el("span", { class: "climate-detail__sub" }, " \u2014 " + clean(er.desc)) : null
            );
          }));
          const detailsEl = el("details", { class: "climate-error-history", open: openErrorDetails.has(b.id) },
            el("summary", { class: "climate-error-history__summary" },
              "Gateway error history (" + historyLog.length + " logged)"),
            histList
          );
          detailsEl.addEventListener("toggle", () => {
            if (detailsEl.open) openErrorDetails.add(b.id);
            else openErrorDetails.delete(b.id);
          });
          card.appendChild(detailsEl);
        }

        stack.appendChild(card);
      });

      replaceContent(plantPanelEl, stack);
    }

    function renderHistoryView() {
      const zones = session.filteredZones();
      const hist = session.history();
      const scale = session.units();
      const histSig = JSON.stringify({
        scale,
        outdoor: hist && Array.isArray(hist.outdoor) ? hist.outdoor.length + ":" + JSON.stringify(hist.outdoor[hist.outdoor.length - 1]) : "0",
        zones: zones.map((z) => [
          z.id, z.label, z.building, z.air_temp, z.heat_setpoint, z.cool_setpoint, z.floor_temp, z.emitter,
          historySigOf(session.zoneHistory(z.id), null)
        ])
      });
      if (histSig === lastHistorySig) return;
      lastHistorySig = histSig;

      const legend = el("div", { class: "climate-chart-legend" },
        el("span", { class: "climate-legend-item" }, el("span", { class: "climate-swatch climate-swatch--outdoor" }), "Outdoor"),
        zones.map((z, idx) => el("span", { class: "climate-legend-item" },
          el("span", { class: "climate-swatch climate-swatch--z" + (idx % 7) }), clean(z.label)))
      );

      const chartCard = el("section", { class: "climate-chart-card" },
        el("div", { class: "climate-section-head" },
          el("h2", {}, "24-Hour Zone Comparison"),
          el("span", { class: "climate-detail__sub" }, "Air temperatures (left axis) & Outdoor temperature (right axis)")
        ),
        buildMultiZoneHistorySvg(zones, hist, Session),
        legend
      );

      const tbody = el("tbody", {});
      zones.forEach((z) => {
        const b = session.building(z.building);
        const zh = session.zoneHistory(z.id);
        const airVals = (zh && Array.isArray(zh.air)) ? zh.air.map((p) => Number(p[1])).filter(Number.isFinite) : [];
        const demandVals = (zh && Array.isArray(zh.demand)) ? zh.demand.map((p) => Number(p[1])).filter(Number.isFinite) : [];
        const minStr = airVals.length ? Session.formatTemp(Math.min.apply(null, airVals), scale) : "\u2014";
        const maxStr = airVals.length ? Session.formatTemp(Math.max.apply(null, airVals), scale) : "\u2014";
        const dutyPct = demandVals.length
          ? Math.round((demandVals.reduce((a, c) => a + (c > 0 ? 1 : 0), 0) / demandVals.length) * 100) + "%"
          : "\u2014";

        tbody.appendChild(el("tr", {},
          el("td", {}, el("strong", {}, clean(z.label))),
          el("td", {}, clean(b ? b.label : z.building)),
          el("td", {}, Session.formatTemp(z.air_temp, scale)),
          el("td", {}, minStr + " / " + maxStr),
          el("td", {}, Session.formatTemp(z.heat_setpoint, scale, 0)),
          el("td", {}, z.floor_temp != null ? Session.formatTemp(z.floor_temp, scale) : "\u2014"),
          el("td", {}, dutyPct),
          el("td", {}, Session.emitterLabel(z.emitter))
        ));
      });

      const tableWrap = el("div", { class: "climate-table-scroll", "data-scroll-cue": "" },
        el("table", { class: "climate-table" },
          el("thead", {},
            el("tr", {},
              el("th", { scope: "col" }, "Zone"),
              el("th", { scope: "col" }, "Building"),
              el("th", { scope: "col" }, "Air Now"),
              el("th", { scope: "col" }, "24h Min / Max"),
              el("th", { scope: "col" }, "Target"),
              el("th", { scope: "col" }, "Floor"),
              el("th", { scope: "col" }, "Duty"),
              el("th", { scope: "col" }, "Emitter")
            )
          ),
          tbody
        )
      );
      tableWrap.addEventListener("scroll", () => updateScrollCue(tableWrap));

      replaceContent(historyPanelEl, el("div", { class: "climate-section-stack" }, chartCard, tableWrap));
    }

    // ---- Master Render -----------------------------------------------------

    function render() {
      if (stopped) return;
      const scale = session.units();
      const est = session.estateSummary();
      const snap = session.snapshot();

      // Estate status strip & lent mobile bar title
      if (snap) {
        const parts = [];
        if (est.outdoorTemp != null) parts.push("Outdoor " + Session.formatTemp(est.outdoorTemp, scale, 0));
        if (est.boilerOutputPct != null) parts.push("Boiler " + est.boilerOutputPct + "%");
        parts.push(est.heatingCount + "/" + est.totalZones + " heating");
        if (est.faultCount > 0) parts.push(est.faultCount + " fault" + (est.faultCount === 1 ? "" : "s"));
        setText(estateStripEl, parts.join(" \u00b7 "));
        if (barTitleEl) {
          setText(barTitleEl, est.outdoorTemp != null
            ? "Climate \u00b7 " + Session.formatTemp(est.outdoorTemp, scale, 0)
            : "Climate");
        }
      } else {
        setText(estateStripEl, session.loading() ? "Reading estate climate\u2026" : "Climate unavailable");
      }

      // Guest read-only banner, admin header actions, provider auth banner & connection/error alert
      setHidden(readOnlyEl, !snap || session.canControl());
      if (saveProfileBtn) setHidden(saveProfileBtn, !snap || !session.canManage() || !session.zones().length);
      const tekmarProv = typeof session.tekmarProvider === "function" ? session.tekmarProvider() : null;
      const hasTekmar = Boolean(tekmarProv) || session.buildings().some((b) => b.provider === "tekmar_cloud");
      if (tekmarAuthBtn) {
        setHidden(tekmarAuthBtn, !snap || !session.canManage() || !hasTekmar);
        const attn = Boolean(tekmarProv && (tekmarProv.needs_auth || tekmarProv.needs_sync));
        tekmarAuthBtn.classList.toggle("is-attention", attn);
      }
      if (providerBannerEl) {
        const showProv = Boolean(snap && session.canManage() && tekmarProv && (tekmarProv.needs_auth || tekmarProv.needs_sync));
        const provSig = showProv ? JSON.stringify([tekmarProv.needs_auth, tekmarProv.needs_sync, tekmarProv.auth_circuit_open, tekmarProv.uncommissioned_buildings]) : "";
        setHidden(providerBannerEl, !showProv);
        if (showProv && provSig !== lastProviderBannerSig) {
          lastProviderBannerSig = provSig;
          const msg = tekmarProv.needs_auth
            ? (tekmarProv.auth_circuit_open
              ? "Tekmar Cloud sign-in paused after repeated failures."
              : "Tekmar 486 Cloud is not signed in yet.")
            : ("Tekmar buildings need syncing: " + (tekmarProv.uncommissioned_buildings || []).join(", "));
          const actBtn = el("button", { type: "button", class: "climate-btn climate-btn--primary climate-btn--sm" },
            tekmarProv.needs_auth ? "Sign in to Tekmar Cloud" : "Sync Buildings");
          actBtn.addEventListener("click", () => openTekmarAuthDialog());
          replaceContent(providerBannerEl, [el("span", {}, msg), actBtn]);
        } else if (!showProv) {
          lastProviderBannerSig = "";
        }
      }
      if (session.error()) {
        setText(alertEl, session.error());
        setHidden(alertEl, false);
      } else if (session.connected() === false) {
        setText(alertEl, "Not connected to thermite. Reconnecting\u2026");
        setHidden(alertEl, false);
      } else {
        setHidden(alertEl, true);
      }

      // Building switcher pills (reconciled only when buildings/filter/badges change)
      const filter = session.buildingFilter();
      const allBldgs = session.buildings();
      const bldgsWithSummary = allBldgs.map((b) => ({ b, sum: session.buildingSummary(b) }));
      const bSig = JSON.stringify({
        filter,
        list: bldgsWithSummary.map(({ b, sum }) => [b.id, b.label, sum ? sum.presetBadge : ""])
      });
      if (bSig !== lastBuildingsSig) {
        lastBuildingsSig = bSig;
        const bNodes = [];
        const allBtn = el("button", {
          type: "button",
          class: "climate-pill-btn",
          "aria-pressed": filter === "all" ? "true" : "false"
        }, "All");
        allBtn.addEventListener("click", () => session.setBuilding("all"));
        bNodes.push(allBtn);

        bldgsWithSummary.forEach(({ b, sum }) => {
          const btn = el("button", {
            type: "button",
            class: "climate-pill-btn",
            "aria-pressed": filter === b.id ? "true" : "false"
          },
          el("span", {}, clean(b.label)),
          sum && sum.presetBadge ? el("span", { class: "climate-pill-btn__meta" }, " \u00b7 " + clean(sum.presetBadge)) : null);
          btn.addEventListener("click", () => session.setBuilding(b.id));
          bNodes.push(btn);
        });
        replaceContent(buildingsEl, bNodes);
      }

      // Quick presets strip (reconciled only when presets/active set change)
      const visiblePresets = session.presets(filter);
      if (quickPresetsWrapEl) setHidden(quickPresetsWrapEl, visiblePresets.length === 0);
      const activePresetSet = new Set(allBldgs.map((b) => b.active_preset).filter(Boolean));
      const pSig = JSON.stringify(visiblePresets.map((p) => [p.slug, p.name, activePresetSet.has(p.slug)]));
      if (pSig !== lastPresetsSig) {
        lastPresetsSig = pSig;
        const pNodes = visiblePresets.map((p) => {
          const active = activePresetSet.has(p.slug);
          const btn = el("button", {
            type: "button",
            class: "climate-pill-btn climate-pill-btn--preset" + (active ? " is-active" : "")
          }, clean(p.name));
          btn.addEventListener("click", () => openPresetPreview(p.slug));
          return btn;
        });
        replaceContent(quickPresetsEl, pNodes);
      }

      // Sub-view tabs & panel visibility
      const view = session.activeView();
      tabsEl.querySelectorAll("[data-climate-view]").forEach((tabBtn) => {
        const isCurrent = tabBtn.getAttribute("data-climate-view") === view;
        setAttr(tabBtn, "aria-selected", isCurrent ? "true" : "false");
      });
      root.querySelectorAll("[data-climate-panel]").forEach((panel) => {
        setHidden(panel, panel.getAttribute("data-climate-panel") !== view);
      });

      if (view === "zones") renderZonesView();
      else if (view === "schedule") renderScheduleView();
      else if (view === "plant") renderPlantView();
      else if (view === "history") renderHistoryView();

      scheduleScrollCueUpdate();
    }

    // ---- Static Wiring -----------------------------------------------------

    tabsEl.querySelectorAll("[data-climate-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        session.setView(btn.getAttribute("data-climate-view"));
      });
    });

    const refreshBtn = $("[data-climate-refresh]");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => {
        session.refresh();
        session.loadHistory("24h");
      });
    }
    if (saveProfileBtn) {
      saveProfileBtn.addEventListener("click", () => openSaveCurrentProfileDialog());
    }
    if (tekmarAuthBtn) {
      tekmarAuthBtn.addEventListener("click", () => openTekmarAuthDialog());
    }

    root.querySelectorAll("[data-dialog-close]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeDialog(btn.closest("dialog"));
      });
    });

    [zoneSheet, presetDialog].forEach((dlg) => {
      if (!dlg) return;
      dlg.addEventListener("click", (ev) => {
        if (ev.target === dlg) closeDialog(dlg);
      });
    });

    root.querySelectorAll("[data-scroll-cue]").forEach((wrap) => {
      wrap.addEventListener("scroll", () => updateScrollCue(wrap));
    });

    const onResize = () => scheduleScrollCueUpdate();
    const onVisibility = () => session.setActive(doc.visibilityState !== "hidden");
    if (typeof win.addEventListener === "function") win.addEventListener("resize", onResize);
    if (typeof doc.addEventListener === "function") doc.addEventListener("visibilitychange", onVisibility);

    const unsub = session.subscribe((ev) => {
      if (!ev) return;
      if (ev.type === "change") render();
      else if (ev.type === "toast") showToast(ev.title, ev.body, ev.tone);
      else if (ev.type === "announce" && announceEl) announceEl.textContent = ev.message || "";
    });

    render();
    session.start();

    function stop() {
      stopped = true;
      if (root.__climateInstance === instance) root.__climateInstance = null;
      unsub();
      if (repeater) repeater.dispose();
      if (toastTimer) win.clearTimeout(toastTimer);
      if (typeof win.removeEventListener === "function") win.removeEventListener("resize", onResize);
      if (typeof doc.removeEventListener === "function") doc.removeEventListener("visibilitychange", onVisibility);
      session.stop();
    }

    const instance = { session, backend, render, stop, updateAllScrollCues };
    root.__climateInstance = instance;
    return instance;
  }

  const api = { mount, buildZoneDetailChartSvg, buildResetCurveSvg, buildWeeklyGanttSvg, buildMultiZoneHistorySvg };
  global.ClimatePage = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  if (global.document && global.ClimateBackend && global.ClimateSession) {
    const boot = () => {
      if (global.document.querySelector("[data-climate-app]") && !global.__climatePageMounted) {
        global.__climatePageMounted = mount();
      }
    };
    if (global.document.readyState === "loading") {
      global.document.addEventListener("DOMContentLoaded", boot, { once: true });
    } else {
      boot();
    }
  }
})(globalThis);
