/*
 * Fictional sample appliances backend for previews (?backend=mock),
 * terminal --mock, and tests. Zero private hostnames, IPs, keys, or real rooms.
 *
 * Appliances:
 *   - Kitchen Fridge (CBNsda 5753, COMBI):
 *       Zone 0 Fridge:  38°F / 38°F [34..45], SuperCool, HydroBreeze MEDIUM
 *       Zone 1 Freezer:  0°F /  0°F [-15..5], SuperFrost, IceMaker ON
 *       Modes: PartyMode, NightMode
 *   - Cellar Wine (WTb 4212, WINE):
 *       Zone 0 Upper: 55°F / 55°F [41..68]
 *       Zone 1 Lower: 46°F / 46°F [41..68]
 *       Modes: PresentationLight 2 / 4
 */
(function (global) {
  "use strict";

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function makeFactory(kit) {
    const { problem, listeners, debouncer } = kit;

    function buildInitialState(nowMs) {
      const updated = new Date(nowMs).toISOString();
      const appliances = [
        {
          id: "kitchen_fridge",
          label: "Kitchen Fridge",
          room: "kitchen",
          room_label: "Kitchen",
          kind: "fridge",
          provider: "liebherr_cloud",
          model: "CBNsda 5753",
          device_type: "COMBI",
          scale: "F",
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          helper_error: null,
          writes_enabled: true,
          write_state: "confirmed",
          received_at: updated,
          zones: [
            {
              zone_id: 0,
              position: "top",
              name: "Fridge",
              label: "Fridge",
              kind: "fridge",
              temp: 38,
              target: 38,
              min: 34,
              max: 45,
              unit: "F",
              raw_unit: "\u00b0F",
              supercool: false,
              superfrost: null,
              icemaker: null,
              icemaker_modes: [],
              hydrobreeze: "MEDIUM",
              hydrobreeze_modes: ["OFF", "LOW", "MEDIUM", "HIGH"],
              biofreshplus: null,
              biofreshplus_modes: [],
              autodoor: null,
              alarm: null
            },
            {
              zone_id: 1,
              position: "bottom",
              name: "Freezer",
              label: "Freezer",
              kind: "freezer",
              temp: 0,
              target: 0,
              min: -15,
              max: 5,
              unit: "F",
              raw_unit: "\u00b0F",
              supercool: null,
              superfrost: false,
              icemaker: "ON",
              has_max_ice: true,
              icemaker_modes: ["OFF", "ON", "MAX_ICE"],
              hydrobreeze: null,
              hydrobreeze_modes: [],
              biofreshplus: null,
              biofreshplus_modes: [],
              autodoor: null,
              alarm: null
            }
          ],
          toggles: {
            partymode: false,
            nightmode: false
          },
          lights: [],
          modes: {
            partymode: false,
            nightmode: false,
            presentationlight: null,
            presentationlight_max: null
          },
          capabilities: [
            "temperature",
            "supercool",
            "superfrost",
            "icemaker",
            "hydrobreeze",
            "partymode",
            "nightmode"
          ],
          alarms: []
        },
        {
          id: "cellar_wine",
          label: "Cellar Wine",
          room: "cellar",
          room_label: "Cellar",
          kind: "wine_cooler",
          provider: "liebherr_cloud",
          model: "WTb 4212",
          device_type: "WINE",
          scale: "F",
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          helper_error: null,
          writes_enabled: true,
          write_state: "confirmed",
          received_at: updated,
          zones: [
            {
              zone_id: 0,
              position: "top",
              name: "Upper",
              label: "Upper",
              kind: "wine",
              temp: 55,
              target: 55,
              min: 41,
              max: 68,
              unit: "F",
              raw_unit: "\u00b0F",
              supercool: null,
              superfrost: null,
              icemaker: null,
              icemaker_modes: [],
              hydrobreeze: null,
              hydrobreeze_modes: [],
              biofreshplus: null,
              biofreshplus_modes: [],
              autodoor: null,
              alarm: null
            },
            {
              zone_id: 1,
              position: "bottom",
              name: "Lower",
              label: "Lower",
              kind: "wine",
              temp: 46,
              target: 46,
              min: 41,
              max: 68,
              unit: "F",
              raw_unit: "\u00b0F",
              supercool: null,
              superfrost: null,
              icemaker: null,
              icemaker_modes: [],
              hydrobreeze: null,
              hydrobreeze_modes: [],
              biofreshplus: null,
              biofreshplus_modes: [],
              autodoor: null,
              alarm: null
            }
          ],
          toggles: {},
          lights: [{ name: "presentationlight", target: 2, max: 4 }],
          modes: {
            partymode: null,
            nightmode: null,
            presentationlight: 2,
            presentationlight_max: 4
          },
          capabilities: [
            "temperature",
            "presentationlight"
          ],
          alarms: []
        }
      ];

      const providers = {
        liebherr_cloud: {
          helper_reachable: true,
          configured: true,
          key_hint: "lh_***7f2a",
          auth_circuit_open: false,
          last_error: null,
          devices_commissioned: ["kitchen_fridge", "cellar_wine"],
          uncommissioned_devices: [],
          needs_auth: false,
          needs_sync: false
        }
      };

      return { units: "F", appliances, providers };
    }

    function maskKey(raw) {
      const s = String(raw || "").trim();
      if (s.length <= 6) return "***" + s.slice(-2);
      return s.slice(0, 3) + "***" + s.slice(-4);
    }

    function MockAppliances(settings) {
      const config = settings || {};
      listeners(this);
      this.mock = true;
      this.latency = config.latency != null ? Number(config.latency) : 30;
      this.now = config.now || (() => Date.now());
      this.later = config.setTimeout || ((callback, ms) => global.setTimeout(callback, ms));
      this.cancel = config.clearTimeout || ((handle) => global.clearTimeout(handle));
      this.guestReadOnly = config.guest === true;
      this.active = config.active !== false;
      this.wanted = false;
      this.sent = [];
      this._state = buildInitialState(this.now());
      debouncer(this);
    }

    MockAppliances.prototype._permissions = function () {
      if (this.guestReadOnly) {
        return { can_read: true, can_control: false, can_manage: false };
      }
      return { can_read: true, can_control: true, can_manage: true };
    };

    MockAppliances.prototype._requireControl = function () {
      if (this.guestReadOnly) {
        throw problem("forbidden", 403, "Read-only \u00b7 Sign in on HTTPS to adjust appliances.");
      }
    };

    MockAppliances.prototype._requireManage = function () {
      if (this.guestReadOnly) {
        throw problem("forbidden", 403, "Administrator access is required to manage Liebherr Cloud.");
      }
    };

    MockAppliances.prototype._answer = function (work) {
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

    MockAppliances.prototype._findAppliance = function (id) {
      return this._state.appliances.find((a) => a.id === id) || null;
    };

    MockAppliances.prototype._findZone = function (app, zoneId) {
      if (!app || !Array.isArray(app.zones)) return null;
      return app.zones.find((z) => String(z.zone_id) === String(zoneId)) || null;
    };

    MockAppliances.prototype.snapshot = function () {
      return deepClone({
        version: 1,
        units: this._state.units,
        permissions: this._permissions(),
        devices: this._state.appliances,
        appliances: this._state.appliances,
        providers: this._state.providers
      });
    };

    MockAppliances.prototype._broadcast = function (type) {
      if (this.wanted && this.active) {
        this.emit({ type: type || "update", appliances: this.snapshot() });
      }
    };

    MockAppliances.prototype.overview = function () {
      return this._answer(() => this.snapshot());
    };

    MockAppliances.prototype.history = function (windowSpec) {
      const win = windowSpec || "24h";
      return this._answer(() => {
        const nowSec = Math.floor(this.now() / 1000);
        const points = 49;
        const stepSec = 1800; // 30m over 24h
        const startSec = nowSec - (points - 1) * stepSec;
        const out = {};
        const devicesOut = {};

        this._state.appliances.forEach((app, aIdx) => {
          const zoneMap = {};
          (app.zones || []).forEach((z, zIdx) => {
            const tempSeries = [];
            const targetSeries = [];
            const baseTgt = Number.isFinite(Number(z.target)) ? Number(z.target) : Number(z.temp || 40);
            const amp = z.kind === "wine" ? 0.35 : 0.65;
            const phase = (aIdx * 1.7 + zIdx * 2.1);
            for (let i = 0; i < points; i += 1) {
              const ts = startSec + i * stepSec;
              // Deterministic slight compressor ripple + gentle door-open bump around -6h on fridge
              const wave = Math.sin(i * 0.55 + phase) * amp;
              const bump = (app.id === "kitchen_fridge" && z.zone_id === 0 && i >= 35 && i <= 37) ? 1.4 : 0;
              const val = i === points - 1 && Number.isFinite(Number(z.temp))
                ? Number(z.temp)
                : Number((baseTgt + wave + bump).toFixed(1));
              tempSeries.push([ts, val]);
              targetSeries.push([ts, baseTgt]);
            }
            zoneMap[String(z.zone_id)] = { temp: tempSeries, target: targetSeries };
          });
          out[app.id] = { zones: zoneMap };
          devicesOut[app.id] = zoneMap;
        });

        return { version: 1, window: win, units: this._state.units, devices: devicesOut, appliances: out };
      });
    };

    MockAppliances.prototype.command = function (applianceId, payload) {
      const req = deepClone(payload || {});
      this.sent.push(["command", applianceId, req]);
      return this._answer(() => {
        this._requireControl();
        const app = this._findAppliance(applianceId);
        if (!app) throw problem("unknown_appliance", 404);
        if (app.writes_enabled === false) throw problem("appliance_readonly", 403);
        if (app.online === false || app.status === "offline") throw problem("appliance_offline", 503);

        const action = String(req.control || req.action || "").toLowerCase();
        const nowIso = new Date(this.now()).toISOString();

        if (action === "set_target" || action === "temperature" || action === "set_temperature") {
          const z = this._findZone(app, req.zone_id);
          if (!z) throw problem("unknown_zone", 404);
          const next = Number(req.target !== undefined ? req.target : req.value);
          if (!Number.isFinite(next)) throw problem("invalid_command", 400);
          if ((z.min != null && next < z.min) || (z.max != null && next > z.max)) {
            throw problem("appliance_limit_clamped", 400);
          }
          z.target = next;
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "supercool" || action === "set_supercool") {
          const z = req.zone_id !== undefined
            ? this._findZone(app, req.zone_id)
            : (app.zones || []).find((item) => item.supercool !== null && item.supercool !== undefined);
          if (!z || z.supercool === null || z.supercool === undefined) throw problem("unsupported_capability", 400);
          z.supercool = Boolean(req.value);
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "superfrost" || action === "set_superfrost") {
          const z = req.zone_id !== undefined
            ? this._findZone(app, req.zone_id)
            : (app.zones || []).find((item) => item.superfrost !== null && item.superfrost !== undefined);
          if (!z || z.superfrost === null || z.superfrost === undefined) throw problem("unsupported_capability", 400);
          z.superfrost = Boolean(req.value);
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "icemaker" || action === "set_icemaker") {
          const z = req.zone_id !== undefined
            ? this._findZone(app, req.zone_id)
            : (app.zones || []).find((item) => Array.isArray(item.icemaker_modes) && item.icemaker_modes.length > 0);
          const mode = String(req.mode !== undefined ? req.mode : (req.value || "")).toUpperCase();
          if (!z || !Array.isArray(z.icemaker_modes) || !z.icemaker_modes.includes(mode)) {
            throw problem("invalid_command", 400);
          }
          z.icemaker = mode;
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "hydrobreeze" || action === "set_hydrobreeze") {
          const z = req.zone_id !== undefined
            ? this._findZone(app, req.zone_id)
            : (app.zones || []).find((item) => Array.isArray(item.hydrobreeze_modes) && item.hydrobreeze_modes.length > 0);
          const mode = String(req.mode !== undefined ? req.mode : (req.value || "")).toUpperCase();
          if (!z || !Array.isArray(z.hydrobreeze_modes) || !z.hydrobreeze_modes.includes(mode)) {
            throw problem("invalid_command", 400);
          }
          z.hydrobreeze = mode;
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "biofreshplus" || action === "set_biofreshplus") {
          const z = req.zone_id !== undefined
            ? this._findZone(app, req.zone_id)
            : (app.zones || []).find((item) => Array.isArray(item.biofreshplus_modes) && item.biofreshplus_modes.length > 0);
          const mode = String(req.mode !== undefined ? req.mode : (req.value || ""));
          const modes = (z && (z.biofreshplus_modes || z.supported_modes)) || [];
          if (!z || !modes.includes(mode)) {
            throw problem("invalid_command", 400);
          }
          z.biofreshplus = mode;
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "autodoor" || action === "set_autodoor") {
          const z = req.zone_id !== undefined
            ? this._findZone(app, req.zone_id)
            : (app.zones || []).find((item) => item.autodoor !== null && item.autodoor !== undefined);
          if (!z || z.autodoor === null || z.autodoor === undefined) throw problem("unsupported_capability", 400);
          z.autodoor = req.action === "open" ? true : (req.action === "close" ? false : Boolean(req.value));
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "partymode" || action === "set_partymode") {
          if (!app.modes || app.modes.partymode === null || app.modes.partymode === undefined) {
            throw problem("unsupported_capability", 400);
          }
          app.modes.partymode = Boolean(req.value);
          if (app.toggles) app.toggles.partymode = Boolean(req.value);
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "nightmode" || action === "set_nightmode") {
          if (!app.modes || app.modes.nightmode === null || app.modes.nightmode === undefined) {
            throw problem("unsupported_capability", 400);
          }
          app.modes.nightmode = Boolean(req.value);
          if (app.toggles) app.toggles.nightmode = Boolean(req.value);
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else if (action === "presentationlight" || action === "set_presentationlight") {
          if (!app.modes || app.modes.presentationlight === null || app.modes.presentationlight === undefined) {
            throw problem("unsupported_capability", 400);
          }
          const level = Math.round(Number(req.target !== undefined ? req.target : req.value));
          const max = Number(app.modes.presentationlight_max || 4);
          if (!Number.isFinite(level) || level < 0 || level > max) {
            throw problem("appliance_limit_clamped", 400);
          }
          app.modes.presentationlight = level;
          if (Array.isArray(app.lights) && app.lights[0]) app.lights[0].target = level;
          app.write_state = "confirmed";
          app.received_at = nowIso;
        } else {
          throw problem("invalid_command", 400);
        }

        this._broadcast("update");
        return { accepted: true, appliance: deepClone(app) };
      });
    };

    MockAppliances.prototype.refresh = function (applianceId) {
      this.sent.push(["refresh", applianceId]);
      return this._answer(() => {
        const app = this._findAppliance(applianceId);
        if (!app) throw problem("unknown_appliance", 404);
        app.received_at = new Date(this.now()).toISOString();
        this._broadcast("update");
        return { ok: true, appliance: deepClone(app) };
      });
    };

    MockAppliances.prototype.liebherrAuth = function () {
      return this._answer(() => {
        this._requireManage();
        return deepClone(this._state.providers.liebherr_cloud);
      });
    };

    MockAppliances.prototype.liebherrSaveAuth = function (payload) {
      const hasKey = Boolean(payload && typeof payload.api_key === "string" && payload.api_key.trim());
      this.sent.push(["liebherrSaveAuth", { has_key: hasKey, verify: payload ? payload.verify !== false : true }]);
      return this._answer(() => {
        this._requireManage();
        const key = payload && typeof payload.api_key === "string" ? payload.api_key.trim() : "";
        if (key.length < 8) throw problem("invalid_command", 400, "Enter a valid Liebherr HomeAPI key (at least 8 characters).");
        if (key === "invalid_key" || key === "wrong_key") throw problem("liebherr_auth_failed", 422);
        const prov = this._state.providers.liebherr_cloud;
        prov.helper_reachable = true;
        prov.configured = true;
        prov.key_hint = maskKey(key);
        prov.auth_circuit_open = false;
        prov.last_error = null;
        prov.needs_auth = false;
        const result = Object.assign({}, deepClone(prov), {
          verified: payload.verify !== false,
          devices_discovered: this._state.appliances.length + (prov.uncommissioned_devices || []).length
        });
        this._broadcast("update");
        return result;
      });
    };

    MockAppliances.prototype.liebherrDiscover = function (payload) {
      this.sent.push(["liebherrDiscover", deepClone(payload || {})]);
      return this._answer(() => {
        this._requireManage();
        const prov = this._state.providers.liebherr_cloud;
        if (!prov.configured) throw problem("liebherr_auth_required", 400);
        const devices = this._state.appliances.map((a) => ({
          id: a.id,
          label: a.label,
          model: a.model,
          device_type: a.device_type,
          commissioned: true
        }));
        return { ok: true, devices };
      });
    };

    MockAppliances.prototype.liebherrSync = function (opts) {
      const cfg = deepClone(opts || {});
      this.sent.push(["liebherrSync", cfg]);
      return this._answer(() => {
        this._requireManage();
        const prov = this._state.providers.liebherr_cloud;
        if (!prov.configured) throw problem("liebherr_auth_required", 400);
        const dry = Boolean(cfg.dry_run);
        const pending = Array.isArray(prov.uncommissioned_devices) ? prov.uncommissioned_devices.slice() : [];
        const changed = [];
        if (!dry && pending.length) {
          pending.forEach((devId) => {
            if (!prov.devices_commissioned.includes(devId)) prov.devices_commissioned.push(devId);
            changed.push(devId);
          });
          prov.uncommissioned_devices = [];
          prov.needs_sync = false;
          this._broadcast("update");
        }
        const devices = this._state.appliances.map((a) => ({
          appliance: a.id,
          label: a.label,
          action: changed.includes(a.id) ? "commissioned" : "unchanged",
          zone_count: (a.zones || []).length,
          writes_enabled: a.writes_enabled !== false
        })).concat(changed.filter((id) => !this._findAppliance(id)).map((id) => ({
          appliance: id,
          label: id,
          action: "commissioned",
          zone_count: 1,
          writes_enabled: true
        })));
        return { ok: true, dry_run: dry, changed, devices };
      });
    };

    MockAppliances.prototype.open = function () {
      this.wanted = true;
      this.listen();
    };

    MockAppliances.prototype.close = function () {
      this.wanted = false;
    };

    MockAppliances.prototype.listen = function () {
      if (!this.wanted || !this.active) return;
      const emitSnap = () => {
        if (!this.wanted || !this.active) return;
        this.emit({ type: "connection", connected: true });
        this.emit({ type: "snapshot", appliances: this.snapshot() });
      };
      if (this.latency <= 0) emitSnap();
      else {
        const timer = this.later(emitSnap, this.latency);
        if (timer && timer.unref) timer.unref();
      }
    };

    MockAppliances.prototype.setActive = function (active) {
      const next = Boolean(active);
      if (next === this.active) return;
      this.active = next;
      this.listen();
    };

    MockAppliances.prototype.stop = function () {
      this.cancelPending();
      this.close();
    };

    // ---- Simulation helpers for tests & demos --------------------------------

    MockAppliances.prototype.setGuestReadOnly = function (flag) {
      this.guestReadOnly = Boolean(flag);
      this._broadcast("update");
    };

    MockAppliances.prototype.simulateFault = function (applianceId, patch) {
      const app = this._findAppliance(applianceId);
      if (!app) return;
      Object.assign(app, patch || {});
      app.received_at = new Date(this.now()).toISOString();
      this._broadcast("update");
    };

    MockAppliances.prototype.simulateZonePatch = function (applianceId, zoneId, patch) {
      const app = this._findAppliance(applianceId);
      const z = this._findZone(app, zoneId);
      if (!z) return;
      Object.assign(z, patch || {});
      app.received_at = new Date(this.now()).toISOString();
      this._broadcast("update");
    };

    MockAppliances.prototype.simulateProvider = function (patch) {
      Object.assign(this._state.providers.liebherr_cloud, patch || {});
      this._broadcast("update");
    };

    MockAppliances.prototype.simulateDrop = function () {
      this.emit({ type: "connection", connected: false });
      this.listen();
    };

    return MockAppliances;
  }

  (global.ThermiteMocks = global.ThermiteMocks || {}).appliancesBackend = makeFactory;
  if (global.AppliancesBackend && typeof global.AppliancesBackend.registerMock === "function") {
    global.AppliancesBackend.registerMock(makeFactory);
  }
  if (typeof module !== "undefined" && module.exports) module.exports = makeFactory;
})(globalThis);
