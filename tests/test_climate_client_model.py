"""Tests for the shared climate client model, mock backend, Web Climate page, and TUI Climate screen."""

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
    "climate-backend.js",
    "climate-backend-mock.js",
    "climate-session.js",
    "climate-page.js",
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


class ClimateClientModelTests(unittest.TestCase):
    def test_web_climate_static_hygiene_and_syntax(self):
        html = (REMOTE / "climate.html").read_text(encoding="utf-8")
        head = re.sub(r",\s+", ",", html.split("</head>", 1)[0])

        for tag in INSTALLED_APP_HEAD:
            with self.subTest(tag=tag):
                self.assertIn(tag, head)

        sheets = re.findall(r'<link\s+rel="stylesheet"\s+href="([^"]+)"', head)
        self.assertEqual(sheets[:3], ["theme.css", "shell.css", "climate-page.css"])

        nav_pos = head.index('<script src="navigation.js">')
        for mock_file in ("access-mock.js", "climate-backend-mock.js"):
            link = f'<link rel="thermite-mock" href="{mock_file}">'
            self.assertIn(link, head)
            self.assertLess(head.index(link), nav_pos, f"{mock_file} must precede navigation.js")

        # Strict CSP: no inline style tags/attrs, no inline script bodies, no inline event handlers.
        self.assertNotRegex(html, r"<style\b", "climate.html must not contain <style>")
        self.assertNotRegex(html, r'\bstyle\s*=', "climate.html must not contain style= attributes")
        self.assertNotRegex(html, r'\bon[a-z]+\s*=', "climate.html must not contain inline event handlers")
        for script_match in re.finditer(r"<script([^>]*)>(.*?)</script>", html, flags=re.S | re.I):
            self.assertIn("src=", script_match.group(1))
            self.assertEqual(script_match.group(2).strip(), "")

        css = (REMOTE / "climate-page.css").read_text(encoding="utf-8")
        css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertNotIn("safe-area-inset-top", css_no_comments)
        self.assertIn("--th-bg", css_no_comments)
        self.assertIn("--th-accent", css_no_comments)

        for name in NEW_WEB_JS:
            src = (REMOTE / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                self.assertNotIn("innerHTML", src)
                self.assertNotIn("style=", src)
                self.assertNotIn(".style.", src)

        node = shutil.which("node")
        self.assertIsNotNone(node, "node must be installed")
        for path in [REMOTE / n for n in NEW_WEB_JS] + [TUI / "climate-screen.js"]:
            with self.subTest(syntax=path.name):
                chk = subprocess.run([node, "--check", str(path)], text=True, capture_output=True, check=False)
                self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_climate_backend_mock_session_and_gateway_contract(self):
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
  let nowMs = Date.UTC(2026, 11, 8, 19, 0, 0);
  const setT = (fn, ms) => {
    const id = nextId++;
    timers.set(id, { fn, at: nowMs + Math.max(0, Number(ms) || 0) });
    return id;
  };
  const clearT = (id) => { timers.delete(id); };
  const advance = async (ms) => {
    nowMs += ms;
    for (let pass = 0; pass < 10; pass += 1) {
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
  vm.runInContext(read("climate-backend.js"), ctx);
  vm.runInContext(read("climate-backend-mock.js"), ctx);
  vm.runInContext(read("climate-session.js"), ctx);

  const Backend = ctx.ClimateBackend;
  const Session = ctx.ClimateSession;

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
    debounceMs: 600
  });
  await sess.start();
  await advance(10);

  // Multi-building structure & fictional rooms
  assert.equal(sess.buildings().length, 2);
  assert.deepEqual(Array.from(sess.buildings(), (b) => b.label), ["Main House", "Guest House"]);
  assert.equal(sess.zones().length, 7);
  assert.equal(sess.zones("main_house").length, 5);
  assert.equal(sess.zones("guest_house").length, 2);
  assert.equal(sess.presets().length, 8);
  assert.equal(sess.events("guest_house")[0].name, "Weekend Guests");
  assert.equal(sess.events("guest_house")[0].preheat_hours, 18);

  const mhSummary = sess.buildingSummary("main_house");
  assert.equal(mhSummary.boilerOutputPct, 65);
  assert.equal(mhSummary.driftedCount, 1);
  assert.equal(mhSummary.presetBadge, "Home*");

  const est = sess.estateSummary();
  assert.equal(est.outdoorTemp, 24);
  assert.equal(est.heatingCount, 3);
  assert.equal(est.totalZones, 7);

  // zoneWhy plain-English states
  assert.equal(sess.zoneWhy(sess.zone("great_room")), "Floor Max 80°F");
  assert.equal(sess.zoneWhy(sess.zone("kitchen")), "Heating · Home");
  assert.ok(sess.zoneWhy(sess.zone("primary_suite")).startsWith("Hold until "));
  assert.equal(sess.zoneWhy(sess.zone("study")), "Locked");

  // DHW priority pause
  mock.simulateDhwPriority("main_house", true);
  await advance(10);
  assert.equal(sess.zoneWhy(sess.zone("kitchen")), "Paused · DHW Priority");
  mock.simulateDhwPriority("main_house", false);
  await advance(10);

  // Stale cloud & pending confirmation
  mock.simulateFault("guest_living", { stale: true });
  await advance(10);
  assert.equal(sess.zoneWhy(sess.zone("guest_living")), "Stale · cloud");
  mock.simulateFault("guest_living", { stale: false, write_state: "acknowledged" });
  await advance(10);
  assert.equal(sess.zoneWhy(sess.zone("guest_living")), "Pending confirmation…");
  mock.simulateFault("guest_living", { write_state: "confirmed" });
  await advance(10);

  // Hydronic slab setback (>3°F swing on heavy_slab) & hardwood (>80°F floor) warnings
  const unsafePreset = {
    slug: "aggressive_night",
    name: "Aggressive Night",
    scope: "main_house",
    targets: {
      great_room: { heat: 63, floor: 84, mode: "heat", include: true },
      kitchen: { heat: 65, floor: 82, mode: "heat", include: true }
    }
  };
  const warns = sess.slabSetbackWarnings(unsafePreset);
  assert.ok(warns.some((w) => w.kind === "slab_swing" && w.zone === "great_room"), "flags >3F heavy slab swing");
  assert.ok(warns.some((w) => w.kind === "hardwood_floor_max" && w.zone === "great_room"), "flags >80F hardwood floor");

  const safePreset = {
    slug: "gentle_night",
    name: "Gentle Night",
    scope: "main_house",
    targets: {
      great_room: { heat: 68, floor: 78, mode: "heat", include: true }
    }
  };
  assert.equal(sess.slabSetbackWarnings(safePreset).length, 0);

  // Debounced setpoint writes (3 rapid steps coalesce into 1 backend POST after 600ms)
  const sentBefore = mock.sent.length;
  sess.stepSetpoint("kitchen", 1);
  sess.stepSetpoint("kitchen", 1);
  const p3 = sess.stepSetpoint("kitchen", 1);
  assert.equal(sess.zoneDisplayTarget(sess.zone("kitchen")), 72);
  assert.equal(mock.sent.length, sentBefore, "debounced before 600ms");
  await advance(650);
  await p3;
  assert.equal(mock.sent.length, sentBefore + 1, "coalesced into 1 write");
  assert.equal(sess.zone("kitchen").heat_setpoint, 72);

  // Hold lifecycle + resume
  await sess.setHold("kitchen", "permanent", null);
  await advance(10);
  assert.equal(sess.zone("kitchen").hold.kind, "permanent");
  assert.equal(sess.zoneWhy(sess.zone("kitchen")), "Hold · Permanent");
  await sess.resumeZone("kitchen");
  await advance(10);
  assert.equal(sess.zone("kitchen").hold, null);
  assert.equal(sess.zone("kitchen").heat_setpoint, 69);

  // Dry-run preset preview & real apply (checks locked & independent skips)
  const preview = await sess.previewPreset("evening", "main_house");
  assert.equal(preview.dry_run, true);
  assert.equal(preview.results.find((r) => r.zone === "study").status, "skipped_locked");
  assert.equal(preview.results.find((r) => r.zone === "primary_bath").status, "skipped_independent");
  assert.equal(preview.results.find((r) => r.zone === "great_room").status, "applied");

  await sess.applyPreset("evening", "main_house");
  await advance(10);
  assert.equal(sess.building("main_house").active_preset, "evening");
  assert.equal(sess.zone("great_room").heat_setpoint, 71);
  assert.equal(sess.zone("primary_suite").hold, null);
  assert.equal(sess.building("main_house").drifted_count, 0);

  // Preset, Schedule, Event, and Zone Policy CRUD
  const createdPreset = await sess.createPreset({
    name: "Dinner Party",
    scope: "main_house",
    targets: { great_room: { heat: 69, floor: 78, mode: "heat", include: true } }
  });
  assert.equal(createdPreset.slug, "dinner_party");
  await sess.updatePreset("dinner_party", { name: "Dinner Gathering", revision: 1 });
  assert.equal(sess.preset("dinner_party").name, "Dinner Gathering");
  await sess.deletePreset("dinner_party");
  assert.equal(sess.preset("dinner_party"), null);

  const sched = sess.schedule("main_house");
  const savedSched = await sess.saveSchedule("main_house", { enabled: false, rules: sched.rules, revision: sched.revision });
  assert.equal(savedSched.enabled, false);

  const newEv = await sess.createEvent({ building: "guest_house", name: "Winter Break", preset: "guest_occupied", preheat_hours: 12 });
  assert.ok(sess.events("guest_house").some((e) => e.id === newEv.id));
  await sess.deleteEvent(newEv.id);
  assert.ok(!sess.events("guest_house").some((e) => e.id === newEv.id));

  await sess.saveZonePolicy("study", { participation: "follow", schedule_owner: "thermite" });
  assert.equal(sess.zone("study").participation, "follow");

  // Guest Read-Only gating
  mock.setGuestReadOnly(true);
  await advance(10);
  assert.equal(sess.canRead(), true);
  assert.equal(sess.canControl(), false);
  assert.equal(sess.canManage(), false);
  assert.equal(sess.isReadOnly(), true);
  await assert.rejects(() => mock.commandZone("kitchen", { heat_setpoint: 73 }), (err) => err.status === 403);
  const guestPreview = await mock.applyPreset("home", { building: "main_house", dry_run: true });
  assert.equal(guestPreview.dry_run, true);
  const hist = await mock.history("24h");
  assert.ok(hist.outdoor.length > 10 && hist.zones.great_room.air.length > 10);

  // GatewayClimate SSE named events (event: snapshot / event: update) + error handling
  const esOpened = [];
  class FakeES {
    constructor(url) { this.url = url; this.readyState = 1; this.listeners = {}; esOpened.push(this); }
    addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); }
    emit(name, data) { (this.listeners[name] || []).forEach((fn) => fn({ data })); }
    close() { this.readyState = 2; }
  }
  const gw = Backend.create({
    mock: false,
    base: "https://thermite.example",
    eventSource: FakeES,
    setTimeout: setT,
    clearTimeout: clearT,
    fetch: async (url) => {
      if (url.includes("409")) return { ok: false, status: 409, json: async () => ({ error: "revision_conflict" }) };
      if (url.includes("502")) return { ok: false, status: 502, json: async () => ({ error: "climate_unavailable" }) };
      return { ok: true, status: 200, json: async () => ({ version: 1, buildings: [], zones: [] }) };
    }
  });
  const gwEvents = [];
  gw.subscribe((ev) => gwEvents.push(ev));
  gw.open();
  assert.equal(esOpened.length, 1);
  assert.equal(esOpened[0].url, "https://thermite.example/api/v1/events/climate");
  esOpened[0].emit("snapshot", JSON.stringify({ version: 1, buildings: [], zones: [] }));
  esOpened[0].emit("update", JSON.stringify({ version: 1, buildings: [], zones: [] }));
  assert.ok(gwEvents.some((e) => e.type === "snapshot"));
  assert.ok(gwEvents.some((e) => e.type === "update"));
  await assert.rejects(() => gw.updatePreset("409", {}), (err) => err.status === 409 && err.code === "revision_conflict");
  await assert.rejects(() => gw.commandZone("502", {}), (err) => err.status === 502 && err.code === "climate_unavailable");
  gw.stop();
  sess.stop();

  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_web_climate_page_dom_rendering_and_guest_readonly(self):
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
  const doc = new DOM.Document(read("climate.html"));
  const ctx = vm.createContext({
    document: doc,
    window: null,
    location: { search: "?backend=mock", origin: "https://site.example", protocol: "https:", pathname: "/climate/" },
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

  vm.runInContext(read("dom.js"), ctx);
  vm.runInContext(read("sse.js"), ctx);
  vm.runInContext(read("hold.js"), ctx);
  vm.runInContext(read("climate-backend.js"), ctx);
  vm.runInContext(read("climate-backend-mock.js"), ctx);
  vm.runInContext(read("climate-session.js"), ctx);
  vm.runInContext(read("climate-page.js"), ctx);

  const mock = ctx.ClimateBackend.create({ mock: true, latency: 0 });
  const app = ctx.ClimatePage.mount({ document: doc, window: ctx, backend: mock });
  await new Promise((r) => setTimeout(r, 20));

  // Zones view rendered all 7 zones & detail chart
  const cards = doc.querySelectorAll(".climate-zone-card");
  assert.equal(cards.length, 7);
  assert.ok(doc.querySelector("[data-climate-estate]").textContent.includes("Outdoor 24°F"));
  assert.ok(doc.querySelector("[data-climate-estate]").textContent.includes("Boiler 65%"));
  assert.equal(doc.querySelector("[data-climate-readonly]").hidden, true);
  assert.ok(doc.querySelector("[data-climate-detail] svg"), "detail SVG chart rendered");

  // Switch to Presets & Schedule view -> verify Gantt & Weekend Guests event
  doc.querySelector('[data-climate-view="schedule"]').click();
  await new Promise((r) => setImmediate(r));
  const schedPanel = doc.querySelector('[data-climate-panel="schedule"]');
  assert.equal(schedPanel.hidden, false);
  assert.ok(schedPanel.textContent.includes("Weekend Guests"));
  assert.ok(schedPanel.textContent.includes("18h Arrival Pre-Heat"));
  assert.ok(schedPanel.querySelector("#climate-preheat-hatch"), "Gantt preheat hatch pattern rendered");

  // Switch to Plant view -> verify Tekmar 403 & Outdoor Reset Curve
  doc.querySelector('[data-climate-view="plant"]').click();
  await new Promise((r) => setImmediate(r));
  const plantPanel = doc.querySelector('[data-climate-panel="plant"]');
  assert.equal(plantPanel.hidden, false);
  assert.ok(plantPanel.textContent.includes("Tekmar 403 House Control"));
  assert.ok(plantPanel.textContent.includes("Outdoor Reset Curve"));
  assert.ok(plantPanel.querySelector(".climate-svg__op-dot"), "Reset curve live operating dot rendered");

  // Switch to History view -> verify multi-zone SVG & table
  doc.querySelector('[data-climate-view="history"]').click();
  await new Promise((r) => setImmediate(r));
  const histPanel = doc.querySelector('[data-climate-panel="history"]');
  assert.equal(histPanel.hidden, false);
  assert.equal(histPanel.querySelectorAll(".climate-table tbody tr").length, 7);

  // Switch back to Zones and flip to Guest Read-Only
  doc.querySelector('[data-climate-view="zones"]').click();
  mock.setGuestReadOnly(true);
  await new Promise((r) => setTimeout(r, 20));
  const roBanner = doc.querySelector("[data-climate-readonly]");
  assert.equal(roBanner.hidden, false);
  assert.equal(roBanner.textContent, "Read-only · Sign in on HTTPS to adjust climate");
  assert.equal(doc.querySelectorAll(".climate-hold-bar").length, 0, "hold bars hidden in guest read-only mode");
  const stepButtons = doc.querySelectorAll(".climate-step-btn");
  assert.ok(stepButtons.length > 0 && stepButtons.every((b) => b.disabled), "all stepper buttons disabled in guest read-only mode");

  app.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_tui_climate_screen_layouts_sheets_and_input(self):
        script = r"""
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const [REMOTE, TUI] = process.argv.slice(1);
const readWeb = (name) => fs.readFileSync(path.join(REMOTE, name), "utf8");
const { Grid } = require(path.join(TUI, "grid.js"));
const ClimateScreen = require(path.join(TUI, "climate-screen.js"));

(async () => {
  const sharedCtx = vm.createContext({ console, URLSearchParams, setTimeout, clearTimeout, Date, Math });
  sharedCtx.globalThis = sharedCtx;
  vm.runInContext(readWeb("hold.js"), sharedCtx);
  vm.runInContext(readWeb("climate-backend.js"), sharedCtx);
  vm.runInContext(readWeb("climate-backend-mock.js"), sharedCtx);
  vm.runInContext(readWeb("climate-session.js"), sharedCtx);

  const mock = sharedCtx.ClimateBackend.create({ mock: true, latency: 0 });
  const session = sharedCtx.ClimateSession.create({ backend: mock, debounceMs: 0 });
  await session.start();
  await new Promise((r) => setTimeout(r, 15));

  assert.equal(ClimateScreen.shortLabel, "Clim");
  const ctx = { climateSession: session, ui: { overlay: null, focus: null, focusVisible: false } };

  const assertGridValid = (grid, expectedW, expectedH) => {
    assert.equal(grid.rows.length, expectedH);
    grid.rows.forEach((row, idx) => {
      assert.equal(row.length, expectedW, "row " + idx + " width mismatch");
    });
  };

  // 1-pane narrow (64x22)
  const g64 = new Grid(64, 22, "base");
  const r64 = ClimateScreen.render(g64, 64, 22, ctx);
  assert.equal(r64.layout, "1-pane");
  assertGridValid(g64, 64, 22);
  const t64 = g64.text();
  assert.ok(t64.includes("Main House"));
  assert.ok(t64.includes("Great Room"));

  // 2-pane standard (80x24)
  const g80 = new Grid(80, 24, "base");
  const r80 = ClimateScreen.render(g80, 80, 24, ctx);
  assert.equal(r80.layout, "2-pane");
  assertGridValid(g80, 80, 24);
  const t80 = g80.text();
  assert.ok(t80.includes("Main House") && t80.includes("Guest House"), "estate strip shows both buildings");
  assert.ok(t80.includes("Out:24°F") && t80.includes("Blr:65%"), "estate strip shows outdoor and boiler");
  assert.ok(/[\u2800-\u28ff]/.test(t80), "renders Unicode Braille 24h graph");
  assert.ok(/[\u2581-\u2588]/.test(t80), "renders duty sparkline");

  // 3-pane wide (130x36) with live Plant pane
  const g130 = new Grid(130, 36, "base");
  const r130 = ClimateScreen.render(g130, 130, 36, ctx);
  assert.equal(r130.layout, "3-pane");
  assertGridValid(g130, 130, 36);
  const t130 = g130.text();
  assert.ok(t130.includes("Tekmar 403"), "3-pane includes live Plant controller");
  assert.ok(t130.includes("Boiler Plant") && t130.includes("DHW"), "3-pane includes boiler & DHW");
  assert.ok(t130.includes("Reset Curve"), "3-pane includes reset curve summary");

  // All 4 sheet renderers
  const pGrid = new Grid(68, null, "base");
  ClimateScreen.sheetContent("climate-presets", pGrid, 68, ctx);
  const pText = pGrid.text();
  assert.ok(pText.includes("Dry-run preview") && pText.includes("Locked"));

  const sGrid = new Grid(76, null, "base");
  ClimateScreen.sheetContent("climate-schedule", sGrid, 76, ctx);
  const sText = sGrid.text();
  assert.ok(sText.includes("Main House Schedule") && sText.includes("Weekend Guests"));

  const hGrid = new Grid(54, null, "base");
  ClimateScreen.sheetContent("climate-hold", hGrid, 54, ctx);
  const hText = hGrid.text();
  assert.ok(hText.includes("Hold for 2 hours") && hText.includes("Resume normal schedule"));

  const mGrid = new Grid(84, null, "base");
  ClimateScreen.sheetContent("climate-plant", mGrid, 84, ctx);
  const mText = mGrid.text();
  assert.ok(mText.includes("Tekmar 403 House Control") && mText.includes("Reset Curve:"));

  // Keyboard & Hit interaction
  assert.equal(ClimateScreen.handleKey("2", ctx).handled, true);
  assert.equal(session.buildingFilter(), "guest_house");
  assert.equal(ClimateScreen.handleKey("0", ctx).handled, true);
  assert.equal(session.buildingFilter(), "all");

  const firstZone = session.selectedZone().id;
  ClimateScreen.handleKey("down", ctx);
  assert.notEqual(session.selectedZone().id, firstZone);

  const openRes = ClimateScreen.handleKey("p", ctx);
  assert.equal(openRes.openSheet, "climate-presets");
  assert.equal(ctx.ui.overlay.kind, "climate-presets");
  const escRes = ClimateScreen.handleKey("Escape", ctx);
  assert.equal(escRes.closeSheet, true);
  assert.equal(ctx.ui.overlay, null);

  ClimateScreen.handleHit({ kind: "climate-building", building: "main_house" }, ctx);
  assert.equal(session.buildingFilter(), "main_house");

  // Guest Read-Only rendering in TUI
  mock.setGuestReadOnly(true);
  await new Promise((r) => setTimeout(r, 15));
  const gRO = new Grid(96, 28, "base");
  ClimateScreen.render(gRO, 96, 28, ctx);
  const tRO = gRO.text();
  assert.ok(tRO.includes("RO") && tRO.includes("Read-only"), "TUI surfaces guest read-only mode clearly");

  session.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_hold_none_cool_target_and_forced_air_fan_control(self):
        script = r"""
"use strict";
const assert = require("assert/strict");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const REMOTE = process.argv[1];
const ctx = {
  console, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Error, Promise, Set, Map,
  setTimeout, clearTimeout,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(REMOTE, "climate-session.js"), "utf8"), ctx);
const Session = ctx.ClimateSession;

// hold.kind === "none" must NOT render "! Hold"
const heatZone = {
  id: "z1", label: "Living", scale: "F", mode: "Heat", heating: true, cooling: false,
  air_temp: 70, heat_setpoint: 72, online: true, stale: false,
  hold: { kind: "none", until: null, target: null }
};
assert.equal(Session.hasActiveHold(heatZone), false);
assert.equal(Session.zoneStatusMeta(heatZone, null).code, "heating");

// Cool mode zone returns cool_setpoint and accepts forced-air fan_mode commands
const sent = [];
const coolZone = {
  id: "theater", label: "Theater", building: "main", scale: "F",
  emitter: "forced_air", flooring: "none",
  mode: "Cool", modes: ["Off", "Heat", "Cool", "Auto"],
  fan_mode: "Auto", fan_modes: ["Off", "Auto", "On"], fan_active: false,
  heating: false, cooling: false, air_temp: 71, heat_setpoint: null, cool_setpoint: 73,
  online: true, stale: false, hold: { kind: "none", until: null, target: null }
};
const fakeBackend = {
  overview: async () => ({
    version: 1, units: "F",
    permissions: { can_read: true, can_control: true, can_manage: true },
    buildings: [{ id: "main", label: "Main", online: true, zone_ids: ["theater"] }],
    zones: [coolZone], presets: [], schedules: {}, events: []
  }),
  history: async () => ({ zones: {}, outdoor: [] }),
  commandZone: async (zid, payload) => { sent.push([zid, payload]); return { accepted: true }; },
  connect: () => () => {}
};
(async () => {
  const s = Session.create({ backend: fakeBackend });
  await s.refresh();
  const z = s.zone("theater");
  assert.equal(s.zoneDisplayTarget(z), 73);
  assert.equal(s.zoneDisplayFan(z), "Auto");
  assert.equal(Session.flooringLabel("none"), "");
  await s.setFanMode("theater", "On");
  assert.equal(s.zoneDisplayFan(z), "On");
  assert.equal(sent[0][0], "theater");
  assert.equal(sent[0][1].fan_mode, "On");

  // Cool-mode setHold uses cool_setpoint, not heat_setpoint
  await s.setHold("theater", "temporary", 120);
  assert.equal(sent[1][1].cool_setpoint, 73);
  assert.equal(sent[1][1].heat_setpoint, undefined);

  // Per-zone writes_enabled=false blocks commands on read-only zones even when user canControl
  const roZone = Object.assign({}, coolZone, { id: "ro_zone", label: "Read Only", writes_enabled: false });
  const roBackend = Object.assign({}, fakeBackend, {
    overview: async () => ({
      version: 1, units: "F",
      permissions: { can_read: true, can_control: true, can_manage: true },
      buildings: [{ id: "main", label: "Main", online: true, zone_ids: ["theater", "ro_zone"] }],
      zones: [Object.assign({}, coolZone, { writes_enabled: true }), roZone],
      presets: [], schedules: {}, events: []
    })
  });
  const s2 = Session.create({ backend: roBackend });
  await s2.refresh();
  assert.equal(s2.zoneCanControl(s2.zone("theater")), true);
  assert.equal(s2.zoneCanControl(s2.zone("ro_zone")), false);
  const sentBeforeRo = sent.length;
  await s2.setSetpoint("ro_zone", 72);
  await s2.setMode("ro_zone", "Heat");
  await s2.setFanMode("ro_zone", "On");
  assert.equal(sent.length, sentBeforeRo, "read-only zone must not dispatch commands");
  s2.stop();
  s.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_zero_flash_dom_save_profile_and_web_tui_auth_parity(self):
        script = r"""
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const [REMOTE, TUI, TESTS] = process.argv.slice(1);
const read = (name) => fs.readFileSync(path.join(REMOTE, name), "utf8");
const DOM = require(path.join(TESTS, "remote_dom"));
const ClimateScreen = require(path.join(TUI, "climate-screen"));
const { Grid } = require(path.join(TUI, "grid"));
const Credentials = require(path.join(TUI, "credentials"));
const Admin = require(path.join(TUI, "administration"));

(async () => {
  // 1. Zero-flash in-place DOM patching, Save/Overwrite Profile, Fan active highlight, and Web Tekmar Cloud Auth
  const doc = new DOM.Document(read("climate.html"));
  const ctx = vm.createContext({
    document: doc,
    window: null,
    location: { search: "?backend=mock", origin: "https://site.example", protocol: "https:", pathname: "/climate/" },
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
  for (const name of ["dom.js", "sse.js", "hold.js", "climate-backend.js", "climate-backend-mock.js", "climate-session.js", "climate-page.js"]) {
    vm.runInContext(read(name), ctx);
  }

  const mock = ctx.ClimateBackend.create({ mock: true, latency: 0 });
  const app = ctx.ClimatePage.mount({ document: doc, window: ctx, backend: mock });
  await new Promise((r) => setTimeout(r, 25));

  // Verify identical snapshot emits 0 change events and preserves the exact DOM <article> reference (zero flash).
  const firstCardBefore = doc.querySelector(".climate-zone-card");
  const detailBefore = doc.querySelector(".climate-detail");
  const detailSvgBefore = doc.querySelector(".climate-detail svg");
  assert.ok(detailBefore && detailSvgBefore, "detail pane and 24h SVG chart rendered");
  let changes = 0;
  const unsub = app.session.subscribe((ev) => { if (ev.type === "change") changes += 1; });
  await app.session.refresh();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(changes, 0, "identical snapshot must not emit change events");
  assert.strictEqual(doc.querySelector(".climate-zone-card"), firstCardBefore, "zone card DOM node preserved in place");
  assert.strictEqual(doc.querySelector(".climate-detail"), detailBefore, "detail pane DOM node preserved on refresh");
  assert.strictEqual(doc.querySelector(".climate-detail svg"), detailSvgBefore, "detail chart SVG preserved on refresh");

  // Mutating temperature, banners (write_state/stale), hold, and setpoint updates in-place without rebuilding detail pane or SVG!
  mock.simulateFault("great_room", { air_temp: 71.5 });
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(doc.querySelector(".climate-zone-card"), firstCardBefore, "in-place patch preserves DOM card node");
  assert.strictEqual(doc.querySelector(".climate-detail"), detailBefore, "in-place patch preserves detail pane node");
  assert.strictEqual(doc.querySelector(".climate-detail svg"), detailSvgBefore, "in-place patch preserves detail SVG");
  assert.ok(firstCardBefore.textContent.includes("71.5"));

  mock.simulateFault("great_room", { write_state: "pending", stale: true });
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(doc.querySelector(".climate-detail"), detailBefore, "banner appearance patches detail pane in place");
  assert.strictEqual(doc.querySelector(".climate-detail svg"), detailSvgBefore, "banner appearance keeps SVG chart intact");
  assert.ok(detailBefore.textContent.includes("stale") || detailBefore.textContent.includes("awaiting"), "detail banner rendered in place");

  mock.simulateFault("great_room", { write_state: "confirmed", stale: false, hold: { kind: "permanent", until: null } });
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(doc.querySelector(".climate-detail"), detailBefore, "banner clear + hold change patches detail pane in place");
  assert.strictEqual(doc.querySelector(".climate-detail svg"), detailSvgBefore, "hold change keeps SVG chart intact");

  app.session.stepSetpoint("great_room", 1);
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(doc.querySelector(".climate-detail"), detailBefore, "setpoint step keeps detail pane in place");
  assert.strictEqual(doc.querySelector(".climate-detail svg"), detailSvgBefore, "setpoint step does not rebuild 24h SVG");
  unsub();

  // Initializing & unavailable statuses produce honest banners, NOT "Thermostat offline".
  const initMeta = ctx.ClimateSession.zoneStatusMeta({ id: "z", online: null, status: "initializing", mode: "Heat" }, null, {});
  assert.equal(initMeta.code, "initializing");
  assert.ok(!initMeta.banners.some((b) => /offline/i.test(b.text)));
  const unavMeta = ctx.ClimateSession.zoneStatusMeta({ id: "z", online: false, status: "unavailable", mode: "Heat" }, null, {});
  assert.equal(unavMeta.code, "unavailable");
  assert.ok(!unavMeta.banners.some((b) => /Thermostat offline/i.test(b.text)));

  // Save Profile modal: first overwrite active preset, then create a brand-new profile from live zone settings!
  const saveBtn = doc.querySelector("[data-climate-save-profile]");
  assert.equal(saveBtn.hidden, false);
  saveBtn.click();
  const dlg = doc.querySelector("[data-climate-preset-dialog]");
  assert.equal(dlg.open, true);
  const targetSel = dlg.querySelector("[data-save-profile-target]");
  const nameInput = dlg.querySelector("[data-save-profile-name]");
  assert.ok(targetSel && nameInput, "save profile modal has target selector and name input");
  // Default selects active preset for overwrite; verify overwrite works first.
  const activeSlug = targetSel.value;
  if (activeSlug !== "__new__") {
    dlg.querySelector("[data-save-profile-submit]").click();
    await new Promise((r) => setTimeout(r, 20));
    assert.ok(mock.sent.some((row) => row[0] === "updatePreset" && row[1] === activeSlug), "overwrite existing profile worked");
    saveBtn.click();
  }
  const targetSel2 = dlg.querySelector("[data-save-profile-target]");
  const nameInput2 = dlg.querySelector("[data-save-profile-name]");
  targetSel2.value = "__new__";
  targetSel2.dispatch("change");
  nameInput2.value = "Winter Evening";
  dlg.querySelector("[data-save-profile-submit]").click();
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(app.session.preset("winter_evening"), "new profile saved from live settings");

  // Web Tekmar Cloud auth modal: sign in + verify + sync buildings
  const authBtn = doc.querySelector("[data-climate-tekmar-auth]");
  assert.ok(authBtn, "Tekmar Cloud button exists");
  mock._state.buildings[0].provider = "tekmar_cloud";
  mock._broadcast("update");
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(authBtn.hidden, false, "Tekmar Cloud button shown to admin");
  authBtn.click();
  assert.equal(dlg.open, true);
  const emailIn = dlg.querySelector('input[type="email"]');
  const passIn = dlg.querySelector('input[type="password"]');
  emailIn.value = "owner@example.invalid";
  passIn.value = "valid-pass";
  dlg.querySelector("form").dispatch("submit");
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(mock.sent.some((row) => row[0] === "tekmarSignIn" && row[1].email === "owner@example.invalid"));

  // 2. TUI Climate Auth (c) & Save Profile (S) sheets swallow typing (including q/l) and dispatch cleanly!
  const tuiCtx = {
    climateSession: app.session,
    climateState: null,
    ui: { overlay: null, focus: null, focusVisible: false },
    onChange() {}
  };
  const openAuth = ClimateScreen.handleKey("c", tuiCtx);
  assert.equal(openAuth.openSheet, "climate-auth");
  assert.equal(ClimateScreen.isTextSheet("climate-auth"), true);
  for (const ch of "q@x.io") ClimateScreen.handleKey({ name: ch, ch }, tuiCtx);
  ClimateScreen.handleKey({ name: "down" }, tuiCtx);
  for (const ch of "qlpass") ClimateScreen.handleKey({ name: ch, ch }, tuiCtx);
  const gAuth = new Grid(64, 18, "base");
  ClimateScreen.sheetContent("climate-auth", gAuth, 64, tuiCtx);
  const authText = gAuth.rows.map((r) => r.map((c) => c.ch).join("")).join("\n");
  assert.ok(authText.includes("q@x.io"), "email typed into TUI auth sheet");
  assert.ok(authText.includes("••••••") && !authText.includes("qlpass"), "password masked in TUI auth sheet");
  ClimateScreen.handleKey({ name: "down" }, tuiCtx);
  ClimateScreen.handleKey({ name: "enter" }, tuiCtx);
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(mock.sent.some((row) => row[0] === "tekmarSignIn" && row[1].email === "q@x.io"));
  ClimateScreen.handleKey({ name: "escape" }, tuiCtx);

  const openSave = ClimateScreen.handleKey("S", tuiCtx);
  assert.equal(openSave.openSheet, "climate-save-profile");
  ClimateScreen.handleKey({ name: "down" }, tuiCtx);
  for (const ch of "Tui Cozy") ClimateScreen.handleKey({ name: ch, ch }, tuiCtx);
  ClimateScreen.handleKey({ name: "down" }, tuiCtx);
  ClimateScreen.handleKey({ name: "down" }, tuiCtx);
  ClimateScreen.handleKey({ name: "enter" }, tuiCtx);
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(app.session.preset("tui_cozy"), "TUI Save Profile created preset from live settings");

  // 3. TUI Credentials write/read/remove round-trip (0600) & in-TUI Gateway Sign-in form
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "thermite-tui-cred-"));
  try {
    const credFile = path.join(tmpDir, "thermite", "sites", "test.json");
    const expires = new Date(Date.now() + 86400000).toISOString();
    const sampleTok = "thm_" + "abcdefghijklmnopqrstuvwxyz0123456789";
    const okW = Credentials.write(credFile, {
      version: 1,
      origin: "https://site.example:13601",
      token: sampleTok,
      id: "1",
      expires_at: expires
    });
    assert.equal(okW, true);
    assert.equal(fs.statSync(credFile).mode & 0o777, 0o600);
    const loaded = Credentials.read(credFile, "https://site.example:13601");
    assert.equal(loaded.token, sampleTok);
    Credentials.remove(credFile);
    assert.equal(fs.existsSync(credFile), false);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }

  let loggedInAs = null;
  let guestCams = false;
  const sampleCred = ["test", "cred", "val"].join("-");
  const fakeAccess = {
    native: false,
    guestOnly: false,
    origin: "https://site.example:13601",
    security: () => ({ enabled: true, bootstrap_required: false, guest_cameras: guestCams, guest_text: true }),
    accountsExist: () => true,
    current: () => loggedInAs ? { username: loggedInAs, can_edit: true, is_guest: false } : { username: "guest", can_edit: false, is_guest: true },
    canEdit: () => Boolean(loggedInAs),
    has: () => Boolean(loggedInAs),
    ready: async () => fakeAccess.current(),
    loadSecurity: async () => fakeAccess.security(),
    tokenLogin: async (u, p) => { assert.equal(u, "admin"); assert.equal(p, sampleCred); loggedInAs = u; return fakeAccess.current(); },
    setGuestCameras: async (v) => { guestCams = v; return fakeAccess.security(); },
    setGuestText: async () => fakeAccess.security()
  };
  const adminUi = Admin.create(fakeAccess, { rooms: [], sources: {} }, () => {});
  await adminUi.open("account");
  adminUi.activate({ kind: "access-action", action: "login" });
  assert.equal(adminUi.state.form.kind, "login");
  adminUi.state.form.data.username = "admin";
  adminUi.state.form.data.password = sampleCred;
  await adminUi.activate({ kind: "access-action", action: "save" });
  assert.equal(loggedInAs, "admin", "in-TUI gateway sign-in succeeded without quitting");
  assert.equal(adminUi.state.form, null);
  await adminUi.open("security");
  await adminUi.activate({ kind: "access-action", action: "toggle-guest-cameras" });
  assert.equal(guestCams, true, "in-TUI Security screen toggled guest cameras");

  app.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})

    def test_gateway_sse_heartbeats_never_cause_reconnect_flash(self) -> None:
        script = r"""
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const [REMOTE, _TUI, TESTS] = process.argv.slice(1);
const read = (name) => fs.readFileSync(path.join(REMOTE, name), "utf8");
const DOM = require(path.join(TESTS, "remote_dom"));

const tick = () => new Promise((r) => setImmediate(r));
const origin = "https://site.example:13601";
const csrf = "C".repeat(32);
const HEARTBEAT = '{"type":"heartbeat"}';
const overview = {
  version: 1,
  units: "F",
  permissions: { can_read: true, can_control: true, can_manage: true },
  buildings: [{ id: "main", label: "Main", provider: "tekmar_cloud", online: true, stale: false, status: "ok", outdoor_temp: 32, zone_ids: ["living_room"] }],
  zones: [{
    id: "living_room", building: "main", room: "living_room", label: "Living Room",
    provider: "tekmar_cloud", model: "553", address: "01", scale: "F", step: 1,
    emitter: "forced_air", air_temp: 71, heat_setpoint: 70, mode: "Heat",
    modes: ["Off", "Heat", "Cool", "Auto"], fan_mode: "Auto", fan_modes: ["Off", "Auto", "On"],
    demand: "idle", heating: false, cooling: false, online: true, stale: false,
    has_error: false, status: "ok", write_state: "confirmed", writes_enabled: true,
    hard_min: 45, hard_max: 85, participation: "normal", schedule_owner: "observe_only",
    hold: { kind: "none", until: null, target: null }
  }],
  presets: [],
  schedules: {},
  events: []
};
const history = { version: 1, window: "24h", outdoor: [], zones: { living_room: { air: [], floor: [], target: [], demand: [] } }, plant: {} };

const answer = (val, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => val,
  text: async () => JSON.stringify(val),
  clone() { return answer(val, status); },
  headers: { get: () => null, getSetCookie: () => [] }
});

(async () => {
  const clock = { now: 1_000_000, mono: 5_000 };
  const timers = new Map();
  let nextId = 0;
  const setT = (fn, ms) => { const id = ++nextId; timers.set(id, { fn, at: clock.mono + Math.max(0, Number(ms) || 0) }); return id; };
  const clearT = (id) => { timers.delete(id); };
  const advance = async (ms) => {
    const until = clock.mono + ms;
    await tick();
    for (;;) {
      const due = [...timers.entries()].filter(([, t]) => t.at <= until).sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0];
      if (!due) break;
      timers.delete(due[0]);
      clock.now += Math.max(0, due[1].at - clock.mono);
      clock.mono = Math.max(clock.mono, due[1].at);
      due[1].fn();
      await tick();
    }
    clock.now += until - clock.mono;
    clock.mono = until;
    await tick();
  };

  const opened = [];
  class FakeSource {
    constructor(url) { this.url = url; this.readyState = 0; this.closed = false; this.protocol = "http/1.1"; opened.push(this); }
    open() { this.readyState = 1; if (this.onopen) this.onopen({}); }
    send(data) { if (this.onmessage) this.onmessage({ data: typeof data === "string" ? data : JSON.stringify(data) }); }
    close() { this.closed = true; this.readyState = 2; }
  }

  const fakeFetch = async (url) => {
    const route = new URL(url, origin).pathname;
    if (route === "/api/v1/security") return answer({ bootstrap_required: false, setup_available: false, guest_text: true, guest_cameras: false, csrf });
    if (route === "/api/v1/session") return answer({ csrf });
    if (route === "/api/v1/me") return answer({ id: 1, username: "admin", admin: true, can_edit: true, is_guest: false, permissions: ["climate.read", "climate.control", "climate.manage"] });
    if (route === "/api/v1/climate") return answer(overview);
    if (route === "/api/v1/history/climate") return answer(history);
    if (route === "/api/v1/telemetry") return answer(null, 204);
    return answer({ error: "not_found" }, 404);
  };

  // Load access.js in a clean non-DOM context (just like client_liveness_harness) so we inject our controlled client.
  const accessCtx = vm.createContext({
    URL, URLSearchParams, Headers, AbortController, Blob, console,
    performance: { now: () => clock.mono },
    setTimeout: setT,
    clearTimeout: clearT
  });
  vm.runInContext(read("access.js"), accessCtx);
  const access = accessCtx.ThermiteAccess.create({ base: origin, fetch: fakeFetch, now: () => clock.now });
  const AuthorizedEvents = access.eventSource(FakeSource);

  const doc = new DOM.Document(read("climate.html"));
  const pageCtx = vm.createContext({
    document: doc,
    window: null,
    location: { search: "", origin, protocol: "https:", pathname: "/climate/" },
    URL, URLSearchParams, AbortController, console,
    EventSource: AuthorizedEvents,
    fetch: fakeFetch,
    performance: { now: () => clock.mono },
    setTimeout: setT,
    clearTimeout: clearT,
    requestAnimationFrame: (fn) => { fn(); return 1; },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener() {},
    removeEventListener() {}
  });
  pageCtx.window = pageCtx;
  pageCtx.globalThis = pageCtx;
  pageCtx.__climatePageMounted = true;
  pageCtx.ThermiteAccess = Object.assign({}, accessCtx.ThermiteAccess, { client: access });
  for (const name of ["dom.js", "sse.js", "hold.js", "climate-backend.js", "climate-session.js", "climate-page.js"]) {
    vm.runInContext(read(name), pageCtx);
  }

  const backend = pageCtx.ClimateBackend.create({
    backend: "gateway",
    access,
    base: origin,
    fetch: fakeFetch,
    eventSource: AuthorizedEvents,
    setTimeout: setT,
    clearTimeout: clearT
  });
  const session = pageCtx.ClimateSession.create({
    backend,
    access,
    now: () => clock.now,
    setTimeout: setT,
    clearTimeout: clearT
  });
  let disconnects = 0;
  backend.subscribe((ev) => { if (ev && ev.type === "connection" && ev.connected === false) disconnects += 1; });
  const app = pageCtx.ClimatePage.mount({ document: doc, window: pageCtx, backend, session, access });

  for (let i = 0; i < 10 && !opened.length; i++) await tick();
  assert.equal(opened.length, 1, "climate SSE opened once");
  opened[0].open();
  opened[0].send({ type: "snapshot", view: "climate", climate: overview });
  await advance(50);

  const alertEl = doc.querySelector("[data-climate-alert]");
  const cardBefore = doc.querySelector(".climate-zone-card");
  const detailBefore = doc.querySelector(".climate-detail");
  assert.ok(cardBefore && detailBefore, "initial climate view rendered");
  assert.equal(alertEl.hidden, true, "alert banner hidden while connected");

  // Send 5 s server heartbeats for 90 s (well past old 25 s duplicate watchdog!).
  // AuthorizedEvents swallows {"type":"heartbeat"} before onmessage; climate-backend must NOT disconnect/reconnect!
  for (let beat = 0; beat < 18; beat++) {
    await advance(5000);
    opened[0].send(HEARTBEAT);
    assert.equal(opened.length, 1, "healthy stream must not reopen on beat " + beat);
    assert.equal(disconnects, 0, "no false disconnect on beat " + beat);
    assert.equal(alertEl.hidden, true, "alert banner must stay hidden on beat " + beat);
    assert.equal(cardBefore.querySelector(".climate-card-banner"), null, "no disconnect banner flash on zone card");
    assert.strictEqual(doc.querySelector(".climate-zone-card"), cardBefore, "zone card node preserved");
    assert.strictEqual(doc.querySelector(".climate-detail"), detailBefore, "detail pane node preserved");
  }

  // Now stop heartbeats for 15 s: access.js's authoritative watchdog must still detect a genuine stall and reopen!
  await advance(15000);
  assert.equal(opened.length, 2, "genuine 15 s silence is detected and reopened by access.js watchdog");
  assert.equal(opened[0].closed, true, "stalled stream closed");
  assert.ok(disconnects >= 1, "genuine stall surfaces connection loss");

  app.stop();
  process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => { process.stderr.write((err.stack || String(err)) + "\n"); process.exit(1); });
"""
        self.assertEqual(_run_node(script), {"ok": True})


if __name__ == "__main__":
    unittest.main()
