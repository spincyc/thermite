/*
 * Appliances backends, mirroring climate-backend.js: the gateway's appliances
 * API (/api/v1/appliances, /api/v1/events/appliances, /api/v1/history/appliances,
 * and Liebherr Cloud admin auth/discover/sync routes) or an in-memory mock
 * registered by appliances-backend-mock.js (loaded only for ?backend=mock,
 * source previews, TUI --mock, or tests).
 *
 * AppliancesBackend.create({ access, mock, eventSource, ... }) returns a backend
 * exposing:
 *   overview()                          GET  /api/v1/appliances
 *   history(window)                     GET  /api/v1/history/appliances?window=24h
 *   command(id, payload)                POST /api/v1/appliances/<id>/command
 *   commandDebounced(id, payload, ms)   500ms debounced/coalesced command write
 *   flushCommand(id, zoneId) / cancelPending(id)
 *   refresh(id)                         POST /api/v1/appliances/<id>/refresh
 *   liebherrAuth()                      GET  /api/v1/appliances/providers/liebherr/auth
 *   liebherrSaveAuth(payload)           POST /api/v1/appliances/providers/liebherr/auth
 *   liebherrDiscover(payload)           POST /api/v1/appliances/providers/liebherr/discover
 *   liebherrSync(opts)                  POST /api/v1/appliances/providers/liebherr/sync
 *   subscribe(fn), open(), close(), setActive(on), stop()
 */
(function (global) {
  "use strict";

  const REOPEN_MS = [1000, 2000, 5000, 15000, 30000];
  const DEBOUNCE_MS = 500;
  const READ_TIMEOUT_MS = 10000;
  const WRITE_TIMEOUT_MS = 15000;

  const MESSAGES = {
    appliance_not_configured: "This thermite host has no configured appliances.",
    appliances_not_configured: "This thermite host has no appliances configured.",
    appliance_unavailable: "Appliance control is unavailable right now. Try again in a moment.",
    appliances_unavailable: "Appliances service is unavailable. Try again in a moment.",
    appliance_forbidden: "Sign in with an account that can control appliances.",
    appliance_limit_clamped: "That setting is outside this compartment\u2019s allowed range.",
    appliance_offline: "This appliance is currently offline.",
    appliance_readonly: "This appliance is read-only.",
    unknown_appliance: "thermite does not know that appliance.",
    unknown_zone: "thermite does not know that appliance compartment.",
    invalid_command: "thermite did not accept that appliance command.",
    unsupported_capability: "This appliance does not support that mode.",
    out_of_range: "Requested temperature or level is outside this compartment\u2019s limits.",
    rate_limited: "Appliance cloud rate limit reached. Try again in a moment.",
    forbidden: "Your account does not allow adjusting appliances.",
    login_required: "Sign in on HTTPS to adjust appliances.",
    session_expired: "Your session has ended. Sign in again.",
    connection_failed: "Could not reach thermite.",
    client_timeout: "thermite did not answer in time. Try again in a moment.",
    command_unconfirmed: "thermite did not answer in time. Check the appliance before retrying.",
    access_not_configured: "Appliance control needs thermite\u2019s gateway.",
    liebherr_auth_failed: "Liebherr SmartDevice HomeAPI rejected that API key. Check the key and try again.",
    liebherr_auth_required: "Enter a Liebherr SmartDevice HomeAPI key before syncing appliances.",
    liebherr_sync_conflict: "Could not match a Liebherr appliance automatically. Pick the cloud device or sync from CLI."
  };

  function problem(code, status, detail) {
    const safeCode = typeof code === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(code) ? code : "appliance_unavailable";
    if (global.ThermiteAccess && typeof global.ThermiteAccess.problem === "function" && !Object.prototype.hasOwnProperty.call(MESSAGES, safeCode)) {
      const err = global.ThermiteAccess.problem(safeCode, status || 0);
      if (detail && err.message === "The action could not be completed.") err.message = String(detail);
      return err;
    }
    const text = detail || MESSAGES[safeCode] || "The appliance action could not be completed.";
    const error = new Error(text);
    error.code = safeCode;
    error.status = status || 0;
    return error;
  }

  function statusCodeFor(status) {
    if (status === 400) return "invalid_command";
    if (status === 401) return "login_required";
    if (status === 403) return "appliance_forbidden";
    if (status === 404) return "appliance_not_configured";
    if (status === 409) return "liebherr_sync_conflict";
    if (status === 422) return "liebherr_auth_failed";
    if (status === 429) return "rate_limited";
    if (status === 502 || status === 503 || status === 504) return "appliance_unavailable";
    return "appliance_unavailable";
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

  function debounceKey(applianceId, payload) {
    const id = String(applianceId || "");
    const p = payload || {};
    const zPart = p.zone_id !== undefined && p.zone_id !== null ? String(p.zone_id) : "_";
    const actPart = p.control ? String(p.control) : (p.action ? String(p.action) : "command");
    return id + ":" + zPart + ":" + actPart;
  }

  function attachDebouncer(target) {
    target._debounced = new Map();

    target.commandDebounced = function (applianceId, payload, delayMs) {
      const id = String(applianceId || "");
      const key = debounceKey(id, payload);
      const wait = delayMs !== undefined ? Math.max(0, Number(delayMs) || 0) : DEBOUNCE_MS;
      const existing = target._debounced.get(key);
      const merged = Object.assign({}, existing ? existing.payload : {}, payload || {});
      const waiters = existing ? existing.waiters : [];
      if (existing && existing.timer) target.cancel(existing.timer);
      return new Promise((resolve, reject) => {
        waiters.push({ resolve, reject });
        const entry = { applianceId: id, payload: merged, waiters, timer: 0 };
        entry.timer = target.later(() => {
          entry.timer = 0;
          if (target._debounced.get(key) === entry) target._debounced.delete(key);
          Promise.resolve(target.command(entry.applianceId, entry.payload)).then(
            (res) => entry.waiters.forEach((w) => w.resolve(res)),
            (err) => entry.waiters.forEach((w) => w.reject(err))
          );
        }, wait);
        if (entry.timer && entry.timer.unref) entry.timer.unref();
        target._debounced.set(key, entry);
      });
    };

    target.flushCommand = function (applianceId, zoneId, action) {
      const id = String(applianceId || "");
      const matching = [];
      target._debounced.forEach((entry, key) => {
        if (entry.applianceId !== id) return;
        if (zoneId !== undefined && zoneId !== null && String(entry.payload.zone_id) !== String(zoneId)) return;
        if (action && String(entry.payload.control || entry.payload.action || "") !== String(action)) return;
        matching.push([key, entry]);
      });
      if (!matching.length) return Promise.resolve(null);
      return Promise.all(matching.map(([key, entry]) => {
        if (entry.timer) target.cancel(entry.timer);
        target._debounced.delete(key);
        return Promise.resolve(target.command(entry.applianceId, entry.payload)).then(
          (res) => { entry.waiters.forEach((w) => w.resolve(res)); return res; },
          (err) => { entry.waiters.forEach((w) => w.reject(err)); throw err; }
        );
      })).then((results) => (results.length === 1 ? results[0] : results));
    };

    target.cancelPending = function (applianceId) {
      if (applianceId !== undefined) {
        const id = String(applianceId);
        target._debounced.forEach((entry, key) => {
          if (entry.applianceId !== id) return;
          if (entry.timer) target.cancel(entry.timer);
          target._debounced.delete(key);
        });
        return;
      }
      target._debounced.forEach((entry) => {
        if (entry.timer) target.cancel(entry.timer);
      });
      target._debounced.clear();
    };
  }

  function extractSnapshot(payload) {
    if (payload && payload.appliances && typeof payload.appliances === "object" && !Array.isArray(payload.appliances)) {
      return payload.appliances;
    }
    return payload;
  }

  // ---- Gateway backend ------------------------------------------------------

  function GatewayAppliances(settings) {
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
    // frames before onmessage (matching climate-backend.js and music-backend.js).
    // Never arm a second liveness watchdog by default or steady streams would
    // falsely reconnect-flash.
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

  GatewayAppliances.prototype.request = function (path, method, value, timeoutMs) {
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
        if (body === null) throw problem("appliances_unavailable", response.status);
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

  GatewayAppliances.prototype.overview = function () {
    return this.request("/api/v1/appliances", "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayAppliances.prototype.history = function (windowSpec) {
    const win = windowSpec || "24h";
    return this.request("/api/v1/history/appliances" + query({ window: win }), "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayAppliances.prototype.command = function (applianceId, payload) {
    return this.request("/api/v1/appliances/" + encodeURIComponent(applianceId) + "/command", "POST", payload || {}, WRITE_TIMEOUT_MS);
  };

  GatewayAppliances.prototype.refresh = function (applianceId) {
    return this.request("/api/v1/appliances/" + encodeURIComponent(applianceId) + "/refresh", "POST", {}, WRITE_TIMEOUT_MS);
  };

  GatewayAppliances.prototype.liebherrAuth = function () {
    return this.request("/api/v1/appliances/providers/liebherr/auth", "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayAppliances.prototype.liebherrSaveAuth = function (payload) {
    return this.request("/api/v1/appliances/providers/liebherr/auth", "POST", payload || {}, 30000);
  };

  GatewayAppliances.prototype.liebherrDiscover = function (payload) {
    return this.request("/api/v1/appliances/providers/liebherr/discover", "POST", payload || {}, 30000);
  };

  GatewayAppliances.prototype.liebherrSync = function (opts) {
    const raw = opts && typeof opts === "object" ? opts : {};
    const body = {};
    if (raw.dry_run !== undefined) body.dry_run = Boolean(raw.dry_run);
    if (raw.read_only !== undefined) body.read_only = Boolean(raw.read_only);
    if (raw.device_map && typeof raw.device_map === "object") body.device_map = raw.device_map;
    return this.request("/api/v1/appliances/providers/liebherr/sync", "POST", body, 30000);
  };

  GatewayAppliances.prototype._handleFrame = function (eventName, rawData) {
    let payload;
    try { payload = JSON.parse(rawData); } catch (_) { return; }
    if (!payload || typeof payload !== "object") return;
    const kind = eventName || payload.type || "";
    if (kind === "heartbeat") return;
    if (kind === "snapshot") {
      const data = extractSnapshot(payload);
      this.emit({ type: "connection", connected: true });
      this.emit({ type: "snapshot", appliances: data });
    } else if (kind === "update") {
      const data = extractSnapshot(payload);
      this.emit({ type: "connection", connected: true });
      this.emit({ type: "update", appliances: data });
    } else if (kind === "unavailable") {
      this.emit({ type: "unavailable", error: payload.error || "appliances_unavailable" });
    }
  };

  GatewayAppliances.prototype.open = function () {
    this.wanted = true;
    this.listen();
  };

  GatewayAppliances.prototype.close = function () {
    this.wanted = false;
    this.listen();
  };

  GatewayAppliances.prototype.listen = function () {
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
        url: () => this.base + "/api/v1/events/appliances",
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

    const source = this.source = new this.EventSource(this.base + "/api/v1/events/appliances");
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

  GatewayAppliances.prototype.reopen = function (generation) {
    if (this.timer) return;
    const attempt = this.attempt;
    this.attempt += 1;
    this.timer = this.later(() => {
      this.timer = 0;
      if (generation === this.generation) this.listen();
    }, REOPEN_MS[Math.min(attempt, REOPEN_MS.length - 1)]);
    if (this.timer && this.timer.unref) this.timer.unref();
  };

  GatewayAppliances.prototype.setActive = function (active) {
    const next = Boolean(active);
    if (next === this.active) return;
    this.active = next;
    this.listen();
  };

  GatewayAppliances.prototype.stop = function () {
    this.cancelPending();
    this.close();
  };

  // ---- Mock registration ----------------------------------------------------

  let registeredFactory = null;
  let MockCtor = null;

  function registerMock(factory) {
    if (typeof factory !== "function") throw new TypeError("Appliances mock factory must be a function");
    registeredFactory = factory;
    MockCtor = null;
    (global.ThermiteMocks = global.ThermiteMocks || {}).appliancesBackend = factory;
  }

  function mockAppliancesCtor() {
    if (MockCtor) return MockCtor;
    const mocks = global.ThermiteMocks || null;
    const factory = registeredFactory || (mocks && (mocks.appliancesBackend || mocks.appliances));
    if (!factory) {
      throw new Error("The sample appliances backend is not loaded. Open the page with ?backend=mock, which loads appliances-backend-mock.js.");
    }
    MockCtor = factory({
      problem: problem,
      listeners: attachListeners,
      debouncer: attachDebouncer,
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

    if (!useMock) return new GatewayAppliances(config);
    const Ctor = mockAppliancesCtor();
    return new Ctor(Object.assign({}, config, { guest: isGuestRequested(config, access) }));
  }

  const api = {
    REOPEN_MS: REOPEN_MS,
    DEBOUNCE_MS: DEBOUNCE_MS,
    MESSAGES: MESSAGES,
    problem: problem,
    registerMock: registerMock,
    GatewayAppliances: GatewayAppliances,
    get MockAppliances() { return mockAppliancesCtor(); },
    create: create
  };

  global.AppliancesBackend = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
