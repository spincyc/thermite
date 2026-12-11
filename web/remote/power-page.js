/*
 * Dedicated Power web page controller (/power/): mounts into .thermite-shell
 * using PowerBackend + PowerSession + ThermiteDom + ThermiteHold.
 *
 * Strict CSP compliant: DOM node construction only, pure SVG geometry
 * attributes, CSS custom properties and classes, zero-flash in-place DOM
 * reconciliation on SSE/poll updates.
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
        if (v !== null && v !== undefined && v !== false) node.setAttribute(k, String(v));
      });
    }
    for (let i = 2; i < arguments.length; i += 1) {
      const c = arguments[i];
      if (c === null || c === undefined || c === false) continue;
      if (Array.isArray(c)) c.forEach((item) => { if (item) node.appendChild(item); });
      else if (typeof c === "string" || typeof c === "number") node.appendChild(doc.createTextNode(String(c)));
      else node.appendChild(c);
    }
    return node;
  }

  function icon(id, ariaLabel) {
    if (global.ThermiteDom && typeof global.ThermiteDom.svgIcon === "function") {
      return global.ThermiteDom.svgIcon("power-icon", id, ariaLabel);
    }
    return svgEl("svg", { class: "power-icon", "aria-hidden": "true", focusable: "false" },
      svgEl("use", { href: "#" + id }));
  }

  function buildHistorySvg(dev, devHist) {
    const w = 480;
    const h = 132;
    const padL = 42;
    const padR = 14;
    const padT = 14;
    const padB = 24;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    const swArr = (devHist && Array.isArray(devHist.switch_on)) ? devHist.switch_on : [];
    const wArr = (devHist && Array.isArray(devHist.power_watts)) ? devHist.power_watts : [];
    const hasWatts = wArr.length > 0;
    const maxW = hasWatts
      ? Math.max(10, Math.ceil(Math.max.apply(null, wArr.map((p) => Number(p[1]) || 0)) * 1.15))
      : 1;

    const mapPts = (arr, maxVal) => {
      if (!arr.length) return "";
      const coords = [];
      for (let i = 0; i < arr.length; i += 1) {
        const val = Number(arr[i][1]);
        if (!Number.isFinite(val)) continue;
        const x = arr.length === 1 ? padL + plotW / 2 : padL + (i / (arr.length - 1)) * plotW;
        const y = padT + (1 - Math.max(0, Math.min(1, val / maxVal))) * plotH;
        coords.push(x.toFixed(1) + "," + y.toFixed(1));
      }
      return coords.join(" ");
    };

    const grid = [];
    for (let i = 0; i <= 2; i += 1) {
      const frac = i / 2;
      const y = (padT + frac * plotH).toFixed(1);
      const label = hasWatts ? Math.round(maxW * (1 - frac)) + "W" : (i === 0 ? "ON" : i === 2 ? "OFF" : "");
      grid.push(svgEl("line", { class: "power-svg__grid", x1: padL, y1: y, x2: padL + plotW, y2: y }));
      if (label) {
        grid.push(svgEl("text", { class: "power-svg__label", x: padL - 5, y: Number(y) + 3, "text-anchor": "end" }, label));
      }
    }

    const xTicks = [
      [padL, "-24h"],
      [padL + plotW * 0.25, "-18h"],
      [padL + plotW * 0.5, "-12h"],
      [padL + plotW * 0.75, "-6h"],
      [padL + plotW, "Now"]
    ].map(([tx, label]) => svgEl("text", {
      class: "power-svg__label",
      x: tx.toFixed(1),
      y: h - 6,
      "text-anchor": label === "-24h" ? "start" : label === "Now" ? "end" : "middle"
    }, label));

    const lines = [];
    const swPts = mapPts(swArr, 1);
    if (swPts) lines.push(svgEl("polyline", { class: "power-svg__switch", points: swPts }));
    const wPts = mapPts(wArr, maxW);
    if (wPts) lines.push(svgEl("polyline", { class: "power-svg__watts", points: wPts }));

    return svgEl("svg", {
      class: "power-svg",
      viewBox: "0 0 " + w + " " + h,
      role: "img",
      "aria-label": clean(dev && dev.label ? dev.label : "Smart plug") + " 24 hour switch and power history"
    }, grid, lines, xTicks);
  }

  function mount(options) {
    const cfg = options || {};
    const doc = cfg.document || global.document;
    const win = cfg.window || global;
    const root = cfg.root || (doc && doc.querySelector("[data-power-app]"));
    if (!root) return null;
    if (root.__powerInstance && typeof root.__powerInstance.stop === "function") {
      root.__powerInstance.stop();
    }

    const Session = cfg.PowerSession || global.PowerSession;
    const Backend = cfg.PowerBackend || global.PowerBackend;
    const access = cfg.access || (global.ThermiteAccess && global.ThermiteAccess.client) || null;

    const backend = cfg.backend || Backend.create({ access: access });
    const session = cfg.session || Session.create({ backend: backend, access: access });

    const $ = (sel) => root.querySelector(sel);
    const barTitleEl = doc.querySelector("[data-power-bar-title]");
    const summaryEl = $("[data-power-summary]");
    const tuyaAdminBtn = $("[data-power-tuya-admin]");
    const refreshBtn = $("[data-power-refresh]");
    const readOnlyEl = $("[data-power-readonly]");
    const alertEl = $("[data-power-alert]");
    const providerBannerEl = $("[data-power-provider-banner]");
    const listEl = $("[data-power-list]");
    const tuyaDialog = $("[data-power-tuya-dialog]");
    const tuyaDialogBody = $("[data-power-tuya-body]");
    const toastEl = $("[data-power-toast]");
    const announceEl = $("[data-power-announce]");

    let toastTimer = 0;
    let lastStructureSig = "";
    let lastProviderBannerSig = "";
    const cardRefs = new Map();
    const openHistoryIds = new Set();

    function setText(node, value) { if (node && node.textContent !== value) node.textContent = value; }
    function setAttr(node, name, value) { if (node && node.getAttribute(name) !== String(value)) node.setAttribute(name, String(value)); }
    function setHidden(node, flag) { const next = Boolean(flag); if (node && node.hidden !== next) node.hidden = next; }
    function setDisabled(node, flag) { const next = Boolean(flag); if (node && node.disabled !== next) node.disabled = next; }

    function replaceContent(parent, content) {
      if (!parent) return;
      const items = Array.isArray(content) ? content.filter(Boolean) : (content ? [content] : []);
      if (typeof parent.replaceChildren === "function") {
        parent.replaceChildren.apply(parent, items);
        return;
      }
      parent.textContent = "";
      items.forEach((n) => parent.appendChild(n));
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
      if (typeof dlg.showModal === "function") { if (!dlg.open) dlg.showModal(); }
      else dlg.setAttribute("open", "");
    }

    function closeDialog(dlg) {
      if (!dlg) return;
      if (typeof dlg.close === "function" && dlg.open) dlg.close();
      else dlg.removeAttribute("open");
    }

    function openTuyaDialog(prefillDevice) {
      if (!tuyaDialog || !tuyaDialogBody || !session.canManage()) return;
      tuyaDialogBody.textContent = "";

      const errorBox = el("p", { class: "ui-notice", "data-tone": "bad", hidden: true });
      const discoverOut = el("div", {});

      const devicesList = session.devices();
      const firstUncomm = devicesList.find((d) => !d.commissioned) || devicesList[0] || null;
      const initialDev = prefillDevice || firstUncomm;

      const idInput = el("input", {
        type: "text",
        class: "power-input",
        autocomplete: "off",
        placeholder: "e.g. dock_aerator",
        value: initialDev ? initialDev.id : "",
        "data-tuya-device-id": "",
        required: true
      });
      const ipInput = el("input", {
        type: "text",
        class: "power-input",
        autocomplete: "off",
        placeholder: "e.g. 192.0.2.41",
        value: initialDev && initialDev.ip ? initialDev.ip : "",
        "data-tuya-ip": "",
        required: true
      });
      const gwInput = el("input", {
        type: "text",
        class: "power-input",
        autocomplete: "off",
        placeholder: "Tuya device ID (gwId)",
        "data-tuya-gw-id": "",
        required: true
      });
      const keyInput = el("input", {
        type: "password",
        class: "power-input",
        autocomplete: "off",
        placeholder: "16-character Tuya local_key",
        "data-tuya-local-key": "",
        required: true
      });
      const versionSel = el("select", { class: "power-select", "data-tuya-version": "" },
        ["3.5", "3.4", "3.3", "3.1"].map((v) => el("option", { value: v, selected: (initialDev ? initialDev.version : "3.5") === v }, "Protocol v" + v))
      );

      const discoverBtn = el("button", { type: "button", class: "ui-btn ui-btn--ghost", "data-tuya-discover": "" }, "Scan LAN");
      const syncBtn = el("button", { type: "button", class: "ui-btn ui-btn--ghost", "data-tuya-sync": "" }, "Sync House");
      const saveBtn = el("button", { type: "submit", class: "ui-btn ui-btn--primary", "data-tuya-save": "" }, "Save & Verify");
      const closeBtn = el("button", { type: "button", class: "ui-btn ui-btn--ghost" }, "Close");
      closeBtn.addEventListener("click", () => closeDialog(tuyaDialog));

      discoverBtn.addEventListener("click", () => {
        setHidden(errorBox, true);
        setDisabled(discoverBtn, true);
        setText(discoverBtn, "Scanning\u2026");
        session.tuyaDiscover({ timeout: 4, include_ids: true }).then((res) => {
          discoverOut.textContent = "";
          const found = (res && Array.isArray(res.devices)) ? res.devices : [];
          if (!found.length) {
            discoverOut.appendChild(el("p", { class: "power-muted" }, "No Tuya smart plugs answered on the LAN."));
            return;
          }
          const ul = el("ul", { class: "power-discover-list" });
          found.forEach((plug) => {
            const useBtn = el("button", { type: "button", class: "ui-btn ui-btn--ghost" }, "Fill");
            useBtn.addEventListener("click", () => {
              if (plug.ip) ipInput.value = plug.ip;
              if (plug.gw_id) gwInput.value = plug.gw_id;
              if (plug.version) versionSel.value = plug.version;
            });
            ul.appendChild(el("li", {},
              el("span", {}, clean(plug.ip || "?") + " \u00b7 v" + clean(plug.version || "?") + " \u00b7 " + clean(plug.gw_id_hint || plug.product_key || "Tuya")),
              useBtn
            ));
          });
          discoverOut.appendChild(ul);
        }).catch((err) => {
          setText(errorBox, (err && err.message) ? err.message : "LAN discovery failed.");
          setHidden(errorBox, false);
        }).finally(() => {
          setDisabled(discoverBtn, false);
          setText(discoverBtn, "Scan LAN");
        });
      });

      syncBtn.addEventListener("click", () => {
        setHidden(errorBox, true);
        setDisabled(syncBtn, true);
        session.tuyaSync({}).catch((err) => {
          setText(errorBox, (err && err.message) ? err.message : "Sync failed.");
          setHidden(errorBox, false);
        }).finally(() => { setDisabled(syncBtn, false); });
      });

      const form = el("form", { class: "power-form" },
        el("p", { class: "power-muted" }, "The Tuya gwId and 16-character local_key are verified over local TCP 6668 and stored in private 0600 service custody. Never written to devices.yaml or Git."),
        errorBox,
        discoverOut,
        el("label", { class: "power-field" }, "House device ID", idInput),
        el("label", { class: "power-field" }, "IPv4 address", ipInput),
        el("label", { class: "power-field" }, "Tuya Device ID (gwId)", gwInput),
        el("label", { class: "power-field" }, "Tuya Local Key (16 chars)", keyInput),
        el("label", { class: "power-field" }, "Protocol version", versionSel),
        el("div", { class: "power-dialog__actions" }, closeBtn, discoverBtn, syncBtn, saveBtn)
      );

      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        setHidden(errorBox, true);
        const localKey = String(keyInput.value || "").trim();
        keyInput.value = "";
        if (localKey.length !== 16) {
          setText(errorBox, "Tuya local_key must be exactly 16 characters.");
          setHidden(errorBox, false);
          return;
        }
        setDisabled(saveBtn, true);
        setText(saveBtn, "Verifying\u2026");
        session.tuyaCommission({
          device_id: String(idInput.value || "").trim(),
          ip: String(ipInput.value || "").trim(),
          gw_id: String(gwInput.value || "").trim(),
          local_key: localKey,
          version: String(versionSel.value || "3.5"),
          verify: true
        }).then(() => {
          closeDialog(tuyaDialog);
        }).catch((err) => {
          setText(errorBox, (err && err.message) ? err.message : "Commissioning failed.");
          setHidden(errorBox, false);
        }).finally(() => {
          setDisabled(saveBtn, false);
          setText(saveBtn, "Save & Verify");
        });
      });

      tuyaDialogBody.appendChild(form);
      openDialog(tuyaDialog);
    }

    function buildCard(dev) {
      const nameEl = el("h2", { class: "power-card__name" });
      const subEl = el("span", { class: "power-card__sub" });
      const statusPill = el("span", { class: "ui-pill", "data-power-status": "" });
      const accessPill = el("span", { class: "ui-pill", "data-power-access": "", hidden: true });
      const cardRefreshBtn = el("button", {
        type: "button",
        class: "power-icon-btn",
        "data-power-device-refresh": dev.id,
        "aria-label": "Refresh " + clean(dev.label || dev.id)
      }, icon("ic-refresh"));
      cardRefreshBtn.addEventListener("click", () => session.refreshDevice(dev.id));

      const headEl = el("header", { class: "ui-card__head power-card__head" },
        el("div", { class: "power-card__ident" }, nameEl, subEl),
        el("div", { class: "power-card__status" }, statusPill, accessPill, cardRefreshBtn)
      );

      const bannersEl = el("div", { class: "power-card__banners", hidden: true });

      const switchLabelEl = el("span", {});
      const switchBtn = el("button", {
        type: "button",
        class: "power-switch-btn",
        "data-power-toggle": dev.id,
        "aria-pressed": "false"
      }, icon("ic-power"), switchLabelEl);
      switchBtn.addEventListener("click", () => {
        session.toggleSwitch(dev.id).catch(() => {});
      });

      const stateLineEl = el("span", {});
      const writeLineEl = el("span", {});
      const bodyEl = el("div", { class: "power-card__body" },
        el("div", { class: "power-switch-group" },
          switchBtn,
          el("div", { class: "power-state-meta" }, stateLineEl, writeLineEl)
        )
      );

      const wattsVal = el("span", { class: "power-meter__value", "data-meter-watts": "" });
      const ampsVal = el("span", { class: "power-meter__value", "data-meter-amps": "" });
      const voltsVal = el("span", { class: "power-meter__value", "data-meter-volts": "" });
      const kwhVal = el("span", { class: "power-meter__value", "data-meter-kwh": "" });
      const metersEl = el("div", { class: "power-meters", "data-power-meters": "", hidden: true },
        el("div", { class: "power-meter" }, el("span", { class: "power-meter__label" }, "Power"), wattsVal),
        el("div", { class: "power-meter" }, el("span", { class: "power-meter__label" }, "Current"), ampsVal),
        el("div", { class: "power-meter" }, el("span", { class: "power-meter__label" }, "Voltage"), voltsVal),
        el("div", { class: "power-meter" }, el("span", { class: "power-meter__label" }, "Energy"), kwhVal)
      );

      const histBody = el("div", { class: "power-history__body" });
      const histDetails = el("details", {
        class: "power-history",
        "data-power-history": dev.id,
        open: openHistoryIds.has(dev.id)
      },
      el("summary", { class: "power-history__summary" },
        icon("ic-chart"),
        el("span", {}, "24h switch & power trend")
      ),
      histBody);
      histDetails.addEventListener("toggle", () => {
        if (histDetails.open) openHistoryIds.add(dev.id);
        else openHistoryIds.delete(dev.id);
      });

      const cardEl = el("article", { class: "ui-card power-card", "data-power-id": dev.id },
        headEl,
        bannersEl,
        bodyEl,
        metersEl,
        histDetails
      );

      return {
        id: dev.id,
        cardEl,
        nameEl,
        subEl,
        statusPill,
        accessPill,
        bannersEl,
        lastBannerSig: "",
        switchBtn,
        switchLabelEl,
        stateLineEl,
        writeLineEl,
        metersEl,
        wattsVal,
        ampsVal,
        voltsVal,
        kwhVal,
        histDetails,
        histBody,
        lastHistSig: ""
      };
    }

    function patchCard(refs, dev) {
      const meta = session.statusMeta(dev);
      const writable = session.deviceCanControl(dev);
      const isOn = session.displaySwitchOn(dev);

      setText(refs.nameEl, clean(dev.label || dev.id));
      const subParts = [];
      if (dev.room_label || dev.room) subParts.push(clean(dev.room_label || dev.room));
      if (dev.model) subParts.push(clean(dev.model));
      if (dev.version) subParts.push("Tuya v" + clean(dev.version));
      setText(refs.subEl, subParts.join(" \u00b7 "));

      setText(refs.statusPill, meta.text);
      setAttr(refs.statusPill, "data-tone", meta.tone);

      if (!session.canControl() || dev.writes_enabled === false) {
        setText(refs.accessPill, "Read-only");
        setAttr(refs.accessPill, "data-tone", "");
        setHidden(refs.accessPill, false);
      } else if (session.hasPending(dev) || dev.write_state === "acknowledged") {
        setText(refs.accessPill, "Pending\u2026");
        setAttr(refs.accessPill, "data-tone", "warn");
        setHidden(refs.accessPill, false);
      } else {
        setHidden(refs.accessPill, true);
      }

      const bSig = JSON.stringify(meta.banners || []);
      if (bSig !== refs.lastBannerSig) {
        refs.lastBannerSig = bSig;
        const list = meta.banners || [];
        if (!list.length) {
          replaceContent(refs.bannersEl, []);
          setHidden(refs.bannersEl, true);
        } else {
          replaceContent(refs.bannersEl, list.map((bn) =>
            el("p", { class: "power-card-banner power-card-banner--" + bn.tone }, bn.text)
          ));
          setHidden(refs.bannersEl, false);
        }
      }

      const swText = isOn === true ? "ON" : isOn === false ? "OFF" : "\u2014";
      setText(refs.switchLabelEl, swText);
      setAttr(refs.switchBtn, "aria-pressed", isOn === true ? "true" : "false");
      setAttr(refs.switchBtn, "aria-label", (isOn === true ? "Turn off " : "Turn on ") + clean(dev.label || dev.id));
      setDisabled(refs.switchBtn, !writable);

      const loadBand = (dev.expected_min_watts != null || dev.expected_max_watts != null)
        ? ("Expected load: " + (dev.expected_min_watts != null ? dev.expected_min_watts : "0") + "\u2013" + (dev.expected_max_watts != null ? dev.expected_max_watts : "\u221e") + " W")
        : (dev.metered ? "Metered plug" : "Relay switch");
      setText(refs.stateLineEl, loadBand);
      setText(refs.writeLineEl, dev.commissioned === false ? "Awaiting local key" : ("Write: " + clean(dev.write_state || "idle")));

      const showMeters = Boolean(dev.metered);
      setHidden(refs.metersEl, !showMeters);
      if (showMeters) {
        setText(refs.wattsVal, Session.formatWatts(dev.power_watts));
        setText(refs.ampsVal, Session.formatAmps(dev.current_amps));
        setText(refs.voltsVal, Session.formatVolts(dev.voltage_volts));
        setText(refs.kwhVal, Session.formatKwh(dev.energy_kwh));
      }

      const devHist = session.historyFor(dev.id);
      const hSig = JSON.stringify(devHist || null);
      if (hSig !== refs.lastHistSig) {
        refs.lastHistSig = hSig;
        if (devHist && ((devHist.switch_on && devHist.switch_on.length) || (devHist.power_watts && devHist.power_watts.length))) {
          const legend = el("div", { class: "power-chart-legend" },
            el("span", { class: "power-legend-item" }, el("span", { class: "power-swatch power-swatch--on" }), "Switch ON/OFF"),
            devHist.power_watts && devHist.power_watts.length
              ? el("span", { class: "power-legend-item" }, el("span", { class: "power-swatch power-swatch--watts" }), "Power (W)")
              : null
          );
          replaceContent(refs.histBody, [buildHistorySvg(dev, devHist), legend]);
        } else {
          replaceContent(refs.histBody, el("p", { class: "power-muted" }, "No 24h history recorded yet."));
        }
      }
    }

    function render() {
      const devicesList = session.devices();
      const sum = session.summary();
      const sumParts = [];
      if (!devicesList.length) {
        sumParts.push(session.loading() ? "Reading smart plugs\u2026" : "No smart plugs configured");
      } else {
        sumParts.push(sum.deviceCount + " plug" + (sum.deviceCount === 1 ? "" : "s"));
        sumParts.push(sum.onCount + " ON");
        if (sum.totalWatts !== null) sumParts.push(Session.formatWatts(sum.totalWatts));
        if (sum.faultCount > 0) sumParts.push(sum.faultCount + " fault" + (sum.faultCount === 1 ? "" : "s"));
      }
      setText(summaryEl, sumParts.join(" \u00b7 "));
      if (barTitleEl) setText(barTitleEl, "Power");

      const prov = session.tuyaProvider();
      const canManage = session.canManage();
      setHidden(tuyaAdminBtn, !canManage);
      if (tuyaAdminBtn && prov) {
        tuyaAdminBtn.classList.toggle("is-attention", Boolean(prov.needs_commission));
      }

      setHidden(readOnlyEl, !session.isReadOnly());
      const err = session.error();
      setText(alertEl, err || "");
      setHidden(alertEl, !err);

      const pSig = canManage && prov && prov.needs_commission
        ? JSON.stringify(prov.uncommissioned_devices || [])
        : "";
      if (pSig !== lastProviderBannerSig) {
        lastProviderBannerSig = pSig;
        if (!pSig) {
          replaceContent(providerBannerEl, []);
          setHidden(providerBannerEl, true);
        } else {
          const btn = el("button", { type: "button", class: "ui-btn ui-btn--ghost" }, "Commission now");
          btn.addEventListener("click", () => openTuyaDialog(null));
          replaceContent(providerBannerEl, [
            el("span", {}, "Smart plug awaiting Tuya local key: " + (prov.uncommissioned_devices || []).join(", ")),
            btn
          ]);
          setHidden(providerBannerEl, false);
        }
      }

      const structSig = devicesList.map((d) => d.id).join("|");
      if (structSig !== lastStructureSig) {
        lastStructureSig = structSig;
        cardRefs.clear();
        if (!devicesList.length) {
          replaceContent(listEl, el("p", { class: "power-empty" }, "No smart plugs configured on this thermite host."));
        } else {
          const nodes = devicesList.map((dev) => {
            const refs = buildCard(dev);
            cardRefs.set(dev.id, refs);
            return refs.cardEl;
          });
          replaceContent(listEl, nodes);
        }
      }

      devicesList.forEach((dev) => {
        const refs = cardRefs.get(dev.id);
        if (refs) patchCard(refs, dev);
      });
    }

    if (refreshBtn) refreshBtn.addEventListener("click", () => session.refresh());
    if (tuyaAdminBtn) tuyaAdminBtn.addEventListener("click", () => openTuyaDialog(null));
    root.querySelectorAll("[data-dialog-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeDialog(btn.closest("dialog")));
    });

    const unsub = session.subscribe((ev) => {
      if (!ev) return;
      if (ev.type === "toast") return showToast(ev.title, ev.body, ev.tone);
      if (ev.type === "announce") { setText(announceEl, ev.message || ""); return; }
      render();
    });

    const onVisibility = () => {
      if (doc && typeof doc.visibilityState === "string") {
        session.setActive(doc.visibilityState !== "hidden");
      }
    };
    if (doc && typeof doc.addEventListener === "function") {
      doc.addEventListener("visibilitychange", onVisibility);
    }

    const instance = {
      session,
      backend,
      render,
      stop: () => {
        if (toastTimer) { win.clearTimeout(toastTimer); toastTimer = 0; }
        unsub();
        if (doc && typeof doc.removeEventListener === "function") {
          doc.removeEventListener("visibilitychange", onVisibility);
        }
        session.stop();
      }
    };
    root.__powerInstance = instance;

    render();
    session.start();
    return instance;
  }

  function autoMount() {
    if (global.document && global.document.querySelector("[data-power-app]")) {
      mount({});
    }
  }

  if (global.document) {
    if (global.document.readyState === "loading") {
      global.document.addEventListener("DOMContentLoaded", autoMount);
    } else {
      autoMount();
    }
  }

  const api = { mount };
  global.PowerPage = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
