/*
 * Fictional multi-building sample climate backend for previews (?backend=mock),
 * terminal --mock, and tests. Zero private hostnames, IPs, MACs, or real rooms.
 *
 * Buildings:
 *   - Main House (Tekmar 403 plant: Boiler 1 65% firing, Mix 1 108°F, DHW 128°F/130°F,
 *     Outdoor 24°F, Outdoor Reset Curve; 5 zones including heavy_slab + hardwood at
 *     Floor 78.8°/80° Max, light_radiant + tile, baseboard, active hold, locked zone)
 *   - Guest House (Vacant 56°F freeze-guard preset, 2 zones, upcoming "Weekend Guests"
 *     dated event with 18h Arrival Pre-Heat)
 */
(function (global) {
  "use strict";

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function makeFactory(kit) {
    const { problem, listeners, debouncer, normalizeApplyArgs } = kit;

    function isoOffset(nowMs, deltaMs) {
      return new Date(nowMs + deltaMs).toISOString();
    }

    function slugify(name) {
      return String(name || "")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "_")
        .replace(/^_+|_+$/g, "")
        .slice(0, 48) || "preset_" + Math.floor(Math.random() * 10000);
    }

    function buildInitialState(nowMs) {
      const updated = new Date(nowMs).toISOString();
      const holdUntil = isoOffset(nowMs, 2 * 3600 * 1000);
      const eveningAt = isoOffset(nowMs, 3 * 3600 * 1000);
      const eventStart = isoOffset(nowMs, 48 * 3600 * 1000);
      const eventEnd = isoOffset(nowMs, 96 * 3600 * 1000);
      const guestPreheatAt = isoOffset(nowMs, 30 * 3600 * 1000);

      const buildings = [
        {
          id: "main_house",
          label: "Main House",
          provider: "tekmar_403",
          online: true,
          stale: false,
          status: "ok",
          updated_at: updated,
          time_basis: "utc",
          outdoor_temp: 24.0,
          active_preset: "home",
          active_preset_label: "Home",
          drifted_count: 1,
          scene: 1,
          scenes: ["Home", "Away", "Sleep", "Vacation"],
          zone_ids: ["great_room", "kitchen", "primary_suite", "primary_bath", "study"],
          plant: {
            controller: "Tekmar 403 House Control",
            model: "403",
            version: "2.14",
            outdoor_temp: 24.0,
            dhw_priority: false,
            wwsd: false,
            loops: [
              {
                name: "Mix 1 (Main Slabs)",
                demand: true,
                supply: 108.0,
                return: 96.4,
                target: 110.0,
                delta_t: 11.6,
                output_pct: 58,
                pump: true
              },
              {
                name: "Mix 2 (Upper Radiant)",
                demand: true,
                supply: 118.5,
                return: 105.0,
                target: 120.0,
                delta_t: 13.5,
                output_pct: 72,
                pump: true
              },
              {
                name: "Direct Baseboard",
                demand: false,
                supply: 146.2,
                return: 134.8,
                target: 152.0,
                delta_t: 11.4,
                output_pct: 0,
                pump: false
              }
            ],
            boilers: [
              {
                name: "Boiler Plant",
                type: "modulating",
                demand: true,
                status: "firing",
                supply: 148.0,
                target: 152.0,
                output_pct: 65,
                pump: true,
                runtime_hr: 1482,
                runtime_basis: "season"
              },
              {
                name: "Boiler 2 (Lag)",
                type: "modulating",
                demand: false,
                status: "standby",
                supply: 132.0,
                target: 152.0,
                output_pct: 0,
                pump: false,
                runtime_hr: 1390,
                runtime_basis: "season"
              }
            ],
            tanks: [
              {
                name: "Indirect DHW",
                demand: false,
                temp: 128.0,
                target: 130.0,
                pump: false
              }
            ],
            reset_curve: {
              design_indoor: 70,
              design_outdoor: 5,
              design_supply: 165,
              boil_min: 110,
              boil_max: 180
            },
            errors: [],
            alerts: [0, 0, 0]
          }
        },
        {
          id: "guest_house",
          label: "Guest House",
          provider: "tekmar_invita",
          online: true,
          stale: false,
          status: "ok",
          updated_at: updated,
          time_basis: "utc",
          outdoor_temp: 24.0,
          active_preset: "guest_vacant",
          active_preset_label: "Guest Vacant",
          drifted_count: 0,
          scene: 2,
          scenes: ["Occupied", "Vacant", "Freeze Guard"],
          zone_ids: ["guest_living", "guest_bedroom"],
          plant: {
            controller: "Guest House Combi",
            model: "564",
            version: "1.8",
            outdoor_temp: 24.0,
            dhw_priority: false,
            wwsd: false,
            loops: [
              {
                name: "Guest Radiant",
                demand: false,
                supply: 88.0,
                return: 84.5,
                target: 92.0,
                delta_t: 3.5,
                output_pct: 0,
                pump: false
              }
            ],
            boilers: [
              {
                name: "Guest Combi Boiler",
                type: "modulating",
                demand: false,
                status: "idle",
                supply: 94.0,
                target: 100.0,
                output_pct: 0,
                pump: false,
                runtime_hr: 412,
                runtime_basis: "season"
              }
            ],
            tanks: [
              {
                name: "Guest DHW Standby",
                demand: false,
                temp: 118.0,
                target: 120.0,
                pump: false
              }
            ],
            reset_curve: {
              design_indoor: 68,
              design_outdoor: 5,
              design_supply: 145,
              boil_min: 100,
              boil_max: 165
            },
            errors: [],
            alerts: [0, 0, 0]
          }
        }
      ];

      const zones = [
        {
          id: "great_room",
          building: "main_house",
          room: "great_room",
          label: "Great Room",
          provider: "tekmar_403",
          model: "Tekmar 561",
          address: "bus:1",
          scale: "F",
          step: 1,
          emitter: "heavy_slab",
          flooring: "hardwood",
          air_temp: 69.5,
          floor_temp: 78.8,
          humidity: 41,
          heat_setpoint: 70,
          cool_setpoint: 76,
          floor_setpoint: 80,
          mode: "heat",
          modes: ["heat", "off"],
          demand: true,
          heating: true,
          cooling: false,
          limit_active: "floor_max",
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 50,
          hard_max: 78,
          hard_floor_max: 80,
          participation: "follow",
          schedule_owner: "thermite",
          native_sched: false,
          native_event: null,
          hold: null,
          preset_target: { heat: 70, cool: 76, floor: 80, mode: "heat" },
          drifted: false,
          next_transition: { at: eveningAt, local_time: "17:30", preset: "evening", preset_label: "Evening" }
        },
        {
          id: "kitchen",
          building: "main_house",
          room: "kitchen",
          label: "Kitchen",
          provider: "tekmar_403",
          model: "Tekmar 561",
          address: "bus:2",
          scale: "F",
          step: 1,
          emitter: "light_radiant",
          flooring: "tile",
          air_temp: 68.8,
          floor_temp: 76.2,
          humidity: 43,
          heat_setpoint: 69,
          cool_setpoint: 76,
          floor_setpoint: 82,
          mode: "heat",
          modes: ["heat", "auto", "off"],
          demand: true,
          heating: true,
          cooling: false,
          limit_active: null,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 50,
          hard_max: 80,
          hard_floor_max: 85,
          participation: "follow",
          schedule_owner: "thermite",
          native_sched: false,
          native_event: null,
          hold: null,
          preset_target: { heat: 69, cool: 76, floor: 82, mode: "heat" },
          drifted: false,
          next_transition: { at: eveningAt, local_time: "17:30", preset: "evening", preset_label: "Evening" }
        },
        {
          id: "primary_suite",
          building: "main_house",
          room: "primary_suite",
          label: "Primary Suite",
          provider: "tekmar_403",
          model: "Tekmar 561",
          address: "bus:3",
          scale: "F",
          step: 1,
          emitter: "heavy_slab",
          flooring: "hardwood",
          air_temp: 68.4,
          floor_temp: 75.0,
          humidity: 40,
          heat_setpoint: 71,
          cool_setpoint: 75,
          floor_setpoint: 78,
          mode: "heat",
          modes: ["heat", "cool", "auto", "off"],
          demand: true,
          heating: true,
          cooling: false,
          limit_active: null,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 50,
          hard_max: 78,
          hard_floor_max: 80,
          participation: "follow",
          schedule_owner: "thermite",
          native_sched: false,
          native_event: null,
          hold: { kind: "temporary", until: holdUntil, target: 71 },
          preset_target: { heat: 68, cool: 75, floor: 78, mode: "heat" },
          drifted: true,
          next_transition: { at: eveningAt, local_time: "17:30", preset: "evening", preset_label: "Evening" }
        },
        {
          id: "primary_bath",
          building: "main_house",
          room: "primary_bath",
          label: "Primary Bath",
          provider: "tekmar_403",
          model: "Tekmar 557",
          address: "bus:4",
          scale: "F",
          step: 1,
          emitter: "light_radiant",
          flooring: "tile",
          air_temp: 71.2,
          floor_temp: 83.4,
          humidity: 48,
          heat_setpoint: 71,
          cool_setpoint: 78,
          floor_setpoint: 84,
          mode: "heat",
          modes: ["heat", "off"],
          demand: false,
          heating: false,
          cooling: false,
          limit_active: null,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 55,
          hard_max: 82,
          hard_floor_max: 86,
          participation: "independent",
          schedule_owner: "native",
          native_sched: true,
          native_event: "warm_floor",
          hold: null,
          preset_target: { heat: 71, cool: 78, floor: 84, mode: "heat" },
          drifted: false,
          next_transition: null
        },
        {
          id: "study",
          building: "main_house",
          room: "study",
          label: "Study",
          provider: "tekmar_403",
          model: "Tekmar 552",
          address: "bus:5",
          scale: "F",
          step: 1,
          emitter: "baseboard",
          flooring: "carpet",
          air_temp: 68.2,
          floor_temp: null,
          humidity: 39,
          heat_setpoint: 68,
          cool_setpoint: 76,
          floor_setpoint: null,
          mode: "heat",
          modes: ["heat", "cool", "auto", "off"],
          demand: false,
          heating: false,
          cooling: false,
          limit_active: null,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 50,
          hard_max: 80,
          hard_floor_max: null,
          participation: "locked",
          schedule_owner: "observe",
          native_sched: false,
          native_event: null,
          hold: null,
          preset_target: { heat: 68, cool: 76, floor: null, mode: "heat" },
          drifted: false,
          next_transition: null
        },
        {
          id: "guest_living",
          building: "guest_house",
          room: "guest_living",
          label: "Guest Living",
          provider: "tekmar_invita",
          model: "Tekmar 564",
          address: "cloud:gh-1",
          scale: "F",
          step: 1,
          emitter: "heavy_slab",
          flooring: "tile",
          air_temp: 56.4,
          floor_temp: 58.0,
          humidity: 36,
          heat_setpoint: 56,
          cool_setpoint: 80,
          floor_setpoint: 60,
          mode: "heat",
          modes: ["heat", "off"],
          demand: false,
          heating: false,
          cooling: false,
          limit_active: null,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 48,
          hard_max: 78,
          hard_floor_max: 84,
          participation: "follow",
          schedule_owner: "thermite",
          native_sched: false,
          native_event: null,
          hold: null,
          preset_target: { heat: 56, cool: 80, floor: 60, mode: "heat" },
          drifted: false,
          next_transition: { at: guestPreheatAt, local_time: "Fri 18:00", preset: "guest_occupied", preset_label: "Guest Occupied" }
        },
        {
          id: "guest_bedroom",
          building: "guest_house",
          room: "guest_bedroom",
          label: "Guest Bedroom",
          provider: "tekmar_invita",
          model: "Tekmar 564",
          address: "cloud:gh-2",
          scale: "F",
          step: 1,
          emitter: "light_radiant",
          flooring: "hardwood",
          air_temp: 56.1,
          floor_temp: 57.6,
          humidity: 35,
          heat_setpoint: 56,
          cool_setpoint: 80,
          floor_setpoint: 60,
          mode: "heat",
          modes: ["heat", "off"],
          demand: false,
          heating: false,
          cooling: false,
          limit_active: null,
          online: true,
          stale: false,
          has_error: false,
          status: "ok",
          write_state: "confirmed",
          received_at: updated,
          time_basis: "utc",
          hard_min: 48,
          hard_max: 78,
          hard_floor_max: 80,
          participation: "follow",
          schedule_owner: "thermite",
          native_sched: false,
          native_event: null,
          hold: null,
          preset_target: { heat: 56, cool: 80, floor: 60, mode: "heat" },
          drifted: false,
          next_transition: { at: guestPreheatAt, local_time: "Fri 18:00", preset: "guest_occupied", preset_label: "Guest Occupied" }
        }
      ];

      const presets = [
        {
          slug: "morning",
          name: "Morning",
          scope: "main_house",
          revision: 1,
          updated_at: updated,
          targets: {
            great_room: { heat: 70, cool: 76, floor: 79, mode: "heat", include: true },
            kitchen: { heat: 70, cool: 76, floor: 82, mode: "heat", include: true },
            primary_suite: { heat: 69, cool: 75, floor: 78, mode: "heat", include: true },
            primary_bath: { heat: 72, cool: 78, floor: 84, mode: "heat", include: true },
            study: { heat: 68, cool: 76, floor: null, mode: "heat", include: true }
          }
        },
        {
          slug: "home",
          name: "Home",
          scope: "main_house",
          revision: 2,
          updated_at: updated,
          targets: {
            great_room: { heat: 70, cool: 76, floor: 80, mode: "heat", include: true },
            kitchen: { heat: 69, cool: 76, floor: 82, mode: "heat", include: true },
            primary_suite: { heat: 68, cool: 75, floor: 78, mode: "heat", include: true },
            primary_bath: { heat: 71, cool: 78, floor: 84, mode: "heat", include: true },
            study: { heat: 68, cool: 76, floor: null, mode: "heat", include: true }
          }
        },
        {
          slug: "evening",
          name: "Evening",
          scope: "main_house",
          revision: 1,
          updated_at: updated,
          targets: {
            great_room: { heat: 71, cool: 76, floor: 80, mode: "heat", include: true },
            kitchen: { heat: 69, cool: 76, floor: 80, mode: "heat", include: true },
            primary_suite: { heat: 69, cool: 75, floor: 78, mode: "heat", include: true },
            primary_bath: { heat: 71, cool: 78, floor: 83, mode: "heat", include: true },
            study: { heat: 69, cool: 76, floor: null, mode: "heat", include: true }
          }
        },
        {
          slug: "sleep",
          name: "Sleep",
          scope: "main_house",
          revision: 1,
          updated_at: updated,
          targets: {
            great_room: { heat: 68, cool: 76, floor: 76, mode: "heat", include: true },
            kitchen: { heat: 66, cool: 76, floor: 76, mode: "heat", include: true },
            primary_suite: { heat: 67, cool: 74, floor: 75, mode: "heat", include: true },
            primary_bath: { heat: 68, cool: 78, floor: 80, mode: "heat", include: true },
            study: { heat: 65, cool: 76, floor: null, mode: "heat", include: true }
          }
        },
        {
          slug: "away",
          name: "Away",
          scope: "main_house",
          revision: 1,
          updated_at: updated,
          targets: {
            great_room: { heat: 62, cool: 80, floor: 68, mode: "heat", include: true },
            kitchen: { heat: 60, cool: 80, floor: 68, mode: "heat", include: true },
            primary_suite: { heat: 62, cool: 80, floor: 68, mode: "heat", include: true },
            primary_bath: { heat: 62, cool: 80, floor: 70, mode: "heat", include: true },
            study: { heat: 60, cool: 80, floor: null, mode: "heat", include: true }
          }
        },
        {
          slug: "guest_vacant",
          name: "Guest Vacant",
          scope: "guest_house",
          revision: 1,
          updated_at: updated,
          targets: {
            guest_living: { heat: 56, cool: 80, floor: 60, mode: "heat", include: true },
            guest_bedroom: { heat: 56, cool: 80, floor: 60, mode: "heat", include: true }
          }
        },
        {
          slug: "guest_occupied",
          name: "Guest Occupied",
          scope: "guest_house",
          revision: 1,
          updated_at: updated,
          targets: {
            guest_living: { heat: 69, cool: 76, floor: 78, mode: "heat", include: true },
            guest_bedroom: { heat: 68, cool: 75, floor: 76, mode: "heat", include: true }
          }
        },
        {
          slug: "estate_away",
          name: "Estate Away",
          scope: "estate",
          revision: 1,
          updated_at: updated,
          targets: {
            great_room: { heat: 62, cool: 80, floor: 68, mode: "heat", include: true },
            kitchen: { heat: 60, cool: 80, floor: 68, mode: "heat", include: true },
            primary_suite: { heat: 62, cool: 80, floor: 68, mode: "heat", include: true },
            primary_bath: { heat: 62, cool: 80, floor: 70, mode: "heat", include: true },
            study: { heat: 60, cool: 80, floor: null, mode: "heat", include: true },
            guest_living: { heat: 54, cool: 82, floor: 58, mode: "heat", include: true },
            guest_bedroom: { heat: 54, cool: 82, floor: 58, mode: "heat", include: true }
          }
        }
      ];

      const schedules = {
        main_house: {
          building: "main_house",
          enabled: true,
          revision: 3,
          updated_at: updated,
          rules: [
            { id: "mh_wk_morning", days: ["mon", "tue", "wed", "thu", "fri"], time: "06:30", preset: "morning", preheat_minutes: 120 },
            { id: "mh_wk_home", days: ["mon", "tue", "wed", "thu", "fri"], time: "09:00", preset: "home", preheat_minutes: 0 },
            { id: "mh_wk_evening", days: ["mon", "tue", "wed", "thu", "fri"], time: "17:30", preset: "evening", preheat_minutes: 60 },
            { id: "mh_wk_sleep", days: ["mon", "tue", "wed", "thu", "fri"], time: "22:30", preset: "sleep", preheat_minutes: 0 },
            { id: "mh_we_morning", days: ["sat", "sun"], time: "07:30", preset: "morning", preheat_minutes: 120 },
            { id: "mh_we_home", days: ["sat", "sun"], time: "10:00", preset: "home", preheat_minutes: 0 },
            { id: "mh_we_evening", days: ["sat", "sun"], time: "18:00", preset: "evening", preheat_minutes: 60 },
            { id: "mh_we_sleep", days: ["sat", "sun"], time: "23:00", preset: "sleep", preheat_minutes: 0 }
          ]
        },
        guest_house: {
          building: "guest_house",
          enabled: true,
          revision: 1,
          updated_at: updated,
          rules: [
            { id: "gh_vacant", days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], time: "00:00", preset: "guest_vacant", preheat_minutes: 0 }
          ]
        }
      };

      const events = [
        {
          id: "evt_weekend_guests",
          building: "guest_house",
          name: "Weekend Guests",
          preset: "guest_occupied",
          starts_at: eventStart,
          ends_at: eventEnd,
          preheat_hours: 18,
          preheat_preset: "guest_occupied"
        }
      ];

      return { buildings, zones, presets, schedules, events };
    }

    function MockClimate(settings) {
      const config = settings || {};
      listeners(this);
      this.mock = true;
      this.latency = config.latency != null ? Number(config.latency) : 40;
      this.now = config.now || (() => Date.now());
      this.later = config.setTimeout || ((callback, ms) => global.setTimeout(callback, ms));
      this.cancel = config.clearTimeout || ((handle) => global.clearTimeout(handle));
      this.guestReadOnly = config.guest === true;
      this.active = config.active !== false;
      this.wanted = false;
      this.sent = [];
      this._eventSeq = 2;
      this._state = buildInitialState(this.now());
      this._recomputeDerived();
      debouncer(this);
    }

    MockClimate.prototype._permissions = function () {
      if (this.guestReadOnly) {
        return { can_read: true, can_control: false, can_manage: false };
      }
      return { can_read: true, can_control: true, can_manage: true };
    };

    MockClimate.prototype._requireControl = function () {
      if (this.guestReadOnly) throw problem("forbidden", 403, "Read-only · Sign in on HTTPS to adjust climate.");
    };

    MockClimate.prototype._requireManage = function () {
      if (this.guestReadOnly) throw problem("forbidden", 403, "Administrator access is required to manage presets and schedules.");
    };

    MockClimate.prototype._answer = function (work) {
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

    MockClimate.prototype._recomputeDerived = function () {
      const nowIso = new Date(this.now()).toISOString();
      const byBuilding = {};
      this._state.buildings.forEach((b) => {
        b.updated_at = nowIso;
        byBuilding[b.id] = b;
        b.drifted_count = 0;
      });
      this._state.zones.forEach((z) => {
        const pt = z.preset_target;
        const heatDiff = pt && pt.heat != null && z.heat_setpoint != null && Math.abs(z.heat_setpoint - pt.heat) >= 0.5;
        const modeDiff = pt && pt.mode && z.mode !== pt.mode;
        z.drifted = Boolean(z.hold || heatDiff || modeDiff);
        if (z.mode === "off") {
          z.heating = false;
          z.cooling = false;
          z.demand = false;
        } else if (z.mode === "heat" || z.mode === "auto") {
          z.heating = z.air_temp != null && z.heat_setpoint != null && z.air_temp < z.heat_setpoint - 0.1;
          z.cooling = z.mode === "auto" && z.air_temp != null && z.cool_setpoint != null && z.air_temp > z.cool_setpoint + 0.5;
          z.demand = Boolean(z.heating || z.cooling);
        } else if (z.mode === "cool") {
          z.heating = false;
          z.cooling = z.air_temp != null && z.cool_setpoint != null && z.air_temp > z.cool_setpoint + 0.1;
          z.demand = Boolean(z.cooling);
        }
        if (z.floor_temp != null && z.hard_floor_max != null && z.heating && z.floor_temp >= z.hard_floor_max - 1.5) {
          z.limit_active = "floor_max";
        } else if (z.limit_active === "floor_max") {
          z.limit_active = null;
        }
        if (z.drifted && byBuilding[z.building]) {
          byBuilding[z.building].drifted_count += 1;
        }
      });
      this._state.buildings.forEach((b) => {
        const bZones = this._state.zones.filter((z) => z.building === b.id);
        const heatingCount = bZones.filter((z) => z.heating).length;
        if (b.plant && b.plant.boilers && b.plant.boilers.length) {
          const lead = b.plant.boilers[0];
          const dhw = Boolean(b.plant.dhw_priority);
          if (dhw) {
            lead.demand = true;
            lead.status = "dhw_priority";
            lead.output_pct = 85;
            lead.pump = true;
          } else if (heatingCount > 0) {
            lead.demand = true;
            lead.status = "firing";
            lead.output_pct = b.id === "main_house" && heatingCount === 3 ? 65 : Math.min(95, 25 + heatingCount * 18);
            lead.pump = true;
          } else {
            lead.demand = false;
            lead.status = "idle";
            lead.output_pct = 0;
            lead.pump = false;
          }
        }
      });
    };

    MockClimate.prototype.snapshot = function () {
      this._recomputeDerived();
      return deepClone({
        version: 1,
        permissions: this._permissions(),
        units: "F",
        buildings: this._state.buildings,
        zones: this._state.zones,
        presets: this._state.presets,
        schedules: this._state.schedules,
        events: this._state.events
      });
    };

    MockClimate.prototype._broadcast = function (type) {
      if (this.wanted && this.active) {
        this.emit({ type: type || "update", climate: this.snapshot() });
      }
    };

    MockClimate.prototype.setGuestReadOnly = function (enabled) {
      this.guestReadOnly = Boolean(enabled);
      this._broadcast("snapshot");
    };

    MockClimate.prototype.overview = function () {
      return this._answer(() => this.snapshot());
    };

    MockClimate.prototype.history = function (windowSpec) {
      const win = windowSpec || "24h";
      return this._answer(() => {
        const end = Math.floor(this.now() / 60000) * 60;
        const hours = win === "7d" ? 168 : win === "48h" ? 48 : 24;
        const step = hours > 48 ? 3600 : 900;
        const points = Math.floor((hours * 3600) / step);
        const start = end - points * step;
        const outdoor = [];
        for (let i = 0; i <= points; i += 1) {
          const ts = start + i * step;
          const phase = (i / Math.max(1, points)) * Math.PI * 2;
          const val = Number((24.0 - 4.8 * Math.cos(phase - 0.9)).toFixed(1));
          outdoor.push([ts, val]);
        }
        const zones = {};
        this._state.zones.forEach((z, idx) => {
          const air = [];
          const floor = [];
          const target = [];
          const demand = [];
          const curAir = z.air_temp != null ? z.air_temp : 68;
          const curTarget = z.heat_setpoint != null ? z.heat_setpoint : 68;
          const curFloor = z.floor_temp;
          const isHeavy = z.emitter === "heavy_slab";
          const isGuest = z.building === "guest_house";
          for (let i = 0; i <= points; i += 1) {
            const ts = start + i * step;
            const frac = i / Math.max(1, points);
            const hour = (frac * 24 + 14) % 24;
            const nightDip = !isGuest && (hour >= 22.5 || hour < 6.0) ? (isHeavy ? -1.8 : -2.6) : 0;
            const tgt = Number((curTarget + (i === points ? 0 : nightDip)).toFixed(1));
            const lag = isHeavy ? 0.45 : 0.85;
            const ripple = Math.sin(frac * Math.PI * (isHeavy ? 4 : 9) + idx * 1.1) * (isHeavy ? 0.35 : 0.65);
            const aVal = i === points
              ? curAir
              : Number((tgt - 0.35 + ripple * lag).toFixed(1));
            const call = (aVal < tgt - 0.1 || (i === points && z.heating)) ? 1 : 0;
            air.push([ts, aVal]);
            target.push([ts, tgt]);
            demand.push([ts, call]);
            if (curFloor != null) {
              const fVal = i === points
                ? curFloor
                : Number(Math.min(z.hard_floor_max || 86, curFloor - (nightDip * -0.9) + (call ? 0.7 : -0.6) + ripple * 0.6).toFixed(1));
              floor.push([ts, fVal]);
            }
          }
          zones[z.id] = { air, floor, target, demand };
        });
        const plant = {};
        this._state.buildings.forEach((b) => {
          const boiler_supply = [];
          const boiler_target = [];
          const boiler_output = [];
          const mix_supply = [];
          const isMain = b.id === "main_house";
          for (let i = 0; i <= points; i += 1) {
            const ts = start + i * step;
            const outVal = outdoor[i][1];
            const rc = b.plant.reset_curve;
            const ratio = Math.max(0, Math.min(1, (rc.design_indoor - outVal) / Math.max(1, rc.design_indoor - rc.design_outdoor)));
            const tgt = Number(Math.max(rc.boil_min, Math.min(rc.boil_max, rc.boil_min + ratio * (rc.design_supply - rc.boil_min))).toFixed(1));
            const activeFrac = isMain ? (0.45 + 0.25 * Math.sin(i * 0.22)) : 0.08;
            const outPct = i === points ? b.plant.boilers[0].output_pct : Math.round(Math.max(0, Math.min(100, activeFrac * 100)));
            const sup = i === points
              ? (b.plant.boilers[0].supply || tgt - 2)
              : Number((tgt - 3.5 + (outPct / 100) * 5.0).toFixed(1));
            const mix = i === points
              ? (b.plant.loops[0] ? b.plant.loops[0].supply : 100)
              : Number((isMain ? 102 + (outPct / 100) * 10 : 86 + (outPct / 100) * 6).toFixed(1));
            boiler_target.push([ts, tgt]);
            boiler_supply.push([ts, sup]);
            boiler_output.push([ts, outPct]);
            mix_supply.push([ts, mix]);
          }
          plant[b.id] = { boiler_supply, boiler_target, boiler_output, mix_supply };
        });
        return { version: 1, window: win, start, end, step, units: "F", outdoor, zones, plant };
      });
    };

    MockClimate.prototype._findZone = function (zoneId) {
      return this._state.zones.find((z) => z.id === zoneId) || null;
    };

    MockClimate.prototype._findPreset = function (slug) {
      return this._state.presets.find((p) => p.slug === slug) || null;
    };

    MockClimate.prototype._findBuilding = function (id) {
      return this._state.buildings.find((b) => b.id === id) || null;
    };

    MockClimate.prototype.commandZone = function (zoneId, payload) {
      const req = payload || {};
      this.sent.push(["commandZone", zoneId, deepClone(req)]);
      return this._answer(() => {
        this._requireControl();
        const zone = this._findZone(zoneId);
        if (!zone) throw problem("unknown_zone", 404);
        if (zone.participation === "locked" && !req.resume) {
          throw problem("zone_locked", 423);
        }
        if (req.resume) {
          zone.hold = null;
          if (zone.preset_target) {
            if (zone.preset_target.heat != null) zone.heat_setpoint = zone.preset_target.heat;
            if (zone.preset_target.cool != null) zone.cool_setpoint = zone.preset_target.cool;
            if (zone.preset_target.floor != null) zone.floor_setpoint = zone.preset_target.floor;
            if (zone.preset_target.mode) zone.mode = zone.preset_target.mode;
          }
          zone.write_state = "confirmed";
          zone.received_at = new Date(this.now()).toISOString();
          this._recomputeDerived();
          this._broadcast("update");
          return { ok: true, zone: deepClone(zone) };
        }

        let clamped = false;
        if (req.mode !== undefined) {
          if (!zone.modes.includes(req.mode)) throw problem("invalid_command", 400, "Unsupported mode " + req.mode);
          zone.mode = req.mode;
        }
        const rawFan = req.fan_mode !== undefined ? req.fan_mode : req.fan;
        if (rawFan !== undefined && rawFan !== null) {
          zone.fan_mode = String(rawFan);
          zone.fan_active = String(rawFan).toLowerCase() === "on";
        }
        if (req.heat_setpoint !== undefined && req.heat_setpoint !== null) {
          let val = Number(req.heat_setpoint);
          if (!Number.isFinite(val)) throw problem("invalid_command", 400);
          if (zone.hard_min != null && val < zone.hard_min) { val = zone.hard_min; clamped = true; }
          if (zone.hard_max != null && val > zone.hard_max) { val = zone.hard_max; clamped = true; }
          zone.heat_setpoint = Math.round(val * 10) / 10;
        }
        if (req.cool_setpoint !== undefined && req.cool_setpoint !== null) {
          const val = Number(req.cool_setpoint);
          if (!Number.isFinite(val)) throw problem("invalid_command", 400);
          zone.cool_setpoint = Math.round(val * 10) / 10;
        }
        if (req.floor_setpoint !== undefined && req.floor_setpoint !== null) {
          let val = Number(req.floor_setpoint);
          if (!Number.isFinite(val)) throw problem("invalid_command", 400);
          if (zone.hard_floor_max != null && val > zone.hard_floor_max) { val = zone.hard_floor_max; clamped = true; }
          if (val < 50) { val = 50; clamped = true; }
          zone.floor_setpoint = Math.round(val * 10) / 10;
        }

        if (req.hold_kind) {
          if (req.hold_kind === "permanent") {
            zone.hold = { kind: "permanent", until: null, target: zone.heat_setpoint };
          } else if (req.hold_kind === "until_next") {
            zone.hold = {
              kind: "until_next",
              until: zone.next_transition ? zone.next_transition.at : isoOffset(this.now(), 3 * 3600 * 1000),
              target: zone.heat_setpoint
            };
          } else {
            const mins = Number(req.hold_minutes) > 0 ? Number(req.hold_minutes) : 120;
            zone.hold = {
              kind: "temporary",
              until: isoOffset(this.now(), mins * 60 * 1000),
              target: zone.heat_setpoint
            };
          }
        } else if (req.heat_setpoint !== undefined && (!zone.preset_target || zone.heat_setpoint !== zone.preset_target.heat)) {
          const mins = Number(req.hold_minutes) > 0 ? Number(req.hold_minutes) : 120;
          zone.hold = zone.hold || {
            kind: "until_next",
            until: zone.next_transition ? zone.next_transition.at : isoOffset(this.now(), mins * 60 * 1000),
            target: zone.heat_setpoint
          };
          zone.hold.target = zone.heat_setpoint;
        }

        zone.write_state = "confirmed";
        zone.received_at = new Date(this.now()).toISOString();
        this._recomputeDerived();
        this._broadcast("update");
        return { ok: true, clamped: clamped, zone: deepClone(zone) };
      });
    };

    MockClimate.prototype.applyPreset = function (presetOrReq, opts) {
      const req = normalizeApplyArgs(presetOrReq, opts);
      this.sent.push(["applyPreset", deepClone(req)]);
      return this._answer(() => {
        if (!req.dry_run) this._requireControl();
        const preset = this._findPreset(req.preset);
        if (!preset) throw problem("unknown_preset", 404);
        const results = [];
        const touchedBuildings = new Set();

        this._state.zones.forEach((zone) => {
          if (req.building && zone.building !== req.building) return;
          if (!req.building && preset.scope && preset.scope !== "estate" && preset.scope !== "all" && zone.building !== preset.scope) return;
          const entry = preset.targets && preset.targets[zone.id];
          if (!entry || entry.include === false) return;

          const from = { heat: zone.heat_setpoint, cool: zone.cool_setpoint, floor: zone.floor_setpoint, mode: zone.mode };
          if (zone.participation === "locked") {
            results.push({ zone: zone.id, label: zone.label, building: zone.building, status: "skipped_locked", from, to: from, reason: "Zone is locked" });
            return;
          }
          if (zone.participation === "independent") {
            results.push({ zone: zone.id, label: zone.label, building: zone.building, status: "skipped_independent", from, to: from, reason: "Independent zone" });
            return;
          }

          let heat = entry.heat != null ? Number(entry.heat) : zone.heat_setpoint;
          let floor = entry.floor != null ? Number(entry.floor) : zone.floor_setpoint;
          const cool = entry.cool != null ? Number(entry.cool) : zone.cool_setpoint;
          const mode = entry.mode || zone.mode;
          let clamped = false;
          const reasons = [];

          if (zone.hard_min != null && heat < zone.hard_min) { heat = zone.hard_min; clamped = true; reasons.push("Clamped to min " + zone.hard_min + "°F"); }
          if (zone.hard_max != null && heat > zone.hard_max) { heat = zone.hard_max; clamped = true; reasons.push("Clamped to max " + zone.hard_max + "°F"); }
          if (floor != null && zone.hard_floor_max != null && floor > zone.hard_floor_max) {
            floor = zone.hard_floor_max;
            clamped = true;
            reasons.push("Floor clamped to " + zone.hard_floor_max + "°F");
          }

          const to = { heat, cool, floor, mode };
          const same = from.heat === to.heat && from.floor === to.floor && from.mode === to.mode && !zone.hold;
          const status = clamped ? "clamped" : same ? "unchanged" : "applied";
          const row = { zone: zone.id, label: zone.label, building: zone.building, status, from, to };
          if (reasons.length) row.reason = reasons.join("; ");
          results.push(row);

          if (!req.dry_run) {
            zone.heat_setpoint = heat;
            zone.cool_setpoint = cool;
            if (zone.floor_setpoint != null || floor != null) zone.floor_setpoint = floor;
            if (zone.modes.includes(mode)) zone.mode = mode;
            if (entry.fan) {
              zone.fan_mode = entry.fan;
              zone.fan_active = String(entry.fan).toLowerCase() === "on";
            }
            zone.preset_target = { heat, cool, floor, mode, fan: entry.fan || undefined };
            zone.hold = null;
            zone.write_state = "confirmed";
            zone.received_at = new Date(this.now()).toISOString();
            touchedBuildings.add(zone.building);
          }
        });

        if (!req.dry_run) {
          touchedBuildings.forEach((bId) => {
            const b = this._findBuilding(bId);
            if (b) {
              b.active_preset = preset.slug;
              b.active_preset_label = preset.name;
            }
          });
          this._recomputeDerived();
          this._broadcast("update");
        }

        return { ok: true, dry_run: Boolean(req.dry_run), preset: preset.slug, results };
      });
    };

    MockClimate.prototype.createPreset = function (preset) {
      this.sent.push(["createPreset", deepClone(preset)]);
      return this._answer(() => {
        this._requireManage();
        if (!preset || !String(preset.name || "").trim()) throw problem("invalid_preset", 400);
        const slug = preset.slug ? slugify(preset.slug) : slugify(preset.name);
        if (this._findPreset(slug)) throw problem("revision_conflict", 409, "A preset with that slug already exists.");
        const created = {
          slug: slug,
          name: String(preset.name).trim(),
          scope: preset.scope || "main_house",
          targets: deepClone(preset.targets || {}),
          revision: 1,
          updated_at: new Date(this.now()).toISOString()
        };
        this._state.presets.push(created);
        this._broadcast("update");
        return deepClone(created);
      });
    };

    MockClimate.prototype.updatePreset = function (slug, preset) {
      this.sent.push(["updatePreset", slug, deepClone(preset)]);
      return this._answer(() => {
        this._requireManage();
        const existing = this._findPreset(slug);
        if (!existing) throw problem("unknown_preset", 404);
        if (preset && preset.revision != null && preset.revision !== existing.revision) {
          throw problem("revision_conflict", 409);
        }
        if (preset && preset.name) existing.name = String(preset.name).trim();
        if (preset && preset.scope) existing.scope = String(preset.scope);
        if (preset && preset.targets) existing.targets = deepClone(preset.targets);
        existing.revision += 1;
        existing.updated_at = new Date(this.now()).toISOString();
        this._broadcast("update");
        return deepClone(existing);
      });
    };

    MockClimate.prototype.deletePreset = function (slug) {
      this.sent.push(["deletePreset", slug]);
      return this._answer(() => {
        this._requireManage();
        const idx = this._state.presets.findIndex((p) => p.slug === slug);
        if (idx < 0) throw problem("unknown_preset", 404);
        this._state.presets.splice(idx, 1);
        this._broadcast("update");
        return { ok: true, slug };
      });
    };

    MockClimate.prototype.saveSchedule = function (buildingId, schedule) {
      this.sent.push(["saveSchedule", buildingId, deepClone(schedule)]);
      return this._answer(() => {
        this._requireManage();
        if (!this._findBuilding(buildingId)) throw problem("unknown_building", 404);
        const existing = this._state.schedules[buildingId] || { building: buildingId, enabled: false, revision: 0, rules: [] };
        if (schedule && schedule.revision != null && schedule.revision !== existing.revision) {
          throw problem("revision_conflict", 409);
        }
        const rules = Array.isArray(schedule && schedule.rules) ? deepClone(schedule.rules) : existing.rules;
        const saved = {
          building: buildingId,
          enabled: schedule && schedule.enabled !== undefined ? Boolean(schedule.enabled) : existing.enabled,
          revision: existing.revision + 1,
          updated_at: new Date(this.now()).toISOString(),
          rules: rules
        };
        this._state.schedules[buildingId] = saved;
        this._broadcast("update");
        return deepClone(saved);
      });
    };

    MockClimate.prototype.createEvent = function (eventObj) {
      this.sent.push(["createEvent", deepClone(eventObj)]);
      return this._answer(() => {
        this._requireManage();
        if (!eventObj || !String(eventObj.name || "").trim() || !this._findBuilding(eventObj.building)) {
          throw problem("invalid_event", 400);
        }
        const created = {
          id: "evt_" + (this._eventSeq++),
          building: eventObj.building,
          name: String(eventObj.name).trim(),
          preset: eventObj.preset || "guest_occupied",
          starts_at: eventObj.starts_at || isoOffset(this.now(), 24 * 3600 * 1000),
          ends_at: eventObj.ends_at || isoOffset(this.now(), 72 * 3600 * 1000),
          preheat_hours: Number(eventObj.preheat_hours) >= 0 ? Number(eventObj.preheat_hours) : 12,
          preheat_preset: eventObj.preheat_preset || eventObj.preset || "guest_occupied"
        };
        this._state.events.push(created);
        this._broadcast("update");
        return deepClone(created);
      });
    };

    MockClimate.prototype.deleteEvent = function (eventId) {
      this.sent.push(["deleteEvent", eventId]);
      return this._answer(() => {
        this._requireManage();
        const idx = this._state.events.findIndex((e) => e.id === eventId);
        if (idx < 0) throw problem("unknown_event", 404);
        this._state.events.splice(idx, 1);
        this._broadcast("update");
        return { ok: true, id: eventId };
      });
    };

    MockClimate.prototype.saveZonePolicy = function (zoneId, policy) {
      this.sent.push(["saveZonePolicy", zoneId, deepClone(policy)]);
      return this._answer(() => {
        this._requireManage();
        const zone = this._findZone(zoneId);
        if (!zone) throw problem("unknown_zone", 404);
        if (policy && ["follow", "independent", "locked"].includes(policy.participation)) {
          zone.participation = policy.participation;
        }
        if (policy && ["observe", "native", "thermite"].includes(policy.schedule_owner)) {
          zone.schedule_owner = policy.schedule_owner;
          zone.native_sched = policy.schedule_owner === "native";
        }
        this._recomputeDerived();
        this._broadcast("update");
        return deepClone(zone);
      });
    };

    MockClimate.prototype.tekmarAuth = function () {
      return this._answer(() => {
        this._requireManage();
        if (!this._tekmarAuth) {
          this._tekmarAuth = {
            helper_reachable: true,
            configured: true,
            email_masked: "de***@example.invalid",
            has_token: true,
            token_valid: true,
            auth_circuit_open: false,
            last_error: null,
            buildings_commissioned: this._state.buildings.map((b) => b.id),
            uncommissioned_buildings: [],
            needs_auth: false,
            needs_sync: false
          };
        }
        return deepClone(this._tekmarAuth);
      });
    };

    MockClimate.prototype.tekmarSignIn = function (payload) {
      const safe = { email: payload && payload.email ? String(payload.email) : "", verify: payload ? payload.verify !== false : true };
      this.sent.push(["tekmarSignIn", safe]);
      return this._answer(() => {
        this._requireManage();
        const email = payload && typeof payload.email === "string" ? payload.email.trim() : "";
        const pass = payload && typeof payload.password === "string" ? payload.password : "";
        if (!email || !pass) throw problem("invalid_command", 400);
        if (pass === "wrong") throw problem("tekmar_auth_failed", 422);
        const parts = email.split("@");
        const masked = parts.length === 2 ? parts[0].slice(0, 2) + "***@" + parts[1] : email.slice(0, 1) + "***";
        this._tekmarAuth = {
          helper_reachable: true,
          configured: true,
          email_masked: masked,
          has_token: true,
          token_valid: true,
          auth_circuit_open: false,
          last_error: null,
          buildings_commissioned: this._state.buildings.map((b) => b.id),
          uncommissioned_buildings: [],
          needs_auth: false,
          needs_sync: false,
          verified: payload.verify !== false,
          buildings_discovered: this._state.buildings.length
        };
        this._state.providers = { tekmar_cloud: deepClone(this._tekmarAuth) };
        this._broadcast("update");
        return deepClone(this._tekmarAuth);
      });
    };

    MockClimate.prototype.tekmarSync = function (opts) {
      this.sent.push(["tekmarSync", deepClone(opts || {})]);
      return this._answer(() => {
        this._requireManage();
        const dry = Boolean(opts && opts.dry_run);
        const buildings = this._state.buildings.map((b) => {
          const zs = this._state.zones.filter((z) => z.building === b.id);
          return {
            building: b.id,
            action: "unchanged",
            uuid_source: "preserved",
            writes_enabled: true,
            writable_scenes: [],
            zone_count: zs.length,
            writable_zones: zs.map((z) => z.id),
            warnings: [],
            refreshed: !dry
          };
        });
        return { ok: true, dry_run: dry, changed: [], buildings };
      });
    };

    MockClimate.prototype.open = function () {
      this.wanted = true;
      this.listen();
    };

    MockClimate.prototype.close = function () {
      this.wanted = false;
    };

    MockClimate.prototype.listen = function () {
      if (!this.wanted || !this.active) return;
      const emitSnap = () => {
        if (!this.wanted || !this.active) return;
        this.emit({ type: "connection", connected: true });
        this.emit({ type: "snapshot", climate: this.snapshot() });
      };
      if (this.latency <= 0) emitSnap();
      else {
        const timer = this.later(emitSnap, this.latency);
        if (timer && timer.unref) timer.unref();
      }
    };

    MockClimate.prototype.setActive = function (active) {
      const next = Boolean(active);
      if (next === this.active) return;
      this.active = next;
      this.listen();
    };

    MockClimate.prototype.stop = function () {
      this.cancelPending();
      this.close();
    };

    // ---- Simulation helpers for tests & demos --------------------------------

    MockClimate.prototype.simulateDhwPriority = function (buildingId, on) {
      const b = this._findBuilding(buildingId);
      if (!b || !b.plant) return;
      b.plant.dhw_priority = Boolean(on);
      if (b.plant.tanks && b.plant.tanks[0]) {
        b.plant.tanks[0].demand = Boolean(on);
        b.plant.tanks[0].pump = Boolean(on);
      }
      this._recomputeDerived();
      this._broadcast("update");
    };

    MockClimate.prototype.simulateFault = function (zoneId, patch) {
      const z = this._findZone(zoneId);
      if (!z) return;
      Object.assign(z, patch || {});
      this._recomputeDerived();
      this._broadcast("update");
    };

    MockClimate.prototype.simulatePlantError = function (buildingId, errorObj) {
      const b = this._findBuilding(buildingId);
      if (!b || !b.plant) return;
      if (errorObj) b.plant.errors.push(errorObj);
      else b.plant.errors = [];
      this._broadcast("update");
    };

    MockClimate.prototype.simulateDrop = function () {
      this.emit({ type: "connection", connected: false });
      this.listen();
    };

    return MockClimate;
  }

  if (global.ClimateBackend && typeof global.ClimateBackend.registerMock === "function") {
    global.ClimateBackend.registerMock(makeFactory);
  } else {
    (global.ThermiteMocks = global.ThermiteMocks || {}).climate = makeFactory;
  }
  if (typeof module !== "undefined" && module.exports) module.exports = makeFactory;
})(globalThis);
