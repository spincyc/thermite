/*
 * Power backends, mirroring appliances-backend.js: the gateway's power API
 * (/api/v1/power, /api/v1/events/power, /api/v1/history/power, and Tuya Local
 * admin discovery/commissioning/sync routes) or an in-memory mock registered
 * by power-backend-mock.js (loaded only for ?backend=mock, source previews,
 * TUI --mock, or tests).
 */
(function (global) {
  "use strict";

  const REOPEN_MS = [1000, 2000, 5000, 15000, 30000];
  const READ_TIMEOUT_MS = 10000;
  const WRITE_TIMEOUT_MS = 15000;

  const MESSAGES = {
    power_not_configured: "This thermite host has no configured smart plugs.",
    power_unavailable: "Smart plug control is unavailable right now. Try again in a moment.",
    power_forbidden: "Sign in with an account that can control smart plugs.",
    unknown_power_device: "thermite does not know that smart plug.",
    tuya_auth_failed: "The smart plug rejected the Tuya local key. Check the 16-character local key and protocol version.",
    tuya_commission_failed: "Smart plug commissioning failed. Check IP, Device ID, and 16-character local key.",
    invalid_command: "thermite did not accept that power command.",
    forbidden: "Your account does not allow switching smart plugs.",
    login_required: "Sign in on HTTPS to control smart plugs.",
    session_expired: "Your session has ended. Sign in again.",
    connection_failed: "Could not reach thermite.",
    client_timeout: "thermite did not answer in time. Try again in a moment.",
    command_unconfirmed: "thermite did not answer in time. Check the smart plug before retrying.",
    access_not_configured: "Power control needs thermite\u2019s gateway."
  };

  function problem(code, status, detail) {
    const safeCode = typeof code === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(code) ? code : "power_unavailable";
    if (global.ThermiteAccess && typeof global.ThermiteAccess.problem === "function" && !Object.prototype.hasOwnProperty.call(MESSAGES, safeCode)) {
      const err = global.ThermiteAccess.problem(safeCode, status || 0);
      if (detail && err.message === "The action could not be completed.") err.message = String(detail);
      return err;
    }
    const text = detail || MESSAGES[safeCode] || "The power action could not be completed.";
    const error = new Error(text);
    error.code = safeCode;
    error.status = status || 0;
    return error;
  }

  function statusCodeFor(status) {
    if (status === 400) return "invalid_command";
    if (status === 401) return "login_required";
    if (status === 403) return "power_forbidden";
    if (status === 404) return "unknown_power_device";
    if (status === 409) return "tuya_commission_failed";
    if (status === 422) return "tuya_auth_failed";
    return "power_unavailable";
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

  function extractSnapshot(payload) {
    if (payload && payload.power && typeof payload.power === "object" && !Array.isArray(payload.power)) {
      return payload.power;
    }
    return payload;
  }

  // ---- Gateway backend ------------------------------------------------------

  function GatewayPower(settings) {
    const config = settings || {};
    attachListeners(this);
    this.mock = false;
    this.access = config.access || (global.ThermiteAccess && global.ThermiteAccess.client) || null;
    this.base = (config.base || "").replace(/\/$/, "");
    this.rawFetch = config.fetch || (typeof global.fetch === "function" ? global.fetch.bind(global) : null);
    this.EventSource = config.eventSource || config.EventSource || global.EventSource || null;
    this.later = config.setTimeout || ((callback, ms) => global.setTimeout(callback, ms));
    this.cancel = config.clearTimeout || ((handle) => global.clearTimeout(handle));
    this.livenessMs = Number(config.livenessMs) > 0 ? Number(config.livenessMs) : 0;
    this.active = config.active !== false;
    this.wanted = false;
    this.source = null;
    this.sse = null;
    this.generation = 0;
    this.attempt = 0;
    this.timer = 0;
  }

  GatewayPower.prototype.request = function (path, method, value, timeoutMs) {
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
        if (body === null) throw problem("power_unavailable", response.status);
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

  GatewayPower.prototype.overview = function () {
    return this.request("/api/v1/power", "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayPower.prototype.history = function (windowSpec) {
    const win = windowSpec || "24h";
    return this.request("/api/v1/history/power" + query({ window: win }), "GET", undefined, READ_TIMEOUT_MS);
  };

  GatewayPower.prototype.command = function (deviceId, payload) {
    return this.request("/api/v1/power/" + encodeURIComponent(deviceId) + "/command", "POST", payload || {}, WRITE_TIMEOUT_MS);
  };

  GatewayPower.prototype.refresh = function (deviceId) {
    return this.request("/api/v1/power/" + encodeURIComponent(deviceId) + "/refresh", "POST", {}, WRITE_TIMEOUT_MS);
  };

  GatewayPower.prototype.tuyaDiscover = function (payload) {
    return this.request("/api/v1/power/providers/tuya/discover", "POST", payload || {}, 20000);
  };

  GatewayPower.prototype.tuyaCommission = function (payload) {
    return this.request("/api/v1/power/providers/tuya/commission", "POST", payload || {}, 20000);
  };

  GatewayPower.prototype.tuyaSync = function (payload) {
    return this.request("/api/v1/power/providers/tuya/sync", "POST", payload || {}, 20000);
  };

  GatewayPower.prototype._handleFrame = function (eventName, rawData) {
    let payload;
    try { payload = JSON.parse(rawData); } catch (_) { return; }
    if (!payload || typeof payload !== "object") return;
    const kind = eventName || payload.type || "";
    if (kind === "heartbeat") return;
    if (kind === "snapshot") {
      const data = extractSnapshot(payload);
      this.emit({ type: "connection", connected: true });
      this.emit({ type: "snapshot", power: data });
    } else if (kind === "update") {
      const data = extractSnapshot(payload);
      this.emit({ type: "connection", connected: true });
      this.emit({ type: "update", power: data });
    } else if (kind === "unavailable") {
      this.emit({ type: "unavailable", error: payload.error || "power_unavailable" });
    }
  };

  GatewayPower.prototype.open = function () {
    this.wanted = true;
    this.listen();
  };

  GatewayPower.prototype.close = function () {
    this.wanted = false;
    this.listen();
  };

  GatewayPower.prototype.listen = function () {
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
        url: () => this.base + "/api/v1/events/power",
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

    const source = this.source = new this.EventSource(this.base + "/api/v1/events/power");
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

  GatewayPower.prototype.reopen = function (generation) {
    if (this.timer) return;
    const attempt = this.attempt;
    this.attempt += 1;
    this.timer = this.later(() => {
      this.timer = 0;
      if (generation === this.generation) this.listen();
    }, REOPEN_MS[Math.min(attempt, REOPEN_MS.length - 1)]);
    if (this.timer && this.timer.unref) this.timer.unref();
  };

  GatewayPower.prototype.setActive = function (active) {
    const next = Boolean(active);
    if (next === this.active) return;
    this.active = next;
    this.listen();
  };

  GatewayPower.prototype.stop = function () {
    this.close();
  };

  // ---- Mock registration ----------------------------------------------------

  let registeredFactory = null;
  let MockCtor = null;

  function registerMock(factory) {
    if (typeof factory !== "function") throw new TypeError("Power mock factory must be a function");
    registeredFactory = factory;
    MockCtor = null;
    (global.ThermiteMocks = global.ThermiteMocks || {}).powerBackend = factory;
  }

  function mockPowerCtor() {
    if (MockCtor) return MockCtor;
    const mocks = global.ThermiteMocks || null;
    const factory = registeredFactory || (mocks && (mocks.powerBackend || mocks.power));
    if (!factory) {
      throw new Error("The sample power backend is not loaded. Open the page with ?backend=mock, which loads power-backend-mock.js.");
    }
    MockCtor = factory({
      problem: problem,
      listeners: attachListeners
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

    if (!useMock) return new GatewayPower(config);
    const Ctor = mockPowerCtor();
    return new Ctor(Object.assign({}, config, { guest: isGuestRequested(config, access) }));
  }

  const api = {
    REOPEN_MS: REOPEN_MS,
    MESSAGES: MESSAGES,
    problem: problem,
    registerMock: registerMock,
    GatewayPower: GatewayPower,
    get MockPower() { return mockPowerCtor(); },
    create: create
  };

  global.PowerBackend = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
