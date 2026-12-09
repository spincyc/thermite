/*
 * Climate's two backends, mirroring music-backend.js: the gateway's climate
 * API (/api/v1/climate, /api/v1/events/climate, /api/v1/history/climate) or
 * an in-memory multi-building mock registered by climate-backend-mock.js
 * (loaded only for ?backend=mock, source previews, TUI --mock, or tests).
 *
 * ClimateBackend.create({ access, mock, eventSource, ... }) returns a backend
 * exposing:
 *   overview()                          GET  /api/v1/climate
 *   history(window)                     GET  /api/v1/history/climate?window=24h
 *   commandZone(id, payload)            POST /api/v1/climate/zones/<id>/command
 *   commandZoneDebounced(id, payload)   600ms debounced/coalesced setpoint write
 *   flushZone(id) / cancelPending(id)
 *   applyPreset(preset, opts)           POST /api/v1/climate/presets/apply
 *   createPreset(preset)                POST /api/v1/climate/presets
 *   updatePreset(slug, preset)          PUT  /api/v1/climate/presets/<slug>
 *   deletePreset(slug)                  DELETE /api/v1/climate/presets/<slug>
 *   saveSchedule(building, schedule)    PUT  /api/v1/climate/schedules/<building>
 *   createEvent(event)                  POST /api/v1/climate/events
 *   deleteEvent(id)                     DELETE /api/v1/climate/events/<id>
 *   saveZonePolicy(id, policy)          PUT  /api/v1/climate/zones/<id>/policy
 *   subscribe(fn), open(), close(), setActive(on), stop()
 */
(function (global) {
  "use strict";

  const REOPEN_MS = [1000, 2000, 5000, 15000, 30000];
  const DEBOUNCE_MS = 600;
  const READ_TIMEOUT_MS = 10000;
  const WRITE_TIMEOUT_MS = 15000;

  const MESSAGES = {
    climate_not_configured: "This thermite host has no climate devices configured.",
    climate_unavailable: "Climate service is unavailable. Try again in a moment.",
    zone_locked: "This zone is locked against changes.",
    unknown_zone: "thermite does not know that climate zone.",
    unknown_preset: "thermite does not know that climate preset.",
    unknown_building: "thermite does not know that building.",
    unknown_event: "thermite does not know that climate event.",
    invalid_preset: "Check the preset name, scope and zone targets.",
    invalid_schedule: "Check the schedule days, times and presets.",
    invalid_event: "Check the event dates, building and preset.",
    invalid_command: "thermite did not accept that climate command.",
    revision_conflict: "The schedule or preset changed elsewhere. Review its current state and try again.",
    forbidden: "Your account does not allow adjusting climate.",
    login_required: "Sign in on HTTPS to adjust climate.",
    session_expired: "Your session has ended. Sign in again.",
    connection_failed: "Could not reach thermite.",
    client_timeout: "thermite did not answer in time. Try again in a moment.",
    command_unconfirmed: "thermite did not answer in time. Check the thermostat before retrying.",
    access_not_configured: "Climate control needs thermite's gateway.",
    tekmar_auth_failed: "Tekmar Cloud rejected that email or password. Check your credentials and try again.",
    tekmar_auth_required: "Sign in to Tekmar Cloud before syncing buildings.",
    tekmar_sync_conflict: "Could not match a building automatically. Check zone bus addresses or sync from CLI."
  };

  function problem(code, status, detail) {
    const safeCode = typeof code === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(code) ? code : "climate_unavailable";
    if (global.ThermiteAccess && typeof global.ThermiteAccess.problem === "function" && !Object.prototype.hasOwnProperty.call(MESSAGES, safeCode)) {
      const err = global.ThermiteAccess.problem(safeCode, status || 0);
      if (detail && err.message === "The action could not be completed.") err.message = String(detail);
      return err;
    }
    const text = detail || MESSAGES[safeCode] || "The climate action could not be completed.";
    const error = new Error(text);
    error.code = safeCode;
    error.status = status || 0;
    return error;
  }

  function statusCodeFor(status) {
    if (status === 401) return "login_required";
    if (status === 403) return "forbidden";
    if (status === 404) return "climate_not_configured";
    if (status === 409) return "revision_conflict";
    if (status === 423) return "zone_locked";
    if (status === 502 || status === 503 || status === 504) return "climate_unavailable";
    return "climate_unavailable";
  }

  function query(values) {
    const params = new URLSearchParams();
    Object.keys(values || {}).forEach((key) => {
      const val = values[key];
      if (val !== null && val !== undefined && val !== "") params.set(key, String(val));
    });
    const text = params.toString();
    return text ? "?" + text : "";
  }

  function attachListeners(target) {
    target.listeners = [];
    target.subscribe = function (callback) {
      if (typeof callback !== "function") return () => {};
      target.listeners.push(callback);
      return () => {
        const index = target.listeners.indexOf(callback);
        if (index >= 0) target.listeners.splice(index, 1);
      };
    };
    target.emit = function (event) {
      target.listeners.slice().forEach((listener) => {
        try { listener(event); } catch (error) { if (global.console) console.error(error); }
      });
    };
  }

  function attachDebouncer(target) {
    target._debounced = new Map();

    target.commandZoneDebounced = function (zoneId, payload, delayMs) {
      const id = String(zoneId || "");
      const wait = delayMs !== undefined ? Math.max(0, Number(delayMs) || 0) : DEBOUNCE_MS;
      const existing = target._debounced.get(id);
      const merged = Object.assign({}, existing ? existing.payload : {}, payload || {});
      const waiters = existing ? existing.waiters : [];
      if (existing && existing.timer) target.cancel(existing.timer);
      return new Promise((resolve, reject) => {
        waiters.push({ resolve, reject });
        const entry = { payload: merged, waiters, timer: 0 };
        entry.timer = target.later(() => {
          entry.timer = 0;
          if (target._debounced.get(id) === entry) target._debounced.delete(id);
          Promise.resolve(target.commandZone(id, entry.payload)).then(
            (res) => entry.waiters.forEach((w) => w.resolve(res)),
            (err) => entry.waiters.forEach((w) => w.reject(err))
          );
        }, wait);
        if (entry.timer && entry.timer.unref) entry.timer.unref();
        target._debounced.set(id, entry);
      });
    };

    target.flushZone = function (zoneId) {
      const id = String(zoneId || "");
      const entry = target._debounced.get(id);
      if (!entry) return Promise.resolve(null);
      if (entry.timer) target.cancel(entry.timer);
      target._debounced.delete(id);
      return Promise.resolve(target.commandZone(id, entry.payload)).then(
        (res) => { entry.waiters.forEach((w) => w.resolve(res)); return res; },
        (err) => { entry.waiters.forEach((w) => w.reject(err)); throw err; }
      );
    };

    target.cancelPending = function (zoneId) {
      if (zoneId !== undefined) {
        const entry = target._debounced.get(String(zoneId));
        if (!entry) return;
        if (entry.timer) target.cancel(entry.timer);
        target._debounced.delete(String(zoneId));
        return;
      }
      target._debounced.forEach((entry) => {
        if (entry.timer) target.cancel(entry.timer);
      });
      target._debounced.clear();
    };
  }

  function normalizeApplyArgs(presetOrReq, opts) {
    if (presetOrReq && typeof presetOrReq === "object") {
      const body = { preset: String(presetOrReq.preset || "") };
      if (presetOrReq.building) body.building = String(presetOrReq.building);
      if (presetOrReq.dry_run !== undefined) body.dry_run = Boolean(presetOrReq.dry_run);
      return body;
    }
    const cfg = opts || {};
    const body = { preset: String(presetOrReq || "") };
    if (cfg.building) body.building = String(cfg.building);
    if (cfg.dry_run !== undefined) body.dry_run = Boolean(cfg.dry_run);
    return body;
  }

  // ---- Gateway backend ------------------------------------------------------

  function GatewayClimate(settings) {
    const config = settings || {};
    attachListeners(this);
    this.mock = false;
    this.access = config.access || (global.ThermiteAccess && global.ThermiteAccess.client) || null;
    this.base = (config.base || "").replace(/\/$/, "");
    this.rawFetch = config.fetch || (typeof global.fetch === "function" ? global.fetch.bind(global) : null);
    this.EventSource = config.eventSource || config.EventSource || global.EventSource || null;
    this.later = config.setTimeout || ((callback, ms) => global.setTimeout(callback, ms));
    this.cancel = config.clearTimeout || ((handle) => global.clearTimeout(handle));
    // Gateway streams run behind access.js's AuthorizedEvents, which already runs
    // the authoritative 15 s heartbeat watchdog and strips {"type":"heartbeat"}
    // frames before onmessage (matching backend.js and music-backend.js). Running
    // a second watchdog here would falsely disconnect every 25 s on steady data,
    // so ThermiteSse liveness is opt-in only for standalone callers.
    this.livenessMs = Number(config.livenessMs) > 0 ? Number(config.livenessMs) : 0;
    this.active = config.active !== false;
    this.wanted = false;
    this.source = null;
    this.sse = null;
    this.generation = 0;
    this.attempt = 0;
    this.timer = 0;
    attachDebouncer(this);
  }

  GatewayClimate.prototype.request = function (path, method, value, timeoutMs) {
    const verb = (method || "GET").toUpperCase();
    const ms = timeoutMs || (verb === "GET" ? READ_TIMEOUT_MS : WRITE_TIMEOUT_MS);
    const timeoutCode = verb === "GET" ? "client_timeout" : "command_unconfirmed";
    if (this.access && this.access.native) {
      return Promise.reject(problem("access_not_configured", 404));
    }
    if (this.access && !this.access.mock && typeof this.access.json === "function") {
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      let timer = 0;
      const run = this.access.json(path, verb, value, controller ? { signal: controller.signal } : {});
      return Promise.race([
        run,
        new Promise((_, reject) => {
          timer = this.later(() => {
            if (controller) controller.abort();
            reject(problem(timeoutCode, 0));
          }, ms);
          if (timer && timer.unref) timer.unref();
        })
      ]).finally(() => { if (timer) this.cancel(timer); });
    }
    if (!this.rawFetch) {
      return Promise.reject(problem("access_not_configured", 404));
    }
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    let timer = 0;
    const init = {
      method: verb,
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    };
    if (controller) init.signal = controller.signal;
    if (value !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(value);
    }
    const url = this.base + path;
    const fetched = Promise.resolve().then(() => this.rawFetch(url, init)).catch(() => {
      throw problem("connection_failed", 0);
    }).then((response) => {
      return response.json().catch(() => null).then((body) => {
        if (!response.ok) {
          const code = (body && typeof body.error === "string" && body.error) || statusCodeFor(response.status);
          const detail = body && typeof body.message === "string" ? body.message : undefined;
          throw problem(code, response.status, detail);
        }
        if (body === null) throw problem("climate_unavailable", response.status);
        return body;
      });
    });
    return Promise.race([
      fetched,
      new Promise((_, reject) => {
        timer = this.later(() => {
          if (controller) controller.abort();
          reject(problem(timeoutCode, 0));
        }, ms);
        if (timer && timer.unref) timer.unref();
      })
    ]).finally(() => { if (timer) this.cancel(timer); });
  };

  GatewayClimate.prototype.overview = function () {
    return this.request("/api/v1/climate", "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayClimate.prototype.history = function (windowSpec) {
    const win = windowSpec || "24h";
    return this.request("/api/v1/history/climate" + query({ window: win }), "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayClimate.prototype.commandZone = function (zoneId, payload) {
    return this.request("/api/v1/climate/zones/" + encodeURIComponent(zoneId) + "/command", "POST", payload || {}, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.applyPreset = function (presetOrReq, opts) {
    const body = normalizeApplyArgs(presetOrReq, opts);
    return this.request("/api/v1/climate/presets/apply", "POST", body, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.createPreset = function (preset) {
    return this.request("/api/v1/climate/presets", "POST", preset || {}, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.updatePreset = function (slug, preset) {
    return this.request("/api/v1/climate/presets/" + encodeURIComponent(slug), "PUT", preset || {}, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.deletePreset = function (slug) {
    return this.request("/api/v1/climate/presets/" + encodeURIComponent(slug), "DELETE", undefined, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.saveSchedule = function (buildingId, schedule) {
    return this.request("/api/v1/climate/schedules/" + encodeURIComponent(buildingId), "PUT", schedule || {}, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.createEvent = function (eventObj) {
    return this.request("/api/v1/climate/events", "POST", eventObj || {}, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.deleteEvent = function (eventId) {
    return this.request("/api/v1/climate/events/" + encodeURIComponent(eventId), "DELETE", undefined, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.saveZonePolicy = function (zoneId, policy) {
    return this.request("/api/v1/climate/zones/" + encodeURIComponent(zoneId) + "/policy", "PUT", policy || {}, WRITE_TIMEOUT_MS);
  };

  GatewayClimate.prototype.tekmarAuth = function () {
    return this.request("/api/v1/climate/providers/tekmar/auth", "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayClimate.prototype.tekmarSignIn = function (payload) {
    return this.request("/api/v1/climate/providers/tekmar/auth", "POST", payload || {}, 30000);
  };

  GatewayClimate.prototype.tekmarSync = function (opts) {
    return this.request("/api/v1/climate/providers/tekmar/sync", "POST", opts || {}, 30000);
  };

  GatewayClimate.prototype._handleFrame = function (eventName, rawData) {
    let payload;
    try { payload = JSON.parse(rawData); } catch (_) { return; }
    if (!payload || typeof payload !== "object") return;
    const kind = eventName || payload.type || "";
    if (kind === "heartbeat") return;
    if (kind === "snapshot") {
      const climate = payload.climate && typeof payload.climate === "object" ? payload.climate : payload;
      this.emit({ type: "connection", connected: true });
      this.emit({ type: "snapshot", climate: climate });
    } else if (kind === "update") {
      const climate = payload.climate && typeof payload.climate === "object" ? payload.climate : payload;
      this.emit({ type: "connection", connected: true });
      this.emit({ type: "update", climate: climate });
    } else if (kind === "unavailable") {
      this.emit({ type: "unavailable", error: payload.error || "climate_unavailable" });
    }
  };

  GatewayClimate.prototype.open = function () {
    this.wanted = true;
    this.listen();
  };

  GatewayClimate.prototype.close = function () {
    this.wanted = false;
    this.listen();
  };

  GatewayClimate.prototype.listen = function () {
    if (this.sse) {
      this.sse.close();
      this.sse = null;
    } else if (this.source) {
      try { this.source.close(); } catch (_) { /* ignore */ }
    }
    this.source = null;
    if (this.timer) {
      this.cancel(this.timer);
      this.timer = 0;
    }
    const generation = ++this.generation;
    if (!this.wanted || !this.active || !this.EventSource) return;

    const bindNamed = (source, isCurrent, onTouch) => {
      if (typeof source.addEventListener !== "function") return;
      ["snapshot", "update", "unavailable", "heartbeat"].forEach((name) => {
        source.addEventListener(name, (ev) => {
          if (!isCurrent()) return;
          if (onTouch) onTouch();
          this._handleFrame(name, ev && ev.data);
        });
      });
    };

    if (global.ThermiteSse && typeof global.ThermiteSse.create === "function") {
      this.sse = global.ThermiteSse.create({
        url: () => this.base + "/api/v1/events/climate",
        EventSource: this.EventSource,
        backoff: REOPEN_MS,
        livenessMs: this.livenessMs,
        setTimeout: this.later,
        clearTimeout: this.cancel,
        active: this.active,
        onSource: (source, gen) => {
          if (generation !== this.generation) return;
          this.source = source;
          bindNamed(source, () => generation === this.generation && this.sse && this.sse.isCurrent(gen), () => {
            if (this.sse) this.sse.touch();
          });
        },
        onOpen: () => {
          if (generation === this.generation) {
            this.attempt = 0;
            this.emit({ type: "connection", connected: true });
          }
        },
        onMessage: (message) => {
          if (generation === this.generation) this._handleFrame("", message && message.data);
        },
        onStale: () => {
          if (generation === this.generation) this.emit({ type: "connection", connected: false });
        },
        onError: () => {
          if (generation === this.generation) this.emit({ type: "connection", connected: false });
        }
      });
      this.source = this.sse.open();
      return;
    }

    const source = this.source = new this.EventSource(this.base + "/api/v1/events/climate");
    const isCurrent = () => generation === this.generation;
    bindNamed(source, isCurrent, null);
    source.onopen = () => {
      if (!isCurrent()) return;
      this.attempt = 0;
      this.emit({ type: "connection", connected: true });
    };
    source.onmessage = (message) => {
      if (isCurrent()) this._handleFrame("", message && message.data);
    };
    source.onerror = () => {
      if (!isCurrent()) return;
      this.emit({ type: "connection", connected: false });
      if (source.readyState === 2) this.reopen(generation);
    };
  };

  GatewayClimate.prototype.reopen = function (generation) {
    if (this.timer) return;
    const attempt = this.attempt;
    this.attempt += 1;
    this.timer = this.later(() => {
      this.timer = 0;
      if (generation === this.generation) this.listen();
    }, REOPEN_MS[Math.min(attempt, REOPEN_MS.length - 1)]);
    if (this.timer && this.timer.unref) this.timer.unref();
  };

  GatewayClimate.prototype.setActive = function (active) {
    const next = Boolean(active);
    if (next === this.active) return;
    this.active = next;
    this.listen();
  };

  GatewayClimate.prototype.stop = function () {
    this.cancelPending();
    this.close();
  };

  // ---- Mock registration ----------------------------------------------------

  let registeredFactory = null;
  let MockCtor = null;

  function registerMock(factory) {
    if (typeof factory !== "function") throw new TypeError("Climate mock factory must be a function");
    registeredFactory = factory;
    MockCtor = null;
    (global.ThermiteMocks = global.ThermiteMocks || {}).climate = factory;
  }

  function mockClimateCtor() {
    if (MockCtor) return MockCtor;
    const factory = registeredFactory || (global.ThermiteMocks && global.ThermiteMocks.climate);
    if (!factory) {
      throw new Error("The sample climate backend is not loaded. Open the page with ?backend=mock, which loads climate-backend-mock.js.");
    }
    MockCtor = factory({
      problem: problem,
      listeners: attachListeners,
      debouncer: attachDebouncer,
      normalizeApplyArgs: normalizeApplyArgs,
      DEBOUNCE_MS: DEBOUNCE_MS
    });
    return MockCtor;
  }

  function isGuestRequested(config, access) {
    if (config.guest === true) return true;
    if (access && (access.guestOnly === true || (access.current && access.current() && access.current().is_guest))) return true;
    if (global.location && typeof global.location.search === "string") {
      try {
        const params = new URLSearchParams(global.location.search);
        if (params.get("guest") === "1" || params.get("guest") === "true") return true;
      } catch (_) { /* ignore */ }
    }
    return false;
  }

  function create(settings) {
    const config = settings || {};
    const access = config.access || (global.ThermiteAccess && global.ThermiteAccess.client) || null;
    const hosted = global.ThermiteNavigation && typeof global.ThermiteNavigation.hosted === "function"
      ? global.ThermiteNavigation.hosted()
      : false;
    let useMock;
    if (config.mock === true || config.backend === "mock") useMock = true;
    else if (config.mock === false || config.backend === "gateway") useMock = false;
    else useMock = !hosted || Boolean(access && access.mock);

    if (!useMock) return new GatewayClimate(config);
    const Ctor = mockClimateCtor();
    return new Ctor(Object.assign({}, config, { guest: isGuestRequested(config, access) }));
  }

  const api = {
    REOPEN_MS: REOPEN_MS,
    DEBOUNCE_MS: DEBOUNCE_MS,
    MESSAGES: MESSAGES,
    problem: problem,
    registerMock: registerMock,
    GatewayClimate: GatewayClimate,
    get MockClimate() { return mockClimateCtor(); },
    create: create
  };

  global.ClimateBackend = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
