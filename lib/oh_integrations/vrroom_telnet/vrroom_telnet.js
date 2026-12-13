// HDFury VRROOM HDMI switches over telnet (lib/oh_integrations/vrroom_telnet).
//
// DEVICES lists each switch: its id (its Items are <id>_input and
// <id>_reboot), the host and port of its telnet server and its number of
// inputs. The rule keeps one connection open to each switch and every 10 s
// asks it which input TX0 shows (`get insel`, answered `insel <tx0> <tx1>`)
// and posts it, changed or not: each read is an Item update that keeps the
// reading fresh for the room policy worker, which counts one older than
// 30 s as unknown (thermiteDevice.reading). Between polls it listens: with
// its ipinterrupt setting on, the switch says `int` on the connection
// whenever a stream changes, and the rule reads it again at once on that
// connection. The listening never connects: a switch that closed or stopped
// answering is left to the poll and its backoff. A new connection asks `get
// ipinterrupt` and turns the setting on when the switch answers that it is
// off (it is off from the factory, and a reset turns it off); no answer
// changes nothing.
//
// A command to <id>_input, an input number, is sent as `set insel <n> 4`
// (TX1 a copy of TX0, as it always is in splitter mode) and waited for: the
// switch answers it with the new insel line, or refuses it with `insel
// err`, then the rule reads it back. A command naming no
// input of the switch is dropped. A command `reboot` to <id>_reboot sends
// `set reboot`, logged: the switch restarts without losing its settings and
// does not answer for about 15 s. That is the cure when its web server hangs
// (every HTTP request reset) while its telnet still answers; only the
// nightly reboots (reboots.js) send it unasked, to a switch the house file
// gives `reboot: nightly`.
//
// A switch that does not answer within ANSWER_MS, or closes the connection
// while answering, gets UNDEF and a new connection: at the next poll, then
// after 2, 4 and at most RETRY_POLLS polls while it keeps refusing
// (thermiteDevice.health). A command or a route probe connects at once. A
// connection the switch closed while idle is replaced at the next poll. The
// script closes its connections when it unloads (thermiteDevice.links).
//
// The switch takes lowercase ASCII commands ending in a newline and answers
// each it knows with a line, a get with the setting's name and value; a
// command it does not know gets no answer at all. The wording of the
// answers (`insel %d %d`, `insel err`, `ipinterrupt on`, `ipinterrupt err`,
// `reboot`) is taken from strings in the switch's firmware, not from a
// recorded session, so each answer is matched loosely and any other line
// is skipped while waiting. Its command list names
// one "current open IP connection" for its notices, so a read-only copy
// (SEND false, oh_render.read_only), which runs beside the live runtime,
// connects to nothing and only logs what it would send, and nothing probes
// the port (vrroom_telnet.PROBED). openHAB runs one rule of a script file at
// a time, which serializes each connection's use. Each rendered device gets
// its own context, including its ordered command, poll and listen rules.
const DEVICES = null;
const SEND = true;

const openhab = require('openhab');
let routingLifecycleActor = null;

// THERMITE_BOUNDED_IO
// THERMITE_DEVICE
const { reading, withheld } = thermiteDevice;

const POLL = '0/10 * * * * ?';
// How often the kept connections are checked for a change notice.
const LISTEN = '* * * * * ?';
// A refused switch is tried at most every this many polls.
const RETRY_POLLS = 6;
const CONNECT_MS = 2000;
// Time for the answer to one command.
const ANSWER_MS = 2000;
// The deadline of each use of a connection: at most a connect, the two
// ipinterrupt commands, a switch and a read.
const SESSION_MS = 12000;
// The deadline of a check for notices, which waits for nothing.
const LISTEN_MS = 1000;
// The insel value that makes TX1 copy TX0.
const COPY = 4;
// Optional diagnostics share this actor's connection and run separately
// from control. Optional queries occupy the actor at most SIGNAL_MS plus a
// bounded fence; slow optional replies stop this turn and fence the link
// without dropping an otherwise healthy telnet session.
const SIGNAL_MS = 1000;
const SIGNAL_ANSWER_MS = 300;
const STATUS_FIELDS = [
  ['rx0', 'RX0'], ['tx0', 'TX0'], ['aud0', 'AUD0'], ['audout', 'AUDOUT'],
  ['tx1', 'TX1'], ['aud1', 'AUD1'], ['rx1', 'RX1'],
  ['tx0sink', 'SINK0'], ['tx1sink', 'SINK1'], ['spd0', 'SPD0'], ['spd1', 'SPD1'],
];
// The answer to get insel (and to set insel): TX0's input, then TX1's. The
// switch has been seen dropping the first letter of an answer (`get status
// tx0`), so a missing `i` is taken too. An echo of the command is not one.
const INSEL = /^i?nsel\s+(\d+)\s+(\d+)$/i;
// The answer to get ipinterrupt and set ipinterrupt, and its value when off.
const INTERRUPTS = /interrupt\s+(on|off|0|1)$/i;
const OFF = /^(?:off|0)$/i;
// The answer to a command the switch refuses (`insel err`, `ipinterrupt err`).
const ERR = /\berr\b/i;
// Switches that stopped answering, logged once, and their backoff.
const health = thermiteDevice.health(RETRY_POLLS);
// Switches that sent a change notice the rule has not yet read after.
const noticed = new Set();

// Each switch's kept connection. A line it says unasked between commands
// is a change notice: any, so that a notice worded otherwise is read too.
const client = thermiteDevice.lineClient({
  eol: '\n',
  connectMs: CONNECT_MS,
  heard: (device) => noticed.add(device.id),
  onConnect: (device, link, _end, io) => {
    const state = io.ask(link, 'get ipinterrupt', ANSWER_MS, (ans) => INTERRUPTS.test(ans) || ERR.test(ans));
    const value = state && INTERRUPTS.exec(state);
    if (!link.closed && value && OFF.test(value[1])) {
      const answer = io.ask(link, 'set ipinterrupt on', ANSWER_MS, (ans) => INTERRUPTS.test(ans) || ERR.test(ans));
      console.info(`${device.id}: sent set ipinterrupt on, so that it says when a stream changes` +
        (answer === null ? '; it did not answer' : ERR.test(answer) ? `; it answered ${answer}` : ''));
    }
    if (link.closed) throw thermiteDevice.failure('closed the connection', 'no_answer');
  },
});

// Send `line`, and return the first line within ANSWER_MS that answers it:
// one matching `wanted` or ERR. Every other line (a change notice, an echo,
// an answer left over from an earlier command) is skipped: a notice needs
// no read of its own, as every use of the connection ends with get insel.
// null: no answer came.
function ask(device, link, line, wanted) {
  return client.ask(link, line, ANSWER_MS, (answer) => wanted.test(answer) || ERR.test(answer));
}

function isMatrix(device) {
  return device.outputs === 2;
}

function inputItems(device) {
  return isMatrix(device) ? [`${device.id}_tx0_input`, `${device.id}_tx1_input`] : [`${device.id}_input`];
}

function outputOf(device, itemName) {
  if (!isMatrix(device)) return itemName === `${device.id}_input` ? 0 : null;
  if (itemName === `${device.id}_tx0_input`) return 0;
  if (itemName === `${device.id}_tx1_input`) return 1;
  return null;
}

function setCommand(device, input, output) {
  return isMatrix(device) ? `set inseltx${output} ${input}` : `set insel ${input} ${COPY}`;
}

// Each output's input, from the answer to get insel: [tx0] in splitter mode,
// [tx0, tx1] in matrix mode; null when none came or an output follows the
// other without resolving to a valid input.
function shows(device, link) {
  const answer = ask(device, link, 'get insel', INSEL);
  const named = answer === null ? null : INSEL.exec(answer);
  if (!named) return null;
  const a = Number(named[1]), b = Number(named[2]);
  const tx0 = a < device.inputs ? a : (a === COPY && b < device.inputs ? b : null);
  if (!isMatrix(device)) return tx0 === null ? null : [tx0];
  const tx1 = b < device.inputs ? b : (b === COPY && a < device.inputs ? a : null);
  return tx0 === null || tx1 === null ? null : [tx0, tx1];
}

// set insel (splitter) or set inseltx0/1 (matrix), then its answer, waited
// for so that the read after it sees the switch: 'acknowledged' when the
// switch answers naming that input for the target output, 'refused' when it
// answers `insel err` or names another input, and 'unanswered' when no
// answer came in time or the switch closed the connection. Only the last
// may have switched without saying so.
function send(device, link, input, output = 0) {
  const line = setCommand(device, input, output);
  const wanted = isMatrix(device)
    ? new RegExp(`^i?nsel(?:tx${output}\\s+(\\d+)|\\s+(\\d+)\\s+(\\d+))$`, 'i')
    : INSEL;
  const answer = ask(device, link, line, wanted);
  console.info(`${device.id}: sent ${line}`);
  if (answer === null) {
    console.warn(`${device.id}: did not answer ${line}`);
    return 'unanswered';
  }
  const named = wanted.exec(answer);
  const actual = !named ? null : isMatrix(device)
    ? (named[1] !== undefined ? Number(named[1]) : Number(output === 0 ? named[2] : named[3]))
    : Number(named[1]);
  if (actual !== input) {
    console.warn(`${device.id}: answered ${line} with ${answer}`);
    return 'refused';
  }
  return 'acknowledged';
}

// One use of the switch's connection: set the target output's input if
// `input` is not null, then the read. {shown, shownAll, answer, code}: the
// target output's input (and all outputs' inputs in shownAll), or null when
// the read failed; set's answer (see send()), or null when no byte of it was
// written, so that a routing executor knows what the switch did with it even
// when the read after it failed; and the problem code of a session that
// failed (oh_integrations/_commands.py). `kept`: the open connection to use,
// which a session from the listen rule passes so that it never connects;
// else the kept one, or a new one.
function session(device, input = null, kept = null, output = 0) {
  const items = inputItems(device);
  if (!SEND) {
    if (input !== null) withheld(device, `sending ${setCommand(device, input, output)}`);
    return {shown:null, shownAll:null, answer:null, code:'read_only'};
  }
  let answer = null;
  try {
    const end = thermiteIO.deadline(SESSION_MS);
    const link = kept || client.connection(device, end);
    if (kept) thermiteIO.renew(link, end);
    if (input !== null) {
      // A write that fails part way may have sent some of the line.
      answer = 'unanswered';
      answer = send(device, link, input, output);
    }
    const shownAll = shows(device, link);
    if (shownAll === null) throw thermiteDevice.failure(link.closed ? 'closed the connection' : 'does not answer get insel', 'no_answer');
    health.answered(device.id, 'answering over telnet again');
    const shown = shownAll[output];
    if (input !== null && answer !== 'refused' && shown !== input) {
      console.warn(`${device.id}: TX${output} shows input ${shown} after ${setCommand(device, input, output)}`);
    }
    items.forEach((item, idx) => reading(item, String(shownAll[idx])));
    return {shown, shownAll, answer};
  } catch (e) {
    client.drop(device);
    const code = thermiteDevice.codeOf(e, 'no_answer');
    health.failed(device.id, `${e && e.message ? e.message : e}; its Items are UNDEF until it answers`, code);
    items.forEach((item) => reading(item, 'UNDEF'));
    return {shown:null, shownAll:null, answer, code};
  } finally {
    // Read, or failed: either way no notice is left to act on.
    noticed.delete(device.id);
  }
}

// set reboot on the switch's connection. {answer, code}: null when no byte
// of it was written, 'sent' once it was, and 'unanswered' when the write
// failed part way; and the problem code when it failed. Its input(s) are
// UNDEF until the switch answers again.
function reboot(device, source) {
  if (withheld(device, 'sending set reboot')) return {answer:null, code:'read_only'};
  let answer = null, code;
  try {
    const link = client.connection(device, thermiteIO.deadline(SESSION_MS));
    answer = 'unanswered';
    client.write(link, 'set reboot');
    answer = 'sent';
    console.warn(`${device.id}: sent set reboot` + (source ? ` (command from ${source})` : '') +
      '; it restarts and does not answer for about 15 s');
    // What it says before it goes, if anything, answers nothing later.
    client.next(link, ANSWER_MS);
  } catch (e) {
    console.warn(`${device.id}: could not send set reboot: ${e && e.message ? e.message : e}`);
    code = thermiteDevice.codeOf(e, 'no_answer');
  }
  client.drop(device);
  if (answer !== null) inputItems(device).forEach((item) => reading(item, 'UNDEF'));
  return {answer, code};
}

// How a set insel or a set reboot ended, from its {answer, code}, for the
// command record (thermiteDevice.commandRule) and the routing executor: no
// byte of it written is unsent (dropped by a read-only copy), a set reboot
// written whole is applied, an answer naming another input is the switch
// declining, and a set insel it did not answer may still have switched.
function concluded(result) {
  if (!result) return {outcome:'dropped', code:'invalid'};
  if (result.answer === null) return {outcome:result.code === 'read_only' ? 'dropped' : 'unsent', code:result.code};
  if (result.answer === 'sent' || result.answer === 'acknowledged') return {outcome:'applied'};
  if (result.answer === 'refused') return {outcome:'refused', code:'refused'};
  return {outcome:'unknown', code:'no_answer'};
}

// "2" (or "2.0") -> 2; anything else -> null.
function inputOf(command) {
  const match = /^(\d+)(\.0+)?$/.exec(command);
  return match ? Number(match[1]) : null;
}

// Prefixes come from the vendor's FW 0.63 strings (RX0: %s, TX0: %s,
// AUD0: %s, TX0SINK: %s, etc.). An echo or another stream never answers.
function signalAsk(device, link, command, pattern, end, waitMs = SIGNAL_ANSWER_MS) {
  if (link.closed || Date.now() >= end) return null;
  client.write(link, command);
  const until = Math.min(end, Date.now() + waitMs);
  for (let count = 0; count < 32 && Date.now() < until; count += 1) {
    const line = client.next(link, until - Date.now());
    if (line === null) return null;
    const match = pattern.exec(line.trim());
    if (match) return match;
    if (/^int(?:errupt)?$/i.test(line.trim())) noticed.add(device.id);
  }
  return null;
}

let signalStart = 0;
function collectSignals(device) {
  if (!SEND || device.signals === false) return;
  const observedAt = Date.now(), end = observedAt + SIGNAL_MS;
  let values = {}, reason = 'no_response';
  try {
    const link = client.listen(device, thermiteIO.deadline(SIGNAL_MS + ANSWER_MS)); // Never opens another session.
    if (link) {
      const before = signalAsk(device, link, 'get insel', INSEL, end);
      const mode = signalAsk(device, link, 'get opmode', /^o?pmode\s+(\d+)$/i, end);
      if (before && mode && Number(mode[1]) <= 5) {
        // Rotation lets a silent optional query affect only this turn,
        // rather than permanently starving the later ports.
        const fields = STATUS_FIELDS.filter(([, key]) => Number(mode[1]) > 1 || !['RX1', 'SPD1'].includes(key));
        const start = signalStart % fields.length;
        let count = 0, misses = 0;
        for (; count < fields.length; count += 1) {
          if (link.closed || Date.now() + SIGNAL_ANSWER_MS > end) break;
          const [target, key] = fields[(start + count) % fields.length];
          signalStart = (start + count + 1) % fields.length;
          const pattern = new RegExp(`^${target[0]}?${target.slice(1)}:\\s*(.+)$`, 'i');
          const answer = signalAsk(device, link, `get status ${target}`, pattern, end);
          if (!answer) {
            if (++misses >= 2) break;
            continue;
          }
          misses = 0;
          values[key] = thermiteDevice.cleanText(answer[1], 192);
        }
        // get opmode and get insel fence any delayed optional reply so the
        // telnet push link stays alive while the switch still answers control reads.
        const fenceEnd = Date.now() + ANSWER_MS;
        const afterMode = signalAsk(device, link, 'get opmode', /^o?pmode\s+(\d+)$/i, fenceEnd, ANSWER_MS);
        const after = signalAsk(device, link, 'get insel', INSEL, fenceEnd, ANSWER_MS);
        if (after && afterMode && before[1] === after[1] && before[2] === after[2] && mode[1] === afterMode[1]) {
          const found = Object.keys(values).length > 0;
          const a = Number(after[1]), b = Number(after[2]);
          // 4 follows the other output; a follow cycle has no known input.
          if (a < device.inputs) values.portseltx0 = String(a);
          else if (a === COPY && b < device.inputs) values.portseltx0 = String(b);
          if (b < device.inputs) values.portseltx1 = String(b);
          else if (b === COPY && a < device.inputs) values.portseltx1 = String(a);
          values.opmode = mode[1];
          reason = found ? null : 'no_response';
          if (!found) values = {};
        } else {
          values = {};
          reason = after && afterMode ? 'route_changed' : 'no_response';
          if (!after || !afterMode) client.drop(device); // No delayed insel can answer a control read.
        }
      } else {
        if (mode && Number(mode[1]) > 5) reason = 'invalid_response';
        else client.drop(device);
      }
    }
  } catch (_) {
    values = {};
    client.drop(device);
  }
  reading(`${device.id}_telnet_signal`, JSON.stringify({version:1, observedAt, values,
    ...(reason ? {status:'unavailable', reason} : {})}));
}

if (DEVICES.some((device) => device.signals !== false)) {
  openhab.rules.JSRule({
    id: `vrroom_telnet_${DEVICES[0].id}_signal`, name: 'HDMI switches: read native signal formats',
    triggers: [openhab.triggers.GenericCronTrigger('3/30 * * * * ?')],
    execute: () => { for (const device of DEVICES) if (device.signals !== false) collectSignals(device); },
  });
}

openhab.rules.JSRule({
  id: `vrroom_telnet_${DEVICES[0].id}_poll`,
  name: 'HDMI switches: read their input over telnet',
  triggers: [openhab.triggers.GenericCronTrigger(POLL)],
  execute: () => {
    for (const device of DEVICES) if (health.due(device.id)) session(device);
  },
});

openhab.rules.JSRule({
  id: `vrroom_telnet_${DEVICES[0].id}_listen`,
  name: 'HDMI switches: read their input again when they say it changed',
  triggers: [openhab.triggers.GenericCronTrigger(LISTEN)],
  execute: () => {
    if (!SEND) return;
    for (const device of DEVICES) {
      const link = client.listen(device, thermiteIO.deadline(LISTEN_MS));
      if (link && noticed.has(device.id)) session(device, null, link);
    }
  },
});

// Who asked for each reboot the routing actor queued, which the actor does
// not carry to execute(): {source, from, to}, `to` the time legacy() queued
// it by. The actor stamps each operation with its queuedAt, so execute()
// finds its own; any queued before it was sent or dropped.
const rebootSources = [];
// At most this many waiting (the actor's own queue holds 16).
const REBOOT_SOURCES = 16;

// The actor, its legacy() noting the source of each reboot it queues.
function sourcedActor(device) {
  if (!routingLifecycleActor) return null;
  return Object.assign(Object.create(routingLifecycleActor), {
    legacy(resource, value, sensitive, source) {
      const from = Date.now();
      const queued = routingLifecycleActor.legacy(resource, value, sensitive, source);
      if (queued && resource === `${device.id}_reboot`) {
        rebootSources.push({ source: source ? String(source) : null, from, to: Date.now() });
        if (rebootSources.length > REBOOT_SOURCES) rebootSources.shift();
      }
      return queued;
    },
  });
}

// The source of the reboot the actor queued at `queuedAt`, or null.
function rebootSource(queuedAt) {
  const at = Number(queuedAt);
  while (rebootSources.length && rebootSources[0].to < at) rebootSources.shift();
  if (rebootSources.length && rebootSources[0].from <= at) return rebootSources.shift().source;
  return null;
}

for (const device of DEVICES) {
  thermiteDevice.commandRule({
    id: `vrroom_telnet_${device.id}_command`,
    name: `${device.id}: switch its input, or reboot it, over telnet`,
    device: device.id,
    items: [...inputItems(device), `${device.id}_reboot`],
    actor: () => sourcedActor(device),
    direct: (event) => concluded(directRoutingCommand(device, event)),
  });
}

function directRoutingCommand(device, event) {
  const command = String(event.receivedCommand);
  if (event.itemName === `${device.id}_reboot`) {
    if (command !== 'reboot') {
      console.warn(`${event.itemName}: '${command}' is not reboot, dropped`);
      return;
    }
    return reboot(device, event.eventSource ? String(event.eventSource) : null);
  }
  const output = outputOf(device, event.itemName);
  if (output === null) {
    console.warn(`${event.itemName}: unknown VRROOM item, dropped`);
    return;
  }
  const input = inputOf(command);
  if (input === null || input >= device.inputs) {
    console.warn(`${event.itemName}: ${device.id} has no input '${command}', dropped`);
    return;
  }
  return session(device, input, null, output);
}

function routingProvider(fields = {}) {
  const device = DEVICES[0];
  const restart = `${device.id}_reboot`;
  function sample(resource, values) {
    const output = outputOf(device, resource);
    const raw = output === null || !values ? null
      : Array.isArray(values.shownAll) ? values.shownAll[output]
      : (output === 0 ? values.shown : null);
    if (raw === null || raw === undefined) throw Error('native_vrroom_status_unavailable');
    const field = fields[resource];
    const normalized = field && field.reports
      ? thermiteDevice.normalizeReport(field, String(raw))
      : { value: String(raw), transition: false };
    const read = thermiteDevice.sample(normalized.value);
    if (normalized.transition) read.transition = true;
    return read;
  }
  return {
    // A reboot is an action, not a value to hold; it leaves the input as it was.
    oneShot: resource => resource === restart,
    has: (resource, value) => resource === restart ? String(value) === 'reboot' :
      outputOf(device, resource) !== null && inputOf(String(value)) !== null && inputOf(String(value)) < device.inputs,
    // The answer to set insel / set inseltx<n> decides (send()). A connection
    // opened for it, and its ipinterrupt commands, precede it: their failure
    // sent nothing (unsent). An answer naming another input is the switch
    // declining (refused). A switch it acknowledged is applied even when the
    // read after it fails: the actor reads again. One it did not answer may
    // still have switched, so it alone is unknown. A set reboot written whole
    // is applied: the switch restarts, with nothing to read back.
    execute: (resource, value, operation) => {
      const queuedSource = resource === restart && operation ? rebootSource(operation.queuedAt) : null;
      const eventSource = resource === restart && operation && operation.actorSource ? String(operation.actorSource) : queuedSource;
      const result = directRoutingCommand(device, { itemName: resource, receivedCommand: value, eventSource });
      const done = concluded(result);
      if (done.outcome === 'dropped') return { outcome: 'unsent', code: done.code };
      if (done.outcome === 'unsent' && done.code === 'unreachable') return { ...done, transient: true, retryAfterMs: 1500 };
      if (done.outcome !== 'applied' || resource === restart) return done;
      return thermiteDevice.applied(() => sample(resource, result));
    },
    probe: (resource) => {
      const target = resource || inputItems(device)[0];
      const hadKept = client.listen(device, thermiteIO.deadline(LISTEN_MS)) !== null;
      let result = session(device);
      // A kept telnet socket can be half-open after a network or switch hiccup;
      // session() dropped it, so try once more on a fresh connection before failing.
      if (hadKept && result.shownAll === null) result = session(device);
      return sample(target, result);
    },
  };
}

// Set only by the routing lifecycle renderer. Legacy configuration keeps
// this device's existing command rule and protocol ownership.
const ROUTING_EXECUTOR = null;
if (ROUTING_EXECUTOR) routingLifecycleActor = require('thermite-routing-io').actor(ROUTING_EXECUTOR, routingProvider(ROUTING_EXECUTOR.fields),
  {readonly: !SEND, record: thermiteDevice.recorder(DEVICES[0].id)});
