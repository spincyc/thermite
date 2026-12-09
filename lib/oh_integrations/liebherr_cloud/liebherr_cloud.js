// Liebherr SmartDeviceBox cloud appliances through the localhost appliances
// helper (lib/oh_integrations/liebherr_cloud, lib/oh_appliances/daemon.py).
//
// DEVICES lists each appliance and its localhost helper URL. Every POLL (60 s)
// the rule polls GET /liebherr/devices/<id> and updates compartment
// temperatures, targets, mode switches, alarms, and health Items. Missing,
// null, or stale telemetry posts UNDEF (never coerced to 0 or OFF). Commands
// on controlled appliances POST to /liebherr/devices/<id>/command using the
// helper's action/zone_id/target/value contract (withheld when SEND is false
// or control is false). Indeterminate cloud write outcomes are never retried
// and never reported as confirmed.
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
const WRITE_STATES = ['idle', 'acknowledged', 'confirmed', 'different', 'indeterminate'];
const SWITCH_COMMANDS = ['ON', 'OFF'];
const MODE_SWITCH_POINTS = ['supercool', 'superfrost', 'partymode', 'nightmode'];
const TARGET_POINTS = ['primary_target', 'secondary_target'];
const NUMBER_PATTERN = /^-?\d+(?:\.\d+)?$/;

const TELEMETRY_ITEMS = [
  'primary_temp',
  'primary_target',
  'secondary_temp',
  'secondary_target',
  'supercool',
  'superfrost',
  'partymode',
  'nightmode',
  'door_alarm',
  'temp_alarm',
];
const HEALTH_ITEMS = ['online', 'has_error', 'stale', 'write_state'];

const INVALID = Object.freeze({ outcome: 'dropped', code: 'invalid' });
const READ_ONLY = Object.freeze({ outcome: 'dropped', code: 'read_only' });
const NOT_READY = Object.freeze({ outcome: 'unsent', code: 'not_ready' });

const health = thermiteDevice.health();
const lastZones = {};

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

function intOrNull(value) {
  return typeof value === 'number' && Number.isInteger(value) ? value : null;
}

function applianceStatus(data) {
  if (data.commissioned === false) return 'uncommissioned';
  if (data.has_error === true) return 'error';
  if (data.online === false) return 'offline';
  if (data.stale === true) return 'stale';
  if (data.ok === false) return 'unavailable';
  return 'ok';
}

function readProblemCode(data) {
  if (data.commissioned === false) return 'auth';
  const err = data.error || null;
  if (data.ok === false) {
    if (err === 'unauthorized' || err === 'forbidden'
      || err === 'authorization_unavailable' || err === 'auth_circuit_open'
      || err === 'not_commissioned' || err === 'auth_required') {
      return 'auth';
    }
    if (err === 'transport_unavailable' || err === 'transport_timeout') return 'no_answer';
    if (err === 'rate_limited') return 'busy';
    return 'other';
  }
  if (data.online === false) return 'unreachable';
  return null;
}

function clearAppliance(dev, statusValue = 'unavailable') {
  for (const suffix of TELEMETRY_ITEMS) reading(`${dev.id}_${suffix}`, 'UNDEF');
  for (const suffix of HEALTH_ITEMS) reading(`${dev.id}_${suffix}`, 'UNDEF');
  status(`${dev.id}_appliance_status`, statusValue);
}

function matchesDevice(dev, data) {
  if (!data || typeof data !== 'object') return false;
  if (data.id === dev.id) return true;
  return data.id === undefined && data.device === dev.id;
}

function extractAppliance(data) {
  const zones = data.zones;
  let primaryZone = null;
  let secondaryZone = null;
  if (Array.isArray(zones)) {
    primaryZone = zones.length > 0 && zones[0] && typeof zones[0] === 'object' ? zones[0] : null;
    secondaryZone = zones.length > 1 && zones[1] && typeof zones[1] === 'object' ? zones[1] : null;
  } else if (zones && typeof zones === 'object') {
    primaryZone = zones.primary && typeof zones.primary === 'object' ? zones.primary : null;
    secondaryZone = zones.secondary && typeof zones.secondary === 'object' ? zones.secondary : null;
  }
  const modes = data.modes && typeof data.modes === 'object' ? data.modes : null;
  const controls = data.controls && typeof data.controls === 'object' ? data.controls : null;
  const alarms = data.alarms && typeof data.alarms === 'object' ? data.alarms : null;

  let hasError = null;
  if (typeof data.has_error === 'boolean') {
    hasError = data.has_error;
  } else if (Array.isArray(data.errors)) {
    hasError = data.errors.length > 0;
  } else if (data.commissioned !== false && data.stale !== true && data.ok === true) {
    hasError = Boolean(alarms && (alarms.fault === true || alarms.error === true));
  }

  return {
    primary_zone_id: intOrNull(firstDefined(data.primary_zone_id, primaryZone && primaryZone.zone_id)),
    secondary_zone_id: intOrNull(firstDefined(data.secondary_zone_id, secondaryZone && secondaryZone.zone_id)),
    primary_temp: firstDefined(
      data.primary_temp,
      data.primary_temperature,
      primaryZone && firstDefined(primaryZone.value, primaryZone.temp, primaryZone.temperature, primaryZone.current_temp),
    ),
    primary_target: firstDefined(
      data.primary_target,
      data.primary_setpoint,
      data.primary_target_temp,
      primaryZone && firstDefined(primaryZone.target, primaryZone.setpoint, primaryZone.target_temp),
    ),
    secondary_temp: firstDefined(
      data.secondary_temp,
      data.secondary_temperature,
      secondaryZone && firstDefined(secondaryZone.value, secondaryZone.temp, secondaryZone.temperature, secondaryZone.current_temp),
    ),
    secondary_target: firstDefined(
      data.secondary_target,
      data.secondary_setpoint,
      data.secondary_target_temp,
      secondaryZone && firstDefined(secondaryZone.target, secondaryZone.setpoint, secondaryZone.target_temp),
    ),
    supercool: firstDefined(
      data.supercool,
      data.super_cool,
      modes && modes.supercool,
      controls && firstDefined(controls.supercool, controls.super_cool),
    ),
    superfrost: firstDefined(
      data.superfrost,
      data.super_frost,
      modes && modes.superfrost,
      controls && firstDefined(controls.superfrost, controls.super_frost),
    ),
    partymode: firstDefined(
      data.partymode,
      data.party_mode,
      modes && modes.partymode,
      controls && firstDefined(controls.partymode, controls.party_mode),
    ),
    nightmode: firstDefined(
      data.nightmode,
      data.night_mode,
      modes && modes.nightmode,
      controls && firstDefined(controls.nightmode, controls.night_mode),
    ),
    door_alarm: firstDefined(
      data.door_alarm,
      alarms && firstDefined(alarms.door, alarms.door_alarm),
    ),
    temp_alarm: firstDefined(
      data.temp_alarm,
      data.temperature_alarm,
      alarms && firstDefined(alarms.temp, alarms.temperature, alarms.temp_alarm),
    ),
    has_error: hasError,
  };
}

function showAppliance(dev, data) {
  const extracted = extractAppliance(data);
  const statusData = { ...data, has_error: extracted.has_error };
  health.answered(dev.id, 'the appliances helper answers again', readProblemCode(statusData));
  const isStale = data.stale === true;

  if (data.commissioned === false) {
    delete lastZones[dev.id];
  } else if (!isStale) {
    lastZones[dev.id] = {
      primary: extracted.primary_zone_id,
      secondary: extracted.secondary_zone_id,
    };
  }

  if (isStale) {
    for (const suffix of TELEMETRY_ITEMS) reading(`${dev.id}_${suffix}`, 'UNDEF');
  } else {
    reading(`${dev.id}_primary_temp`, numVal(extracted.primary_temp));
    reading(`${dev.id}_primary_target`, numVal(extracted.primary_target));
    reading(`${dev.id}_secondary_temp`, numVal(extracted.secondary_temp));
    reading(`${dev.id}_secondary_target`, numVal(extracted.secondary_target));
    reading(`${dev.id}_supercool`, switchVal(extracted.supercool));
    reading(`${dev.id}_superfrost`, switchVal(extracted.superfrost));
    reading(`${dev.id}_partymode`, switchVal(extracted.partymode));
    reading(`${dev.id}_nightmode`, switchVal(extracted.nightmode));
    reading(`${dev.id}_door_alarm`, switchVal(extracted.door_alarm));
    reading(`${dev.id}_temp_alarm`, switchVal(extracted.temp_alarm));
  }

  reading(`${dev.id}_online`, switchVal(data.online));
  reading(`${dev.id}_has_error`, switchVal(extracted.has_error));
  reading(`${dev.id}_stale`, switchVal(data.stale));
  const ws = firstDefined(data.last_write_state, data.write_state);
  reading(`${dev.id}_write_state`, enumVal(ws, WRITE_STATES));
  status(`${dev.id}_appliance_status`, applianceStatus(statusData));
}

function showAnswer(dev, answer) {
  const data = answer.data;
  const uncommissioned = answer.code === 404 && matchesDevice(dev, data) && data.commissioned === false;
  if ((answer.code !== 200 && !uncommissioned) || !matchesDevice(dev, data)) {
    const code = answer.code !== 0 ? 'protocol' : answer.unreached ? 'unreachable' : 'no_answer';
    const why = `the appliances helper at ${dev.helper} does not answer for ${dev.id}; appliance Items are UNDEF until it does`;
    delete lastZones[dev.id];
    health.failed(dev.id, why, code);
    clearAppliance(dev, 'unavailable');
    return;
  }
  showAppliance(dev, data);
}

function readDevice(dev) {
  showAnswer(dev, call(dev.helper, 'GET', `/liebherr/devices/${dev.id}`, null, READ_MS));
}

function concluded(answer) {
  if (answer.code === 200) {
    const data = answer.data;
    if (data && typeof data === 'object'
      && (data.indeterminate === true || data.last_write_state === 'indeterminate' || data.write_state === 'indeterminate')) {
      return { outcome: 'unknown', code: 'no_answer', answer };
    }
    return { outcome: 'applied', answer };
  }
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

function parseTarget(itemName, raw) {
  if (!NUMBER_PATTERN.test(raw)) {
    console.warn(`${itemName}: '${raw}' is not a numeric target temperature, dropped`);
    return null;
  }
  const value = Number(raw);
  if (!Number.isFinite(value)) {
    console.warn(`${itemName}: '${raw}' is not finite, dropped`);
    return null;
  }
  return value;
}

function hasFullSnapshot(dev, data) {
  return matchesDevice(dev, data)
    && (data.primary_temp !== undefined || data.primary_temperature !== undefined
      || data.primary_target !== undefined || data.supercool !== undefined
      || data.online !== undefined || data.zones !== undefined);
}

function handleCommand(dev, event) {
  const point = event.itemName.slice(dev.id.length + 1);
  const raw = String(event.receivedCommand).trim();
  let payload = null;
  let what = '';

  if (MODE_SWITCH_POINTS.includes(point)) {
    if (!SWITCH_COMMANDS.includes(raw)) {
      console.warn(`${dev.id}_${point}: '${raw}' is not ON or OFF, dropped`);
      return INVALID;
    }
    payload = { action: point, value: raw === 'ON' };
    what = `${point} ${raw}`;
  } else if (TARGET_POINTS.includes(point)) {
    const target = parseTarget(event.itemName, raw);
    if (target === null) return INVALID;
    payload = { action: 'temperature', target };
    what = `${point} ${target}`;
  } else {
    return INVALID;
  }

  if (!dev.control) {
    console.info(`${dev.id}: observe-only, not sending ${what}`);
    return READ_ONLY;
  }
  if (withheld(dev, `sending ${what}`)) return READ_ONLY;

  if (point === 'primary_target') {
    const zones = lastZones[dev.id];
    if (zones && Number.isInteger(zones.primary)) {
      payload.zone_id = zones.primary;
    }
  } else if (point === 'secondary_target') {
    if (!lastZones[dev.id]) readDevice(dev);
    const zones = lastZones[dev.id];
    if (!zones || !Number.isInteger(zones.secondary)) {
      console.warn(`${dev.id}_secondary_target: secondary temperature zone is unavailable on this appliance, not sent`);
      return NOT_READY;
    }
    payload.zone_id = zones.secondary;
  }

  const answer = call(dev.helper, 'POST', `/liebherr/devices/${dev.id}/command`, payload, SEND_MS);
  if (answer.code === 0) {
    console.warn(`${dev.id}: appliances helper at ${dev.helper} did not answer; ${what} outcome unknown`);
  } else if (answer.code !== 200) {
    const why = answer.data && answer.data.error ? answer.data.error : `HTTP ${answer.code}`;
    console.warn(`${dev.id}: ${what}: ${why}`);
  } else {
    console.info(`${dev.id}: sent ${what}`);
  }

  if (hasFullSnapshot(dev, answer.data)) {
    showAppliance(dev, answer.data);
  } else {
    if (answer.data && typeof answer.data === 'object') {
      const ws = enumVal(firstDefined(answer.data.last_write_state, answer.data.write_state), WRITE_STATES);
      if (ws !== 'UNDEF') reading(`${dev.id}_write_state`, ws);
    }
    if (answer.code !== 0) readDevice(dev);
  }
  return concluded(answer);
}

if (Array.isArray(DEVICES) && DEVICES.length > 0) {
  openhab.rules.JSRule({
    id: `liebherr_cloud_${DEVICES[0].id}_poll`,
    name: 'Liebherr cloud: read appliance state from the appliances helper',
    triggers: [openhab.triggers.GenericCronTrigger(POLL)],
    execute: () => {
      for (const dev of DEVICES) readDevice(dev);
    },
  });

  for (const dev of DEVICES) {
    thermiteDevice.commandRule({
      id: `liebherr_cloud_${dev.id}_command`,
      name: `${dev.id}: send mode and target temperature commands through the appliances helper`,
      device: dev.id,
      items: [
        `${dev.id}_supercool`,
        `${dev.id}_superfrost`,
        `${dev.id}_partymode`,
        `${dev.id}_nightmode`,
        `${dev.id}_primary_target`,
        `${dev.id}_secondary_target`,
      ],
      direct: (event) => handleCommand(dev, event),
    });
  }
}
