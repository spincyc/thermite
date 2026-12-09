"""Tests for the shared appliances client model, mock backend, Web Appliances page, and TUI Appliances screen."""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

AREA = Path(__file__).resolve().parents[1]
REMOTE = AREA / "web" / "remote"
TUI = AREA / "tui" / "remote"
TESTS = AREA / "tests"

INSTALLED_APP_HEAD = (
    '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">',
    '<meta name="theme-color" content="#120e0c">',
    '<meta name="mobile-web-app-capable" content="yes">',
    '<meta name="apple-mobile-web-app-capable" content="yes">',
    '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">',
    '<meta name="apple-mobile-web-app-title" content="thermite">',
    '<link rel="manifest" href="manifest.webmanifest">',
    '<link rel="apple-touch-icon" href="apple-touch-icon.png">',
)

NEW_WEB_JS = (
    "appliances-backend.js",
    "appliances-backend-mock.js",
    "appliances-session.js",
    "appliances-page.js",
)


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required")
    run = subprocess.run(
        [node, "-e", script, str(REMOTE), str(TUI), str(TESTS)],
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if run.returncode != 0:
        raise AssertionError(f"Node exited {run.returncode}:\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}")
    return json.loads(run.stdout)


class AppliancesClientModelTests(unittest.TestCase):
    def test_web_appliances_static_hygiene_and_syntax(self):
        html = (REMOTE / "appliances.html").read_text(encoding="utf-8")
        head = re.sub(r",\s+", ",", html.split("</head>", 1)[0])

        for tag in INSTALLED_APP_HEAD:
            with self.subTest(tag=tag):
                self.assertIn(tag, head)

        sheets = re.findall(r'<link\s+rel="stylesheet"\s+href="([^"]+)"', head)
        self.assertEqual(sheets[:3], ["theme.css", "shell.css", "appliances-page.css"])

        nav_pos = head.index('<script src="navigation.js">')
        for mock_file in ("access-mock.js", "appliances-backend-mock.js"):
            link = f'<link rel="thermite-mock" href="{mock_file}">'
            self.assertIn(link, head)
            self.assertLess(head.index(link), nav_pos, f"{mock_file} must precede navigation.js")

        self.assertIn('<body data-thermite-page="appliances">', html)
        self.assertIn('<main class="appliances-page" data-appliances-app>', html)
        self.assertIn("data-thermite-bar-host", html)
        self.assertIn('data-thermite-bar="title"', html)

        # Strict CSP: no inline style tags/attrs, no inline script bodies, no inline event handlers.
        self.assertNotRegex(html, r"<style\b", "appliances.html must not contain <style>")
        self.assertNotRegex(html, r'\bstyle\s*=', "appliances.html must not contain style= attributes")
        self.assertNotRegex(html, r'\bon[a-z]+\s*=', "appliances.html must not contain inline event handlers")
        for script_match in re.finditer(r"<script([^>]*)>(.*?)</script>", html, flags=re.S | re.I):
            self.assertIn("src=", script_match.group(1))
            self.assertEqual(script_match.group(2).strip(), "")

        css = (REMOTE / "appliances-page.css").read_text(encoding="utf-8")
        css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertNotIn("safe-area-inset-top", css_no_comments)
        self.assertIn("--th-text", css_no_comments)
        self.assertIn("--th-accent", css_no_comments)

        for name in NEW_WEB_JS:
            src = (REMOTE / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "style=", ".style."):
                    self.assertNotIn(forbidden, src)

        node = shutil.which("node")
        self.assertIsNotNone(node, "node must be installed")
        for path in [REMOTE / n for n in NEW_WEB_JS] + [TUI / "appliances-screen.js"]:
            with self.subTest(syntax=path.name):
                chk = subprocess.run([node, "--check", str(path)], text=True, capture_output=True, check=False)
                self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_appliances_backend_sse_heartbeat_and_session_model(self):
        script = r"""
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const [REMOTE] = process.argv.slice(1);
const read = (name) => fs.readFileSync(path.join(REMOTE, name), "utf8");

(async () => {
  const timers = new Map();
  let nextId = 1;
  let nowMs = Date.UTC(2026, 11, 9, 19, 0, 0);
  const setT = (fn, ms) => {
    const id = nextId++;
    timers.set(id, { fn, at: nowMs + Math.max(0, Number(ms) || 0) });
    return id;
  };
  const clearT = (id) => { timers.delete(id); };
  const advance = async (ms) => {
    nowMs += ms;
    for (let pass = 0; pass < 12; pass += 1) {
      const due = [...timers.entries()].filter(([, t]) => t.at <= nowMs).sort((a, b) => a[1].at - b[1].at);
      if (!due.length) break;
      for (const [id, t] of due) {
        timers.delete(id);
        t.fn();
        await new Promise((r) => setImmediate(r));
      }
    }
    await new Promise((r) => setImmediate(r));
  };

  const ctx = vm.createContext({
    console,
    URLSearchParams,
    setTimeout: setT,
    clearTimeout: clearT,
    Date,
    Math
  });
  ctx.globalThis = ctx;
  vm.runInContext(read("sse.js"), ctx);
  vm.runInContext(read("hold.js"), ctx);
  vm.runInContext(read("appliances-backend-mock.js"), ctx);
  vm.runInContext(read("appliances-backend.js"), ctx);
  vm.runInContext(read("appliances-session.js"), ctx);

  // Mock registered on globalThis.ThermiteMocks.appliancesBackend even when loaded before backend
  assert.equal(typeof ctx.ThermiteMocks.appliancesBackend, "function");

  const Backend = ctx.AppliancesBackend;
  const Session = ctx.AppliancesSession;

  const mock = Backend.create({
    mock: true,
    latency: 0,
    now: () => nowMs,
    setTimeout: setT,
    clearTimeout: clearT
  });
  const sess = Session.create({
    backend: mock,
    now: () => nowMs,
    setTimeout: setT,
    clearTimeout: clearT,
    debounceMs: 500
  });
  await sess.start();
  await advance(10);

  // Fictional sample house appliances
  assert.equal(sess.appliances().length, 2);
  assert.deepEqual(Array.from(sess.appliances(), (a) => a.label), ["Kitchen Fridge", "Cellar Wine"]);
  assert.equal(sess.flatZones().length, 4);
  const fridge = sess.appliance("kitchen_fridge");
  const wine = sess.appliance("cellar_wine");
  assert.equal(fridge.model, "CBNsda 5753");
  assert.equal(fridge.device_type, "COMBI");
  assert.equal(wine.model, "WTb 4212");
  assert.equal(wine.device_type, "WINE");
  assert.equal(wine.modes.presentationlight, 2);
  assert.equal(wine.modes.presentationlight_max, 4);

  // Deterministic 24h history
  const hist = sess.applianceHistory("kitchen_fridge");
  assert.ok(hist && hist.zones["0"].temp.length === 49 && hist.zones["1"].target.length === 49);

  // Optimistic debounced 500ms coalescing + setpoint clamping [34..45]
  const sentBefore = mock.sent.length;
  sess.stepTarget("kitchen_fridge", 0, -1); // 37
  sess.stepTarget("kitchen_fridge", 0, -1); // 36
  const pFridge = sess.stepTarget("kitchen_fridge", 0, -10); // clamped to 34
  // Independently debounce zone 1 in the same window without clobbering zone 0!
  const pFreezer = sess.stepTarget("kitchen_fridge", 1, -2); // -2
  assert.equal(sess.zoneDisplayTarget(sess.appliance("kitchen_fridge"), sess.appliance("kitchen_fridge").zones[0]), 34);
  assert.equal(sess.zoneThermalDirection(sess.appliance("kitchen_fridge"), sess.appliance("kitchen_fridge").zones[0]), "down");
  assert.equal(mock.sent.length, sentBefore, "debounced before 500ms");
  await advance(520);
  await Promise.all([pFridge, pFreezer]);
  assert.equal(mock.sent.length, sentBefore + 2, "two distinct zones each coalesced into 1 POST");
  assert.equal(sess.appliance("kitchen_fridge").zones[0].target, 34);
  assert.equal(sess.appliance("kitchen_fridge").zones[1].target, -2);

  // Capability toggles, enum selectors, and PresentationLight level clamping
  await sess.setZoneToggle("kitchen_fridge", 0, "supercool", true);
  await advance(10);
  assert.equal(sess.appliance("kitchen_fridge").zones[0].supercool, true);
  assert.equal(sess.zoneStatusMeta(sess.appliance("kitchen_fridge"), sess.appliance("kitchen_fridge").zones[0]).text, "SuperCool");

  await sess.setZoneMode("kitchen_fridge", 0, "hydrobreeze", "HIGH");
  await sess.setZoneMode("kitchen_fridge", 1, "icemaker", "MAX_ICE");
  await sess.setApplianceToggle("kitchen_fridge", "partymode", true);
  const pLight = sess.setPresentationLight("cellar_wine", 9); // clamped to 4
  await advance(520);
  await pLight;
  assert.equal(sess.appliance("kitchen_fridge").zones[0].hydrobreeze, "HIGH");
  assert.equal(sess.appliance("kitchen_fridge").zones[1].icemaker, "MAX_ICE");
  assert.equal(sess.appliance("kitchen_fridge").modes.partymode, true);
  assert.equal(sess.appliance("cellar_wine").modes.presentationlight, 4);

  // Guest read-only gating
  mock.setGuestReadOnly(true);
  await advance(10);
  assert.equal(sess.canRead(), true);
  assert.equal(sess.canControl(), false);
  assert.equal(sess.canManage(), false);
  assert.equal(sess.isReadOnly(), true);
  const sentGuestBefore = mock.sent.length;
  await sess.stepTarget("kitchen_fridge", 0, 1);
  assert.equal(mock.sent.length, sentGuestBefore, "session blocks guest writes");
  await assert.rejects(() => mock.command("kitchen_fridge", { action: "set_target", zone_id: 0, target: 39 }), (err) => err.status === 403);
  mock.setGuestReadOnly(false);
  await advance(10);

  // Admin Liebherr Cloud auth + discover + sync
  mock.simulateProvider({ configured: false, needs_auth: true, needs_sync: true, uncommissioned_devices: ["pantry_freezer"] });
  await advance(10);
  assert.equal(sess.needsLiebherrAuth(), true);
  assert.equal(sess.needsLiebherrSync(), true);
  const badKey = ["invalid", "key"].join("_");
  const okKey = ["lh", "test", "key", "9988"].join("_");
  await assert.rejects(() => sess.liebherrSaveAuth({ api_key: badKey, verify: true }), (err) => err.code === "liebherr_auth_failed");
  const saved = await sess.liebherrSaveAuth({ api_key: okKey, verify: true });
  assert.equal(saved.verified, true);
  assert.equal(saved.needs_auth, false);
  assert.equal(saved.key_hint, "lh_***9988");
  const synced = await sess.liebherrSync({});
  assert.deepEqual(Array.from(synced.changed), ["pantry_freezer"]);
  assert.equal(sess.needsLiebherrSync(), false);

  // GatewayAppliances REST routes + SSE heartbeat non-reconnect (livenessMs === 0) + exact appliances_api.py schema
  const esOpened = [];
  class FakeES {
    constructor(url) { this.url = url; this.readyState = 1; this.listeners = {}; esOpened.push(this); }
    addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); }
    emit(name, data) { (this.listeners[name] || []).forEach((fn) => fn({ data })); }
    close() { this.readyState = 2; }
  }
  const fetchedCalls = [];
  const gw = Backend.create({
    mock: false,
    base: "https://thermite.example",
    eventSource: FakeES,
    setTimeout: setT,
    clearTimeout: clearT,
    fetch: async (url, init) => {
      fetchedCalls.push([init.method, url, init.body ? JSON.parse(init.body) : null]);
      if (url.includes("422")) return { ok: false, status: 422, json: async () => ({ error: "liebherr_auth_failed" }) };
      if (url.includes("/history/appliances")) {
        return { ok: true, status: 200, json: async () => ({ version: 1, window: "24h", units: "F", devices: { dev1: { "0": { temp: [[1, 38]], target: [[1, 38]] } } } }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          version: 1,
          units: "F",
          permissions: { can_read: true, can_control: true, can_manage: true },
          devices: [{
            id: "dev1",
            label: "Gateway Fridge",
            room: "kitchen",
            room_label: "Kitchen",
            scale: "F",
            online: true,
            stale: false,
            has_error: false,
            status: "ok",
            writes_enabled: true,
            zones: [{ zone_id: 0, name: "Fridge", temp: 38, target: 38, min: 34, max: 45, unit: "F", supercool: false, icemaker: "ON", has_max_ice: false }],
            toggles: { partymode: false, nightmode: true },
            lights: [{ name: "presentationlight", target: 2, max: 4 }],
            capabilities: ["temperature", "supercool", "icemaker", "partymode", "nightmode", "presentationlight"],
            alarms: []
          }]
        })
      };
    }
  });
  assert.equal(gw.livenessMs, 0, "default livenessMs must be 0 so stripped heartbeats never trigger reconnect flashes");
  const gwEvents = [];
  gw.subscribe((ev) => gwEvents.push(ev));
  gw.open();
  assert.equal(esOpened.length, 1);
  assert.equal(esOpened[0].url, "https://thermite.example/api/v1/events/appliances");
  esOpened[0].onopen();
  esOpened[0].onmessage({ data: JSON.stringify({ type: "snapshot", view: "appliances", appliances: { version: 1, units: "F", devices: [] } }) });
  // Advance 90 seconds with zero messages (simulating heartbeats stripped by access.js): MUST NOT reconnect or disconnect!
  await advance(90000);
  assert.equal(esOpened.length, 1, "SSE must not reconnect during quiet period with stripped heartbeats");
  assert.ok(!gwEvents.some((e) => e.type === "connection" && e.connected === false), "no false disconnect flash");
  assert.ok(gwEvents.some((e) => e.type === "snapshot"));

  // Verify AppliancesSession consumes real appliances_api.py devices/toggles/lights/history shapes & emits exact control payloads
  const gwSess = Session.create({ backend: gw, debounceMs: 0, now: () => nowMs, setTimeout: setT, clearTimeout: clearT });
  await gwSess.refresh();
  await gwSess.loadHistory("24h");
  assert.equal(gwSess.appliances().length, 1);
  const gwApp = gwSess.appliance("dev1");
  const gwCaps = gwSess.applianceCapabilities(gwApp);
  assert.deepEqual(Array.from(gwCaps.find((c) => c.action === "icemaker").options), ["OFF", "ON"], "has_max_ice=false omits MAX_ICE");
  assert.equal(gwCaps.find((c) => c.action === "nightmode").value, true);
  assert.equal(gwCaps.find((c) => c.action === "presentationlight").value, 2);
  assert.ok(gwSess.applianceHistory("dev1").zones["0"].temp.length === 1);

  const pTemp = gwSess.setTarget("dev1", 0, 37);
  await advance(10);
  await pTemp;
  await gwSess.setApplianceToggle("dev1", "partymode", true);
  const pGwLight = gwSess.setPresentationLight("dev1", 3);
  await advance(10);
  await pGwLight;
  await gw.refresh("dev1");
  await gw.liebherrAuth();
  await gw.liebherrDiscover();
  await gw.liebherrSync({ discover: true, dry_run: true });
  await assert.rejects(() => gw.command("422", {}), (err) => err.status === 422 && err.code === "liebherr_auth_failed");
  const tempCmd = fetchedCalls.find(([m, u, b]) => m === "POST" && u.endsWith("/api/v1/appliances/dev1/command") && b && b.control === "temperature");
  assert.deepEqual(tempCmd[2], { control: "temperature", zone_id: 0, target: 37, unit: "F" });
  const partyCmd = fetchedCalls.find(([m, u, b]) => m === "POST" && u.endsWith("/api/v1/appliances/dev1/command") && b && b.control === "partymode");
  assert.deepEqual(partyCmd[2], { control: "partymode", value: true });
  const lightCmd = fetchedCalls.find(([m, u, b]) => m === "POST" && u.endsWith("/api/v1/appliances/dev1/command") && b && b.control === "presentationlight");
  assert.deepEqual(lightCmd[2], { control: "presentationlight", target: 3 });
  const syncCall = fetchedCalls.find(([m, u]) => m === "POST" && u.endsWith("/api/v1/appliances/providers/liebherr/sync"));
  assert.deepEqual(syncCall[2], { dry_run: true }, "liebherrSync strips extraneous keys rejected by gateway");
  assert.ok(fetchedCalls.some(([m, u]) => m === "GET" && u.endsWith("/api/v1/appliances")));
  assert.ok(fetchedCalls.some(([m, u]) => m === "GET" && u.endsWith("/api/v1/history/appliances?window=24h")));
  assert.ok(fetchedCalls.some(([m, u]) => m === "POST" && u.endsWith("/api/v1/appliances/dev1/refresh")));
  assert.ok(fetchedCalls.some(([m, u]) => m === "GET" && u.endsWith("/api/v1/appliances/providers/liebherr/auth")));
  assert.ok(fetchedCalls.some(([m, u]) => m === "POST" && u.endsWith("/api/v1/appliances/providers/liebherr/discover")));
  gwSess.stop();

  gw.stop();
  sess.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_web_appliances_page_zero_flash_capabilities_guest_and_admin_dialog(self):
        script = r"""
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const [REMOTE, , TESTS] = process.argv.slice(1);
const read = (name) => fs.readFileSync(path.join(REMOTE, name), "utf8");
const DOM = require(path.join(TESTS, "remote_dom"));

(async () => {
  const doc = new DOM.Document(read("appliances.html"));
  const ctx = vm.createContext({
    document: doc,
    window: null,
    location: { search: "?backend=mock", origin: "https://site.example", protocol: "https:", pathname: "/appliances/" },
    URLSearchParams,
    console,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => { fn(); return 1; },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener() {},
    removeEventListener() {}
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;

  for (const name of [
    "dom.js",
    "sse.js",
    "hold.js",
    "appliances-backend.js",
    "appliances-backend-mock.js",
    "appliances-session.js",
    "appliances-page.js"
  ]) {
    vm.runInContext(read(name), ctx);
  }

  const mock = ctx.AppliancesBackend.create({ mock: true, latency: 0 });
  const app = ctx.AppliancesPage.mount({ document: doc, window: ctx, backend: mock });
  await new Promise((r) => setTimeout(r, 25));

  // Renders both appliance cards & all 4 compartment rows
  const fridgeCard = doc.querySelector('[data-appliance-id="kitchen_fridge"]');
  const wineCard = doc.querySelector('[data-appliance-id="cellar_wine"]');
  assert.ok(fridgeCard && wineCard, "both appliance cards rendered");
  assert.equal(doc.querySelectorAll("[data-zone-row]").length, 4);
  assert.ok(doc.querySelector("[data-appliances-summary]").textContent.includes("2 appliances"));

  // Capability-driven mode bars: Fridge has SuperCool/SuperFrost/PartyMode/NightMode/IceMaker/HydroBreeze; Wine has Light only
  assert.ok(fridgeCard.querySelector('[data-cap-action="supercool"]'));
  assert.ok(fridgeCard.querySelector('[data-cap-action="superfrost"]'));
  assert.ok(fridgeCard.querySelector('[data-cap-action="partymode"]'));
  assert.ok(fridgeCard.querySelector('[data-cap-action="nightmode"]'));
  assert.ok(fridgeCard.querySelector('select[data-cap-action="icemaker"]'));
  assert.ok(fridgeCard.querySelector('select[data-cap-action="hydrobreeze"]'));
  assert.equal(fridgeCard.querySelector('[data-cap-action="presentationlight"]'), null);

  assert.ok(wineCard.querySelector('[data-cap-action="presentationlight"]'));
  assert.equal(wineCard.querySelector("[data-light-val]").textContent, "2/4");
  assert.equal(wineCard.querySelector('[data-cap-action="supercool"]'), null);
  assert.equal(wineCard.querySelector('[data-cap-action="icemaker"]'), null);

  // Collapsible 24h pure-SVG chart present & preserves open state across SSE updates
  const fridgeDetails = fridgeCard.querySelector('[data-appliance-history="kitchen_fridge"]');
  const fridgeSvgBefore = fridgeDetails.querySelector("svg");
  assert.ok(fridgeSvgBefore, "pure SVG 24h chart rendered");
  fridgeDetails.open = true;
  fridgeDetails.dispatch("toggle");

  // Zero-flash in-place reconciliation: identical refresh emits 0 changes & preserves exact DOM references
  const rowBefore = fridgeCard.querySelector('[data-zone-row="0"]');
  const superCoolBtn = fridgeCard.querySelector('[data-cap-action="supercool"]');
  superCoolBtn.focus();
  let changeCount = 0;
  const unsub = app.session.subscribe((ev) => { if (ev.type === "change") changeCount += 1; });
  await app.session.refresh();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(changeCount, 0, "identical refresh emits 0 change events");
  assert.strictEqual(doc.querySelector('[data-appliance-id="kitchen_fridge"]'), fridgeCard);
  assert.strictEqual(doc.activeElement, superCoolBtn, "focus preserved on refresh");

  // Live SSE update mutates temperature, SuperCool active state, and banners IN-PLACE without replacing card/row/SVG or closing <details>
  mock.simulateZonePatch("kitchen_fridge", 0, { temp: 41, supercool: true });
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(doc.querySelector('[data-appliance-id="kitchen_fridge"]'), fridgeCard, "card node preserved in place");
  assert.strictEqual(fridgeCard.querySelector('[data-zone-row="0"]'), rowBefore, "zone row node preserved in place");
  assert.strictEqual(fridgeDetails.querySelector("svg"), fridgeSvgBefore, "SVG chart preserved in place");
  assert.equal(fridgeDetails.open, true, "<details> open state preserved across SSE updates");
  assert.strictEqual(doc.activeElement, superCoolBtn, "focus preserved across live SSE patch");
  assert.equal(rowBefore.querySelector("[data-zone-temp]").textContent, "41°F");
  assert.equal(rowBefore.querySelector(".appliances-dir").getAttribute("data-dir"), "down");
  assert.equal(superCoolBtn.getAttribute("aria-pressed"), "true");
  assert.equal(superCoolBtn.classList.contains("is-active"), true);
  unsub();

  // Admin Liebherr Cloud provider banner & dialog (4-step instructions, Save & Verify auto-sync, Discover & Sync)
  mock.simulateProvider({ configured: false, needs_auth: true, needs_sync: true, uncommissioned_devices: ["pantry_freezer"] });
  await new Promise((r) => setTimeout(r, 15));
  const provBanner = doc.querySelector("[data-appliances-provider-banner]");
  assert.equal(provBanner.hidden, false, "provider setup banner shown to admin");
  const authBtn = doc.querySelector("[data-appliances-liebherr-auth]");
  assert.equal(authBtn.hidden, false);
  assert.equal(authBtn.classList.contains("is-attention"), true);

  authBtn.click();
  const dlg = doc.querySelector("[data-appliances-liebherr-dialog]");
  assert.equal(dlg.open, true, "Liebherr Cloud dialog opened");
  assert.equal(dlg.querySelectorAll(".appliances-steps li").length, 4, "4-step SmartDevice instructions rendered");
  assert.ok(dlg.textContent.includes("Become a beta tester") && dlg.textContent.includes("HomeAPI"));
  const keyInput = dlg.querySelector("[data-liebherr-api-key]");
  assert.equal(keyInput.getAttribute("type"), "password");
  assert.equal(keyInput.getAttribute("autocomplete"), "off");

  keyInput.value = "lh_demo_key_4321";
  dlg.querySelector("form").dispatch("submit");
  await new Promise((r) => setTimeout(r, 25));
  assert.equal(keyInput.value, "", "key input cleared immediately after submit");
  assert.ok(mock.sent.some((row) => row[0] === "liebherrSaveAuth"), "Save & Verify dispatched");
  assert.ok(mock.sent.some((row) => row[0] === "liebherrSync"), "auto-sync ran for uncommissioned devices");
  assert.equal(provBanner.hidden, true, "provider banner hides once configured and synced");

  // Guest read-only disabling
  mock.setGuestReadOnly(true);
  await new Promise((r) => setTimeout(r, 15));
  const roNotice = doc.querySelector("[data-appliances-readonly]");
  assert.equal(roNotice.hidden, false, "guest read-only banner shown");
  assert.equal(authBtn.hidden, true, "Liebherr Cloud admin button hidden for guests");
  const stepBtns = doc.querySelectorAll(".appliances-step-btn");
  assert.ok(stepBtns.length > 0 && stepBtns.every((b) => b.disabled), "all stepper buttons disabled for guest");
  const modeBtns = doc.querySelectorAll(".appliances-mode-btn");
  assert.ok(modeBtns.length > 0 && modeBtns.every((b) => b.disabled), "all mode toggle buttons disabled for guest");
  const selects = doc.querySelectorAll(".appliances-select");
  assert.ok(selects.length > 0 && selects.every((s) => s.disabled), "all mode selects disabled for guest");

  app.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_tui_appliances_screen_render_keys_modes_and_auth_sheet(self):
        script = r"""
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const [REMOTE, TUI] = process.argv.slice(1);
const readWeb = (name) => fs.readFileSync(path.join(REMOTE, name), "utf8");
const { Grid } = require(path.join(TUI, "grid.js"));
const AppliancesScreen = require(path.join(TUI, "appliances-screen.js"));

(async () => {
  const sharedCtx = vm.createContext({ console, URLSearchParams, setTimeout, clearTimeout, Date, Math });
  sharedCtx.globalThis = sharedCtx;
  vm.runInContext(readWeb("hold.js"), sharedCtx);
  vm.runInContext(readWeb("appliances-backend.js"), sharedCtx);
  vm.runInContext(readWeb("appliances-backend-mock.js"), sharedCtx);
  vm.runInContext(readWeb("appliances-session.js"), sharedCtx);

  const mock = sharedCtx.AppliancesBackend.create({ mock: true, latency: 0 });
  const session = sharedCtx.AppliancesSession.create({ backend: mock, debounceMs: 0 });
  await session.start();
  await new Promise((r) => setTimeout(r, 15));

  assert.equal(AppliancesScreen.shortLabel, "Appl");
  assert.ok(Array.isArray(AppliancesScreen.SHORTCUTS) && AppliancesScreen.SHORTCUTS.length >= 4);
  assert.equal(AppliancesScreen.isTextSheet("appliances-auth"), true);
  assert.equal(AppliancesScreen.isTextSheet("appliances-modes"), false);

  const ctx = {
    appliancesSession: session,
    appliancesState: null,
    ui: { overlay: null, focus: null, focusVisible: false },
    onChange() {}
  };

  const assertGridValid = (grid, expectedW, expectedH) => {
    assert.equal(grid.rows.length, expectedH);
    grid.rows.forEach((row, idx) => {
      assert.equal(row.length, expectedW, "row " + idx + " width mismatch");
    });
  };

  // 1-pane narrow (64x22)
  const g64 = new Grid(64, 22, "base");
  const r64 = AppliancesScreen.render(g64, 64, 22, ctx);
  assert.equal(r64.layout, "1-pane");
  assertGridValid(g64, 64, 22);
  const t64 = g64.text();
  assert.ok(t64.includes("Kitchen Fridge") && t64.includes("Cellar Wine"));
  assert.ok(t64.includes("Fridge") && t64.includes("Freezer"));

  // 2-pane standard (100x28) with Braille 24h trend graph
  const g100 = new Grid(100, 28, "base");
  const r100 = AppliancesScreen.render(g100, 100, 28, ctx);
  assert.equal(r100.layout, "2-pane");
  assertGridValid(g100, 100, 28);
  const t100 = g100.text();
  assert.ok(t100.includes("Kitchen Fridge") && t100.includes("38°F"));
  assert.ok(/[\u2800-\u28ff]/.test(t100), "renders Unicode Braille 24h temperature trend");

  // +/- steps target on selected zone (Kitchen Fridge zone 0: 38 -> 37)
  assert.equal(AppliancesScreen.handleKey("-", ctx).handled, true);
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(session.appliance("kitchen_fridge").zones[0].target, 37);

  // j/k navigates zones across appliances, 2 jumps to Cellar Wine, 1 back to Kitchen Fridge
  const firstKey = session.selectedZoneKey();
  AppliancesScreen.handleKey("j", ctx);
  assert.notEqual(session.selectedZoneKey(), firstKey);
  AppliancesScreen.handleKey("2", ctx);
  assert.equal(session.selectedEntry().appliance.id, "cellar_wine");
  AppliancesScreen.handleKey("1", ctx);
  assert.equal(session.selectedZoneKey(), firstKey);

  // Quick shortcuts s (SuperCool) and i (IceMaker)
  AppliancesScreen.handleKey("s", ctx);
  AppliancesScreen.handleKey("i", ctx);
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(session.appliance("kitchen_fridge").zones[0].supercool, true);
  assert.equal(session.appliance("kitchen_fridge").zones[1].icemaker, "MAX_ICE");

  // m opens appliances-modes sheet -> toggle SuperCool back off -> Esc closes
  const openModes = AppliancesScreen.handleKey("m", ctx);
  assert.equal(openModes.openSheet, "appliances-modes");
  const mGrid = new Grid(64, null, "base");
  AppliancesScreen.sheetContent("appliances-modes", mGrid, 64, ctx);
  const mText = mGrid.text();
  assert.ok(mText.includes("SuperCool") && mText.includes("HydroBreeze") && mText.includes("IceMaker"));
  AppliancesScreen.handleKey("Enter", ctx); // toggles SuperCool (row 0) back off
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(session.appliance("kitchen_fridge").zones[0].supercool, false);
  assert.equal(AppliancesScreen.handleKey("Escape", ctx).closeSheet, true);

  // r triggers appliance refresh
  const sentBeforeRefresh = mock.sent.length;
  AppliancesScreen.handleKey("r", ctx);
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(mock.sent.slice(sentBeforeRefresh).some((row) => row[0] === "refresh" && row[1] === "kitchen_fridge"));

  // c opens appliances-auth admin sheet, masks API key (including q), saves + syncs
  mock.simulateProvider({ configured: false, needs_auth: true, needs_sync: true, uncommissioned_devices: ["pantry_freezer"] });
  await new Promise((r) => setTimeout(r, 10));
  const openAuth = AppliancesScreen.handleKey("c", ctx);
  assert.equal(openAuth.openSheet, "appliances-auth");
  for (const ch of "q_lh_secret99") AppliancesScreen.handleKey({ name: ch, ch }, ctx);
  const aGrid = new Grid(68, null, "base");
  AppliancesScreen.sheetContent("appliances-auth", aGrid, 68, ctx);
  const aText = aGrid.text();
  assert.ok(aText.includes("•••••••••••••") && !aText.includes("q_lh_secret99"), "API key masked in TUI auth sheet");
  AppliancesScreen.handleKey({ name: "down" }, ctx); // move to Save & Verify
  AppliancesScreen.handleKey({ name: "enter" }, ctx);
  await new Promise((r) => setTimeout(r, 25));
  assert.ok(mock.sent.some((row) => row[0] === "liebherrSaveAuth"), "TUI auth sheet saved key");
  assert.ok(mock.sent.some((row) => row[0] === "liebherrSync"), "TUI auth sheet chained sync");
  assert.equal(AppliancesScreen.handleKey("Escape", ctx).closeSheet, true);

  // BioFreshPlus dual-drawer enum labels format crisply in both F and C
  assert.equal(sharedCtx.AppliancesSession.modeLabel("ZERO_ZERO", "F"), "32\u00b0 / 32\u00b0F");
  assert.equal(sharedCtx.AppliancesSession.modeLabel("MINUS_TWO_ZERO", "F"), "28\u00b0 / 32\u00b0F");
  assert.equal(sharedCtx.AppliancesSession.modeLabel("MINUS_TWO_MINUS_TWO", "F"), "28\u00b0 / 28\u00b0F");
  assert.equal(sharedCtx.AppliancesSession.modeLabel("ZERO_ZERO", "C"), "0\u00b0 / 0\u00b0C");
  assert.equal(sharedCtx.AppliancesSession.modeLabel("MINUS_TWO_ZERO", "C"), "-2\u00b0 / 0\u00b0C");
  assert.equal(sharedCtx.AppliancesSession.modeLabel("MINUS_TWO_MINUS_TWO", "C"), "-2\u00b0 / -2\u00b0C");

  // Guest read-only indicator in TUI
  mock.setGuestReadOnly(true);
  await new Promise((r) => setTimeout(r, 10));
  const gRO = new Grid(92, 24, "base");
  AppliancesScreen.render(gRO, 92, 24, ctx);
  const tRO = gRO.text();
  assert.ok(tRO.includes("RO") && tRO.includes("Read-only"), "TUI surfaces guest read-only mode clearly");

  session.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})


if __name__ == "__main__":
    unittest.main()
