/*
 * Dedicated Appliances web page controller (/appliances/): mounts into
 * .thermite-shell using AppliancesBackend + AppliancesSession + ThermiteDom +
 * ThermiteHold.
 *
 * Strict CSP compliant: DOM node construction only, pure SVG geometry attributes,
 * CSS custom properties and classes for all presentation, zero-flash in-place
 * DOM reconciliation on SSE/poll updates.
 */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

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
          if (k === "disabled" || k === "hidden" || k === "checked" || k === "selected" || k === "open") node[k] = true;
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
      return global.ThermiteDom.svgIcon("appliances-icon", id, ariaLabel);
    }
    return svgEl("svg", { class: "appliances-icon", "aria-hidden": "true", focusable: "false" },
      svgEl("use", { href: "#" + id }));
  }

  // ---- Pure-SVG 24h Temperature History Chart ------------------------------

  function buildHistoryChartSvg(app, appHist, Session) {
    const w = 480;
    const h = 148;
    const padL = 40;
    const padR = 14;
    const padT = 14;
    const padB = 24;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    const zones = Array.isArray(app && app.zones) ? app.zones : [];
    const zoneHistMap = (appHist && appHist.zones) || {};
    const allVals = [];

    zones.forEach((z) => {
      const zh = zoneHistMap[String(z.zone_id)];
      if (!zh) return;
      [zh.temp, zh.target].forEach((arr) => {
        if (!Array.isArray(arr)) return;
        arr.forEach((pt) => {
          const v = Number(Array.isArray(pt) ? pt[1] : pt);
          if (Number.isFinite(v)) allVals.push(v);
        });
      });
    });

    const minV = allVals.length ? Math.floor(Math.min.apply(null, allVals) - 2) : 0;
    const maxV = allVals.length ? Math.ceil(Math.max.apply(null, allVals) + 2) : 60;
    const span = Math.max(4, maxV - minV);
    const scale = (app && app.scale) || "F";

    const mapSeries = (arr) => {
      if (!Array.isArray(arr) || !arr.length) return "";
      const coords = [];
      for (let idx = 0; idx < arr.length; idx += 1) {
        const pt = arr[idx];
        const val = Number(Array.isArray(pt) ? pt[1] : pt);
        if (!Number.isFinite(val)) continue;
        const x = arr.length === 1 ? padL + plotW / 2 : padL + (idx / (arr.length - 1)) * plotW;
        const y = padT + (1 - (val - minV) / span) * plotH;
        coords.push(x.toFixed(1) + "," + Math.max(padT, Math.min(padT + plotH, y)).toFixed(1));
      }
      return coords.join(" ");
    };

    const grid = [];
    for (let i = 0; i <= 3; i += 1) {
      const frac = i / 3;
      const y = (padT + frac * plotH).toFixed(1);
      const val = Math.round(maxV - frac * span);
      grid.push(svgEl("line", { class: "appliances-svg__grid", x1: padL, y1: y, x2: padL + plotW, y2: y }));
      grid.push(svgEl("text", { class: "appliances-svg__label", x: padL - 5, y: Number(y) + 3, "text-anchor": "end" }, val + "\u00b0" + scale));
    }

    const xTicks = [
      [padL, "-24h"],
      [padL + plotW * 0.25, "-18h"],
      [padL + plotW * 0.5, "-12h"],
      [padL + plotW * 0.75, "-6h"],
      [padL + plotW, "Now"]
    ].map(([tx, label]) => svgEl("text", {
      class: "appliances-svg__label",
      x: tx.toFixed(1),
      y: h - 6,
      "text-anchor": label === "-24h" ? "start" : label === "Now" ? "end" : "middle"
    }, label));

    const lines = [];
    zones.forEach((z, idx) => {
      const zh = zoneHistMap[String(z.zone_id)];
      if (!zh) return;
      const tgtPts = mapSeries(zh.target);
      const tmpPts = mapSeries(zh.temp);
      const colorIdx = idx % 4;
      if (tgtPts) lines.push(svgEl("polyline", { class: "appliances-svg__target-" + colorIdx, points: tgtPts }));
      if (tmpPts) lines.push(svgEl("polyline", { class: "appliances-svg__zone-" + colorIdx, points: tmpPts }));
    });

    return svgEl("svg", {
      class: "appliances-svg",
      viewBox: "0 0 " + w + " " + h,
      role: "img",
      "aria-label": clean(app && app.label ? app.label : "Appliance") + " 24 hour temperature trend"
    }, grid, lines, xTicks);
  }

  // ---- Page Controller -----------------------------------------------------

  function mount(options) {
    const cfg = options || {};
    const doc = cfg.document || global.document;
    const win = cfg.window || global;
    const root = cfg.root || (doc && doc.querySelector("[data-appliances-app]"));
    if (!root) return null;
    if (root.__appliancesInstance && typeof root.__appliancesInstance.stop === "function") {
      root.__appliancesInstance.stop();
    }

    const Session = cfg.AppliancesSession || global.AppliancesSession;
    const Backend = cfg.AppliancesBackend || global.AppliancesBackend;
    const Hold = cfg.ThermiteHold || global.ThermiteHold;
    const access = cfg.access || (global.ThermiteAccess && global.ThermiteAccess.client) || null;

    const backend = cfg.backend || Backend.create({ access: access });
    const session = cfg.session || Session.create({ backend: backend, access: access });

    const $ = (sel) => root.querySelector(sel);
    const barTitleEl = doc.querySelector("[data-appliances-bar-title]");
    const summaryEl = $("[data-appliances-summary]");
    const liebherrAuthBtn = $("[data-appliances-liebherr-auth]");
    const refreshBtn = $("[data-appliances-refresh]");
    const readOnlyEl = $("[data-appliances-readonly]");
    const alertEl = $("[data-appliances-alert]");
    const providerBannerEl = $("[data-appliances-provider-banner]");
    const listEl = $("[data-appliances-list]");
    const liebherrDialog = $("[data-appliances-liebherr-dialog]");
    const liebherrDialogBody = $("[data-appliances-liebherr-body]");
    const toastEl = $("[data-appliances-toast]");
    const announceEl = $("[data-appliances-announce]");

    let toastTimer = 0;
    let rafId = 0;
    let pointerHandled = false;
    let stopped = false;

    // Zero-flash in-place reconciliation caches
    let lastStructureSig = "";
    let lastProviderBannerSig = "";
    const cardRefs = new Map();
    const openHistoryIds = new Set();

    function setText(node, value) {
      if (node && node.textContent !== value) node.textContent = value;
    }

    function setAttr(node, name, value) {
      if (!node) return;
      const str = String(value);
      if (node.getAttribute(name) !== str) node.setAttribute(name, str);
    }

    function clearAttr(node, name) {
      if (node && node.hasAttribute(name)) node.removeAttribute(name);
    }

    function setHidden(node, flag) {
      const next = Boolean(flag);
      if (node && node.hidden !== next) node.hidden = next;
    }

    function setDisabled(node, flag) {
      const next = Boolean(flag);
      if (node && node.disabled !== next) node.disabled = next;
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

    function historySigOf(app, appHist) {
      const zones = Array.isArray(app && app.zones) ? app.zones : [];
      const zMap = (appHist && appHist.zones) || {};
      return zones.map((z) => {
        const zh = zMap[String(z.zone_id)];
        const tArr = (zh && Array.isArray(zh.temp)) ? zh.temp : [];
        const gArr = (zh && Array.isArray(zh.target)) ? zh.target : [];
        const tTail = tArr.length ? tArr.length + ":" + JSON.stringify(tArr[tArr.length - 1]) : "0";
        const gTail = gArr.length ? gArr.length + ":" + JSON.stringify(gArr[gArr.length - 1]) : "0";
        return z.zone_id + "=" + tTail + "/" + gTail;
      }).join("|");
    }

    const repeater = Hold && typeof Hold.createRepeater === "function"
      ? Hold.createRepeater({
          window: win,
          document: doc,
          isValid: (item) => Boolean(item && item.btn && !item.btn.disabled && session.canControl()),
          onFire: (item) => {
            if (item.kind === "light") session.stepPresentationLight(item.applianceId, item.delta);
            else session.stepTarget(item.applianceId, item.zoneId, item.delta);
          }
        })
      : null;

    function bindStepperButton(btn, itemSpec) {
      btn.addEventListener("pointerdown", (ev) => {
        if (btn.disabled) return;
        pointerHandled = true;
        if (repeater) {
          repeater.start(Object.assign({ btn: btn }, itemSpec));
        } else if (itemSpec.kind === "light") {
          session.stepPresentationLight(itemSpec.applianceId, itemSpec.delta);
        } else {
          session.stepTarget(itemSpec.applianceId, itemSpec.zoneId, itemSpec.delta);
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
        if (itemSpec.kind === "light") session.stepPresentationLight(itemSpec.applianceId, itemSpec.delta);
        else session.stepTarget(itemSpec.applianceId, itemSpec.zoneId, itemSpec.delta);
      });
    }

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
      setText(toastEl, body ? title + " \u00b7 " + body : title);
      setAttr(toastEl, "data-tone", tone || "");
      setHidden(toastEl, false);
      if (toastTimer) win.clearTimeout(toastTimer);
      toastTimer = win.setTimeout(() => {
        toastTimer = 0;
        setHidden(toastEl, true);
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

    // ---- Admin Liebherr Cloud Auth & Sync Dialog ---------------------------

    function openLiebherrDialog() {
      if (!liebherrDialog || !liebherrDialogBody || !session.canManage()) return;
      liebherrDialogBody.textContent = "";

      const statusBox = el("div", { class: "appliances-provider-status" });
      const errorBox = el("p", { class: "ui-notice", "data-tone": "bad", hidden: true });
      const syncOut = el("div", { class: "appliances-provider-sync-out" });

      function drawStatus(info) {
        statusBox.textContent = "";
        if (!info) {
          statusBox.appendChild(el("p", { class: "appliances-muted" }, "Checking Liebherr Cloud status\u2026"));
          return;
        }
        let stateText = "Connected";
        let tone = "ok";
        if (info.helper_reachable === false) {
          stateText = "Appliances helper unreachable";
          tone = "bad";
        } else if (!info.configured) {
          stateText = "API key not configured";
          tone = "warn";
        } else if (info.auth_circuit_open) {
          stateText = "Auth paused after repeated failures";
          tone = "bad";
        } else if (info.last_error) {
          stateText = "Needs attention (" + clean(info.last_error) + ")";
          tone = "warn";
        }
        const metaParts = [];
        if (info.key_hint) metaParts.push("Key: " + clean(info.key_hint));
        const comm = Array.isArray(info.devices_commissioned) ? info.devices_commissioned : [];
        const uncomm = Array.isArray(info.uncommissioned_devices) ? info.uncommissioned_devices : [];
        if (comm.length) metaParts.push("Commissioned: " + comm.join(", "));
        if (uncomm.length) metaParts.push("Uncommissioned: " + uncomm.join(", "));
        statusBox.appendChild(el("div", { class: "appliances-provider-status__row" },
          el("span", { class: "ui-pill", "data-tone": tone }, stateText),
          metaParts.length ? el("span", { class: "appliances-muted" }, metaParts.join(" \u00b7 ")) : null
        ));
      }

      drawStatus(session.liebherrProvider());
      if (typeof session.liebherrAuth === "function") {
        session.liebherrAuth().then((fresh) => { if (fresh) drawStatus(fresh); }).catch(() => {});
      }

      const stepsList = el("ol", { class: "appliances-steps" },
        el("li", {}, "Open the Liebherr SmartDevice app on your phone and tap Settings."),
        el("li", {}, "Enable Become a beta tester if it is not already turned on."),
        el("li", {}, "Open HomeAPI inside Settings."),
        el("li", {}, "Tap Generate new key and paste it below.")
      );
      const keyWarn = el("p", { class: "appliances-steps__warn" },
        "Liebherr shows the generated key only once, and generating a new key immediately invalidates any previous HomeAPI key.");

      const keyInput = el("input", {
        type: "password",
        class: "appliances-input",
        autocomplete: "off",
        placeholder: "Paste Liebherr HomeAPI key",
        "data-liebherr-api-key": "",
        required: true
      });

      const submitBtn = el("button", { type: "submit", class: "ui-btn ui-btn--primary", "data-liebherr-save": "" }, "Save & Verify");
      const syncBtn = el("button", { type: "button", class: "ui-btn ui-btn--ghost", "data-liebherr-sync": "" }, "Discover & Sync");
      const closeBtn = el("button", { type: "button", class: "ui-btn ui-btn--ghost" }, "Close");
      closeBtn.addEventListener("click", () => closeDialog(liebherrDialog));

      function renderSyncResult(res) {
        syncOut.textContent = "";
        if (!res || !Array.isArray(res.devices)) return;
        const list = el("ul", { class: "appliances-sync-list" });
        res.devices.forEach((item) => {
          const name = clean(item.label || item.appliance || item.id || "Device");
          const action = clean(item.action || "synced");
          const zc = item.zone_count != null ? " \u00b7 " + item.zone_count + " zone" + (item.zone_count === 1 ? "" : "s") : "";
          list.appendChild(el("li", {}, name + ": " + action + zc));
        });
        syncOut.appendChild(list);
      }

      syncBtn.addEventListener("click", () => {
        setHidden(errorBox, true);
        setDisabled(syncBtn, true);
        setText(syncBtn, "Syncing\u2026");
        session.liebherrSync({}).then((res) => {
          renderSyncResult(res);
          return session.liebherrAuth();
        }).then((fresh) => {
          if (fresh) drawStatus(fresh);
        }).catch((err) => {
          setText(errorBox, (err && err.message) ? err.message : "Could not sync appliances.");
          setHidden(errorBox, false);
        }).finally(() => {
          setDisabled(syncBtn, false);
          setText(syncBtn, "Discover & Sync");
        });
      });

      const form = el("form", { class: "appliances-form" },
        statusBox,
        stepsList,
        keyWarn,
        el("p", { class: "appliances-muted" }, "The HomeAPI key is verified live and stored in private 0600 service custody. Never written to devices.yaml or Git."),
        errorBox,
        el("label", { class: "appliances-field" }, "Liebherr HomeAPI key", keyInput),
        syncOut,
        el("div", { class: "appliances-dialog__actions" }, closeBtn, syncBtn, submitBtn)
      );

      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        setHidden(errorBox, true);
        const apiKey = String(keyInput.value || "").trim();
        keyInput.value = "";
        if (apiKey.length < 8) {
          setText(errorBox, "Enter a Liebherr HomeAPI key (at least 8 characters).");
          setHidden(errorBox, false);
          return;
        }
        setDisabled(submitBtn, true);
        setDisabled(syncBtn, true);
        setText(submitBtn, "Verifying\u2026");
        session.liebherrSaveAuth({ api_key: apiKey, verify: true }).then((info) => {
          if (info) drawStatus(info);
          const hasUncomm = info && ((Array.isArray(info.uncommissioned_devices) && info.uncommissioned_devices.length > 0) || info.needs_sync);
          if (hasUncomm) {
            return session.liebherrSync({}).then((syncRes) => {
              renderSyncResult(syncRes);
              return session.liebherrAuth();
            }).then((fresh) => {
              if (fresh) drawStatus(fresh);
            });
          }
          return null;
        }).catch((err) => {
          setText(errorBox, (err && err.message) ? err.message : "Liebherr Cloud authentication failed.");
          setHidden(errorBox, false);
        }).finally(() => {
          setDisabled(submitBtn, false);
          setDisabled(syncBtn, false);
          setText(submitBtn, "Save & Verify");
        });
      });

      liebherrDialogBody.appendChild(form);
      openDialog(liebherrDialog);
    }

    // ---- Card Construction & Zero-Flash In-Place Patching ------------------

    function syncDirectionEl(dirEl, dir) {
      if (!dirEl) return;
      const nextDir = dir === "down" || dir === "up" ? dir : "steady";
      setAttr(dirEl, "data-dir", nextDir);
      if (nextDir === "down") {
        setText(dirEl, "\u2193");
        setAttr(dirEl, "aria-label", "Cooling toward target");
        setAttr(dirEl, "title", "Cooling toward target");
        clearAttr(dirEl, "aria-hidden");
      } else if (nextDir === "up") {
        setText(dirEl, "\u2191");
        setAttr(dirEl, "aria-label", "Warming toward target");
        setAttr(dirEl, "title", "Warming toward target");
        clearAttr(dirEl, "aria-hidden");
      } else {
        setText(dirEl, "");
        clearAttr(dirEl, "aria-label");
        clearAttr(dirEl, "title");
        setAttr(dirEl, "aria-hidden", "true");
      }
    }

    function buildCard(app) {
      const caps = session.applianceCapabilities(app);
      const nameEl = el("h2", { class: "appliances-card__name" });
      const subEl = el("span", { class: "appliances-card__sub" });
      const statusPill = el("span", { class: "ui-pill", "data-appliance-status": "" });
      const accessPill = el("span", { class: "ui-pill", "data-appliance-access": "", hidden: true });
      const cardRefreshBtn = el("button", {
        type: "button",
        class: "appliances-icon-btn",
        "data-appliance-refresh": app.id,
        "aria-label": "Refresh " + clean(app.label || app.id)
      }, icon("ic-refresh"));
      cardRefreshBtn.addEventListener("click", () => session.refreshAppliance(app.id));

      const headEl = el("header", { class: "ui-card__head appliances-card__head" },
        el("div", { class: "appliances-card__ident" }, nameEl, subEl),
        el("div", { class: "appliances-card__status" }, statusPill, accessPill, cardRefreshBtn)
      );

      const bannersEl = el("div", { class: "appliances-card__banners", hidden: true });

      const tbody = el("tbody", {});
      const zoneRows = new Map();

      (app.zones || []).forEach((z) => {
        const zName = Session.zoneLabel ? Session.zoneLabel(z) : (z.label || z.name || ("Zone " + z.zone_id));
        const zoneNameEl = el("span", { class: "appliances-zone-name" });
        const tempValEl = el("span", { "data-zone-temp": "" });
        const dirEl = el("span", { class: "appliances-dir", "data-dir": "steady", "aria-hidden": "true" });

        const downBtn = el("button", {
          type: "button",
          class: "appliances-step-btn",
          "data-step-down": String(z.zone_id),
          "aria-label": "Lower " + clean(zName) + " target"
        }, icon("ic-minus"));
        const targetValEl = el("span", { class: "appliances-stepper__val", "data-zone-target": "" });
        const upBtn = el("button", {
          type: "button",
          class: "appliances-step-btn",
          "data-step-up": String(z.zone_id),
          "aria-label": "Raise " + clean(zName) + " target"
        }, icon("ic-plus"));

        bindStepperButton(downBtn, { kind: "target", applianceId: app.id, zoneId: z.zone_id, delta: -1 });
        bindStepperButton(upBtn, { kind: "target", applianceId: app.id, zoneId: z.zone_id, delta: 1 });

        const zStatusPill = el("span", { class: "ui-pill", "data-zone-status": "" });

        const tr = el("tr", { "data-zone-row": String(z.zone_id) },
          el("td", {}, zoneNameEl),
          el("td", {}, el("span", { class: "appliances-temp-cell" }, tempValEl, dirEl)),
          el("td", {}, el("div", { class: "appliances-stepper" }, downBtn, targetValEl, upBtn)),
          el("td", {}, zStatusPill)
        );
        tbody.appendChild(tr);

        zoneRows.set(String(z.zone_id), {
          tr,
          zoneNameEl,
          tempValEl,
          dirEl,
          downBtn,
          targetValEl,
          upBtn,
          zStatusPill
        });
      });

      const tableWrap = el("div", { class: "ui-table-wrap", "data-scroll-cue": "" },
        el("table", { class: "ui-table appliances-table" },
          el("thead", {},
            el("tr", {},
              el("th", { scope: "col" }, "Zone"),
              el("th", { scope: "col" }, "Current"),
              el("th", { scope: "col" }, "Target"),
              el("th", { scope: "col" }, "Status")
            )
          ),
          tbody
        )
      );
      tableWrap.addEventListener("scroll", () => updateScrollCue(tableWrap));

      // Capability-driven mode bar
      const modesBar = el("div", { class: "appliances-modes", "data-appliance-modes": "", hidden: caps.length === 0 });
      const capControls = new Map();

      caps.forEach((cap) => {
        const capKey = cap.action + ":" + (cap.zone_id !== null && cap.zone_id !== undefined ? cap.zone_id : "_");
        if (cap.kind === "toggle") {
          const isAccent = cap.action === "partymode" || cap.action === "nightmode";
          const btn = el("button", {
            type: "button",
            class: "appliances-mode-btn",
            "data-cap-action": cap.action,
            "data-mode-kind": isAccent ? "accent" : "cool",
            "aria-pressed": "false"
          }, clean(cap.label));
          btn.addEventListener("click", () => {
            if (cap.scope === "zone") session.setZoneToggle(app.id, cap.zone_id, cap.action);
            else session.setApplianceToggle(app.id, cap.action);
          });
          modesBar.appendChild(btn);
          capControls.set(capKey, { kind: "toggle", btn });
        } else if (cap.kind === "select") {
          const selectId = "ap-" + clean(app.id) + "-" + clean(cap.action) + "-" + String(cap.zone_id ?? 0);
          const sel = el("select", {
            id: selectId,
            class: "appliances-select",
            "data-cap-action": cap.action,
            "aria-label": clean(app.label || app.id) + " " + clean(cap.label)
          },
          (cap.options || []).map((opt) => el("option", { value: opt }, Session.modeLabel(opt, app.scale || session.units()))));
          sel.addEventListener("change", () => {
            session.setZoneMode(app.id, cap.zone_id, cap.action, sel.value);
          });
          const wrap = el("div", { class: "appliances-mode-select-wrap" },
            el("label", { class: "appliances-mode-select-label", for: selectId }, clean(cap.label)),
            sel
          );
          modesBar.appendChild(wrap);
          capControls.set(capKey, { kind: "select", sel });
        } else if (cap.kind === "level") {
          const downBtn = el("button", {
            type: "button",
            class: "appliances-step-btn",
            "data-cap-action": cap.action + "-down",
            "aria-label": "Decrease " + clean(app.label || app.id) + " light"
          }, icon("ic-minus"));
          const valEl = el("span", { class: "appliances-light-control__val", "data-light-val": "" });
          const upBtn = el("button", {
            type: "button",
            class: "appliances-step-btn",
            "data-cap-action": cap.action + "-up",
            "aria-label": "Increase " + clean(app.label || app.id) + " light"
          }, icon("ic-plus"));
          bindStepperButton(downBtn, { kind: "light", applianceId: app.id, delta: -1 });
          bindStepperButton(upBtn, { kind: "light", applianceId: app.id, delta: 1 });
          const wrap = el("div", { class: "appliances-light-control", "data-cap-action": cap.action },
            el("span", { class: "appliances-mode-select-label" }, clean(cap.label)),
            downBtn,
            valEl,
            upBtn
          );
          modesBar.appendChild(wrap);
          capControls.set(capKey, { kind: "level", downBtn, valEl, upBtn });
        }
      });

      // Collapsible 24h temperature trend chart (open state preserved across updates)
      const histBody = el("div", { class: "appliances-history__body" });
      const histDetails = el("details", {
        class: "appliances-history",
        "data-appliance-history": app.id,
        open: openHistoryIds.has(app.id)
      },
      el("summary", { class: "appliances-history__summary" },
        icon("ic-chart"),
        el("span", {}, "24h temperature trend")
      ),
      histBody);
      histDetails.addEventListener("toggle", () => {
        if (histDetails.open) openHistoryIds.add(app.id);
        else openHistoryIds.delete(app.id);
      });

      const cardEl = el("article", { class: "ui-card appliances-card", "data-appliance-id": app.id },
        headEl,
        bannersEl,
        tableWrap,
        modesBar,
        histDetails
      );

      return {
        id: app.id,
        cardEl,
        nameEl,
        subEl,
        statusPill,
        accessPill,
        bannersEl,
        lastBannerSig: "",
        zoneRows,
        modesBar,
        capControls,
        histDetails,
        histBody,
        lastHistSig: ""
      };
    }

    function patchCard(refs, app) {
      const meta = session.applianceStatusMeta(app);
      const writable = session.applianceCanControl(app);
      const scale = app.scale || session.units();

      setText(refs.nameEl, clean(app.label || app.id));
      const subParts = [];
      if (app.room_label || app.room) subParts.push(clean(app.room_label || app.room));
      if (app.model) subParts.push(clean(app.model));
      const typeLbl = Session.deviceTypeLabel(app.device_type);
      if (typeLbl) subParts.push(typeLbl);
      setText(refs.subEl, subParts.join(" \u00b7 "));

      setText(refs.statusPill, meta.text);
      setAttr(refs.statusPill, "data-tone", meta.tone);

      if (!session.canControl() || app.writes_enabled === false) {
        setText(refs.accessPill, "Read-only");
        setAttr(refs.accessPill, "data-tone", "");
        setHidden(refs.accessPill, false);
      } else if (app.write_state === "pending" || app.write_state === "acknowledged") {
        setText(refs.accessPill, "Pending\u2026");
        setAttr(refs.accessPill, "data-tone", "warn");
        setHidden(refs.accessPill, false);
      } else {
        setHidden(refs.accessPill, true);
      }

      // Honest banners (only replace when banner list actually changed)
      const bSig = JSON.stringify(meta.banners || []);
      if (bSig !== refs.lastBannerSig) {
        refs.lastBannerSig = bSig;
        const list = meta.banners || [];
        if (!list.length) {
          replaceContent(refs.bannersEl, []);
          setHidden(refs.bannersEl, true);
        } else {
          replaceContent(refs.bannersEl, list.map((bn) =>
            el("p", { class: "appliances-card-banner appliances-card-banner--" + bn.tone }, bn.text)
          ));
          setHidden(refs.bannersEl, false);
        }
      }

      // Patch compartment rows in-place
      (app.zones || []).forEach((z) => {
        const row = refs.zoneRows.get(String(z.zone_id));
        if (!row) return;
        const zScale = z.unit || scale;
        const dispTarget = session.zoneDisplayTarget(app, z);
        const dir = session.zoneThermalDirection(app, z);
        const zMeta = session.zoneStatusMeta(app, z);

        const zName = Session.zoneLabel ? Session.zoneLabel(z) : (z.label || z.name || ("Zone " + z.zone_id));
        setText(row.zoneNameEl, clean(zName));
        setText(row.tempValEl, Session.formatTemp(z.temp, zScale));
        syncDirectionEl(row.dirEl, dir);
        setText(row.targetValEl, Session.formatTemp(dispTarget, zScale, 0));

        const numTarget = Number(dispTarget);
        const atMin = z.min != null && Number.isFinite(numTarget) && numTarget <= Number(z.min);
        const atMax = z.max != null && Number.isFinite(numTarget) && numTarget >= Number(z.max);
        setDisabled(row.downBtn, !writable || !Number.isFinite(numTarget) || atMin);
        setDisabled(row.upBtn, !writable || !Number.isFinite(numTarget) || atMax);

        setText(row.zStatusPill, zMeta.text);
        setAttr(row.zStatusPill, "data-tone", zMeta.tone);
      });

      // Patch capability-driven mode controls in-place
      const caps = session.applianceCapabilities(app);
      setHidden(refs.modesBar, caps.length === 0);
      caps.forEach((cap) => {
        const capKey = cap.action + ":" + (cap.zone_id !== null && cap.zone_id !== undefined ? cap.zone_id : "_");
        const ctl = refs.capControls.get(capKey);
        if (!ctl) return;
        if (ctl.kind === "toggle") {
          const on = Boolean(cap.value);
          ctl.btn.classList.toggle("is-active", on);
          setAttr(ctl.btn, "aria-pressed", on ? "true" : "false");
          setDisabled(ctl.btn, !writable);
        } else if (ctl.kind === "select") {
          const val = String(cap.value || "");
          if (ctl.sel.value !== val) ctl.sel.value = val;
          setDisabled(ctl.sel, !writable);
        } else if (ctl.kind === "level") {
          const val = Number(cap.value || 0);
          const max = Number(cap.max || 4);
          setText(ctl.valEl, val + "/" + max);
          setDisabled(ctl.downBtn, !writable || val <= 0);
          setDisabled(ctl.upBtn, !writable || val >= max);
        }
      });

      // Patch 24h SVG chart only when history data changed (never touches <details>.open)
      const appHist = session.applianceHistory(app.id);
      const hSig = historySigOf(app, appHist);
      if (hSig !== refs.lastHistSig) {
        refs.lastHistSig = hSig;
        const zones = Array.isArray(app.zones) ? app.zones : [];
        const hasAnyPoints = zones.some((z) => {
          const zh = appHist && appHist.zones && appHist.zones[String(z.zone_id)];
          return zh && Array.isArray(zh.temp) && zh.temp.length > 0;
        });
        if (!hasAnyPoints) {
          replaceContent(refs.histBody, el("p", { class: "appliances-muted" }, "No 24-hour temperature history recorded yet."));
        } else {
          const legendItems = zones.map((z, idx) =>
            el("span", { class: "appliances-legend-item" },
              el("span", { class: "appliances-swatch appliances-swatch--z" + (idx % 4) }),
              clean(Session.zoneLabel ? Session.zoneLabel(z) : (z.label || z.name || ("Zone " + z.zone_id)))
            )
          );
          legendItems.push(el("span", { class: "appliances-legend-item" },
            el("span", { class: "appliances-swatch appliances-swatch--dashed" }),
            "Target"
          ));
          replaceContent(refs.histBody, [
            buildHistoryChartSvg(app, appHist, Session),
            el("div", { class: "appliances-chart-legend" }, legendItems)
          ]);
        }
      }
    }

    function computeStructureSig(apps) {
      return JSON.stringify(apps.map((app) => [
        app.id,
        (app.zones || []).map((z) => z.zone_id),
        session.applianceCapabilities(app).map((c) => [c.action, c.zone_id, c.kind, c.options || null])
      ]));
    }

    // ---- Master Render -----------------------------------------------------

    function render() {
      if (stopped) return;
      const snap = session.snapshot();
      const apps = session.appliances();
      const sum = session.summary();

      // Header summary strip & mobile bar title
      if (snap) {
        const parts = [];
        parts.push(sum.applianceCount + " appliance" + (sum.applianceCount === 1 ? "" : "s"));
        parts.push(sum.zoneCount + " compartment" + (sum.zoneCount === 1 ? "" : "s"));
        if (sum.boostCount > 0) parts.push(sum.boostCount + " boost active");
        if (sum.offlineCount > 0) parts.push(sum.offlineCount + " offline");
        if (sum.faultCount > 0) parts.push(sum.faultCount + " fault" + (sum.faultCount === 1 ? "" : "s"));
        setText(summaryEl, parts.join(" \u00b7 "));
        if (barTitleEl) setText(barTitleEl, "Appliances");
      } else {
        setText(summaryEl, session.loading() ? "Reading appliances\u2026" : "Appliances unavailable");
      }

      // Guest read-only banner
      setHidden(readOnlyEl, !snap || session.canControl());

      // Admin Liebherr Cloud button & attention banner
      const liebherrProv = session.liebherrProvider();
      const hasLiebherr = Boolean(liebherrProv) || apps.some((a) => a.provider === "liebherr_cloud");
      if (liebherrAuthBtn) {
        setHidden(liebherrAuthBtn, !snap || !session.canManage() || !hasLiebherr);
        const attn = Boolean(liebherrProv && (liebherrProv.needs_auth || liebherrProv.needs_sync));
        liebherrAuthBtn.classList.toggle("is-attention", attn);
      }
      if (providerBannerEl) {
        const showProv = Boolean(snap && session.canManage() && liebherrProv && (liebherrProv.needs_auth || liebherrProv.needs_sync));
        const provSig = showProv
          ? JSON.stringify([liebherrProv.needs_auth, liebherrProv.needs_sync, liebherrProv.auth_circuit_open, liebherrProv.uncommissioned_devices])
          : "";
        setHidden(providerBannerEl, !showProv);
        if (showProv && provSig !== lastProviderBannerSig) {
          lastProviderBannerSig = provSig;
          const msg = liebherrProv.needs_auth
            ? (liebherrProv.auth_circuit_open
              ? "Liebherr Cloud authentication paused after repeated failures."
              : "Liebherr Cloud HomeAPI key is not configured yet.")
            : ("Liebherr appliances need syncing: " + (liebherrProv.uncommissioned_devices || []).join(", "));
          const actBtn = el("button", { type: "button", class: "ui-btn ui-btn--primary" },
            liebherrProv.needs_auth ? "Configure Liebherr Cloud" : "Discover & Sync");
          actBtn.addEventListener("click", () => openLiebherrDialog());
          replaceContent(providerBannerEl, [el("span", {}, msg), actBtn]);
        } else if (!showProv) {
          lastProviderBannerSig = "";
        }
      }

      // Connection / error alert
      if (session.error()) {
        setText(alertEl, session.error());
        setHidden(alertEl, false);
      } else if (session.connected() === false) {
        setText(alertEl, "Not connected to thermite. Reconnecting\u2026");
        setHidden(alertEl, false);
      } else {
        setHidden(alertEl, true);
      }

      // Appliance cards (zero-flash in-place reconciliation)
      if (!apps.length) {
        if (lastStructureSig !== "__empty__") {
          lastStructureSig = "__empty__";
          cardRefs.clear();
          const msg = !snap
            ? (session.loading() ? "Reading appliances\u2026" : "No appliances available.")
            : "No appliances configured on this thermite host. Run thermite appliances setup to discover Liebherr appliances automatically.";
          replaceContent(listEl, el("div", { class: "ui-card appliances-empty" }, msg));
        }
      } else {
        const sig = computeStructureSig(apps);
        if (sig !== lastStructureSig) {
          // Preserve currently open <details> state before any structural rebuild
          cardRefs.forEach((refs, id) => {
            if (refs.histDetails && refs.histDetails.open) openHistoryIds.add(id);
            else openHistoryIds.delete(id);
          });
          lastStructureSig = sig;
          cardRefs.clear();
          const frag = [];
          apps.forEach((app) => {
            const refs = buildCard(app);
            cardRefs.set(app.id, refs);
            patchCard(refs, app);
            frag.push(refs.cardEl);
          });
          replaceContent(listEl, frag);
        } else {
          apps.forEach((app) => {
            const refs = cardRefs.get(app.id);
            if (refs) patchCard(refs, app);
          });
        }
      }

      scheduleScrollCueUpdate();
    }

    // ---- Static Wiring -----------------------------------------------------

    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => {
        session.refresh();
        session.loadHistory("24h");
      });
    }
    if (liebherrAuthBtn) {
      liebherrAuthBtn.addEventListener("click", () => openLiebherrDialog());
    }

    root.querySelectorAll("[data-dialog-close]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeDialog(btn.closest("dialog"));
      });
    });

    if (liebherrDialog) {
      liebherrDialog.addEventListener("click", (ev) => {
        if (ev.target === liebherrDialog) closeDialog(liebherrDialog);
      });
    }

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
      if (root.__appliancesInstance === instance) root.__appliancesInstance = null;
      unsub();
      if (repeater) repeater.dispose();
      if (toastTimer) win.clearTimeout(toastTimer);
      if (typeof win.removeEventListener === "function") win.removeEventListener("resize", onResize);
      if (typeof doc.removeEventListener === "function") doc.removeEventListener("visibilitychange", onVisibility);
      session.stop();
    }

    const instance = { session, backend, render, stop, updateAllScrollCues, openLiebherrDialog };
    root.__appliancesInstance = instance;
    return instance;
  }

  const api = { mount, buildHistoryChartSvg };
  global.AppliancesPage = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  if (global.document && global.AppliancesBackend && global.AppliancesSession) {
    const boot = () => {
      if (global.document.querySelector("[data-appliances-app]") && !global.__appliancesPageMounted) {
        global.__appliancesPageMounted = mount();
      }
    };
    if (global.document.readyState === "loading") {
      global.document.addEventListener("DOMContentLoaded", boot, { once: true });
    } else {
      boot();
    }
  }
})(globalThis);
