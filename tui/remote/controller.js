/*
 * The terminal remote's state and input, without a terminal: it keeps what
 * is on the screen (the screen, a sheet, the focus, toasts, the log, scroll
 * offsets) and turns keys and mouse events into RemoteSession,
 * PairingBackend and RemoteListen calls (Listen's library, group sheet and
 * settings on its RemoteMusic and RemoteAudio), as remote.js and pair.js
 * do for the page. app.js draws its frame(), feeds it key() and mouse(),
 * and hands fault() what either threw; the tests call the same.
 *
 * The views get the time (ctx.now, ms, from options.now) and whether
 * motion is off (ctx.still: --still, THERMITE_REMOTE_STILL, or the a key).
 * A drawer that moves asks for its next frame with
 * ctx.animate = Math.min(ctx.animate || Infinity, ms); frame() hands the
 * least of those on as frame.animate, null when nothing moves or a sheet
 * covers the panels.
 */
"use strict";

const View = require("./view");
const Topology = require("./topology");
const Access = require("./administration");
const ClimateScreen = require("./climate-screen");
const AppliancesScreen = require("./appliances-screen");
const PowerScreen = require("./power-screen");
const Navigation = require("../../web/remote/navigation");

const TOAST_MS = 1900;
const FLASH_MS = 140;
const TICK_MS = 500;
const LOG_KEEP = 200;
// A mouse button held on a repeating key presses at most this long: a
// terminal that loses the release must not run the volume to its limit.
const REPEAT_LIMIT_MS = 8000;
// What is typed while the library's search field is gone goes nowhere this
// long after the last key; a q typed later is the remote's again.
const TYPING_MS = 3000;
// Blessed key names for the page's KeyboardEvent.key names in RemoteSession.KEYS.
const KEY_NAMES = { up: "ArrowUp", down: "ArrowDown", left: "ArrowLeft", right: "ArrowRight", backspace: "Backspace", escape: "Escape" };
// The keys a focused volume slider takes, as a focused range input does on the page.
const RANGE = { up: 1, right: 1, down: -1, left: -1, pageup: "page", pagedown: "-page", home: "min", end: "max" };
const CHARS = { digits: /^[0-9]$/, hex: /^[0-9A-Fa-f]$/ };
// Listen's sliders: ← and → step them while they have the focus.
const LEVELS = ["listen-volume", "listen-group-volume", "listen-progress"];
// What a locked room in a speaker's group refuses: what moves the group.
const GROUP_KEYS = ["play_pause", "previous", "next", "shuffle", "repeat"];
// Sheets opened over another sheet, which they give back once closed.
const CHILD_SHEETS = ["audio-choice", "music-item"];

function create(options) {
  const session = options.session;
  const Session = options.Session;
  const Pairing = options.Pairing;
  const store = options.store;
  const now = options.now || (() => Date.now());
  const later = options.setTimeout || ((callback, ms) => setTimeout(callback, ms));
  const cancel = options.clearTimeout || ((handle) => clearTimeout(handle));
  const onChange = options.onChange || (() => {});
  const onQuit = options.onQuit || (() => {});
  const hints = Session.keyHints();

  const ui = {
    screen: Navigation.pages.some(page => page.screen === options.screen) ? options.screen : "home",
    overlay: null,
    focus: null,
    focusVisible: false,
    revealFocus: true,
    pane: null,
    paneFocus: {},
    sourceCursor: {},
    revealRoom: true,
    pressed: {},
    toast: null,
    announce: "",
    log: [],
    logVisible: options.logVisible != null ? Boolean(options.logVisible) : store.get("remote.logVisible") !== false,
    // The signal view's open groups, kept as the page keeps its own.
    signalGroups: typeof store.get("remote.signal") === "string"
      ? View.SIGNAL_GROUPS.filter((id) => store.get("remote.signal").split(",").includes(id)) : View.SIGNAL_OPEN.slice(),
    scroll: {},
    bubbles: {},
    blink: false,
    theme: options.theme || store.get("remote.theme") || "dark",
    still: options.still != null ? Boolean(options.still) : store.get("remote.still") === true,
    clock: clock(),
    target: options.target || { label: "", mock: true },
    error: null,
    ready: false
  };
  const access = Access.create(options.access, options.house, changed);
  const pairing = { backend: null, selected: null, codes: {}, alert: null, loaded: false, mock: Boolean(ui.target.mock), notes: {}, announce: "", sortField: "room", sortDescending: false };
  const cameras = { backend: null, selected: null, link: null };
  const topology = { backend: null, room: null, source: null, link: null };
  const system = { backend: options.system || null, expanded: false, link: null };
  // Rooms through the day (day.js): read while its sheet is open.
  const day = { backend: null };
  // Listen (listen-session.js), over the device's own session and Music
  // Assistant's: they run while a room list shows (syncListen). The
  // speakers ticked in the group sheet, and when the last key was typed
  // into the library's search field (null: the last was not).
  const listen = session.listen || null;
  // openedFrom: what opened each of a library tab's pages (by hit key, at the depth it opened from), for Back.
  const music = { picked: new Set(), typed: null, running: false, openedFrom: {} };
  const timers = { toast: 0, flash: {}, repeat: null, tick: 0 };
  let frame = null;
  let frameStale = false;
  let size = { width: 80, height: 24 };
  let dragging = null;
  let listenDragging = null;
  let stopped = false;
  let signalRunning = false;
  let signalContext = null;

  function syncDiagnostics() {
    if (!session.openDiagnostics) return;
    const visible = ui.ready && ui.screen === "remote" && !listening() && (ui.overlay ? ui.overlay.kind === "signal"
      : View.signalInline(size.width, size.height, ui.logVisible !== false));
    if (visible && !signalRunning) {
      signalRunning = true;
      session.openDiagnostics().then(changed);
    } else if (!visible && signalRunning) {
      signalRunning = false;
      session.closeDiagnostics();
    }
  }

  // Every room's lock is read only while a room list can show it: on Home
  // and Remotes (its rooms panel or sheet), whose speakers' rooms lock them.
  function syncLocks() {
    if (options.access && options.access.watchLocks) options.access.watchLocks(ui.ready && ["home", "remote"].includes(ui.screen));
  }

  // Firing alerts are polled only while Home is shown, and never in --native.
  const alerts = options.alerts || null;
  function syncAlerts() {
    if (alerts && typeof alerts.setActive === "function") alerts.setActive(!stopped && ui.ready && ui.screen === "home");
  }

  // Dedicated Climate screen session: active only while Climate is shown.
  const climateSession = options.climateSession || null;
  const climateState = { presetIdx: 0, holdIdx: 0, schedBuilding: null };
  let climateRunning = false;
  function syncClimate() {
    if (!climateSession) return;
    const wanted = !stopped && ui.ready && ui.screen === "climate";
    if (wanted === climateRunning) return;
    climateRunning = wanted;
    if (wanted) {
      climateSession.setActive(true);
      climateSession.start().then(changed).catch(() => {});
    } else {
      climateSession.setActive(false);
    }
  }

  // Dedicated Appliances screen session: active only while Appliances is shown.
  const appliancesSession = options.appliancesSession || null;
  const appliancesState = {};
  let appliancesRunning = false;
  function syncAppliances() {
    if (!appliancesSession) return;
    const wanted = !stopped && ui.ready && ui.screen === "appliances";
    if (wanted === appliancesRunning) return;
    appliancesRunning = wanted;
    if (wanted) {
      appliancesSession.setActive(true);
      appliancesSession.start().then(changed).catch(() => {});
    } else {
      appliancesSession.setActive(false);
    }
  }

  // Dedicated Power screen session: active only while Power is shown.
  const powerSession = options.powerSession || null;
  const powerState = {};
  let powerRunning = false;
  function syncPower() {
    if (!powerSession) return;
    const wanted = !stopped && ui.ready && ui.screen === "power";
    if (wanted === powerRunning) return;
    powerRunning = wanted;
    if (wanted) {
      powerSession.setActive(true);
      powerSession.start().then(changed).catch(() => {});
    } else {
      powerSession.setActive(false);
    }
  }

  // Listen's sessions read the speakers, and Music Assistant's stream is
  // held, only while a room list can show what they play.
  function syncListen() {
    if (!listen) return;
    const wanted = !stopped && ui.ready && ["home", "remote"].includes(ui.screen);
    if (wanted === music.running) return;
    music.running = wanted;
    if (wanted) {
      listen.audio.start(listen.selected()).then(changed);
      if (listen.music) listen.music.start(listen.selected()).then(changed);
    } else {
      listen.audio.stop();
      if (listen.music) listen.music.stop();
    }
  }

  // Whether Remotes shows its room's speakers.
  function listening() {
    return Boolean(listen && ui.ready && ui.screen === "remote" && session.current() && session.mode() === "listen");
  }

  function changed() {
    if (!stopped) onChange();
  }

  function clock(at) {
    const date = new Date(at == null ? now() : at);
    const two = (number) => String(number).padStart(2, "0");
    return two(date.getHours()) + ":" + two(date.getMinutes()) + ":" + two(date.getSeconds());
  }

  function context() {
    return {
      session: session, Session: Session, Remote: options.Remote, layouts: options.layouts, house: options.house,
      Pairing: Pairing, hints: hints, ui: ui, access, alerts, climateSession, climateState, appliancesSession, appliancesState, powerSession, powerState, pairing: pairing, cameras: cameras, topology: topology, system, day, listen, music, look: options.look || null,
      now: now(), still: ui.still, animate: undefined, onChange: changed
    };
  }

  function needsBlink() {
    if (ui.still) return false;
    if (!ui.ready) return ["remote", "home", "pairing"].includes(ui.screen);
    if (!session.connected()) return false;
    if (ui.screen === "home" || ui.screen === "remote") {
      const list = session.listed ? session.listed() : [];
      for (let i = 0; i < list.length; i += 1) {
        const state = session.state(list[i].id);
        if (state && state.status === "switching") return true;
      }
    }
    if (ui.screen === "pairing" && pairing.backend && pairing.selected) {
      const view = pairing.backend.view ? pairing.backend.view(pairing.selected) : null;
      if (view && view.tone === "busy") return true;
    }
    return false;
  }

  // ---- start and stop --------------------------------------------------

  function start(roomId, chosen) {
    if (stopped) return Promise.resolve();
    session.subscribe(onSession);
    if (listen) listen.subscribe(onListen);
    if (alerts && typeof alerts.subscribe === "function") alerts.subscribe(changed);
    if (climateSession && typeof climateSession.subscribe === "function") {
      climateSession.subscribe((event) => {
        if (!event) return;
        if (event.type === "toast") return toast(event.title, event.body, event.tone);
        if (event.type === "announce") ui.announce = event.message;
        changed();
      });
    }
    if (appliancesSession && typeof appliancesSession.subscribe === "function") {
      appliancesSession.subscribe((event) => {
        if (!event) return;
        if (event.type === "toast") return toast(event.title, event.body, event.tone);
        if (event.type === "announce") ui.announce = event.message;
        changed();
      });
    }
    if (powerSession && typeof powerSession.subscribe === "function") {
      powerSession.subscribe((event) => {
        if (!event) return;
        if (event.type === "toast") return toast(event.title, event.body, event.tone);
        if (event.type === "announce") ui.announce = event.message;
        changed();
      });
    }
    if (options.access && typeof options.access.subscribe === "function") {
      options.access.subscribe((event) => {
        if (!event || stopped) return;
        if (event.type === "change" && climateSession && climateRunning) {
          climateSession.refresh().catch(() => {});
        }
        if (event.type === "change" && appliancesSession && appliancesRunning) {
          appliancesSession.refresh().catch(() => {});
        }
        if (event.type === "change" && powerSession && powerRunning) {
          powerSession.refresh().catch(() => {});
        }
        changed();
      });
    }
    timers.tick = (options.setInterval || setInterval)(() => {
      const nextClock = clock();
      let dirty = false;
      if (needsBlink()) {
        ui.blink = !ui.blink;
        dirty = true;
      } else if (ui.blink) {
        ui.blink = false;
        dirty = true;
      }
      if (nextClock !== ui.clock) {
        ui.clock = nextClock;
        dirty = true;
      }
      if (dirty) changed();
    }, TICK_MS);
    return Promise.resolve(options.access ? options.access.ready() : null).then(() => { if (ui.screen === "pairing") openPairing(); return session.start(roomId); })
      .then(() => {
        if (stopped) return;
        ui.ready = true;
        ui.pane = ui.screen === "pairing" ? "pair-list" : ui.screen === "remote" ? "rooms" : ui.screen;
        ui.focus = ui.screen === "remote" && session.current() ? "room:" + session.current().id : ui.screen === "home" ? "home:remote" : null;
        ui.focusVisible = true;
        syncLocks();
        syncListen();
        syncAlerts();
        syncClimate();
        syncAppliances();
        syncPower();
        if (ui.screen === "cameras") openCameras();
        if (ui.screen === "topology") openTopology();
        if (ui.screen === "system") system.backend?.open().then(changed);
        if (["security", "settings", "users", "account"].includes(ui.screen)) access.open(ui.screen, session.current()?.id);
        changed();
        if (chosen) session.choose(chosen);
      })
      .catch((error) => {
        if (stopped) return;
        ui.error = "The remote could not start: " + String((error && error.message) || error);
        if (options.access && !options.access.native) { ui.screen = "account"; ui.overlay = null; ui.pane = "account"; access.state.kind = "account"; access.state.error = ui.error; }
        changed();
      });
  }

  function stop() {
    stopped = true;
    (options.clearInterval || clearInterval)(timers.tick);
    cancel(timers.toast);
    Object.keys(timers.flash).forEach((key) => cancel(timers.flash[key]));
    stopRepeat();
    if (pairing.backend) pairing.backend.stop();
    if (cameras.backend) cameras.backend.stop();
    if (topology.backend) topology.backend.stop();
    if (day.backend) day.backend.stop();
    if (alerts && typeof alerts.setActive === "function") alerts.setActive(false);
    if (climateSession) climateSession.stop();
    climateRunning = false;
    if (appliancesSession) appliancesSession.stop();
    appliancesRunning = false;
    if (powerSession) powerSession.stop();
    powerRunning = false;
    syncListen();
    if (listen) listen.stop();
    system.backend?.close();
    if (signalRunning && session.closeDiagnostics) session.closeDiagnostics();
    signalRunning = false;
    if (store && typeof store.stop === "function") store.stop();
    else if (store && typeof store.flush === "function") store.flush();
    if (options.backend && options.backend.stop) options.backend.stop();
  }

  function quit() {
    stop();
    onQuit();
  }

  // What app.js caught from a key or a click: said, and the remote goes on.
  function fault(error) {
    stopRepeat();
    toast("That did not work", String((error && error.message) || error), "bad");
  }

  // ---- what the session and the pairing backend say ----------------------

  function log(entry) {
    ui.log.push(Object.assign({ time: clock() }, entry));
    if (ui.log.length > LOG_KEEP) ui.log.splice(0, ui.log.length - LOG_KEEP);
  }

  function activity(event) {
    if (!["command", "state", "problem", "connection"].includes(event.kind) || !Number.isFinite(event.at)
        || !Number.isFinite(new Date(event.at).getTime())) return;
    const plain = (value) => typeof value === "string"
      ? value.replace(/[\u0000-\u001f\u007f-\u009f]/g, " ").replace(/\s+/g, " ").trim() : "";
    const title = plain(event.title), body = plain(event.body);
    if (!title && !body) return;
    log({ time: clock(event.at), title: [plain(event.room), plain(event.device)].filter(Boolean).join(" \u00b7 ") || "House",
      tag: event.kind, body: title + (title && body ? ": " : "") + body,
      tone: event.tone === "bad" || event.tone === "muted" ? event.tone : "" });
  }

  function toast(title, body, tone, tag) {
    ui.toast = { title: title, body: body || "", tone: tone || "", tag: tag || "" };
    cancel(timers.toast);
    timers.toast = later(() => {
      ui.toast = null;
      changed();
    }, TOAST_MS);
    changed();
  }

  function onSession(event) {
    if (event.type === "access" && event.unauthorized) {
      ui.log = []; ui.toast = null; ui.announce = "";
      ui.error = event.guest ? "The site's access settings changed. Reopen the remote." : "Your sign-in has ended. Run thermite access login again.";
      pairing.codes = {}; pairing.notes = {}; if (pairing.backend) pairing.backend.stop(); pairing.backend = null; pairing.loaded = false;
      if (cameras.backend) cameras.backend.stop();
      if (day.backend) day.backend.stop();
      if (alerts && typeof alerts.setActive === "function") alerts.setActive(false);
      if (climateSession) climateSession.setActive(false);
      climateRunning = false;
      if (appliancesSession) appliancesSession.setActive(false);
      appliancesRunning = false;
      if (powerSession) powerSession.setActive(false);
      powerRunning = false;
      music.typed = null;
      system.backend?.close(); system.expanded = false; system.link = null;
      access.cancel(); access.state.users = []; access.state.policy = null;
      access.state.kind = "account"; access.state.error = ui.error; ui.screen = "account"; ui.overlay = null; ui.pane = "account"; ui.focus = null;
      syncListen();
    }
    if (event.type === "activity") {
      activity(event);
      changed();
      return;
    }
    if (event.type === "toast") {
      toast(event.title, event.body, event.tone, event.tag);
      return;
    }
    if (event.type === "announce") {
      ui.announce = event.message;
    } else if (event.type === "inputs") {
      if (ui.screen === "remote") openSheet("inputs", event.title);
      return;
    }
    changed();
  }

  function onPairing(event) {
    const backend = pairing.backend;
    if (event.type === "list") {
      pairing.alert = null;
      pairing.loaded = true;
      if (!backend.device(pairing.selected)) {
        const first = View.pairDevices(context())[0];
        pairing.selected = first ? first.id : null;
      }
    } else if (event.type === "device") {
      const device = backend.device(event.device);
      const view = backend.view(event.device);
      if (device && view && view.note && view.note !== pairing.notes[event.device]) {
        speak(device, view.note, view.noteTone === "bad" ? "bad" : "");
      }
      pairing.notes[event.device] = view ? view.note : null;
      if (view && !view.form) delete pairing.codes[event.device];
    } else if (event.type === "status") {
      const device = backend.device(event.device);
      // A status that comes with a note (Paired, not accepted) is logged by the note.
      if (device && !backend.view(event.device).note) speak(device, Pairing.STATES[event.status] + ".", "");
    } else if (event.type === "error") {
      pairing.alert = event.message;
      pairing.loaded = true;
    }
    changed();
  }

  // What pair.js's page has its screen reader say, for the status line and the log.
  function speak(device, text, tone) {
    pairing.announce = device.label + ", " + device.room + ": " + text;
  }

  function openPairing() {
    if (options.access && !options.access.native && !options.access.accountsExist()) {
      pairing.alert = "Create the first administrator in Security (F3) to pair devices."; pairing.loaded = true; changed(); return;
    }
    if (options.access && !options.access.native && options.access.current() && !options.access.has("pairing.manage")) {
      pairing.alert = "Sign in as an administrator with thermite access login to pair devices."; pairing.loaded = true; changed(); return;
    }
    if (pairing.backend) {
      pairing.backend.refresh().catch(() => null);
      return;
    }
    const backend = options.createPairing();
    pairing.backend = backend;
    backend.subscribe(event => { if (pairing.backend === backend && ui.screen === "pairing") onPairing(event); });
    backend.start().catch(() => null);
  }

  function openCameras() {
    if (!cameras.backend) {
      cameras.backend = options.createCameras();
      cameras.backend.subscribe(() => {
        if (!cameras.backend.camera(cameras.selected)) cameras.selected = (cameras.backend.list()[0] || {}).id || null;
        if (ui.screen === "cameras") {
          if (!["camera:" + cameras.selected, "camera-open"].includes(ui.focus)) {
            ui.focus = cameras.selected ? "camera:" + cameras.selected : null;
          }
          changed();
        }
      });
    }
    cameras.backend.open().then(changed);
  }

  function stepCamera(delta) {
    const list = cameras.backend ? cameras.backend.list() : [];
    if (!list.length) return;
    const index = Math.max(0, list.findIndex((camera) => camera.id === cameras.selected));
    cameras.selected = list[(index + delta + list.length) % list.length].id;
    cameras.link = null;
    ui.focus = "camera:" + cameras.selected;
    ui.focusVisible = true;
    ui.revealFocus = true;
    changed();
  }

  function openCamera() {
    if (!cameras.selected || !options.openCamera) return;
    const selected = cameras.selected;
    options.openCamera(selected).then((result) => {
      if (ui.screen !== "cameras") return;
      if (cameras.selected === selected) cameras.link = result.url;
      toast("Camera web view", result.opened ? "Opened in your browser" : result.url);
    }).catch(() => toast("Camera web view", "Open Cameras from the web remote.", "bad"));
  }

  // What Listen says: toasts as the remote's, the rest a redraw.
  function onListen(event) {
    if (event.type === "toast") return toast(event.title, event.body, event.tone);
    if (event.type === "announce") ui.announce = event.message;
    changed();
  }

  // G, or the Group chip: the chosen speaker's group in a sheet, nothing
  // ticked yet. As the page's, a locked room in the group keeps it shut.
  function openGroup() {
    const view = listen.view();
    const grouping = view && view.canGroup && listen.music.grouping();
    if (!grouping) return;
    if (view.groupLocked) return toast(view.speaker.label, "Locked by " + view.groupLocked.rooms.join(", "), "muted");
    music.picked.clear();
    openSheet("music-group", "Group with " + grouping.leaderName);
  }

  // /, or the Library chip: the library in a sheet, on its search field for /.
  function openLibrary(search) {
    const view = listen.view();
    if (!view || !view.library) return;
    if (search) listen.music.setTab("search");
    openSheet("music-library", "Library", search ? { focus: "music-search" } : undefined);
  }

  // ← and → off the controls: the room's previous or next speaker.
  function stepSpeaker(delta) {
    const list = listen.speakers();
    if (list.length < 2) return;
    const index = list.findIndex((speaker) => speaker.current);
    listen.choose(list[(index + delta + list.length) % list.length].id);
    if (ui.pane === "speakers") ui.focus = "speaker:" + listen.selected();
    ui.revealFocus = true;
    changed();
  }

  // ---- the frame -------------------------------------------------------

  function render(width, height) {
    size = { width: width, height: height };
    if (access.state.form && ui.overlay?.kind !== "access-form") {
      const fk = access.state.form.kind;
      const formTitle = fk === "login" ? "Sign in"
        : fk === "setup" ? "Create first administrator"
        : fk === "policy" ? "Room schedule"
        : (access.state.form.id ? "Edit " : "Add ") + fk;
      ui.returnPane = ui.pane; ui.overlay = { kind: "access-form", title: formTitle }; ui.pane = "sheet:access-form"; ui.focus = null;
    } else if (!access.state.form && ui.overlay?.kind === "access-form") { ui.overlay = null; ui.pane = ui.screen; ui.focus = null; }
    // A lock menu closes once it has nothing left to offer.
    if (ui.overlay?.kind === "lock-menu" && !(ui.screen === "remote" && session.current()?.id === ui.overlay.room
        && session.lockMenu(ui.overlay.item).length)) {
      ui.overlay = null; ui.pane = ui.returnPane || "remote"; ui.focus = null;
    }
    const current = ui.ready && session.current();
    const nextContext = current ? current.id + ":" + session.state(current.id).value : null;
    if (nextContext !== signalContext) {
      ui.scroll.signal = ui.scroll["sheet:signal"] = 0;
      signalContext = nextContext;
    }
    const inline = ui.screen === "remote" && !listening() && View.signalInline(width, height, ui.logVisible !== false);
    if (ui.ready && inline && ui.overlay && ui.overlay.kind === "signal") {
      ui.overlay = null; ui.pane = "signal"; ui.focus = null; ui.focusVisible = true;
    } else if (ui.ready && ui.screen === "remote" && !listening() && !inline && !ui.overlay && ui.pane === "signal") {
      ui.overlay = { kind: "signal", title: "" }; ui.pane = "sheet:signal"; ui.returnPane = "remote";
    }
    syncDiagnostics();
    frameStale = false;
    let ctx = context();
    frame = View.render(ctx, width, height);
    if (ui.ready) {
      // Rooms remain visible and usable when a narrow terminal replaces the
      // inline list with its existing sheet.
      if (!ui.overlay && ui.pane === "rooms" && !frame.regions.some((region) => region.key === "rooms")) {
        ui.overlay = { kind: "rooms", title: "" };
        ui.pane = "sheet:rooms";
        ctx = context();
        frame = View.render(ctx, width, height);
      }
      const beforePane = ui.pane, beforeFocus = ui.focus, beforeVisible = ui.focusVisible, beforeReveal = ui.revealFocus;
      // The library's search field back under the typing that went on without it: the focus goes back to it.
      const field = typing() && ui.overlay?.kind === "music-library" && frame.focusables.find((hit) => hit.key === "music-search");
      if (field && ui.focus !== field.key) {
        Object.assign(ui, { pane: field.pane, focus: field.key, focusVisible: true, revealFocus: true });
      }
      const panes = visiblePanes();
      // A room walked to without the pane: its sources are the other mode's speakers, else the rooms.
      const twin = { sources: "speakers", speakers: "sources" }[ui.pane];
      if (!panes.includes(ui.pane)) enterPane(twin ? [twin, "rooms", "remote"].find((pane) => panes.includes(pane)) || panes[0]
        : panes.includes("remote") ? "remote" : panes[0]);
      else if (!ui.focus || !frame.focusables.some((hit) => hit.key === ui.focus && hit.pane === ui.pane)) enterPane(ui.pane);
      if (ui.pane !== beforePane || ui.focus !== beforeFocus || ui.focusVisible !== beforeVisible || ui.revealFocus !== beforeReveal) {
        ctx = context();
        frame = View.render(ctx, width, height);
      }
    }
    frame.animate = !ui.overlay && !ui.still && Number.isFinite(ctx.animate) && ctx.animate > 0 ? ctx.animate : null;
    ui.scroll = frame.scroll;
    ui.bubbles = frame.bubbles;
    if (ui.focus && !frame.focusables.some((hit) => hit.key === ui.focus)) {
      ui.focus = null;
    }
    return frame;
  }

  function ensureFrame() {
    if (!frame || frameStale) render(size.width, size.height);
  }

  function focusedHit() {
    if (frameStale) ensureFrame();
    if (!frame || !ui.focus) return null;
    return frame.focusables.find((hit) => hit.key === ui.focus) || null;
  }

  function visiblePanes() {
    const sheet = ui.overlay ? "sheet:" + ui.overlay.kind : null;
    return frame ? frame.regions.filter((region) => !sheet || region.key === sheet).map((region) => region.key) : [];
  }

  function enterPane(pane) {
    if (!pane) return;
    if (ui.pane && ui.focus) ui.paneFocus[ui.pane] = ui.focus;
    ui.pane = pane;
    const list = frame.focusables.filter((hit) => hit.pane === pane);
    const remembered = list.find((hit) => hit.key === ui.paneFocus[pane]);
    let hit = remembered;
    if (pane === "rooms" || pane === "sheet:rooms") hit = list.find((entry) => entry.room === session.current().id);
    else if (pane === "pair-list") hit = list.find((entry) => entry.device === pairing.selected);
    else if (pane === "cameras") hit = list.find(entry => entry.camera === cameras.selected) || hit;
    else if (pane === "home") hit = list.find(entry => entry.key === ui.focus) || hit || list[0];
    else if (pane === "sources") hit = list.find((entry) => entry.item && entry.item.id === ui.sourceCursor[session.current().id])
      || hit || list.find((entry) => entry.item && entry.item.id === session.state(session.current().id).value);
    else if (pane === "speakers") hit = list.find((entry) => entry.speaker === listen.selected()) || hit;
    else if (pane === "remote" && !hit) hit = list.find((entry) => ["key:ok", "listen-key:play_pause"].includes(entry.key))
      || list.find((entry) => ["key", "listen-key"].includes(entry.kind));
    else if (pane === "pair-card" && !hit) hit = list.find((entry) => entry.key === "code");
    // Listen's Info panel has the speaker's settings to choose; Watch's only says.
    const quiet = ["signal", "log", "sheet:help"].concat(listening() ? [] : ["info"]);
    if (quiet.includes(pane)) hit = null;
    ui.focus = hit ? hit.key : list.length && !quiet.includes(pane) ? list[0].key : null;
    ui.focusVisible = true;
    ui.revealFocus = true;
  }

  function movePane(delta) {
    ensureFrame();
    const list = visiblePanes();
    if (!list.length) return;
    const index = list.indexOf(ui.pane);
    enterPane(list[(index + delta + list.length) % list.length]);
    changed();
  }

  // The focus to the pane's next or previous control, which the panel then
  // scrolls into sight; round: from the last on to the first, and back.
  function moveControl(delta, round) {
    ensureFrame();
    const list = frame.focusables.filter((hit) => hit.pane === ui.pane);
    const index = list.findIndex((hit) => hit.key === ui.focus);
    const next = round && index >= 0 ? (index + delta + list.length) % list.length : Math.max(0, Math.min(list.length - 1, index + delta));
    if (list.length) ui.focus = list[next].key;
    ui.focusVisible = true;
    ui.revealFocus = true;
    changed();
  }

  // Rooms are a live selection: every arrow changes the rest of the remote.
  // Keep arrows within the room list rather than reaching All off or Pairing.
  function stepRoomFocus(delta, keepPane) {
    const rooms = session.listed();
    if (!rooms.length) return;
    const hit = focusedHit();
    const id = !keepPane && hit && hit.kind === "room" ? hit.room : session.current().id;
    const index = rooms.findIndex((room) => room.id === id);
    const next = rooms[(index + delta + rooms.length) % rooms.length];
    session.selectRoom(next.id, true);
    ui.sourceCursor[next.id] = session.state(next.id).value;
    ui.paneFocus.sources = "bubble:" + ui.sourceCursor[next.id];
    ui.paneFocus.rooms = "room:" + next.id;
    if (!keepPane || ui.pane === "rooms") ui.focus = "room:" + next.id;
    else if (ui.pane === "sources") ui.focus = "bubble:" + (ui.sourceCursor[next.id] || session.state(next.id).value);
    ui.focusVisible = true;
    ui.revealFocus = true;
    ui.revealRoom = true;
    changed();
  }

  function focusRemote() {
    const hadOverlay = Boolean(ui.overlay && ui.overlay.kind === "rooms");
    if (hadOverlay) {
      ui.overlay = null;
      ui.pane = "remote";
      ui.focus = null;
      ui.focusVisible = true;
      ui.revealFocus = true;
      frameStale = true;
    } else {
      ensureFrame();
      enterPane("remote");
    }
    changed();
  }

  function stepSourceFocus(delta) {
    const list = session.bubbles(session.controls());
    if (!list.length) return;
    const room = session.current().id;
    const focused = ui.pane === "sources" ? focusedHit() : null;
    const id = focused && focused.item ? focused.item.id : ui.sourceCursor[room] || session.state(room).value;
    const index = list.findIndex((candidate) => candidate.id === id);
    const start = index < 0 ? delta > 0 ? -1 : 0 : index;
    const next = list[(start + delta + list.length) % list.length];
    ui.sourceCursor[room] = next.id;
    ui.paneFocus.sources = "bubble:" + next.id;
    if (ui.pane === "sources") ui.focus = "bubble:" + next.id;
    ui.focusVisible = true;
    ui.revealFocus = true;
    changed();
  }

  function applySourceCursor() {
    const blocked = session.controlBlock();
    if (blocked) return toast("Read-only", blocked);
    const room = session.current().id;
    const list = session.bubbles(session.controls());
    const id = ui.sourceCursor[room] || session.state(room).value;
    const item = list.find((entry) => entry.id === id);
    if (!item) return;
    ui.sourceCursor[room] = item.id;
    ui.paneFocus.sources = "bubble:" + item.id;
    session.tapBubble(item);
    changed();
  }

  function flash(key) {
    ui.pressed[key] = true;
    cancel(timers.flash[key]);
    timers.flash[key] = later(() => {
      delete ui.pressed[key];
      delete timers.flash[key];
      changed();
    }, FLASH_MS);
    changed();
  }

  // ---- sheets and screens ----------------------------------------------

  function openSheet(kind, title, extra) {
    stopRepeat();
    music.typed = null;
    if (kind === "cameras") return setScreen("cameras");
    if (kind === "topology") return setScreen("topology");
    if (kind === "day" && access.guestOnly) {
      return toast("Rooms through the day", "Available on the HTTPS gateway" + (access.secureSite() ? " (" + access.secureSite() + ")" : "") + ".");
    }
    if (kind === "signal" && ui.screen === "remote" && View.signalInline(size.width, size.height, ui.logVisible !== false)) {
      ui.overlay = null;
      ui.pane = "signal";
      ui.focus = null;
      ui.focusVisible = true;
      ui.revealFocus = true;
      frameStale = true;
      changed(); return;
    }
    if (ui.overlay && ui.overlay.kind === "day" && kind !== "day" && day.backend) day.backend.close();
    // A sheet over a sheet (a setting's choices over Info, an item's over
    // the library) gives that one back, its focus with it, once closed.
    const parent = ui.overlay && CHILD_SHEETS.includes(kind) ? { overlay: ui.overlay, focus: ui.focus, returnPane: ui.returnPane } : null;
    // Closed, the sheet gives the focus back to the control that opened it.
    if (ui.focus && !parent) ui.paneFocus[ui.pane] = ui.focus;
    if (!parent) ui.returnPane = ui.pane;
    ui.overlay = Object.assign({ kind: kind, title: title || "", parent: parent }, extra);
    ui.pane = "sheet:" + kind;
    ui.scroll["sheet:" + kind] = 0;
    ui.focusVisible = kind !== "help";
    ui.focus = extra && extra.focus ? extra.focus : null;
    if (kind === "rooms" && session.current()) ui.focus = "room:" + session.current().id;
    if (kind === "inputs") {
      const options = session.inputOptions();
      const used = options.find((entry) => entry.inUse) || options[0];
      ui.focus = used ? "input:" + used.value : null;
    }
    if (kind === "audio-choice") ui.focus = "audio-option:" + extra.item + ":" + extra.value;
    if (kind === "audio-inputs") {
      const input = listen.view() && listen.view().input;
      ui.focus = input ? "audio-input:" + input.value : null;
    }
    frameStale = true;
    changed();
    if (kind === "day") openDay();
  }

  function openDay() {
    if (!options.createDay) return;
    if (!day.backend) day.backend = options.createDay(() => {
      // The first answer gives the sheet its rooms: the focus starts on the first.
      if (ui.overlay?.kind === "day" && !String(ui.focus || "").startsWith("day:")) {
        render(size.width, size.height);
        const first = frame.focusables.find((hit) => hit.kind === "day-room");
        if (first) ui.focus = first.key;
      }
      changed();
    });
    day.backend.open();
  }

  function openTopology() {
    if (options.createTopology) {
      if (!topology.backend) topology.backend = options.createTopology();
      if (!topology.room) topology.room = session.current() && session.current().id;
      topology.source = null;
      topology.link = null;
      topology.backend.open().then(() => {
        if (stopped || ui.screen !== "topology") return;
        stepTopology(null, 0); changed();
      });
    }
  }

  function stepTopology(axis, delta) {
    const manifest = topology.backend && topology.backend.state().manifest;
    if (!manifest || !manifest.rooms.length) return;
    const rooms = manifest.rooms;
    let index = rooms.findIndex((room) => room.id === topology.room);
    if (index < 0) index = 0;
    if (axis === "room") { index = (index + delta + rooms.length) % rooms.length; topology.source = null; }
    topology.room = rooms[index].id;
    topology.link = null;
    const sources = Topology.orderedRows(Topology.routeRows(manifest, topology.room, session.state(topology.room) || {}, session.connected()),
      topology.sortField, topology.sortDescending).map(row => row.id);
    if (!sources.includes(topology.source)) {
      const reading = session.state(topology.room);
      topology.source = reading && sources.includes(reading.value) ? reading.value : sources[0] || null;
    }
    if (axis === "source" && sources.length) topology.source = sources[(sources.indexOf(topology.source) + delta + sources.length) % sources.length];
    ui.scroll.topology = 0;
    changed();
  }

  function closeSheet() {
    const parent = ui.overlay && ui.overlay.parent;
    if (parent) {
      stopRepeat();
      music.typed = null;
      Object.assign(ui, { overlay: parent.overlay, pane: "sheet:" + parent.overlay.kind, focus: parent.focus, returnPane: parent.returnPane, focusVisible: true });
      frameStale = true;
      changed();
      return;
    }
    if (ui.overlay && ui.overlay.kind === "day" && day.backend) day.backend.close();
    ui.overlay = null;
    ui.focus = null;
    ui.pane = ui.returnPane || (ui.screen === "pairing" ? "pair-list" : "remote");
    ui.focusVisible = true;
    frameStale = true;
    changed();
  }

  function setScreen(name) {
    access.cancel();
    if (stopped) return;
    const page = Navigation.pages.find(page => page.screen === name);
    if (access.guestOnly && page && !Navigation.allowed(page, access)) {
      return toast(page.label, "Not available on the plain-HTTP Guest port" + (access.secureSite() ? " (use " + access.secureSite() + ")" : "") + ".");
    }
    if (page?.system && !Navigation.allowed(page, access)) return toast("System", "Only administrators can view System.");
    if (ui.screen === name && !ui.overlay) return;
    stopRepeat();
    music.typed = null;
    if (dragging) { dragging = null; session.setDragging(false); }
    listenDragging = null;
    if (ui.screen === "pairing" && name !== "pairing" && pairing.backend) {
      pairing.backend.stop();
      pairing.backend = null;
      pairing.loaded = false;
      pairing.codes = {};
      pairing.notes = {};
      pairing.alert = null;
    }
    if (ui.screen === "cameras" && cameras.backend) cameras.backend.close();
    if (ui.screen === "topology" && topology.backend) topology.backend.close();
    if (ui.screen === "system") { system.backend?.close(); system.expanded = false; system.link = null; }
    if (ui.overlay && ui.overlay.kind === "day" && day.backend) day.backend.close();
    ui.screen = name;
    ui.overlay = null;
    ui.focus = null;
    ui.pane = name === "pairing" ? "pair-list" : name === "remote" ? "rooms" : name;
    if (name === "home") ui.focus = "home:remote";
    ui.focusVisible = true;
    syncDiagnostics();
    syncLocks();
    syncListen();
    syncAlerts();
    syncClimate();
    syncAppliances();
    syncPower();
    if (name === "pairing") openPairing();
    if (name === "cameras") openCameras();
    if (name === "topology") openTopology();
    if (name === "system") system.backend?.open().then(changed);
    if (["security", "settings", "users", "account"].includes(name)) access.open(name, session.current()?.id);
    frameStale = true;
    changed();
  }

  function toggleTheme() {
    ui.theme = ui.theme === "dark" ? "light" : "dark";
    store.set("remote.theme", ui.theme);
    changed();
  }

  function toggleStill() {
    ui.still = !ui.still;
    if (ui.still) ui.blink = false;
    store.set("remote.still", ui.still);
    changed();
  }

  // The signal view's groups: one opened or closed (a click on its heading),
  // or with no group named all of them open, then all but the two current ones closed.
  function toggleSignalGroups(group) {
    const open = ui.signalGroups;
    const next = group ? (open.includes(group) ? open.filter((id) => id !== group) : open.concat(group))
      : View.SIGNAL_GROUPS.every((id) => open.includes(id)) ? View.SIGNAL_OPEN : View.SIGNAL_GROUPS;
    ui.signalGroups = View.SIGNAL_GROUPS.filter((id) => next.includes(id));
    store.set("remote.signal", ui.signalGroups.join(","));
    ui.revealFocus = false;
    changed();
  }

  function toggleLog() {
    ui.logVisible = !ui.logVisible;
    store.set("remote.logVisible", ui.logVisible);
    changed();
  }

  // ---- the controls ----------------------------------------------------

  function activate(hit) {
    if ((ui.screen === "climate" || ui.overlay?.kind?.startsWith("climate-")) && hit.kind && hit.kind.startsWith("climate-")) {
      const res = ClimateScreen.handleHit(hit, context());
      if (res && res.handled) {
        if (res.openSheet) { ui.overlay = null; openSheet(res.openSheet, res.title); }
        else if (res.closeSheet) closeSheet();
        else if (res.changed) changed();
      }
      return;
    }
    if ((ui.screen === "appliances" || ui.overlay?.kind?.startsWith("appliances-")) && hit.kind && hit.kind.startsWith("appliances-")) {
      const res = AppliancesScreen.handleHit(hit, context());
      if (res && res.handled) {
        if (res.openSheet) { ui.overlay = null; openSheet(res.openSheet, res.title); }
        else if (res.closeSheet) closeSheet();
        else if (res.changed) changed();
      }
      return;
    }
    if (ui.screen === "power" && hit.kind && hit.kind.startsWith("power-")) {
      const res = PowerScreen.handleHit(hit, context());
      if (res && res.handled) {
        if (res.changed) changed();
      }
      return;
    }
    // A page switch can outrun a terminal redraw. Old control hit boxes must
    // not operate a device once its page has been left.
    if (["bubble", "key", "volume-mode", "control", "input", "all-off", "room-lock", "lock-menu", "simulate-matrix", "simulate-external", "scroll-bubbles"].includes(hit.kind)
        && ui.screen !== "remote") return;
    // Watch or Listen is Home's switch too; it commands no device.
    if (hit.kind === "mode" && !["remote", "home"].includes(ui.screen)) return;
    if (hit.kind.startsWith("pair-") || ["send-code", "new-code", "code"].includes(hit.kind)) {
      if (ui.screen !== "pairing") return;
    }
    // Nor may a mode's controls once the room shows the other.
    if (["bubble", "key", "control", "input", "lock-menu", "scroll-bubbles"].includes(hit.kind) && listening()) return;
    if (/^(listen|audio|music)-/.test(hit.kind)) return listening() ? activateListen(hit) : undefined;
    const blocked = session.controlBlock();
    if (blocked && ["key", "control", "input", "bubble"].includes(hit.kind)) return toast("Read-only", blocked);
    if (hit.kind === "access-action" || hit.kind === "access-field") {
      if (hit.action === "settings" || hit.action === "users") setScreen(hit.action);
      else { access.activate(hit); changed(); }
      return;
    }
    switch (hit.kind) {
      case "room-lock":
        toggleRoomLock(hit.room);
        break;
      case "lock-menu":
        closeSheet();
        if (!hit.entry.disabled) hit.entry.run();
        break;
      case "pair-sort":
        if (!pairing.backend || pairing.backend.view(pairing.selected)?.confirm || !View.PAIR_FIELDS.includes(hit.field)) return;
        pairing.sortDescending = pairing.sortField === hit.field ? !pairing.sortDescending : false;
        pairing.sortField = hit.field;
        ui.scroll["pair-list"] = 0;
        break;
      case "topology-sort":
        if (ui.screen !== "topology") return;
        Topology.sortBy(topology, hit.field);
        ui.scroll.topology = 0;
        break;
      case "topology-preview": {
        if (ui.screen !== "topology") return;
        const manifest = topology.backend && topology.backend.state().manifest;
        if (!manifest || !Object.prototype.hasOwnProperty.call(manifest.routes[topology.room] || {}, hit.source)) return;
        topology.source = hit.source;
        topology.link = null;
        break;
      }
      case "home-room":
        session.selectRoom(hit.room, true);
        setScreen("remote");
        break;
      case "room":
        session.selectRoom(hit.room, true);
        if (ui.overlay && ui.overlay.kind === "rooms") closeSheet();
        break;
      case "all-off":
        if (session.allOff() && ui.overlay) closeSheet();
        break;
      case "screen":
        setScreen(hit.screen);
        break;
      case "mode":
        // Watch's volume caption names the room's speaker: Listen on it.
        if (hit.device) session.listenTo(hit.device);
        else session.setMode(hit.mode);
        break;
      case "system-action":
        if (!system.backend?.canView()) break;
        if (hit.action === "advanced") system.expanded = !system.expanded;
        else if (hit.action === "refresh") system.backend.open().then(changed);
        else if (hit.action === "open" && system.expanded) {
          const tool = system.backend.state.manifest?.tools.find(tool => tool.id === hit.tool);
          if (tool && !tool.localOnly && options.openSystem) options.openSystem(tool.url).then(result => {
            if (ui.screen !== "system") return;
            system.link = result.url; toast(tool.label, result.opened ? "Opened in your browser" : result.url); changed();
          }).catch(() => toast("System", "The browser could not be opened.", "bad"));
        }
        break;
      case "open":
        openSheet(hit.sheet);
        break;
      case "day-room":
        if (ui.overlay?.kind === "day") ui.focus = hit.key;
        break;
      case "theme":
        toggleTheme();
        break;
      case "camera":
        cameras.selected = hit.camera;
        cameras.link = null;
        ui.focus = "camera:" + hit.camera;
        break;
      case "camera-open":
        openCamera();
        break;
      case "bubble":
        session.tapBubble(hit.item);
        break;
      case "scroll-bubbles":
        ui.revealFocus = false;
        ui.bubbles.offset = (ui.bubbles.offset || 0) + hit.step * (ui.bubbles.step || 16);
        break;
      case "key":
        session.press(hit.button);
        flash(hit.key);
        break;
      case "volume-mode":
        session.toggleVolumeMode();
        break;
      case "signal-group":
        if (View.SIGNAL_GROUPS.includes(hit.group)) toggleSignalGroups(hit.group);
        break;
      case "control":
        session.operate(hit.control, hit.action);
        break;
      case "input":
        session.chooseInput(hit.value);
        closeSheet();
        break;
      case "simulate-matrix":
        session.toggleMatrix();
        break;
      case "simulate-external":
        session.simulateExternal();
        break;
      case "dismiss":
        closeSheet();
        break;
      case "pair-device":
        pairing.selected = hit.device;
        ui.scroll["pair-card"] = 0;
        break;
      case "pair-step":
        stepDevice(hit.step);
        break;
      case "pair-request":
        requestCode(hit.device);
        break;
      case "code":
        ui.focus = "code";
        break;
      case "send-code":
        sendCode(hit.device);
        break;
      case "new-code":
        pairing.codes[hit.device] = "";
        requestCode(hit.device);
        break;
      case "pair-confirm":
        if (!pairing.backend.view(hit.device).busy) pairing.backend.confirmAgain(hit.device).catch(() => null);
        if (ui.focus === "pair-confirm") ui.focus = null;
        break;
      case "pair-keep":
        pairing.backend.keepPairing(hit.device);
        if (ui.focus === "pair-keep") ui.focus = null;
        break;
      case "pair-cancel":
        pairing.codes[hit.device] = "";
        if (!pairing.backend.view(hit.device).busy) pairing.backend.cancelAgain(hit.device).catch(() => null);
        if (ui.focus === "pair-cancel") ui.focus = null;
        break;
      default:
        return;
    }
    changed();
  }

  // A control of Listen, its library, its sheets or its speaker's Info; the
  // sessions refuse, with a toast, what a locked room holds.
  function activateListen(hit) {
    const audio = listen.audio, player = listen.music;
    if (hit.kind.startsWith("music-") && !player) return;
    switch (hit.kind) {
      case "listen-speaker":
        listen.choose(hit.speaker);
        break;
      case "listen-key":
        return listenPress([hit.button], hit.key);
      case "listen-group":
        return openGroup();
      case "listen-library":
        return openLibrary(false);
      case "listen-inputs":
        return openSheet("audio-inputs", "Input");
      case "listen-group-volume-step":
        player.stepGroupVolume(hit.step);
        break;
      case "audio-power":
        audio.togglePower();
        break;
      case "audio-input":
        audio.chooseInput(hit.value);
        if (ui.overlay && ui.overlay.kind === "audio-inputs") closeSheet();
        break;
      case "audio-switch":
        audio.toggle(hit.item);
        break;
      case "audio-choose":
        return openSheet("audio-choice", hit.title, { item: hit.item, value: hit.value });
      case "audio-option":
        audio.set(hit.item, hit.value);
        if (ui.overlay && ui.overlay.kind === "audio-choice") closeSheet();
        break;
      case "audio-step":
        audio.step(hit.item, hit.step);
        break;
      case "music-tidal-start":
        player.tidalStart();
        break;
      case "music-tidal-cancel":
        player.tidalCancel();
        break;
      case "music-tab":
        player.setTab(hit.value);
        break;
      case "music-search":
        player.searchNow();
        break;
      case "music-kind":
      case "music-all":
        player.setKind(hit.value);
        break;
      case "music-source":
        player.setSource(hit.value);
        break;
      case "music-back":
        pageBack();
        break;
      case "music-more":
        player.more();
        break;
      case "music-item":
        // A folder, album, artist or playlist opens; a track offers how to play it.
        if (hit.item.opens) openPage(() => player.open(hit.item), hit.key);
        else return openSheet("music-item", hit.item.name, { item: hit.item, from: hit.key });
        break;
      case "music-section":
        openPage(() => player.openSection(hit.value), hit.key);
        break;
      case "music-artist":
        openPage(() => player.open(hit.item), hit.key);
        break;
      case "music-head":
        if (hit.disabled) return;
        if (hit.action === "more") return openSheet("music-item", hit.item.name, { item: hit.item, from: hit.key });
        player.act(hit.item, hit.action);
        break;
      case "music-action": {
        const item = ui.overlay && ui.overlay.item, from = ui.overlay && ui.overlay.from;
        if (hit.disabled || !item) return;
        closeSheet();
        if (hit.action === "open" || hit.action.startsWith("go:")) openPage(() => player.act(item, hit.action), from);
        else player.act(item, hit.action);
        break;
      }
      case "music-pick":
        if (hit.disabled) return;
        if (music.picked.has(hit.speaker)) music.picked.delete(hit.speaker);
        else music.picked.add(hit.speaker);
        break;
      case "music-join": {
        const ids = Array.from(music.picked);
        if (!ids.length) return;
        music.picked.clear();
        player.join(ids);
        break;
      }
      case "music-leave":
        player.leave(hit.speaker);
        break;
      case "music-end": {
        const grouping = player.grouping();
        if (grouping) player.leave(grouping.leader);
        break;
      }
      default:
        return;
    }
    changed();
  }

  // Listen's keys (RemoteSession.KEYS' buttons) to its speaker, flashed
  // unless refused: by its room's lock, or what moves the group by a lock
  // in the group.
  function listenPress(candidates, flashed) {
    const view = listen.view();
    const button = session.pressKey(candidates);
    if (!button || !view || view.locked || view.groupLocked && GROUP_KEYS.includes(button)) return changed();
    flash(flashed || "listen-key:" + button);
  }

  // K, or the button, from any Remotes pane: the D-pad keeps Enter and the arrows.
  function toggleRoomLock(room) {
    const lock = session.roomLock(), current = session.current();
    // Only a routed room has a lock: its speakers' locks are their rooms'.
    if (current && current.listenOnly) return toast("Room lock", current.label + " has no room lock.", "muted");
    if (!lock.canManage) return toast("Room lock", manageRefusal(lock));
    if (lock.disabled) return toast("Room lock", lock.reason || "Wait for the current change to finish");
    session.toggleRoomLock(room);
  }

  // Why K and o cannot manage this room's lock: an administrator waits for it to be known.
  function manageRefusal(lock) {
    return lock.reason || (lock.enabled ? "Sign in as an administrator to lock rooms" : "Create the first administrator in Security to lock rooms");
  }

  // A bubble's lock menu as a small sheet; false when it offers nothing.
  function openLockMenu(item) {
    if (!item || !session.lockMenu(item).length) return false;
    const room = session.current().id;
    ui.sourceCursor[room] = item.id;
    ui.paneFocus.sources = "bubble:" + item.id;
    openSheet("lock-menu", "Room lock: " + item.label, { item: item, room: room });
    return true;
  }

  // o: the focused bubble's menu, else the source cursor's, else what the room shows.
  function lockMenuKey() {
    const lock = session.roomLock();
    if (!lock.canManage) return toast("Room lock", manageRefusal(lock));
    const room = session.current().id, hit = ui.focusVisible ? focusedHit() : null;
    const id = hit && hit.kind === "bubble" ? hit.item.id
      : ui.pane === "remote" ? options.Remote.showing(session.state(room)) : ui.sourceCursor[room] || session.state(room).value;
    const item = session.bubbles(session.controls()).find((entry) => entry.id === id);
    if (openLockMenu(item)) return;
    toast("Room lock", lock.locked ? "A schedule holds this room: only what it shows can stay locked" : "Choose Off or a source to lock the room on");
  }

  function pressKey(candidates) {
    const blocked = session.controlBlock();
    if (blocked) return toast("Read-only", blocked);
    const button = session.pressKey(candidates);
    flash("key:" + button);
  }

  // A key held: press() now, and again while it is held in the mode it began in.
  function startRepeat(press) {
    stopRepeat();
    const started = now(), mode = listening();
    press();
    timers.repeat = later(function tick() {
      if (stopped || ui.screen !== "remote" || ui.overlay || listening() !== mode || now() - started > REPEAT_LIMIT_MS) {
        stopRepeat();
        return;
      }
      press();
      timers.repeat = later(tick, Session.REPEAT_EVERY);
    }, Session.REPEAT_DELAY);
  }

  function stopRepeat() {
    if (timers.repeat) cancel(timers.repeat);
    timers.repeat = null;
  }

  function slideBy(name) {
    if (session.controlBlock()) return;
    const view = session.audioView();
    if (view.disabled) return;
    const step = RANGE[name];
    // The device's own scale: a key moves one of its steps, a page a tenth of its range.
    const scale = { min: view.min, max: view.max, step: view.step };
    let value = view.value;
    if (step === "min") value = view.min;
    else if (step === "max") value = view.max;
    else if (step === "page") value += (view.max - view.min) / 10;
    else if (step === "-page") value -= (view.max - view.min) / 10;
    else value += step * view.step;
    session.slide(options.Remote.volumeValue(scale, value), true);
  }

  // Where on a group volume (0–100) or a track's position (seconds) x falls.
  function musicValue(entry, x) {
    const fraction = Math.max(0, Math.min(1, (x - entry.x) / Math.max(1, entry.w - 1)));
    return Math.round(entry.hit.min + fraction * (entry.hit.max - entry.hit.min));
  }

  // A Listen volume dragged to x; final: the mouse let go there.
  function listenSlide(entry, x, final) {
    if (entry.hit.kind === "listen-volume") listen.setVolume(sliderValue(entry, x));
    else listen.music.setGroupVolume(musicValue(entry, x), final);
  }

  // ← and → on a focused Listen slider: a step of the volume, or 10 s.
  function stepLevel(kind, step) {
    if (kind === "listen-volume") listen.stepVolume(step);
    else if (kind === "listen-group-volume") listen.music.stepGroupVolume(step);
    else listen.seekBy(step);
  }

  function sliderValue(entry, x) {
    const fraction = Math.max(0, Math.min(1, (x - entry.x) / Math.max(1, entry.w - 1)));
    const scale = { min: entry.hit.min, max: entry.hit.max, step: entry.hit.step };
    return options.Remote.volumeValue(scale, scale.min + fraction * (scale.max - scale.min));
  }

  // ---- the Pairing screen ----------------------------------------------

  function selectedDevice() {
    return pairing.backend && pairing.selected ? pairing.backend.device(pairing.selected) : null;
  }

  function stepDevice(step, keyboard) {
    const devices = View.pairDevices(context());
    if (!devices.length) return;
    const index = devices.findIndex((device) => device.id === pairing.selected);
    pairing.selected = devices[(Math.max(0, index) + step + devices.length) % devices.length].id;
    ui.scroll["pair-card"] = 0;
    if (keyboard) {
      ui.focus = "pair-device:" + pairing.selected;
      ui.focusVisible = true;
    }
    changed();
  }

  function requestCode(id) {
    const view = pairing.backend.view(id);
    if (!view || view.busy) return;
    // Pair again may first ask its question (view.confirm), answered by its own two buttons.
    (view.action === "again" ? pairing.backend.again(id) : pairing.backend.request(id)).catch(() => null);
  }

  function sendCode(id) {
    const device = pairing.backend.device(id);
    const code = pairing.codes[id] || "";
    if (!device || !Pairing.codeOk(device, code) || pairing.backend.view(id).busy) return;
    pairing.codes[id] = "";
    if (ui.focus === "code" || ui.focus === "send-code") ui.focus = null;
    pairing.backend.sendCode(id, code).catch(() => null);
  }

  function pairingKey(ch, key) {
    const name = key.name;
    const device = selectedDevice();
    const view = device ? pairing.backend.view(device.id) : null;
    if ((ch === "s" || ch === "S") && !key.ctrl && !key.meta && ui.pane === "pair-list" && ui.focus !== "code" && !(view && view.confirm)) {
      if (ch === "S" || key.shift) pairing.sortDescending = !pairing.sortDescending;
      else pairing.sortField = View.PAIR_FIELDS[(View.PAIR_FIELDS.indexOf(pairing.sortField) + 1) % View.PAIR_FIELDS.length];
      ui.scroll["pair-list"] = 0;
      changed();
      return;
    }
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (name === "escape") {
      if (view && view.confirm) {
        pairing.backend.keepPairing(device.id);
        changed();
      } else {
        setScreen("remote");
      }
      return;
    }
    const hit = ui.focusVisible ? focusedHit() : null;
    if (name === "up" || name === "down") {
      const step = name === "up" ? -1 : 1;
      if (ui.pane === "log") return scroll("log", -step);
      if (ui.pane === "pair-card" && hit) return moveControl(step);
      stepDevice(step, true);
      return;
    }
    if (["left", "right"].includes(name)) return;
    if (ui.pane === "log") return;
    if (name === "space" && hit && hit.kind !== "code") {
      activate(hit);
      return;
    }
    if (name === "enter") {
      if (ui.pane === "pair-card" && hit && hit.kind !== "code") activate(hit);
      else if (view && view.form) sendCode(device.id);
      else if (view && view.action) requestCode(device.id);
      // A question (view.confirm) is answered only by its buttons, never by Enter alone.
      changed();
      return;
    }
    if (view && view.form) {
      const code = pairing.codes[device.id] || "";
      if (name === "backspace") {
        pairing.codes[device.id] = code.slice(0, -1);
        changed();
        return;
      }
      if (ch && CHARS[device.chars] && CHARS[device.chars].test(ch)) {
        if (code.length < device.length) pairing.codes[device.id] = code + (device.chars === "hex" ? ch.toUpperCase() : ch);
        changed();
        return;
      }
    }
    if (ch === "t" || ch === "T") toggleTheme();
    else if (ch === "a" || ch === "A") toggleStill();
  }

  // ---- keys --------------------------------------------------------------

  function sheetKey(ch, key) {
    const name = key.name;
    if (ui.overlay.kind === "access-form") {
      if (name === "escape") { access.cancel(); return closeSheet(); }
      if (["up", "down"].includes(name)) return moveControl(name === "up" ? -1 : 1);
      if (name === "enter" || name === "space") { const hit = focusedHit(); if (hit) activate(hit); return; }
      if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
      return;
    }
    if (["music-library", "music-group"].includes(ui.overlay.kind) || ui.overlay.kind === "info" && listening()) return listenSheetKey(ch, key);
    if (ui.overlay.kind.startsWith("climate-")) {
      if (name === "escape") {
        ClimateScreen.handleKey({ name: "escape" }, context());
        return closeSheet();
      }
      if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
      const keyInput = ClimateScreen.isTextSheet && ClimateScreen.isTextSheet(ui.overlay.kind)
        ? { name, ch }
        : (ch && ch.length === 1 && !["\r", "\n", "\x1b"].includes(ch) ? ch : name);
      const res = ClimateScreen.handleKey(keyInput, context());
      if (res && res.handled) {
        if (res.openSheet) { ui.overlay = null; openSheet(res.openSheet, res.title); }
        else if (res.closeSheet) closeSheet();
        else if (res.changed) changed();
        return;
      }
      if (name === "up" || name === "down") scroll("sheet:" + ui.overlay.kind, name === "up" ? -1 : 1);
      return;
    }
    if (ui.overlay.kind.startsWith("appliances-")) {
      if (name === "escape") {
        AppliancesScreen.handleKey({ name: "escape" }, context());
        return closeSheet();
      }
      if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
      const keyInput = AppliancesScreen.isTextSheet && AppliancesScreen.isTextSheet(ui.overlay.kind)
        ? { name, ch }
        : (ch && ch.length === 1 && !["\r", "\n", "\x1b"].includes(ch) ? ch : name);
      const res = AppliancesScreen.handleKey(keyInput, context());
      if (res && res.handled) {
        if (res.openSheet) { ui.overlay = null; openSheet(res.openSheet, res.title); }
        else if (res.closeSheet) closeSheet();
        else if (res.changed) changed();
        return;
      }
      if (name === "up" || name === "down") scroll("sheet:" + ui.overlay.kind, name === "up" ? -1 : 1);
      return;
    }
    if (name === "escape") {
      closeSheet();
      return;
    }
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (ui.overlay.kind === "signal" && (ch === "d" || ch === "D")) return toggleSignalGroups();
    // Watch's Info as these: the arrows choose its buttons and switches, PgUp and PgDn scroll it.
    if (["remotes-menu", "lock-menu", "audio-choice", "audio-inputs", "music-item", "info"].includes(ui.overlay.kind) && ["up", "down", "left", "right"].includes(name)) return moveControl(name === "up" || name === "left" ? -1 : 1);
    if (ui.overlay.kind === "day" && (name === "up" || name === "down")) return moveControl(name === "up" ? -1 : 1);
    if (name === "up" || name === "down" || (ui.overlay.kind === "inputs" && ["left", "right"].includes(name))) {
      if (ui.overlay.kind === "rooms") stepRoomFocus(name === "up" ? -1 : 1);
      else if (ui.overlay.kind === "inputs") moveControl(name === "up" || name === "left" ? -1 : 1);
      else scroll("sheet:" + ui.overlay.kind, name === "up" ? -1 : 1);
      return;
    }
    if (name === "enter" || name === "space") {
      const hit = focusedHit();
      if (name === "enter" && hit && hit.kind === "room") {
        session.selectRoom(hit.room, true);
        focusRemote();
        return;
      }
      if (hit) activate(hit);
    }
  }

  // A page opened on the library's tab shown: the focus to its Back, and
  // what opened it kept for Back.
  function openPage(open, from) {
    const library = listen.music.library();
    if (library) {
      const depth = library.page ? library.page.depth : 0;
      const opener = (music.openedFrom[library.tab] || []).slice(0, depth);
      opener[depth] = from || null;
      music.openedFrom[library.tab] = opener;
    }
    open();
    Object.assign(ui, { focus: "music-back", revealFocus: true });
  }

  // Back a page, and the focus to what opened the one left (else its Back,
  // or the tab when it has none: Browse's own list).
  function pageBack() {
    const library = listen.music.library();
    const depth = library && library.page ? library.page.depth : 0;
    if (!depth || !listen.music.back()) return;
    const opener = music.openedFrom[library.tab] || [];
    music.openedFrom[library.tab] = opener.slice(0, depth - 1);
    const shown = listen.music.library().page;
    Object.assign(ui, { focus: opener[depth - 1] || (shown && shown.back ? "music-back" : "music-tab:" + library.tab), revealFocus: true });
  }

  // The library, the group sheet and Listen's Info, as Listen's controls:
  // the arrows choose a control (← and → step a level or a volume), Enter or
  // Space presses it, Backspace goes back a page and / goes to the
  // search. Esc clears a search typed, else closes the sheet.
  function listenSheetKey(ch, event) {
    const name = event.name;
    const hit = ui.focusVisible ? focusedHit() : null;
    const player = listen.music;
    if (name === "escape") {
      const search = player && hit && hit.kind === "music-search" && player.library()?.search;
      if (search && search.query) return player.setQuery("");
      return closeSheet();
    }
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    const level = hit && ["audio-level", "listen-group-volume"].includes(hit.kind);
    if ((name === "left" || name === "right") && level) {
      const step = name === "left" ? -1 : 1;
      if (hit.kind === "audio-level") listen.audio.step(hit.item, step);
      else player.stepGroupVolume(step);
      return;
    }
    if (["up", "down", "left", "right"].includes(name)) return moveControl(name === "up" || name === "left" ? -1 : 1);
    if (hit && (name === "enter" || name === "space" && !level)) return activate(hit);
    if (ui.overlay.kind !== "music-library" || !player) return;
    if (ch === "/") {
      player.setTab("search");
      render(size.width, size.height);
      if (frame.focusables.some((entry) => entry.key === "music-search")) Object.assign(ui, { focus: "music-search", focusVisible: true, revealFocus: true });
      return changed();
    }
    if (name === "backspace") return pageBack();
  }

  function remoteKey(ch, key) {
    const name = key.name;
    if (!ui.ready || !session.current()) return;
    if (listening()) return listenKey(ch, key);
    const hit = ui.focusVisible ? focusedHit() : null;
    if (ui.pane === "remote" && hit && hit.kind === "slider" && RANGE[name] !== undefined) {
      slideBy(name);
      return;
    }
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (["up", "down", "left", "right"].includes(name)) {
      if (ui.pane !== "remote") {
        if (name === "up" || name === "down") stepRoomFocus(name === "up" ? -1 : 1, true);
        else stepSourceFocus(name === "left" ? -1 : 1);
        return;
      }
    }
    if (ch && /^[0-9]$/.test(ch)) {
      const blocked = session.controlBlock();
      if (blocked) return toast("Read-only", blocked);
      const choice = session.chooseDigit(ch);
      if (choice) flash("bubble:" + choice);
      return;
    }
    if (ch === "[" || ch === "]") {
      session.stepRoom(ch === "]" ? 1 : -1);
      return;
    }
    if (ch === "y" || ch === "Y") {
      session.toggleMode();
      return;
    }
    if (name === "enter") {
      if (ui.pane === "remote") pressKey(["ok"]);
      else applySourceCursor();
      return;
    }
    // The remote's keys beyond the page's (Session.KEYS): n and N walk the
    // focus over every button it draws, as Listen's arrows do there, and
    // Space presses the one it stands on. The arrows stay the D-pad's and
    // Enter OK; the focus starts on OK, so Space is OK until it is moved.
    if (name === "space") {
      if (ui.pane !== "remote") return;
      if (hit && hit.kind === "key") activate(hit);
      else if (!hit) pressKey(["ok"]);
      return;
    }
    if ((ch === "n" || ch === "N") && ui.pane === "remote") return moveControl(ch === "n" ? 1 : -1, true);
    const lower = ch ? ch.toLowerCase() : "";
    if (lower === "r") return openSheet("rooms");
    if (lower === "i") return openSheet("info");
    if (lower === "d") return ui.pane === "signal" ? toggleSignalGroups() : openSheet("signal");
    if (lower === "h") return openSheet("day");
    if (lower === "v") {
      session.toggleVolumeMode();
      return;
    }
    if (lower === "t") return toggleTheme();
    if (lower === "a") return toggleStill();
    if (lower === "k") return toggleRoomLock();
    if (lower === "o") return lockMenuKey();
    const buttons = Session.KEYS[KEY_NAMES[name] || ch];
    if (["backspace", "escape"].includes(name) && ui.pane !== "remote") return;
    if (buttons) pressKey(buttons);
  }

  // Listen's keys, as the page's: in the remote pane the arrows choose a
  // control (← and → step a volume or move 10 s on the position) and Enter
  // or Space presses it; elsewhere ↑ and ↓ choose the room, ← and → the
  // speaker. Digits choose a speaker; P (or Space off a control), + − M
  // < > go to it; S shuffles, R repeats, G groups, / searches, Y watches.
  // The Info panel beside Listen's remote: its controls take the keys as the Info sheet's do.
  function infoKey(name) {
    const hit = focusedHit();
    ui.focusVisible = true;
    if ((name === "left" || name === "right") && hit && hit.kind === "audio-level") return listen.audio.step(hit.item, name === "left" ? -1 : 1);
    if (["up", "down", "left", "right"].includes(name)) return moveControl(name === "up" || name === "left" ? -1 : 1);
    if (hit) activate(hit);
  }

  function listenKey(ch, event) {
    const name = event.name;
    const lower = ch ? ch.toLowerCase() : "";
    const remote = ui.pane === "remote";
    const hit = remote && ui.focusVisible ? focusedHit() : null;
    const level = Boolean(hit && LEVELS.includes(hit.kind));
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (ui.pane === "info" && ["up", "down", "left", "right", "enter", "space"].includes(name)
        && frame.focusables.some((entry) => entry.pane === "info")) return infoKey(name);
    if (["up", "down", "left", "right"].includes(name)) {
      const step = name === "up" || name === "left" ? -1 : 1;
      if (!remote) return name === "up" || name === "down" ? stepRoomFocus(step, true) : stepSpeaker(step);
      if ((name === "left" || name === "right") && level) return stepLevel(hit.kind, step);
      return moveControl(step);
    }
    if (ch && /^[0-9]$/.test(ch)) {
      const chosen = session.chooseDigit(ch);
      if (chosen) flash("speaker:" + chosen);
      return;
    }
    if (ch === "[" || ch === "]") return session.stepRoom(ch === "]" ? 1 : -1);
    if (name === "enter") return hit ? activate(hit) : remote ? undefined : focusRemote();
    if (name === "space") return hit && !level ? activate(hit) : level ? undefined : listenPress(["play_pause"]);
    if (lower === "y") return session.toggleMode();
    if (lower === "i") return openSheet("info");
    if (lower === "h") return openSheet("day");
    if (lower === "v") return session.toggleVolumeMode();
    if (lower === "t") return toggleTheme();
    if (lower === "a") return toggleStill();
    if (lower === "k") return toggleRoomLock();
    // r is the rooms, as in Watch; R repeats.
    if (lower === "s") return listenPress(["shuffle"]);
    if (ch === "R") return listenPress(["repeat"]);
    if (ch === "r") return openSheet("rooms");
    if (lower === "g") return openGroup();
    if (ch === "/") return openLibrary(true);
    const buttons = !["backspace", "escape"].includes(name) && Session.KEYS[ch];
    if (buttons) listenPress(buttons);
  }

  function key(ch, event) {
    if (stopped) return;
    const keyEvent = event || {};
    const name = keyEvent.name;
    if (ui.overlay?.kind === "access-form") {
      if (name === "return") return;
      if (keyEvent.ctrl && name === "c") return quit();
      if (access.key(ch, keyEvent, focusedHit())) return;
      return sheetKey(ch, keyEvent);
    }
    if (ClimateScreen.isTextSheet && ClimateScreen.isTextSheet(ui.overlay?.kind)) {
      if (name === "return") return;
      if (keyEvent.ctrl && name === "c") return quit();
      return sheetKey(ch, keyEvent);
    }
    if (AppliancesScreen.isTextSheet && AppliancesScreen.isTextSheet(ui.overlay?.kind)) {
      if (name === "return") return;
      if (keyEvent.ctrl && name === "c") return quit();
      return sheetKey(ch, keyEvent);
    }
    // A letter typed into the library's search goes there, q and the remote's keys included.
    if (musicTyping(ch, keyEvent)) return;
    // blessed reports Enter twice, as "enter" and "return".
    if (name === "return") return;
    if (keyEvent.ctrl && name === "c") return quit();
    if (!keyEvent.ctrl && !keyEvent.meta && (ch === "l" || ch === "L")) return toggleLog();
    if (ch === "q" || ch === "Q") return quit();
    if (name === "tab") return movePane(keyEvent.shift ? -1 : 1);
    // A page's key (navigation.js) opens it from any screen, except that a
    // child page's opens it only from its parent's: F6 (or Ctrl-P) from
    // Remotes. Account pages stay reachable from anywhere, so Users
    // (F8), System's child, does too. A letter takes no Ctrl or Alt.
    const typed = keyEvent.ctrl && name === "p" ? "f6" : name;
    const page = Navigation.pages.find(entry => entry.key.toLowerCase() === typed && (typed.length > 1 || !keyEvent.ctrl && !keyEvent.meta));
    if (page && (!page.parent || page.account || ui.screen === Navigation.pages.find(entry => entry.id === page.parent).screen)) return setScreen(page.screen);
    if (ui.overlay) return sheetKey(ch, keyEvent);
    if (ch === "?") return openSheet("help");
    if (ui.screen === "pairing") return pairingKey(ch, keyEvent);
    if (ui.screen === "remote") return remoteKey(ch, keyEvent);
    if (ui.screen === "climate") return climateKey(ch, keyEvent);
    if (ui.screen === "appliances") return appliancesKey(ch, keyEvent);
    if (ui.screen === "power") return powerKey(ch, keyEvent);
    return pageKey(ch, keyEvent);
  }

  function powerKey(ch, event) {
    const name = event.name;
    if (name === "escape") return setScreen("home");
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (ch === "t" || ch === "T") return toggleTheme();
    if (ch === "a" || ch === "A") return toggleStill();
    const token = ch && ch.length === 1 && !["\r", "\n", "\x1b"].includes(ch) ? ch : name;
    const res = PowerScreen.handleKey(token, context());
    if (res && res.handled) {
      if (res.changed) changed();
      return;
    }
    if (name === "enter" || name === "space") {
      const hit = focusedHit();
      if (hit) activate(hit);
    }
  }

  function appliancesKey(ch, event) {
    const name = event.name;
    if (name === "escape") return setScreen("home");
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (ch === "t" || ch === "T") return toggleTheme();
    if (ch === "a" || ch === "A") return toggleStill();
    const token = ch && ch.length === 1 && !["\r", "\n", "\x1b"].includes(ch) ? ch : name;
    const res = AppliancesScreen.handleKey(token, context());
    if (res && res.handled) {
      if (res.openSheet) { ui.overlay = null; openSheet(res.openSheet, res.title); }
      else if (res.closeSheet) closeSheet();
      else if (res.changed) changed();
      return;
    }
    if (name === "enter" || name === "space") {
      const hit = focusedHit();
      if (hit) activate(hit);
    }
  }

  function climateKey(ch, event) {
    const name = event.name;
    if (name === "escape") return setScreen("home");
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (ch === "t" || ch === "T") return toggleTheme();
    if (ch === "a" || ch === "A") return toggleStill();
    const token = ch && ch.length === 1 && !["\r", "\n", "\x1b"].includes(ch) ? ch : name;
    const res = ClimateScreen.handleKey(token, context());
    if (res && res.handled) {
      if (res.openSheet) { ui.overlay = null; openSheet(res.openSheet, res.title); }
      else if (res.closeSheet) closeSheet();
      else if (res.changed) changed();
      return;
    }
    if (name === "enter" || name === "space") {
      const hit = focusedHit();
      if (hit) activate(hit);
    }
  }

  // Typing into the library's search field while it has the focus: a
  // character, a space, Backspace. Enter, Esc, Tab and the arrows keep theirs.
  // Should the field go under the typing (Music Assistant away, a Guest
  // refused), what is typed while it is gone goes nowhere, q included,
  // until TYPING_MS pass without a key, or another key, a click or another
  // screen or sheet; back in that time, the field has the focus again
  // (render).
  function musicTyping(ch, event) {
    const typed = event.name === "backspace"
      || Boolean(ch) && !event.ctrl && !event.meta && Array.from(ch).length === 1 && !/[\u0000-\u001f\u007f-\u009f]/.test(ch);
    const here = ui.screen === "remote" && ui.overlay?.kind === "music-library" && Boolean(listen && listen.music);
    const field = here && ui.focusVisible && ui.focus === "music-search";
    const library = here && listen.music.library();
    const search = library && library.search;
    if (!typed || !here || !field && !(typing() && !search)) {
      music.typed = null;
      return false;
    }
    music.typed = now();
    if (!field || !search) return true;
    if (event.name === "backspace") listen.music.setQuery(Array.from(search.query).slice(0, -1).join(""));
    else listen.music.setQuery(search.query + ch);
    return true;
  }

  // A key typed into the library's search, or where it was, within TYPING_MS.
  function typing() {
    return music.typed !== null && now() - music.typed < TYPING_MS;
  }

  function pageKey(ch, event) {
    const name = event.name;
    if (name === "escape") return setScreen("home");
    if (name === "pageup" || name === "pagedown") return pageScroll(name === "pageup" ? -1 : 1);
    if (["settings", "users", "account", "system"].includes(ui.screen)) {
      if (["up", "down", "left", "right"].includes(name)) return moveControl(name === "up" || name === "left" ? -1 : 1);
      if (name === "enter" || name === "space") { const hit = focusedHit(); if (hit) activate(hit); }
    } else if (ui.screen === "home") {
      if (["up", "down", "left", "right"].includes(name)) return moveControl(name === "up" || name === "left" ? -1 : 1);
      if (name === "enter" || name === "space") { const hit = focusedHit(); if (hit) activate(hit); }
      if (ch === "h" || ch === "H") return openSheet("day");
      if (ch === "c" || ch === "C") return setScreen("climate");
      if (ch === "f" || ch === "F") return setScreen("appliances");
      if (ch === "y" || ch === "Y") return session.toggleMode();
    } else if (ui.screen === "cameras") {
      if (["up", "down", "left", "right"].includes(name)) return stepCamera(name === "up" || name === "left" ? -1 : 1);
      if (name === "enter") return openCamera();
    } else if (ui.screen === "topology") {
      if ((ch === "s" || ch === "S") && !event.ctrl && !event.meta) {
        Topology.cycleSort(topology, ch === "S" || event.shift);
        ui.scroll.topology = 0;
        changed();
        return;
      }
      if (name === "up" || name === "down") return stepTopology("room", name === "up" ? -1 : 1);
      if (name === "left" || name === "right") return stepTopology("source", name === "left" ? -1 : 1);
      if (name === "enter") return openTopologyBrowser();
    }
    if (ch === "t" || ch === "T") toggleTheme();
    if (ch === "a" || ch === "A") toggleStill();
  }

  function openTopologyBrowser() {
    if (!options.openTopology) return;
    const room = topology.room, source = topology.source;
    options.openTopology(room, source).then(result => {
      if (ui.screen !== "topology" || room !== topology.room || source !== topology.source) return;
      topology.link = result.url;
      if (!result.opened) toast("Site topology", "Open the map link in your browser.");
      changed();
    }).catch(() => toast("Site topology", "The browser could not be opened."));
  }

  // ---- the mouse -----------------------------------------------------------

  function scroll(key, delta) {
    ui.scroll[key] = Math.max(0, (ui.scroll[key] || 0) + delta);
    changed();
  }

  function pageScroll(delta) {
    const region = frame.regions.find((entry) => entry.key === ui.pane);
    if (!region) return;
    ui.revealFocus = false;
    ui.revealRoom = false;
    scroll(region.key, delta * Math.max(1, region.h - 1) * (region.fromEnd ? -1 : 1));
  }

  function wheel(x, y, delta) {
    const entry = frame.grid.hitAt(x, y);
    const kind = entry ? entry.hit.kind : null;
    if (kind === "bubble" || kind === "bubbles-row" || kind === "scroll-bubbles") {
      if (ui.bubbles.overflow) {
        ui.revealFocus = false;
        ui.revealRoom = false;
        ui.bubbles.offset = Math.max(0, (ui.bubbles.offset || 0) + delta * 6);
        changed();
      }
      return;
    }
    if (kind === "slider" && ui.screen === "remote" && !listening()) {
      slideBy(delta < 0 ? "up" : "down");
      return;
    }
    if (["listen-volume", "listen-group-volume"].includes(kind) && listening()) {
      stepLevel(kind, delta < 0 ? 1 : -1);
      return;
    }
    const sheetKey = ui.overlay ? "sheet:" + ui.overlay.kind : null;
    const regions = frame.regions.filter((region) => !sheetKey || region.key === sheetKey);
    for (let index = regions.length - 1; index >= 0; index -= 1) {
      const region = regions[index];
      if (x >= region.x && x < region.x + region.w && y >= region.y && y < region.y + region.h) {
        ui.revealFocus = false;
        ui.revealRoom = false;
        if (region.overflow) scroll(region.key, (region.fromEnd ? -delta : delta) * 3);
        return;
      }
    }
  }

  function mouse(event) {
    if (stopped || !frame) return;
    const { action, x, y } = event;
    if (action === "mousedown") {
      music.typed = null;
      const regions = frame.regions.filter((region) => !ui.overlay || region.key === "sheet:" + ui.overlay.kind);
      const region = regions.find((candidate) => x >= candidate.x - 1 && x <= candidate.x + candidate.w
        && y >= candidate.y - 1 && y <= candidate.y + candidate.h);
      if (region) enterPane(region.key);
      ui.focusVisible = true;
      stopRepeat();
      const entry = frame.grid.hitAt(x, y);
      if (!entry) {
        changed();
        return;
      }
      const hit = entry.hit;
      if (hit.focus) {
        ui.focus = hit.key;
        ui.paneFocus[ui.pane] = hit.key;
      }
      // A right-click on a source or Off opens its lock menu; with none, it clicks.
      // Watch's, not a frame drawn before y switched to Listen.
      if (event.button === "right" && hit.kind === "bubble" && ui.screen === "remote" && !listening() && openLockMenu(hit.item)) return;
      if (hit.kind === "slider" && ui.screen === "remote" && !listening()) {
        if (session.controlBlock()) return;
        dragging = entry;
        session.setDragging(true);
        session.slide(sliderValue(entry, x), false);
        changed();
        return;
      }
      if (hit.kind === "key" && hit.repeat && ui.screen === "remote" && !listening()) {
        const blocked = session.controlBlock();
        if (blocked) { toast("Read-only", blocked); return; }
        startRepeat(() => { session.press(hit.button); flash(hit.key); });
        return;
      }
      if (hit.kind === "listen-key" && hit.repeat && listening()) {
        startRepeat(() => listenPress([hit.button], hit.key));
        return;
      }
      // Listen's volumes slide as Watch's (the sessions send one being
      // dragged at most every SLIDE_EVERY, and the last); a click on the
      // position seeks there.
      if (LEVELS.includes(hit.kind) && listening()) {
        const view = listen.view();
        if (hit.kind === "listen-progress") listen.seek(musicValue(entry, x));
        // Locked, it is refused once (the session says why), not at each move.
        else if (view && (hit.kind === "listen-volume" ? view.locked : view.groupLocked)) listenSlide(entry, x, true);
        else {
          listenDragging = entry;
          listenSlide(entry, x);
        }
        return;
      }
      activate(hit);
      return;
    }
    if (action === "mousemove") {
      if (dragging) session.slide(sliderValue(dragging, x), false);
      if (listenDragging && listening()) listenSlide(listenDragging, x);
      return;
    }
    if (action === "mouseup") {
      if (dragging) {
        session.slide(sliderValue(dragging, x), true);
        dragging = null;
      }
      if (listenDragging && listening()) listenSlide(listenDragging, x, true);
      listenDragging = null;
      stopRepeat();
      return;
    }
    if (action === "wheelup" || action === "wheeldown") wheel(x, y, action === "wheelup" ? -1 : 1);
  }

  return {
    ui: ui,
    pairing: pairing,
    look: options.look || null,
    start: start,
    stop: stop,
    frame: render,
    lastFrame: () => frame,
    key: key,
    mouse: mouse,
    fault,
    context: context
  };
}

module.exports = { create, TOAST_MS, FLASH_MS, REPEAT_LIMIT_MS };
