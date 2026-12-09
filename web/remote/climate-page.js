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
    const buildingsEl = $("[data-climate-buildings]");
    const quickPresetsWrapEl = $("[data-climate-presets-wrap]");
    const quickPresetsEl = $("[data-climate-quick-presets]");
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
        node.setAttribute("data-more", "");
        return;
      }
      const left = node.scrollLeft > 2 ? "left" : "";
      const right = node.scrollLeft + node.clientWidth < node.scrollWidth - 2 ? "right" : "";
      node.setAttribute("data-more", left && right ? "both" : (left || right));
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
        el("option", { value: "estate", selected: draft.scope === "estate" }, "All buildings (Estate)"),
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
        const scopedZones = draft.scope === "estate" ? allZones : allZones.filter((z) => z.building === draft.scope);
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
        const scopedZones = draft.scope === "estate" ? allZones : allZones.filter((z) => z.building === draft.scope);
        scopedZones.forEach((z) => {
          if (draft.targets[z.id]) scopedTargets[z.id] = draft.targets[z.id];
        });
        const payload = {
          name: draft.name.trim(),
          scope: draft.scope,
          targets: scopedTargets,
          revision: existingPreset ? existingPreset.revision : undefined
        };
        const call = editing
          ? session.updatePreset(existingPreset.slug, payload)
          : session.createPreset(payload);
        Promise.resolve(call).then(() => closeDialog(presetDialog));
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
      container.textContent = "";
      if (!zone) {
        container.appendChild(el("p", { class: "climate-detail__sub" }, "Select a zone to inspect temperatures, 24h history, and policy."));
        return;
      }
      const b = session.building(zone.building);
      const meta = session.zoneStatusMeta(zone);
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

      const wrap = el("div", { class: "climate-detail" });

      wrap.appendChild(el("div", { class: "climate-detail__head" },
        el("div", {},
          el("h2", {}, clean(zone.label)),
          el("p", { class: "climate-detail__sub" },
            [b ? clean(b.label) : "", Session.emitterLabel(zone.emitter), Session.flooringLabel(zone.flooring)].filter(Boolean).join(" \u00b7 "))
        ),
        el("span", { class: "climate-why-pill", "data-tone": meta.tone }, meta.glyph + " " + meta.text)
      ));

      if (meta.banners.length) {
        const bList = el("div", { class: "climate-card-banners" });
        meta.banners.forEach((bn) => {
          bList.appendChild(el("p", { class: "climate-card-banner climate-card-banner--" + bn.tone }, bn.text));
        });
        wrap.appendChild(bList);
      }

      // Dual-axis 24h pure-SVG chart
      const chartCard = el("div", { class: "climate-chart-card" },
        buildZoneDetailChartSvg(zone, zHist, hist && hist.outdoor, Session),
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

      const stepRow = el("div", { class: "climate-zone-card__body" },
        el("div", { class: "climate-temps" },
          el("span", { class: "climate-temps__air" }, Session.formatTemp(zone.air_temp, scale)),
          el("span", { class: "climate-temps__meta" },
            [
              zone.floor_temp != null ? "Floor " + Session.formatTemp(zone.floor_temp, scale) + (zone.hard_floor_max ? " / " + Session.formatTemp(zone.hard_floor_max, scale, 0) + " Max" : "") : null,
              zone.humidity != null ? zone.humidity + "% RH" : null
            ].filter(Boolean).join(" \u00b7 "))
        ),
        el("div", { class: "climate-stepper", role: "group", "aria-label": clean(zone.label) + " air target" },
          downAir,
          el("div", { class: "climate-stepper__val" },
            el("span", { class: "climate-stepper__label" }, "Air Target"),
            el("span", { class: "climate-stepper__num" }, Session.formatTemp(dispTarget, scale, 0))
          ),
          upAir
        )
      );
      wrap.appendChild(stepRow);

      // Floor setpoint stepper when supported
      if (dispFloor != null || zone.floor_temp != null || zone.hard_floor_max != null) {
        const downFl = el("button", { type: "button", class: "climate-step-btn", "aria-label": "Lower " + clean(zone.label) + " floor target", disabled: controlsDisabled }, "\u2212");
        const upFl = el("button", { type: "button", class: "climate-step-btn", "aria-label": "Raise " + clean(zone.label) + " floor target", disabled: controlsDisabled }, "+");
        bindStepperButton(downFl, zone.id, -1, "floor");
        bindStepperButton(upFl, zone.id, 1, "floor");
        wrap.appendChild(el("div", { class: "climate-detail-section" },
          el("h3", {}, "Floor Setpoint"),
          el("div", { class: "climate-zone-card__body" },
            el("span", { class: "climate-detail__sub" }, "Current floor: " + Session.formatTemp(zone.floor_temp, scale) + (zone.hard_floor_max ? " (Hard max " + Session.formatTemp(zone.hard_floor_max, scale, 0) + ")" : "")),
            el("div", { class: "climate-stepper", role: "group", "aria-label": clean(zone.label) + " floor target" },
              downFl,
              el("div", { class: "climate-stepper__val" },
                el("span", { class: "climate-stepper__label" }, "Floor"),
                el("span", { class: "climate-stepper__num" }, Session.formatTemp(dispFloor, scale, 0))
              ),
              upFl
            )
          )
        ));
      }

      // Mode selector
      const modeRow = el("div", { class: "climate-modes-row", role: "group", "aria-label": clean(zone.label) + " mode" });
      const dispModeLow = String(dispMode || "").toLowerCase();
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
      });
      wrap.appendChild(el("div", { class: "climate-detail-section" }, el("h3", {}, "Mode"), modeRow));

      // Fan selector for forced-air / fan-coil zones (or any zone reporting fan settings)
      const isForcedAir = zone.emitter === "forced_air" || zone.emitter === "fan_coil";
      const fanModes = Array.isArray(zone.fan_modes) && zone.fan_modes.length
        ? zone.fan_modes
        : (isForcedAir ? ["Off", "Auto", "On"] : []);
      if (isForcedAir || fanModes.length || dispFan != null) {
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
        });
        const fanHead = zone.fan_active === true ? "Fan \u00b7 Running"
          : zone.fan_active === false ? "Fan \u00b7 Idle"
          : "Fan";
        wrap.appendChild(el("div", { class: "climate-detail-section" }, el("h3", {}, fanHead), fanRow));
      }

      // Hold & Next Transition
      const holdInfo = [];
      const activeHold = Session.hasActiveHold ? Session.hasActiveHold(zone) : Boolean(zone.hold && zone.hold.kind && zone.hold.kind !== "none");
      if (activeHold) {
        const cd = zone.hold.until ? Session.formatCountdown(zone.hold.until) : "";
        holdInfo.push(el("p", { class: "climate-detail__sub" },
          "Active hold: " + (zone.hold.kind === "permanent" ? "Permanent" : "Until " + (Session.formatClock(zone.hold.until) || "next")) + (cd ? " (" + cd + ")" : "")));
      } else if (zone.next_transition) {
        holdInfo.push(el("p", { class: "climate-detail__sub" },
          "Next transition: " + clean(zone.next_transition.preset_label || zone.next_transition.preset) + " at " + clean(zone.next_transition.local_time || Session.formatClock(zone.next_transition.at))));
      }
      if (canCtrl && zoneWritable && !locked) {
        const holdBar = buildHoldBar(zone);
        holdInfo.push(holdBar);
      }
      if (holdInfo.length) {
        wrap.appendChild(el("div", { class: "climate-detail-section" }, el("h3", {}, "Hold & Schedule"), holdInfo));
      }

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
      wrap.appendChild(el("div", { class: "climate-detail-section" },
        el("h3", {}, "Safety Clamps & Hardware"),
        el("dl", { class: "climate-facts" },
          el("div", {}, el("dt", {}, "Hard Air Range"), el("dd", {}, Session.formatTemp(zone.hard_min, scale, 0) + " \u2013 " + Session.formatTemp(zone.hard_max, scale, 0))),
          el("div", {}, el("dt", {}, "Hard Floor Max"), el("dd", {}, zone.hard_floor_max != null ? Session.formatTemp(zone.hard_floor_max, scale, 0) : "\u2014")),
          el("div", {}, el("dt", {}, "Thermostat"), el("dd", {}, [clean(zone.model), clean(zone.address)].filter(Boolean).join(" \u00b7 ") || "\u2014")),
          el("div", {}, el("dt", {}, "Write State"), el("dd", {}, !zoneWritable ? "read-only" : clean(zone.write_state || "confirmed")))
        )
      ));

      container.appendChild(wrap);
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

    function renderZonesView() {
      zonesListEl.textContent = "";
      const zones = session.filteredZones();
      const sel = session.selectedZone();
      const canCtrl = session.canControl();

      if (!zones.length) {
        zonesListEl.appendChild(el("p", { class: "climate-notice" }, session.loading() ? "Reading climate zones\u2026" : "No climate zones configured."));
        renderZoneDetailInto(detailPaneEl, null);
        return;
      }

      const showGroups = session.buildingFilter() === "all" && session.buildings().length > 1;
      let lastB = null;
      let groupEl = null;
      let rowsWrap = null;
      const ensureGroup = (bId) => {
        if (!groupEl || (showGroups && bId !== lastB)) {
          lastB = bId;
          groupEl = el("section", { class: "climate-building-group" });
          if (showGroups) {
            const b = session.building(bId);
            const sum = session.buildingSummary(b);
            const metaParts = [];
            if (b && b.outdoor_temp != null) metaParts.push("Out " + Session.formatTemp(b.outdoor_temp, session.units(), 0));
            if (sum && sum.presetBadge) metaParts.push(sum.presetBadge);
            if (sum) metaParts.push(sum.heatingCount + "/" + sum.totalZones + " heating");
            groupEl.appendChild(el("div", { class: "climate-building-heading" },
              el("h2", {}, clean(b ? b.label : bId)),
              el("span", { class: "climate-building-heading__meta" }, metaParts.join(" \u00b7 "))
            ));
          }
          rowsWrap = el("div", { class: "climate-building-rows" });
          groupEl.appendChild(rowsWrap);
          zonesListEl.appendChild(groupEl);
        }
        return rowsWrap;
      };

      zones.forEach((zone) => {
        const container = ensureGroup(zone.building);
        const meta = session.zoneStatusMeta(zone);
        const scale = zone.scale || session.units();
        const isSel = sel && sel.id === zone.id;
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

        const titleBtn = el("button", {
          type: "button",
          class: "climate-zone-card__title-btn",
          "data-climate-select": zone.id
        },
        el("span", { class: "climate-zone-card__name" }, clean(zone.label)),
        inlineMetaParts.length
          ? el("span", { class: "climate-zone-card__sub" }, inlineMetaParts.join(" \u00b7 "))
          : null);

        titleBtn.addEventListener("click", () => {
          session.selectZone(zone.id);
          const isNarrow = typeof win.matchMedia === "function" && win.matchMedia("(max-width: 999px)").matches;
          if (isNarrow && zoneSheet) {
            zoneSheetTitle.textContent = clean(zone.label);
            renderZoneDetailInto(zoneSheetBody, session.zone(zone.id));
            openDialog(zoneSheet);
          }
        });

        const bannerBox = meta.banners.length
          ? el("div", { class: "climate-card-banners" }, meta.banners.map((bn) =>
              el("p", { class: "climate-card-banner climate-card-banner--" + bn.tone }, bn.text)
            ))
          : null;

        let targetControl;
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
          bindStepperButton(downBtn, zone.id, -1, "heat");
          bindStepperButton(upBtn, zone.id, 1, "heat");
          targetControl = el("div", { class: "climate-stepper climate-stepper--row", role: "group", "aria-label": clean(zone.label) + " setpoint" },
            downBtn,
            el("span", { class: "climate-stepper__num climate-stepper__num--row" }, Session.formatTemp(dispTarget, scale, 0)),
            upBtn
          );
        } else {
          targetControl = el("span", { class: "climate-zone-row__target", "aria-label": "Target" },
            "\u2192 " + Session.formatTemp(dispTarget, scale, 0));
        }

        const card = el("article", {
          class: "climate-zone-card" + (isSel ? " is-selected" : ""),
          "data-zone-id": zone.id,
          "data-tone": meta.tone
        },
        el("div", { class: "climate-zone-row" },
          titleBtn,
          el("span", { class: "climate-why-pill climate-why-pill--compact", "data-tone": meta.tone }, meta.glyph + " " + meta.text),
          el("span", { class: "climate-temps__air climate-temps__air--row" }, Session.formatTemp(zone.air_temp, scale)),
          targetControl
        ),
        bannerBox);

        container.appendChild(card);
      });

      renderZoneDetailInto(detailPaneEl, sel);
      if (zoneSheet && zoneSheet.open && sel) {
        zoneSheetTitle.textContent = clean(sel.label);
        renderZoneDetailInto(zoneSheetBody, sel);
      }
    }

    function renderScheduleView() {
      schedulePanelEl.textContent = "";
      const stack = el("div", { class: "climate-section-stack" });
      const bFilter = session.buildingFilter();
      const canCtrl = session.canControl();
      const canMng = session.canManage();
      const allBuildings = session.buildings();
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
      schedulePanelEl.appendChild(stack);
    }

    function renderPlantView() {
      plantPanelEl.textContent = "";
      const bFilter = session.buildingFilter();
      const scale = session.units();
      const bList = bFilter === "all" ? session.buildings() : session.buildings().filter((b) => b.id === bFilter);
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
          card.appendChild(el("details", { class: "climate-error-history" },
            el("summary", { class: "climate-error-history__summary" },
              "Gateway error history (" + historyLog.length + " logged)"),
            histList
          ));
        }

        stack.appendChild(card);
      });

      plantPanelEl.appendChild(stack);
    }

    function renderHistoryView() {
      historyPanelEl.textContent = "";
      const zones = session.filteredZones();
      const hist = session.history();
      const scale = session.units();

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

      historyPanelEl.appendChild(el("div", { class: "climate-section-stack" }, chartCard, tableWrap));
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
        estateStripEl.textContent = parts.join(" \u00b7 ");
        if (barTitleEl) {
          barTitleEl.textContent = est.outdoorTemp != null
            ? "Climate \u00b7 " + Session.formatTemp(est.outdoorTemp, scale, 0)
            : "Climate";
        }
      } else {
        estateStripEl.textContent = session.loading() ? "Reading estate climate\u2026" : "Climate unavailable";
      }

      // Guest read-only banner & connection/error alert
      readOnlyEl.hidden = !snap || session.canControl();
      if (session.error()) {
        alertEl.textContent = session.error();
        alertEl.hidden = false;
      } else if (session.connected() === false) {
        alertEl.textContent = "Not connected to thermite. Reconnecting\u2026";
        alertEl.hidden = false;
      } else {
        alertEl.hidden = true;
      }

      // Building switcher pills
      buildingsEl.textContent = "";
      const filter = session.buildingFilter();
      const allBtn = el("button", {
        type: "button",
        class: "climate-pill-btn",
        "aria-pressed": filter === "all" ? "true" : "false"
      }, "All");
      allBtn.addEventListener("click", () => session.setBuilding("all"));
      buildingsEl.appendChild(allBtn);

      session.buildings().forEach((b) => {
        const sum = session.buildingSummary(b);
        const btn = el("button", {
          type: "button",
          class: "climate-pill-btn",
          "aria-pressed": filter === b.id ? "true" : "false"
        },
        el("span", {}, clean(b.label)),
        sum && sum.presetBadge ? el("span", { class: "climate-pill-btn__meta" }, " \u00b7 " + clean(sum.presetBadge)) : null);
        btn.addEventListener("click", () => session.setBuilding(b.id));
        buildingsEl.appendChild(btn);
      });

      // Quick presets strip (hidden when no presets exist so it adds zero vertical height)
      quickPresetsEl.textContent = "";
      const visiblePresets = session.presets(filter);
      if (quickPresetsWrapEl) quickPresetsWrapEl.hidden = visiblePresets.length === 0;
      const activePresetSet = new Set(session.buildings().map((b) => b.active_preset).filter(Boolean));
      visiblePresets.forEach((p) => {
        const active = activePresetSet.has(p.slug);
        const btn = el("button", {
          type: "button",
          class: "climate-pill-btn climate-pill-btn--preset" + (active ? " is-active" : "")
        }, clean(p.name));
        btn.addEventListener("click", () => openPresetPreview(p.slug));
        quickPresetsEl.appendChild(btn);
      });

      // Sub-view tabs & panel visibility
      const view = session.activeView();
      tabsEl.querySelectorAll("[data-climate-view]").forEach((tabBtn) => {
        const isCurrent = tabBtn.getAttribute("data-climate-view") === view;
        tabBtn.setAttribute("aria-selected", isCurrent ? "true" : "false");
      });
      root.querySelectorAll("[data-climate-panel]").forEach((panel) => {
        panel.hidden = panel.getAttribute("data-climate-panel") !== view;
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
      unsub();
      if (repeater) repeater.dispose();
      if (toastTimer) win.clearTimeout(toastTimer);
      if (typeof win.removeEventListener === "function") win.removeEventListener("resize", onResize);
      if (typeof doc.removeEventListener === "function") doc.removeEventListener("visibilitychange", onVisibility);
      session.stop();
    }

    return { session, backend, render, stop, updateAllScrollCues };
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
