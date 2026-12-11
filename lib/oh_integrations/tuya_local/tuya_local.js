// Tuya Local Wi-Fi smart plugs through the localhost power helper
// (lib/oh_integrations/tuya_local, lib/oh_power/daemon.py).
//
// DEVICES lists each plug and its localhost helper URL. Every POLL (30 s) the
// rule polls GET /power/devices/<id> and updates power, electrical metering,
// connectivity, staleness, fault, write state, and status Items. Missing,
// null, or stale telemetry posts UNDEF (never coerced to 0 or OFF). Commands
// on controlled plugs POST to /power/devices/<id>/command (withheld when SEND
// is false or control is false). Indeterminate writes are never auto-retried.
const DEVICES = null;
const SEND = true;

const openhab = require('openhab');

// THERMITE_BOUNDED_IO
// THERMITE_DEVICE
const { reading, status, withheld } = thermiteDevice;

const POLL = '0/30 * * * * ?';
const CONNECT_MS = 1000;
const READ_MS = 5000;
const SEND_MS = 10000;
const WRITE_STATES = ['idle', 'acknowledged', 'confirmed', 'different', 'indeterminate'];
const SWITCH_COMMANDS = ['ON', 'OFF'];

const TELEMETRY_ITEMS = [
  'power',
  'power_watts',
  'current_amps',
  'voltage_volts',
  'energy_kwh',
];
const HEALTH_ITEMS = ['connected', 'has_error', 'stale', 'write_state'];

const INVALID = Object.freeze({ outcome: 'dropped', code: 'invalid' });
const READ_ONLY = Object.freeze({ outcome: 'dropped', code: 'read_only' });
const NOT_READY = Object.freeze({ outcome: 'unsent', code: 'not_ready' });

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

function numVal(value) {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : 'UNDEF';
}

function switchVal(value) {
  return typeof value === 'boolean' ? (value ? 'ON' : 'OFF') : 'UNDEF';
}

function enumVal(value, allowed) {
  return typeof value === 'string' && allowed.includes(value) ? value : 'UNDEF';
}

function plugStatus(data) {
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
  if (err === 'auth_error' || err === 'not_commissioned') return 'auth';
  if (err === 'transport_timeout') return 'no_answer';
  if (err === 'transport_unavailable') return 'unreachable';
  if (data.online === false) return 'unreachable';
  if (data.ok === false) return 'protocol';
  return null;
}

function clearPlug(dev, statusValue = 'unavailable') {
  for (const suffix of TELEMETRY_ITEMS) reading(`${dev.id}_${suffix}`, 'UNDEF');
  for (const suffix of HEALTH_ITEMS) reading(`${dev.id}_${suffix}`, 'UNDEF');
  status(`${dev.id}_power_status`, statusValue);
}

function applySnapshot(dev, data) {
  health.answered(dev.id, 'the power helper answers again', readProblemCode(data));
  const stale = data.stale === true;
  const commissioned = data.commissioned !== false;
  const fresh = commissioned && !stale && data.online === true;

  if (fresh) {
    reading(`${dev.id}_power`, switchVal(data.switch_on));
    reading(`${dev.id}_power_watts`, numVal(data.power_watts));
    reading(`${dev.id}_current_amps`, numVal(data.current_amps));
    reading(`${dev.id}_voltage_volts`, numVal(data.voltage_volts));
    reading(`${dev.id}_energy_kwh`, numVal(data.energy_kwh));
  } else {
    for (const suffix of TELEMETRY_ITEMS) reading(`${dev.id}_${suffix}`, 'UNDEF');
  }

  reading(`${dev.id}_connected`, switchVal(data.online));
  reading(`${dev.id}_has_error`, switchVal(data.has_error));
  reading(`${dev.id}_stale`, switchVal(data.stale));
  reading(`${dev.id}_write_state`, enumVal(data.write_state, WRITE_STATES));
  status(`${dev.id}_power_status`, plugStatus(data));
}

function poll(dev) {
  const r = call(dev.helper, 'GET', `/power/devices/${dev.id}`, null, READ_MS);
  if (r.code === 404) {
    health.failed(dev.id, `${dev.id} is not commissioned in the power helper`, 'auth');
    clearPlug(dev, 'uncommissioned');
    return;
  }
  if (r.code !== 200 || !r.data || typeof r.data !== 'object') {
    const code = r.code !== 0 ? 'protocol' : r.unreached ? 'unreachable' : 'no_answer';
    health.failed(dev.id, `the power helper at ${dev.helper} does not answer for ${dev.id}`, code);
    clearPlug(dev, 'unavailable');
    return;
  }
  applySnapshot(dev, r.data);
}

function sendPower(dev, event) {
  if (!dev.control) return READ_ONLY;
  const cmd = String((event && event.receivedCommand) || '').trim().toUpperCase();
  if (!SWITCH_COMMANDS.includes(cmd)) return INVALID;
  if (withheld(dev, `switching ${dev.id} ${cmd}`)) return READ_ONLY;

  const body = { state: cmd };
  const r = call(dev.helper, 'POST', `/power/devices/${dev.id}/command`, body, SEND_MS);
  if (r.code === 0) {
    return r.unreached
      ? { outcome: 'unsent', code: 'unreachable' }
      : { outcome: 'unknown', code: 'no_answer' };
  }
  if (r.code === 403) return READ_ONLY;
  if (r.code === 400) return INVALID;
  if (r.code === 404 || r.code === 409) {
    if (r.data && r.data.device) applySnapshot(dev, r.data.device);
    if (r.data && r.data.error === 'not_commissioned') return NOT_READY;
    return { outcome: 'refused', code: 'protocol' };
  }
  if (r.code === 504 || r.code === 502) {
    if (r.data && r.data.device) applySnapshot(dev, r.data.device);
    return { outcome: 'unknown', code: 'no_answer' };
  }
  if (r.code !== 200 || !r.data) {
    return { outcome: 'unknown', code: 'protocol' };
  }
  if (r.data.device) applySnapshot(dev, r.data.device);
  if (r.data.write_state === 'confirmed' || r.data.write_state === 'acknowledged') {
    return { outcome: 'applied' };
  }
  return { outcome: 'unknown', code: 'no_answer' };
}

if (Array.isArray(DEVICES) && DEVICES.length > 0) {
  openhab.rules.JSRule({
    id: `tuya_local_${DEVICES[0].id}_poll`,
    name: 'Tuya Local: read smart plug state from the power helper',
    triggers: [openhab.triggers.GenericCronTrigger(POLL)],
    execute: () => {
      for (const dev of DEVICES) poll(dev);
    },
  });

  for (const dev of DEVICES) {
    if (!dev.control) continue;
    thermiteDevice.commandRule({
      id: `tuya_local_${dev.id}_command`,
      name: `${dev.id}: send smart plug switch command through the power helper`,
      device: dev.id,
      items: [`${dev.id}_power`],
      direct: (event) => sendPower(dev, event),
    });
  }
}
