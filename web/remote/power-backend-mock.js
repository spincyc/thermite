/*
 * Fictional sample power backend for previews (?backend=mock), terminal
 * --mock, and tests. Uses RFC 5737 documentation IPs and fictional devices
 * only — zero private hostnames, IPs, MACs, or keys.
 */
(function (global) {
  "use strict";

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function makeFactory(kit) {
    const { problem, listeners } = kit;

    function buildInitialState(nowMs) {
      const updated = new Date(nowMs).toISOString();
      const devices = [
        {
          id: "dock_aerator",
          label: "Dock Aerator",
          room: "dock",
          room_label: "Boat Dock",
          kind: "smart_plug",
          model: "Smart Plug",
          provider: "tuya_local",
          version: "3.5",
          ip: "192.0.2.41",
          product_key: "exampleprod01",
          gw_id_hint: "eb01...9a01",
          key_configured: true,
          commissioned: true,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          error: null,
          load_warning: null,
          expected_min_watts: 250,
          expected_max_watts: 900,
          write_state: "confirmed",
          writes_enabled: true,
          received_at: updated,
          last_attempt_at: updated,
          last_write_at: updated,
          time_basis: "local_lan_poll",
          switch_on: true,
          power_watts: 540.4,
          current_amps: 4.52,
          voltage_volts: 119.8,
          energy_kwh: 18.42,
          metered: true
        },
        {
          id: "patio_fountain",
          label: "Patio Fountain",
          room: "patio",
          room_label: "Patio",
          kind: "smart_plug",
          model: "Smart Plug",
          provider: "tuya_local",
          version: "3.5",
          ip: "192.0.2.42",
          product_key: "exampleprod02",
          gw_id_hint: "eb02...9a02",
          key_configured: true,
          commissioned: true,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          error: null,
          load_warning: null,
          expected_min_watts: null,
          expected_max_watts: null,
          write_state: "idle",
          writes_enabled: true,
          received_at: updated,
          last_attempt_at: updated,
          last_write_at: null,
          time_basis: "local_lan_poll",
          switch_on: false,
          power_watts: null,
          current_amps: null,
          voltage_volts: null,
          energy_kwh: null,
          metered: false
        }
      ];
      return { devices };
    }

    function MockPower(settings) {
      const config = settings || {};
      listeners(this);
      this.mock = true;
      this.latency = config.latency != null ? Number(config.latency) : 30;
      this.now = config.now || (() => Date.now());
      this.later = config.setTimeout || ((cb, ms) => global.setTimeout(cb, ms));
      this.cancel = config.clearTimeout || ((id) => global.clearTimeout(id));
      this.guestReadOnly = config.guest === true;
      this.active = config.active !== false;
      this.wanted = false;
      this.sent = [];
      this._state = buildInitialState(this.now());
    }

    MockPower.prototype._permissions = function () {
      if (this.guestReadOnly) {
        return { can_read: true, can_control: false, can_manage: false };
      }
      return { can_read: true, can_control: true, can_manage: true };
    };

    MockPower.prototype._requireControl = function () {
      if (this.guestReadOnly) {
        throw problem("forbidden", 403, "Read-only \u00b7 Sign in on HTTPS to switch smart plugs.");
      }
    };

    MockPower.prototype._requireManage = function () {
      if (this.guestReadOnly) {
        throw problem("forbidden", 403, "Administrator access is required to commission smart plugs.");
      }
    };

    MockPower.prototype._answer = function (work) {
      return new Promise((resolve, reject) => {
        const run = () => {
          try { resolve(work()); } catch (err) { reject(err); }
        };
        if (this.latency <= 0) {
          run();
          return;
        }
        const timer = this.later(run, this.latency);
        if (timer && timer.unref) timer.unref();
      });
    };

    MockPower.prototype._find = function (id) {
      return this._state.devices.find((d) => d.id === id) || null;
    };

    MockPower.prototype._providerStatus = function () {
      const commissioned = this._state.devices.filter((d) => d.commissioned).map((d) => d.id);
      const uncommissioned = this._state.devices.filter((d) => !d.commissioned).map((d) => d.id);
      return {
        helper_reachable: true,
        devices_commissioned: commissioned,
        uncommissioned_devices: uncommissioned,
        needs_commission: uncommissioned.length > 0
      };
    };

    MockPower.prototype.snapshot = function () {
      const perms = this._permissions();
      const out = {
        version: 1,
        permissions: perms,
        devices: this._state.devices
      };
      if (perms.can_manage) {
        out.providers = { tuya_local: this._providerStatus() };
      }
      return deepClone(out);
    };

    MockPower.prototype._broadcast = function (type) {
      if (this.wanted && this.active) {
        this.emit({ type: type || "update", power: this.snapshot() });
      }
    };

    MockPower.prototype.overview = function () {
      return this._answer(() => this.snapshot());
    };

    MockPower.prototype.history = function (windowSpec) {
      const win = windowSpec || "24h";
      return this._answer(() => {
        const nowSec = Math.floor(this.now() / 1000);
        const points = 49;
        const stepSec = 1800;
        const startSec = nowSec - (points - 1) * stepSec;
        const devicesOut = {};
        this._state.devices.forEach((dev, idx) => {
          const sw = [];
          const watts = [];
          for (let i = 0; i < points; i += 1) {
            const ts = startSec + i * stepSec;
            const on = i === points - 1 ? (dev.switch_on ? 1 : 0) : ((i + idx * 5) % 12 < 8 ? 1 : 0);
            sw.push([ts, on]);
            if (dev.metered) {
              const base = on ? 535 + Math.sin(i * 0.4) * 12 : 0.4;
              watts.push([ts, Number(base.toFixed(1))]);
            }
          }
          devicesOut[dev.id] = { switch_on: sw, power_watts: watts };
        });
        return { version: 1, window: win, start: startSec, end: nowSec, step: stepSec, devices: devicesOut };
      });
    };

    MockPower.prototype.command = function (deviceId, payload) {
      const req = deepClone(payload || {});
      this.sent.push(["command", deviceId, req]);
      return this._answer(() => {
        this._requireControl();
        const dev = this._find(deviceId);
        if (!dev) throw problem("unknown_power_device", 404);
        if (dev.writes_enabled === false) throw problem("power_forbidden", 403);
        if (!dev.commissioned) throw problem("tuya_commission_failed", 409);
        if (!dev.online) throw problem("power_unavailable", 503);
        const raw = req.state !== undefined ? String(req.state).toUpperCase()
          : (typeof req.value === "boolean" ? (req.value ? "ON" : "OFF") : String(req.value || "").toUpperCase());
        if (raw !== "ON" && raw !== "OFF") throw problem("invalid_command", 400);
        const nowIso = new Date(this.now()).toISOString();
        dev.switch_on = raw === "ON";
        if (dev.metered) {
          dev.power_watts = dev.switch_on ? 540.4 : 0.4;
          dev.current_amps = dev.switch_on ? 4.52 : 0.01;
        }
        dev.write_state = "confirmed";
        dev.last_write_at = nowIso;
        dev.received_at = nowIso;
        this._broadcast("update");
        return { accepted: true, device: deviceId, write_state: "confirmed", state: deepClone(dev) };
      });
    };

    MockPower.prototype.refresh = function (deviceId) {
      this.sent.push(["refresh", deviceId]);
      return this._answer(() => {
        this._requireControl();
        const dev = this._find(deviceId);
        if (!dev) throw problem("unknown_power_device", 404);
        dev.received_at = new Date(this.now()).toISOString();
        this._broadcast("update");
        return { accepted: true, device: deviceId, throttled: false, state: deepClone(dev) };
      });
    };

    MockPower.prototype.tuyaDiscover = function (payload) {
      this.sent.push(["tuyaDiscover", deepClone(payload || {})]);
      return this._answer(() => {
        this._requireManage();
        return {
          ok: true,
          devices: this._state.devices.map((d) => ({
            ip: d.ip,
            version: d.version,
            product_key: d.product_key,
            gw_id_hint: d.gw_id_hint
          }))
        };
      });
    };

    MockPower.prototype.tuyaCommission = function (payload) {
      const req = payload || {};
      this.sent.push(["tuyaCommission", { device_id: req.device_id, ip: req.ip, version: req.version, verify: req.verify !== false }]);
      return this._answer(() => {
        this._requireManage();
        const key = String(req.local_key || "").trim();
        if (key.length !== 16) throw problem("tuya_commission_failed", 400);
        if (key === "0000000000000000") throw problem("tuya_auth_failed", 422);
        const dev = this._find(req.device_id);
        if (dev) {
          dev.commissioned = true;
          dev.key_configured = true;
          dev.online = true;
          dev.status = "ok";
          dev.error = null;
          dev.received_at = new Date(this.now()).toISOString();
          this._broadcast("update");
        }
        return { ok: true, verified: req.verify !== false, device: dev ? deepClone(dev) : null };
      });
    };

    MockPower.prototype.tuyaSync = function (payload) {
      this.sent.push(["tuyaSync", deepClone(payload || {})]);
      return this._answer(() => {
        this._requireManage();
        return { ok: true, synced: this._state.devices.map((d) => d.id), devices: deepClone(this._state.devices) };
      });
    };

    MockPower.prototype.open = function () {
      this.wanted = true;
      this.listen();
    };

    MockPower.prototype.close = function () {
      this.wanted = false;
    };

    MockPower.prototype.listen = function () {
      if (!this.wanted || !this.active) return;
      const emitSnap = () => {
        if (!this.wanted || !this.active) return;
        this.emit({ type: "connection", connected: true });
        this.emit({ type: "snapshot", power: this.snapshot() });
      };
      if (this.latency <= 0) emitSnap();
      else {
        const timer = this.later(emitSnap, this.latency);
        if (timer && timer.unref) timer.unref();
      }
    };

    MockPower.prototype.setActive = function (active) {
      const next = Boolean(active);
      if (next === this.active) return;
      this.active = next;
      this.listen();
    };

    MockPower.prototype.stop = function () {
      this.close();
    };

    MockPower.prototype.setGuestReadOnly = function (flag) {
      this.guestReadOnly = Boolean(flag);
      this._broadcast("update");
    };

    MockPower.prototype.simulateFault = function (deviceId, patch) {
      const dev = this._find(deviceId);
      if (!dev) return;
      Object.assign(dev, patch || {});
      dev.received_at = new Date(this.now()).toISOString();
      this._broadcast("update");
    };

    return MockPower;
  }

  (global.ThermiteMocks = global.ThermiteMocks || {}).powerBackend = makeFactory;
  if (global.PowerBackend && typeof global.PowerBackend.registerMock === "function") {
    global.PowerBackend.registerMock(makeFactory);
  }
  if (typeof module !== "undefined" && module.exports) module.exports = makeFactory;
})(globalThis);
