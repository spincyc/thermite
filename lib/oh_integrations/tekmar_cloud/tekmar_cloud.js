// Tekmar / Watts OnSite hydronic gateways and thermostats through the
// localhost climate helper (lib/oh_integrations/tekmar_cloud, lib/oh_climate/).
//
// DEVICES lists each gateway (or standalone building) and its child thermostats
// with the localhost helper URL. Every POLL (60 s) the rule polls
// GET /tekmar/buildings/<building> once per gateway and updates gateway plant
// Items and all child thermostat Items atomically. Missing, null, or stale
// telemetry posts UNDEF (never coerced to 0 or OFF). Commands on controlled
// thermostats POST to /tekmar/devices/<id>/command and commands on a
// controlled gateway's _scene Item POST to /tekmar/buildings/<building>/scene
// (withheld when SEND is false or control is false). Indeterminate cloud write
// outcomes are never retried and never reported as confirmed.
const DEVICES = null;
const SEND = true;

const openhab = require('openhab');

// THERMITE_BOUNDED_IO
// THERMITE_DEVICE
const { reading, status, withheld } = thermiteDevice;

const POLL = '0 * * * * ?';
const CONNECT_MS = 1000;
const READ_MS = 5000;
const SEND_MS = 12000;
const MODES = ['Off', 'Heat', 'Cool', 'Auto', 'Vent'];
const DEMANDS = ['Off', 'Heating', 'Cooling'];
const SCENES = ['Normal', 'Away', 'Perm UnOcc', 'Temp Occ'];
const WRITE_STATES = ['idle', 'acknowledged', 'confirmed', 'different', 'indeterminate'];
const NUMBER_PATTERN = /^-?\d+(?:\.\d+)?$/;

const GATEWAY_PLANT_ITEMS = [
  'outdoor_temp',
  'boiler_supply', 'boiler_return', 'boiler_target', 'boiler_output', 'boiler_runtime', 'boiler_pump',
  'mix_supply', 'mix_target', 'mix_output', 'mix_pump',
  'dhw_temp', 'dhw_target', 'dhw_active', 'dhw_pump',
  'scene',
];
const GATEWAY_HEALTH_ITEMS = ['online', 'has_error', 'stale'];

const THERMOSTAT_TELEMETRY_ITEMS = [
  'temperature', 'floor_temperature', 'humidity',
  'climate_setpoint', 'cool_setpoint', 'floor_setpoint',
  'climate_mode', 'climate_demand', 'heating_call', 'cooling_call', 'hold_until',
];
const THERMOSTAT_HEALTH_ITEMS = ['online', 'has_error', 'stale', 'write_state'];

const INVALID = Object.freeze({ outcome: 'dropped', code: 'invalid' });
const READ_ONLY = Object.freeze({ outcome: 'dropped', code: 'read_only' });

const health = thermiteDevice.health();

function call(helper, method, path, body, ms) {
  const headers = { Accept: 'application/json' };
  if (body !== null) headers['Content-Type'] = 'application/json';
  let response;
  try {
    response = thermiteIO.http(helper + path, method,
      body === null ? null : JSON.stringify(body), headers, ms, CONNECT_MS);
  } catch (e) {
    return { code: 0, data: null, unreached: thermiteIO.unreached(e) };
  }
  let data = null;
  try {
    data = JSON.parse(String(response.getContentAsString()));
  } catch (_) {
    data = null;
  }
  return { code: Number(response.getStatus()), data };
}

function firstDefined(...values) {
  for (const value of values) {
    if (value !== undefined && value !== null) return value;
  }
  return null;
}

function numVal(value) {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : 'UNDEF';
}

function switchVal(value) {
  return typeof value === 'boolean' ? (value ? 'ON' : 'OFF') : 'UNDEF';
}

function enumVal(value, allowed) {
  return typeof value === 'string' && allowed.includes(value) ? value : 'UNDEF';
}

function dateVal(value) {
  return typeof value === 'string' && value.length > 0 ? value : 'UNDEF';
}

function climateStatus(data, parentData) {
  const commissioned = data.commissioned !== undefined ? data.commissioned
    : (parentData && parentData.commissioned !== undefined ? parentData.commissioned : true);
  if (commissioned === false) return 'uncommissioned';
  if (data.has_error === true) return 'error';
  if (data.online === false) return 'offline';
  const isStale = data.stale === true || (data.stale !== false && parentData && parentData.stale === true);
  if (isStale) return 'stale';
  if (data.ok === false || (parentData && parentData.ok === false)) return 'unavailable';
  return 'ok';
}

function readProblemCode(data, parentData) {
  const commissioned = data.commissioned !== undefined ? data.commissioned
    : (parentData && parentData.commissioned !== undefined ? parentData.commissioned : true);
  if (commissioned === false) return 'auth';
  const err = data.error || (parentData && parentData.error) || null;
  if (data.ok === false || (parentData && parentData.ok === false)) {
    if (err === 'unauthorized' || err === 'forbidden' || err === 'authorization_unavailable' || err === 'auth_circuit_open') {
      return 'auth';
    }
    if (err === 'transport_unavailable') return 'no_answer';
    return 'other';
  }
  if (data.online === false) return 'unreachable';
  return null;
}

function clearGateway(gw) {
  if (!gw.hasGateway) return;
  for (const suffix of GATEWAY_PLANT_ITEMS) reading(`${gw.id}_${suffix}`, 'UNDEF');
  for (const suffix of GATEWAY_HEALTH_ITEMS) reading(`${gw.id}_${suffix}`, 'UNDEF');
  status(`${gw.id}_climate_status`, 'unavailable');
}

function clearThermostat(stat, statusValue = 'unavailable') {
  for (const suffix of THERMOSTAT_TELEMETRY_ITEMS) reading(`${stat.id}_${suffix}`, 'UNDEF');
  for (const suffix of THERMOSTAT_HEALTH_ITEMS) reading(`${stat.id}_${suffix}`, 'UNDEF');
  status(`${stat.id}_climate_status`, statusValue);
}

function extractSystemPlant(data) {
  const sys = data.system && typeof data.system === 'object' ? data.system : null;
  const plant = data.plant && typeof data.plant === 'object' ? data.plant : data;
  const loops = sys && Array.isArray(sys.loops) ? sys.loops : [];
  const boilers = sys && Array.isArray(sys.boilers) ? sys.boilers : [];
  const tanks = sys && Array.isArray(sys.tanks) ? sys.tanks : [];

  const boiler = boilers.length > 0 && boilers[0] && typeof boilers[0] === 'object' ? boilers[0] : null;
  const boilerLoop = loops.find((l) => l && typeof l.name === 'string' && /boiler|primary/i.test(l.name)) || null;
  const mixLoop = loops.find((l) => l && typeof l.name === 'string' && /mix|radiant|slab|floor/i.test(l.name))
    || loops.find((l) => l && l !== boilerLoop)
    || null;
  const tank = tanks.length > 0 && tanks[0] && typeof tanks[0] === 'object' ? tanks[0] : null;

  const dhwActive = firstDefined(
    plant.dhw_active,
    data.dhw_active,
    tank ? (typeof tank.demand === 'boolean' ? tank.demand : (typeof tank.pump === 'boolean' ? tank.pump : null)) : null,
  );

  return {
    outdoor_temp: firstDefined(plant.outdoor_temp, plant.outdoor_temperature, sys && sys.outdoor, data.outdoor_temp),
    boiler_supply: firstDefined(plant.boiler_supply, plant.boiler_supply_temp, boiler && boiler.outlet, boilerLoop && boilerLoop.supply, data.boiler_supply),
    boiler_return: firstDefined(plant.boiler_return, plant.boiler_return_temp, boiler && boiler.inlet, boilerLoop && boilerLoop.return, data.boiler_return),
    boiler_target: firstDefined(plant.boiler_target, plant.boiler_target_temp, boilerLoop && boilerLoop.target, data.boiler_target),
    boiler_output: firstDefined(plant.boiler_output, plant.boiler_output_pct, boiler && boiler.output_pct, boilerLoop && boilerLoop.output_pct, data.boiler_output),
    boiler_runtime: firstDefined(plant.boiler_runtime, plant.boiler_runtime_hours, boiler && boiler.runtime_hours, data.boiler_runtime),
    boiler_pump: firstDefined(plant.boiler_pump, boiler && boiler.pump, boilerLoop && boilerLoop.pump, data.boiler_pump),
    mix_supply: firstDefined(plant.mix_supply, plant.mix_supply_temp, mixLoop && mixLoop.supply, data.mix_supply),
    mix_target: firstDefined(plant.mix_target, plant.mix_target_temp, mixLoop && mixLoop.target, data.mix_target),
    mix_output: firstDefined(plant.mix_output, plant.mix_output_pct, mixLoop && mixLoop.output_pct, data.mix_output),
    mix_pump: firstDefined(plant.mix_pump, mixLoop && mixLoop.pump, data.mix_pump),
    dhw_temp: firstDefined(plant.dhw_temp, plant.dhw_temperature, tank && tank.temp, data.dhw_temp),
    dhw_target: firstDefined(plant.dhw_target, plant.dhw_target_temp, tank && tank.target, data.dhw_target),
    dhw_active: dhwActive,
    dhw_pump: firstDefined(plant.dhw_pump, tank && tank.pump, data.dhw_pump),
    scene: firstDefined(data.scene, sys && sys.scene, plant.scene),
    has_error: typeof data.has_error === 'boolean'
      ? data.has_error
      : (Array.isArray(data.errors)
        ? (data.errors.length > 0 || (sys !== null && sys.outdoor_sensor_error === true))
        : (sys !== null && typeof sys.outdoor_sensor_error === 'boolean' ? sys.outdoor_sensor_error : null)),
  };
}

function showGatewayPlant(gw, data) {
  if (!gw.hasGateway) return;
  const isStale = data.stale === true;
  const extracted = extractSystemPlant(data);

  if (isStale) {
    for (const suffix of GATEWAY_PLANT_ITEMS) reading(`${gw.id}_${suffix}`, 'UNDEF');
  } else {
    reading(`${gw.id}_outdoor_temp`, numVal(extracted.outdoor_temp));
    reading(`${gw.id}_boiler_supply`, numVal(extracted.boiler_supply));
    reading(`${gw.id}_boiler_return`, numVal(extracted.boiler_return));
    reading(`${gw.id}_boiler_target`, numVal(extracted.boiler_target));
    reading(`${gw.id}_boiler_output`, numVal(extracted.boiler_output));
    reading(`${gw.id}_boiler_runtime`, numVal(extracted.boiler_runtime));
    reading(`${gw.id}_boiler_pump`, switchVal(extracted.boiler_pump));

    reading(`${gw.id}_mix_supply`, numVal(extracted.mix_supply));
    reading(`${gw.id}_mix_target`, numVal(extracted.mix_target));
    reading(`${gw.id}_mix_output`, numVal(extracted.mix_output));
    reading(`${gw.id}_mix_pump`, switchVal(extracted.mix_pump));

    reading(`${gw.id}_dhw_temp`, numVal(extracted.dhw_temp));
    reading(`${gw.id}_dhw_target`, numVal(extracted.dhw_target));
    reading(`${gw.id}_dhw_active`, switchVal(extracted.dhw_active));
    reading(`${gw.id}_dhw_pump`, switchVal(extracted.dhw_pump));

    reading(`${gw.id}_scene`, enumVal(extracted.scene, SCENES));
  }

  const gatewayStatusData = { ...data, has_error: extracted.has_error };
  reading(`${gw.id}_online`, switchVal(data.online));
  reading(`${gw.id}_has_error`, switchVal(extracted.has_error));
  reading(`${gw.id}_stale`, switchVal(data.stale));
  status(`${gw.id}_climate_status`, climateStatus(gatewayStatusData, null));
}

function findThermostat(data, stat) {
  const container = data.zones !== undefined ? data.zones
    : (data.devices !== undefined ? data.devices : data.thermostats);
  if (!container) return null;
  if (Array.isArray(container)) {
    for (const entry of container) {
      if (!entry || typeof entry !== 'object') continue;
      if (entry.id === stat.id) return entry;
      if (stat.address && (entry.address === stat.address || entry.addr === stat.address)) return entry;
    }
    return null;
  }
  if (typeof container === 'object') {
    if (thermiteDevice.has(container, stat.id) && container[stat.id] && typeof container[stat.id] === 'object') {
      return container[stat.id];
    }
    if (stat.address && thermiteDevice.has(container, stat.address)
      && container[stat.address] && typeof container[stat.address] === 'object') {
      return container[stat.address];
    }
  }
  return null;
}

function showThermostat(gw, stat, entry, parentData) {
  if (!entry || typeof entry !== 'object') {
    const uncommissioned = parentData && parentData.commissioned === false;
    health.failed(stat.id, `the climate helper returned no data for ${stat.id}; thermostat Items are UNDEF`,
      uncommissioned ? 'auth' : 'no_answer');
    clearThermostat(stat, uncommissioned ? 'uncommissioned' : 'unavailable');
    return;
  }
  health.answered(stat.id, 'the climate helper answers again', readProblemCode(entry, parentData));
  const isStale = entry.stale === true || (entry.stale !== false && parentData && parentData.stale === true);

  if (isStale) {
    for (const suffix of THERMOSTAT_TELEMETRY_ITEMS) reading(`${stat.id}_${suffix}`, 'UNDEF');
  } else {
    const demand = enumVal(entry.demand, DEMANDS);
    const heating = typeof entry.heating_call === 'boolean'
      ? (entry.heating_call ? 'ON' : 'OFF')
      : demand !== 'UNDEF' ? (demand === 'Heating' ? 'ON' : 'OFF') : 'UNDEF';
    const cooling = typeof entry.cooling_call === 'boolean'
      ? (entry.cooling_call ? 'ON' : 'OFF')
      : demand !== 'UNDEF' ? (demand === 'Cooling' ? 'ON' : 'OFF') : 'UNDEF';

    reading(`${stat.id}_temperature`, numVal(firstDefined(entry.temperature, entry.temperature_display, entry.temp, entry.air_temp)));
    reading(`${stat.id}_floor_temperature`, numVal(firstDefined(entry.floor_temperature, entry.floor_temp)));
    reading(`${stat.id}_humidity`, numVal(firstDefined(entry.humidity, entry.relative_humidity)));
    reading(`${stat.id}_climate_setpoint`, numVal(firstDefined(entry.heat_setpoint, entry.setpoint, entry.setpoint_display)));
    reading(`${stat.id}_cool_setpoint`, numVal(entry.cool_setpoint));
    reading(`${stat.id}_floor_setpoint`, numVal(entry.floor_setpoint));
    reading(`${stat.id}_climate_mode`, enumVal(entry.mode, MODES));
    reading(`${stat.id}_climate_demand`, demand);
    reading(`${stat.id}_heating_call`, heating);
    reading(`${stat.id}_cooling_call`, cooling);
    reading(`${stat.id}_hold_until`, dateVal(entry.hold_until));
  }

  reading(`${stat.id}_online`, switchVal(entry.online));
  reading(`${stat.id}_has_error`, switchVal(entry.has_error));
  const staleFlag = entry.stale !== undefined ? entry.stale
    : (parentData && parentData.stale !== undefined ? parentData.stale : null);
  reading(`${stat.id}_stale`, switchVal(staleFlag));
  const ws = firstDefined(entry.last_write_state, entry.write_state);
  reading(`${stat.id}_write_state`, enumVal(ws, WRITE_STATES));
  status(`${stat.id}_climate_status`, climateStatus(entry, parentData));
}

function buildingKey(gw) {
  return gw.building || gw.id;
}

function matchesBuilding(gw, data) {
  if (!data || typeof data !== 'object') return false;
  const key = buildingKey(gw);
  if (data.id === key || data.id === gw.id || data.building === key || data.building === gw.id) return true;
  return data.id === undefined && data.building === undefined
    && (data.system !== undefined || data.zones !== undefined
      || data.plant !== undefined || data.devices !== undefined || data.thermostats !== undefined);
}

function showBuilding(gw, answer) {
  const data = answer.data;
  if (answer.code !== 200 || !matchesBuilding(gw, data)) {
    const code = answer.code !== 0 ? 'protocol' : answer.unreached ? 'unreachable' : 'no_answer';
    const why = `the climate helper at ${gw.helper} does not answer for ${gw.id}; climate Items are UNDEF until it does`;
    if (gw.hasGateway) {
      health.failed(gw.id, why, code);
      clearGateway(gw);
    }
    for (const stat of gw.thermostats) {
      health.failed(stat.id, why, code);
      clearThermostat(stat, 'unavailable');
    }
    return;
  }
  if (gw.hasGateway) {
    health.answered(gw.id, 'the climate helper answers again', readProblemCode(data, null));
    showGatewayPlant(gw, data);
  }
  for (const stat of gw.thermostats) {
    showThermostat(gw, stat, findThermostat(data, stat), data);
  }
}

function readBuilding(gw) {
  showBuilding(gw, call(gw.helper, 'GET', `/tekmar/buildings/${buildingKey(gw)}`, null, READ_MS));
}

function concluded(answer) {
  if (answer.code === 200) return { outcome: 'applied', answer };
  if (answer.code === 0) {
    return answer.unreached
      ? { outcome: 'unsent', code: 'unreachable', answer }
      : { outcome: 'unknown', code: 'no_answer', answer };
  }
  if (answer.code === 429) return { outcome: 'refused', code: 'busy', answer };
  if (answer.code === 409) return { outcome: 'unsent', code: 'auth', answer };
  if (answer.code >= 400 && answer.code < 500) return { outcome: 'refused', code: 'protocol', answer };
  return { outcome: 'unknown', code: answer.code === 502 ? 'no_answer' : 'other', answer };
}

function handleSceneCommand(gw, event) {
  const raw = String(event.receivedCommand).trim();
  if (!SCENES.includes(raw)) {
    console.warn(`${gw.id}_scene: '${raw}' is not a valid tekmar scene, dropped`);
    return INVALID;
  }
  if (!gw.control) {
    console.info(`${gw.id}: observe-only, not sending scene ${raw}`);
    return READ_ONLY;
  }
  if (withheld(gw, `sending building scene ${raw}`)) return READ_ONLY;
  const answer = call(gw.helper, 'POST', `/tekmar/buildings/${buildingKey(gw)}/scene`, { scene: raw }, SEND_MS);
  if (answer.code === 0) {
    console.warn(`${gw.id}: climate helper at ${gw.helper} did not answer; scene ${raw} outcome unknown`);
  } else if (answer.code !== 200) {
    const why = answer.data && answer.data.error ? answer.data.error : `HTTP ${answer.code}`;
    console.warn(`${gw.id}: scene ${raw}: ${why}`);
  } else {
    console.info(`${gw.id}: sent scene ${raw}`);
  }
  if (answer.code === 200 && matchesBuilding(gw, answer.data)) {
    showBuilding(gw, answer);
  } else if (answer.code !== 0) {
    readBuilding(gw);
  }
  return concluded(answer);
}

function parseSetpoint(itemName, raw, lower, upper) {
  if (!NUMBER_PATTERN.test(raw)) {
    console.warn(`${itemName}: '${raw}' is not a numeric setpoint, dropped`);
    return null;
  }
  const value = Number(raw);
  if (!Number.isFinite(value)) {
    console.warn(`${itemName}: '${raw}' is not finite, dropped`);
    return null;
  }
  if (typeof lower === 'number' && value < lower) {
    console.warn(`${itemName}: ${value} is below lower limit (${lower}), dropped`);
    return null;
  }
  if (typeof upper === 'number' && value > upper) {
    console.warn(`${itemName}: ${value} exceeds upper limit (${upper}), dropped`);
    return null;
  }
  return value;
}

function handleThermostatCommand(gw, stat, event) {
  const point = event.itemName.slice(stat.id.length + 1);
  const raw = String(event.receivedCommand).trim();
  let payload = null;
  let what = '';

  if (point === 'climate_mode') {
    if (!MODES.includes(raw)) {
      console.warn(`${stat.id}_climate_mode: '${raw}' is not a valid tekmar mode, dropped`);
      return INVALID;
    }
    payload = { mode: raw };
    what = `climate mode ${raw}`;
  } else if (point === 'climate_setpoint') {
    const target = parseSetpoint(event.itemName, raw, stat.hardMin, stat.hardMax);
    if (target === null) return INVALID;
    payload = { heat_setpoint: target };
    what = `heat setpoint ${target}`;
  } else if (point === 'cool_setpoint') {
    const target = parseSetpoint(event.itemName, raw, stat.hardMin, stat.hardMax);
    if (target === null) return INVALID;
    payload = { cool_setpoint: target };
    what = `cool setpoint ${target}`;
  } else if (point === 'floor_setpoint') {
    const target = parseSetpoint(event.itemName, raw, stat.hardMin, stat.hardFloorMax);
    if (target === null) return INVALID;
    payload = { floor_setpoint: target };
    what = `floor setpoint ${target}`;
  } else {
    return INVALID;
  }

  if (!stat.control) {
    console.info(`${stat.id}: observe-only, not sending ${what}`);
    return READ_ONLY;
  }
  if (withheld(stat, `sending ${what}`)) return READ_ONLY;
  const answer = call(gw.helper, 'POST', `/tekmar/devices/${stat.id}/command`, payload, SEND_MS);
  if (answer.code === 0) {
    console.warn(`${stat.id}: climate helper at ${gw.helper} did not answer; ${what} outcome unknown`);
  } else if (answer.code !== 200) {
    const why = answer.data && answer.data.error ? answer.data.error : `HTTP ${answer.code}`;
    console.warn(`${stat.id}: ${what}: ${why}`);
  } else {
    console.info(`${stat.id}: sent ${what}`);
  }
  const hasFullThermostat = answer.data && typeof answer.data === 'object' && answer.data.id === stat.id
    && (answer.data.temperature !== undefined || answer.data.temperature_display !== undefined
      || answer.data.mode !== undefined || answer.data.online !== undefined);
  if (hasFullThermostat) {
    showThermostat(gw, stat, answer.data, null);
  } else if (answer.code === 200 && matchesBuilding(gw, answer.data)) {
    showBuilding(gw, answer);
  } else {
    if (answer.data && typeof answer.data === 'object') {
      const ws = enumVal(firstDefined(answer.data.last_write_state, answer.data.write_state), WRITE_STATES);
      if (ws !== 'UNDEF') reading(`${stat.id}_write_state`, ws);
    }
    if (answer.code !== 0) readBuilding(gw);
  }
  return concluded(answer);
}

if (Array.isArray(DEVICES) && DEVICES.length > 0) {
  openhab.rules.JSRule({
    id: `tekmar_cloud_${DEVICES[0].id}_poll`,
    name: 'Tekmar cloud: read building plant and thermostat state from the climate helper',
    triggers: [openhab.triggers.GenericCronTrigger(POLL)],
    execute: () => {
      for (const gw of DEVICES) readBuilding(gw);
    },
  });

  for (const gw of DEVICES) {
    if (gw.hasGateway) {
      thermiteDevice.commandRule({
        id: `tekmar_cloud_${gw.id}_scene_command`,
        name: `${gw.id}: send building scene commands through the climate helper`,
        device: gw.id,
        items: [`${gw.id}_scene`],
        direct: (event) => handleSceneCommand(gw, event),
      });
    }
    for (const stat of gw.thermostats) {
      thermiteDevice.commandRule({
        id: `tekmar_cloud_${stat.id}_command`,
        name: `${stat.id}: send thermostat mode and setpoint commands through the climate helper`,
        device: stat.id,
        items: [
          `${stat.id}_climate_mode`,
          `${stat.id}_climate_setpoint`,
          `${stat.id}_cool_setpoint`,
          `${stat.id}_floor_setpoint`,
        ],
        direct: (event) => handleThermostatCommand(gw, stat, event),
      });
    }
  }
}
