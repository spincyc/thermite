/*
 * Dedicated Terminal TUI Power screen, mirroring tui/remote/appliances-screen.js.
 *
 * Exports:
 *   shortLabel: "Pwr"
 *   SHORTCUTS
 *   SHEET_TITLES
 *   isTextSheet(kind)
 *   render(g, width, height, ctx)
 *   handleHit(hit, ctx)
 *   handleKey(key, ctx)
 */
"use strict";

const { fit, wrap } = require("./grid");

const shortLabel = "Pwr";
const SHEET_TITLES = {};
const SHORTCUTS = [
  [["\u2191\u2193", "j/k"], "Plug"],
  [["Enter", "Space"], "Toggle ON/OFF"],
  [["1-9"], "Select plug"],
  [["r"], "Refresh"]
];

function isTextSheet() {
  return false;
}

function getSession(ctx) {
  if (!ctx) return null;
  if (ctx.powerSession) return ctx.powerSession;
  if (ctx.power && typeof ctx.power.devices === "function") return ctx.power;
  return null;
}

function fmtNum(v, decimals, unit) {
  if (v === null || v === undefined || v === "" || !Number.isFinite(Number(v))) return "\u2014";
  return Number(v).toFixed(decimals) + " " + unit;
}

function toneStyle(tone) {
  if (tone === "ok") return "tone.ok";
  if (tone === "warn") return "tone.busy";
  if (tone === "bad") return "tone.bad";
  return "dim";
}

function render(g, width, height, ctx) {
  const session = getSession(ctx);
  const w = Math.max(20, width);
  let y = 1;

  const line = (text, style) => {
    wrap(text, Math.max(4, w - 4)).forEach((part) => {
      if (y < height - 1) g.put(2, y++, part, style || "dim");
    });
  };

  if (!session) {
    line("Power control needs thermite\u2019s gateway.", "dim");
    return { screen: "power" };
  }

  const devices = session.devices();
  const sum = session.summary();
  const headerParts = [
    sum.deviceCount + " plug" + (sum.deviceCount === 1 ? "" : "s"),
    sum.onCount + " ON"
  ];
  if (sum.totalWatts !== null) headerParts.push(sum.totalWatts.toFixed(1) + " W");
  if (sum.faultCount > 0) headerParts.push(sum.faultCount + " fault" + (sum.faultCount === 1 ? "" : "s"));

  g.put(2, y, fit("Power \u00b7 " + headerParts.join(" \u00b7 "), w - 4), "strong");
  y += 1;

  if (session.isReadOnly()) {
    line("Read-only \u00b7 Sign in on HTTPS to toggle smart plugs.", "dim");
  }
  const err = session.error();
  if (err) {
    line("\u26a0 " + err, "tone.bad");
  }
  y += 1;

  if (!devices.length) {
    line(session.loading() ? "Reading smart plugs\u2026" : "No smart plugs configured.", "dim");
    return { screen: "power" };
  }

  const selected = session.selectedDevice();
  const selId = selected ? selected.id : null;

  devices.forEach((dev, idx) => {
    if (y >= height - 2) return;
    const isSel = dev.id === selId;
    const isOn = session.displaySwitchOn(dev);
    const meta = session.statusMeta(dev);
    const writable = session.deviceCanControl(dev);

    const rowStyle = isSel ? "row.focus" : "row";
    const key = "power-dev:" + dev.id;
    const hit = {
      kind: "power-select",
      deviceId: dev.id,
      key: key,
      focus: true,
      label: (dev.label || dev.id) + " (" + (isOn === true ? "ON" : isOn === false ? "OFF" : "unknown") + ")"
    };

    g.fill(1, y, w - 2, 1, rowStyle);
    const numPrefix = (idx < 9 ? (idx + 1) + " " : "  ");
    const stateBadge = isOn === true ? "[ ON  ]" : isOn === false ? "[ OFF ]" : "[  \u2014  ]";
    const stateStyle = isSel ? rowStyle + "+bold" : (isOn === true ? "tone.ok+bold" : "dim");
    const nameWidth = Math.max(12, Math.min(28, Math.floor((w - 6) * 0.35)));
    let x = 2;
    x = g.put(x, y, numPrefix + fit(dev.label || dev.id, nameWidth), isSel ? rowStyle + "+bold" : "base");
    x = g.put(x + 1, y, stateBadge, stateStyle);
    const statusText = " " + meta.glyph + " " + meta.text;
    x = g.put(x + 1, y, fit(statusText, 16), isSel ? rowStyle : toneStyle(meta.tone));

    if (dev.metered && w >= 66) {
      const mStr = fmtNum(dev.power_watts, 1, "W") + " \u00b7 " + fmtNum(dev.current_amps, 2, "A") + " \u00b7 " + fmtNum(dev.voltage_volts, 1, "V");
      g.put(x + 1, y, fit(mStr, Math.max(0, w - x - 3)), isSel ? rowStyle : "dim");
    } else if (dev.room_label && w >= 56) {
      g.put(x + 1, y, fit(dev.room_label, Math.max(0, w - x - 3)), isSel ? rowStyle : "dim");
    }
    g.hit(1, y, w - 2, 1, hit);
    y += 1;

    if (isSel && y < height - 2) {
      const detailParts = [];
      if (dev.room_label || dev.room) detailParts.push("Room: " + (dev.room_label || dev.room));
      if (dev.version) detailParts.push("Tuya v" + dev.version);
      if (dev.metered && dev.energy_kwh != null) detailParts.push("Energy: " + fmtNum(dev.energy_kwh, 2, "kWh"));
      detailParts.push("Write: " + (dev.write_state || "idle"));
      if (writable) detailParts.push("Enter/Space to toggle");
      g.put(4, y++, fit(detailParts.join(" \u00b7 "), Math.max(4, w - 6)), "dim");

      (meta.banners || []).slice(0, 2).forEach((bn) => {
        if (y < height - 2) {
          g.put(4, y++, fit("! " + bn.text, Math.max(4, w - 6)), bn.tone === "bad" ? "tone.bad" : "tone.busy");
        }
      });
    }
  });

  return { screen: "power" };
}

function handleHit(hit, ctx) {
  const session = getSession(ctx);
  if (!session || !hit) return { handled: false };
  if (hit.kind === "power-select" && hit.deviceId) {
    const prev = session.selectedDevice();
    if (prev && prev.id === hit.deviceId && session.deviceCanControl(prev)) {
      session.toggleSwitch(hit.deviceId).catch(() => {});
    } else {
      session.selectDevice(hit.deviceId);
    }
    return { handled: true, changed: true };
  }
  return { handled: false };
}

function handleKey(key, ctx) {
  const session = getSession(ctx);
  if (!session) return { handled: false };
  const name = typeof key === "string" ? key : (key && key.name) || "";
  if (name === "up" || name === "k" || name === "ArrowUp") {
    session.selectNext(-1);
    return { handled: true, changed: true };
  }
  if (name === "down" || name === "j" || name === "ArrowDown") {
    session.selectNext(1);
    return { handled: true, changed: true };
  }
  if (/^[1-9]$/.test(name)) {
    const list = session.devices();
    const target = list[Number(name) - 1];
    if (target) {
      session.selectDevice(target.id);
      return { handled: true, changed: true };
    }
    return { handled: true, changed: false };
  }
  if (name === "enter" || name === "space" || name === " ") {
    const dev = session.selectedDevice();
    if (dev && session.deviceCanControl(dev)) {
      session.toggleSwitch(dev.id).catch(() => {});
    }
    return { handled: true, changed: true };
  }
  if (name === "r" || name === "R") {
    const dev = session.selectedDevice();
    if (dev && session.canControl()) session.refreshDevice(dev.id);
    else session.refresh();
    return { handled: true, changed: true };
  }
  return { handled: false };
}

module.exports = {
  shortLabel,
  SHORTCUTS,
  SHEET_TITLES,
  isTextSheet,
  render,
  handleHit,
  handleKey
};
