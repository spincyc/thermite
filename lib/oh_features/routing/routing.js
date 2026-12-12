// Room Source selectors over the HDMI and USB matrices. With TABLE.lifecycle,
// ordered execution, quarantine and recovery are described at the top of
// lifecycle_io.js (thermite-routing-io) and planning in lifecycle.js.
//
// TABLE comes from the routing in instance/devices.yaml. For each room it
// names the room's Source Item, the port Items to command for each choice
// (choices: the HDMI output first, then the room's HDMI switch, then its USB
// device ports), and the choice each input on the room's HDMI output means
// (hdmi is null for a room the matrix does not feed). A room with an HDMI
// switch in front of its display (switch) also names the switch's Item, its
// input from the matrix, and the choice each of its other inputs means.
// Its stages are its display, then its receiver: each one's power and input
// Items, the input the signal before it arrives on (feed; null for none) and
// the choice each of its other inputs means. For each choice, power lists
// what is turned on first, inputs what is switched once the matrices are,
// and after what is sent last: the power turned off for Off, and the room's
// actions (the example's curtain and lights). TABLE.edid, when the routing
// has edid, names each source input's EDID Item, the EDID code each room's
// HDMI output gives its sources, and the code for an input no room shows
// (idle; null leaves it).
//
// Only a command sent to openHAB writes. A device just woken may miss an
// input command, so the inputs are sent again at each of RESEND_MS while the
// room has no newer choice, to any device that has not shown its input since
// the choice: one that has, or showed it already, is left alone, even when it
// is switched away at the device. An Item that is not there, such as the action Item of a device
// whose integration is not written yet, is skipped and named in the log.
//
// The Source state is always read back: Off while the room's display or
// receiver reports its power off; else from the display's input, then the
// receiver's, while each shows the signal before it; an unread input makes
// the Source unknown, since the device may show a source cabled to it alone.
// Then from the room's HDMI switch and, while that
// shows the matrix, the HDMI output. So it also shows switches made at the
// front panel or on a web page, and goes UNDEF when the matrix or the switch
// does not answer or a device shows an input this room does not offer; such
// a read-back writes nothing. A receiver is read seconds after the matrix,
// so while the room's receiver or display still reports otherwise than its
// last choice sent it, for up to RECENT_MS, the Source is left as it is: a
// remote waiting for the choice then never sees the room as it was before.
// An input cleared in standby is waited for when its device is woken too:
// power coming back alone does not finish the choice.
//
// EDIDs follow the choices. Choosing a source sets its input's EDID to the
// room's code before switching, every time, so the source picks a mode the
// room's display shows. A room's edid_by_source takes precedence while it
// uses that input on its own feed. Otherwise the last chooser wins. Once the switch is
// read back, the room has left the input it showed before: if other rooms
// still show that input, however they were switched, and its EDID suits none
// of them, it gets the code of the one that chose it most recently in
// openHAB; once no room shows it, the idle code. A choice not yet read back
// keeps its EDID claim: delayed device updates do not prove the switch failed.
// A later choice, including Off, explicitly releases or replaces that claim.
// A source on a room's HDMI switch has no matrix input: choosing it turns
// the room's HDMI output off, which for EDIDs is choosing Off.
//
// A synced route (zone sync, below) claims no EDID: the follower's zone
// shows its leader's output, so the source keeps the leader's code, and the
// follower leaving it finds that code suiting the leader and writes nothing.
// A follower that claimed the source on its own route just before syncing
// (its leader's output still switching) hands that claim back as it syncs,
// as a room leaving would. When its sync ends while its own output stays on
// the source (break before, or the leader's output switched elsewhere), its
// own receiver input carries the picture, and that input may not take the
// mode the leader's code chose: the source gets the follower's code then,
// as its zone changes input, unless it has it already.
//
// NULL or UNDEF (the matrix not answering) is no input, so the input an
// output showed before is the last one known. A change that names the same
// input ("3" -> "3.0") is no switch.
//
// One missed read is not yet a matrix that does not answer: the house's
// BK-808 misses a poll, its Items UNDEF until the next 8 s later, many
// times a day. So for the Source alone, a room's HDMI output, audio output
// or HDMI switch Item (TABLE.reads: each with its hold, one and a half of
// its device's polls) that reads NULL or UNDEF after a known input still
// shows that input, with no readback problem, until the next read, a second
// read that finds nothing (an update, changed or not), or the hold's end,
// whichever comes first: then the Source is unknown and the problem names
// the Item, as at once before. An input read before the room's last choice
// is never held, so a held input never confirms a choice; and nothing else
// here holds one: the EDIDs, zone sync, the lifecycle planner and the hot-
// plug count see the Items as they are.
//
// A matrix that reports each output's hot-plug (oh_integrations/_hotplug.py)
// says whether a display is cabled to the output a room's HDMI output or
// HDMI switch names (hdmiHotplug, switch.hotplug); a matrix confirms a
// switch of an output with nothing on it all the same. Once TABLE.hotplug
// reports reads in a row, the last absentMs or more after the first, found
// none while every device the room powers reported on, the room's display
// is missing from that output: the Source is UNDEF, and the readback problem
// names the output (no_display), while those devices stay on and until a
// read finds a display there. A read while they are not all on, or of
// nothing (UNDEF), starts the count again; a display is never taken for
// missing for its standby or for a moment's drop as it wakes.
//
// Zone sync. A follower's receiver is another zone of its leader's (sync:
// the leader, the leader's HDMI output Item, the follower zone's input Item
// and, for each source both rooms take from the matrix, the synced route:
// its planner route, the zone input that shows the leader's output, and the
// inputs it sends). While both rooms chose that source the follower's zone
// takes the leader's input, so the two pictures are one; the follower's own
// matrix output stays on the source, so falling back is only an input
// change and its EDID (above). Off is never synced. The rule remembers each
// room's last choice and whether a follower is synced:
// - Break before: before a leader's new choice is claimed, each follower
//   synced on another source goes back to its own route, in the same
//   planner transaction and first; if the leader is refused, they are put
//   back before anything leaves it.
// - Make after: a follower syncs only while its leader's choice is the same
//   source and the leader's output shows it, never while the leader is mid
//   change, so its zone never shows the leader's previous picture.
// - Reconcile: each read-back of the leader's output breaks a synced
//   follower it shows something else on (front panel, another controller),
//   and makes an unsynced one it now shows; NULL or UNDEF changes nothing.
// - Lease = reference count: a synced planner route leases the leader's
//   output at the source. The leader cannot move it while a follower is
//   synced; the planner parks it only once the leader released it and
//   neither room holds it. The follower never writes it.
// - Left: zone sync moves a follower only while its room shows its choice
//   (or is on its way there). One turned off or switched elsewhere at its
//   own devices is never turned back on for another room: it leaves, its
//   planner claims end without a write, and like a room yielded to a manual
//   command it takes no part until its next choice.
// A follower on its leader's input reads its source back from the leader's
// output. After a reload the planner's journal (else what each room shows)
// says what each room last chose.
//
// Each command is logged at info as
//   routing command room=<id> choice=<choice> origin=<origin> route=<id|->
// (outcome=refused reason=unknown_choice, at warn, for a choice the room does
// not offer). A gateway command's source names its origin and the 8-hex
// command id of the gateway's journal line (commandSource()); any other
// source is origin=openhab, other or none, never its text. With
// TABLE.lifecycle the id rides the planner request as a log label only, so
// executor ticket lines and a route's deadline warning carry route=<id> too.
const TABLE = null;

const openhab = require('openhab');
const nowMs = () => typeof Java === 'undefined' ? Date.now() : Number(Java.type('java.lang.System').nanoTime()) / 1000000;

const EDID = TABLE.edid;
// After a choice, when its inputs are sent again.
const RESEND_MS = [5000, 15000, 30000];
// Room id -> {due, timers}: the inputs its last choice sent that no device
// has shown yet (Item -> value), and the timers sending them again.
const resends = new Map();
// Source Item -> {choice, items, deadline, timer}: its room's receiver and
// display power and input Items that still report otherwise than its last choice
// sent them (Item -> value), and the timer that stops waiting for them.
const holds = new Map();
// How long to hold stage readback during a choice: 15 s, or longer for a
// room whose stage reads at a slower poll (room.holdMs, falling back to
// TABLE.holdMs). Also how long an EDID this script gave stands for the
// input's EDID Item, which only a poll updates.
const RECENT_MS = TABLE.holdMs;
const PARTIAL = TABLE.partial || 'partial';

function holdOf(room) {
  return room && Number.isFinite(room.holdMs) && room.holdMs > 0 ? room.holdMs : RECENT_MS;
}

function switchesOf(room) {
  if (Array.isArray(room.switches)) return room.switches;
  return room.switch ? [room.switch] : [];
}
// Source Item + ' ' + hot-plug Item -> {since, reports, missing}: when the
// first of the reads in a row that found no display on the room's output
// came, how many came, and whether they made its display missing.
const plugs = new Map();
// HDMI output Item -> the input it showed at its last read-back (null until known).
const showing = new Map();
// HDMI output Item -> pending input and, when leaving an active override,
// the old input to protect until the switch is confirmed.
const pendingOf = new Map();
// input -> {code, at}: the EDID code this script last gave it, and when.
const given = new Map();
// input -> the HDMI output Items whose rooms chose it, the latest last.
const chosen = new Map();
// Room id -> {choice, synced}: its last choice routed and, for a follower,
// whether that route is on its leader's output. Bounded by the room count.
const intents = new Map();
// Source Item -> what its room last read back while not held.
const lastShown = new Map();
// Item of TABLE.reads -> {value, misses, since, timer}: the input its last
// read found (null: none known, or none since its room's last choice), how
// many reads since found nothing, when the first of those came, and the
// timer that ends its hold.
const reads = new Map();
// Item of TABLE.reads -> the rooms whose Source is read from it.
const readers = new Map();
// Numeric port Items in TABLE.reads (normalized via numberOf); stage Items use reported().
const numericReads = new Set();

// Telemetry, as JSON in METRICS_ITEM (version 1) for the metrics exporter:
// each choice routed is observed once, in seconds, as confirmed (a readback
// shows it), deadline (the first readback from RECENT_MS on does not; a
// newer choice then counts the deadline too) or superseded (a newer choice
// came first); resends counts rounds that sent a command; the executor's
// operation outcomes and device failures come from executor.telemetry().
// Zone ids, fixed names and counts only, since this script loaded. Posted
// only on change, at most once per PUBLISH_MS, the last change by a timer.
// A fault here is logged once and never reaches routing.
const METRICS_ITEM = 'house_routing_metrics';
const telemetry = (() => {
  const BUCKETS = [1, 2, 4, 8, 15, 30, 60, 120, 240, 360], PUBLISH_MS = 10000;
  const route = Object.create(null), resent = Object.create(null), open = new Map();
  let last = null, at = -Infinity, timer = null, failed = false;
  const guard = (fn) => (...args) => {
    try { return fn(...args); } catch (_) {
      if (!failed) console.warn('routing telemetry hit an internal error; routing is unaffected');
      failed = true;
      return undefined;
    }
  };
  function collectQuarantines() {
    const merged = new Map();
    if (executor && typeof executor.quarantines === 'function') {
      for (const row of executor.quarantines()) merged.set(`${row.device}\0${row.slot}`, row);
    }
    if (lifecycle && typeof lifecycle.quarantines === 'function') {
      for (const row of lifecycle.quarantines()) merged.set(`${row.device}\0${row.slot}`, row);
    }
    return [...merged.values()].sort((a, b) => a.device.localeCompare(b.device) || a.slot.localeCompare(b.slot));
  }
  function publish() {
    timer = null;
    const counts = executor && typeof executor.telemetry === 'function' ? executor.telemetry() : {};
    const routes = {};
    for (const [zone, outcomes] of Object.entries(route)) {
      routes[zone] = {};
      for (const [outcome, h] of Object.entries(outcomes)) {
        routes[zone][outcome] = { buckets: h.buckets.slice(), count: h.count, sum: Math.round(h.sum * 1000) / 1000 };
      }
    }
    const payload = { version: 1, route: routes, operations: counts.operations || {},
      failures: counts.failures || {}, resends: resent };
    if (lifecycle) payload.quarantines = collectQuarantines();
    const value = JSON.stringify(payload);
    if (value === last) return;
    const item = openhab.items.getItem(METRICS_ITEM, true);
    if (item === null) return;
    item.postUpdate(value);
    last = value;
    at = nowMs();
  }
  function touch() {
    if (timer !== null) return;
    const wait = at + PUBLISH_MS - nowMs();
    if (wait <= 0) publish();
    else timer = setTimeout(guard(publish), wait);
  }
  function observe(entry, outcome, ms) {
    open.delete(TABLE.rooms[entry.zone].item);
    const seconds = Math.max(0, ms) / 1000;
    const outcomes = route[entry.zone] || (route[entry.zone] = Object.create(null));
    const h = outcomes[outcome] || (outcomes[outcome] = { buckets: BUCKETS.map(() => 0), count: 0, sum: 0 });
    // Deadlines are counted in _count only, never observed into duration buckets.
    if (outcome !== 'deadline') {
      BUCKETS.forEach((le, i) => { if (seconds <= le) h.buckets[i] += 1; });
      h.sum += seconds;
    }
    h.count += 1;
    touch();
  }
  try {
    require('@runtime').lifecycleTracker.addDisposeHook(() => { if (timer !== null) clearTimeout(timer); timer = null; });
  } catch (_) {
    console.warn('routing telemetry could not register its dispose hook');
  }
  return {
    // A room's new choice, before its hold: one still open is superseded,
    // or counted at its deadline if that passed first.
    choose: guard((zone, choice, deadlineMs = RECENT_MS) => {
      const item = TABLE.rooms[zone].item, now = nowMs(), entry = open.get(item);
      if (entry) observe(entry, now >= entry.deadline ? 'deadline' : 'superseded', Math.min(now, entry.deadline) - entry.start);
      const limit = Number.isFinite(deadlineMs) && deadlineMs > 0 ? deadlineMs : RECENT_MS;
      open.set(item, { zone, choice: String(choice), start: now, deadline: now + limit });
    }),
    // What a readback posted for the room with this Source Item.
    shown: guard((item, value) => {
      const entry = open.get(item), now = nowMs();
      if (!entry) return;
      if (String(value) === entry.choice) observe(entry, 'confirmed', now - entry.start);
      else if (now >= entry.deadline) observe(entry, 'deadline', entry.deadline - entry.start);
    }),
    resent: guard((zone) => {
      resent[zone] = (resent[zone] || 0) + 1;
      touch();
    }),
    cancel: guard((item) => {
      open.delete(item);
    }),
    touch: guard(touch),
  };
})();

function has(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

// "3" (or "3.0") -> "3"; NULL, UNDEF and anything else -> null.
function numberOf(state) {
  const match = /^(\d+)(\.0+)?$/.exec(String(state));
  return match ? String(Number(match[1])) : null;
}

// An openHAB event source as {origin, route}. The gateway sends
// `X-OpenHAB-Source: thermite.<origin>:<id>`, which openHAB's REST API
// delegates as `thermite.<origin>:<id>=>org.openhab.core.io.rest$<user>`.
// The same parser is commandSource() in lifecycle_io.js, which this script
// requires only with TABLE.lifecycle; the routing harness checks they agree.
const THERMITE_SOURCE = /^thermite\.([a-z_]{2,16}):([0-9a-f]{8})$/;
function commandSource(source) {
  const text = typeof source === 'string' ? source : source === null || source === undefined ? '' : String(source);
  const first = text.split('=>', 1)[0];
  const match = THERMITE_SOURCE.exec(first);
  if (match) return { origin: match[1], route: match[2] };
  return { origin: text === '' ? 'none' : first.startsWith('org.openhab.') ? 'openhab' : 'other', route: null };
}

// openHAB can load this script before it adds the Items, and drops a
// script that throws, with its rules. A room whose Items are not there yet
// is read back by its rules instead: their triggers start once the Items
// are added, and the matrix's first poll changes the HDMI output from NULL.
function ready(room) {
  return [room.item]
    .concat(room.hdmi ? [room.hdmi] : [], room.audioHdmi ? [room.audioHdmi] : [], switchesOf(room).map((sw) => sw.item))
    .every((item) => openhab.items.getItem(item, true) !== null);
}

// A String or Switch Item's state; null for NULL, UNDEF or no such Item.
function reported(name) {
  const item = openhab.items.getItem(name, true);
  const state = item === null ? 'NULL' : String(item.state);
  return state === 'NULL' || state === 'UNDEF' ? null : state;
}

function stateOf(item) {
  const found = openhab.items.getItem(item, true);
  return found === null ? null : numberOf(found.state);
}

function send(item, value) {
  const found = openhab.items.getItem(item, true);
  if (found !== null) found.sendCommand(String(value));
}

// Steps to the room's devices: those whose Item is not there are skipped.
function sendDevices(room, steps) {
  const skipped = [];
  for (const [name, value] of steps) {
    const item = openhab.items.getItem(name, true);
    if (item === null) skipped.push(name);
    else item.sendCommand(String(value));
  }
  if (skipped.length) console.info(`${room.label}: no Item ${skipped.join(', ')}; skipped`);
}

// A choice's route to a room's devices: the follower's synced one when
// `synced` (sync.choices), else its own. plan names it to the planner.
function routeOf(room, choice, synced) {
  const sync = synced && room.sync && has(room.sync.choices, choice) ? room.sync.choices[choice] : null;
  return sync ? { choice, plan: sync.plan, inputs: sync.inputs, synced: true }
    : { choice, plan: choice, inputs: room.inputs[choice], synced: false };
}

// A planner route of the room as its choice, and whether it is synced.
function choiceOf(room, plan) {
  const choices = room.sync ? Object.keys(room.sync.choices) : [];
  const synced = choices.find((choice) => room.sync.choices[choice].plan === plan);
  return synced === undefined ? { choice: plan, synced: false } : { choice: synced, synced: true };
}

function resend(id, room, target) {
  const last = resends.get(id);
  if (last) last.timers.forEach((timer) => clearTimeout(timer));
  resends.delete(id);
  const due = target.inputs.filter(([name, value]) => {
    if (TABLE.lifecycle && has(TABLE.lifecycle.resources, name)) return false;
    const item = openhab.items.getItem(name, true);
    return item !== null && String(item.state) !== String(value);
  });
  if (due.length === 0) return;
  const entry = { due: new Map(due.map(([name, value]) => [name, String(value)])) };
  entry.timers = RESEND_MS.map((ms) => setTimeout(() => {
    for (const [name, value] of entry.due) {
      const item = openhab.items.getItem(name, true);
      if (item === null || String(item.state) === value) entry.due.delete(name);
    }
    if (entry.due.size) sendDevices(room, [...entry.due]);
    if (entry.due.size) telemetry.resent(id);
  }, ms));
  resends.set(id, entry);
}

// A device that shows the input its room's last choice sent it is not sent
// it again.
function arrived(id, name, state) {
  const entry = resends.get(id);
  if (entry && entry.due.get(name) === String(state)) entry.due.delete(name);
}

function release(room) {
  const entry = holds.get(room.item);
  if (!entry) return;
  clearTimeout(entry.timer);
  holds.delete(room.item);
}

// Before a route is sent: what it sends the room's receiver and display
// that they report otherwise. A waking device's existing input Item is also
// waited for while it reports nothing: standby clears some TVs' inputs.
function hold(room, target, holdMs = null) {
  const choice = target.choice;
  const previous = holds.get(room.item);
  const sameChoice = previous && previous.plan === target.plan;
  release(room);
  const staged = new Set(room.stages.flatMap((stage) => [stage.power, stage.input]));
  const waking = new Set(room.stages.filter((stage) => reported(stage.power) === 'OFF'
    && room.power[choice].some(([name, value]) => name === stage.power && String(value) === 'ON'))
    .map((stage) => stage.input));
  const items = new Map();
  for (const [name, value] of room.power[choice].concat(target.inputs, room.after[choice])) {
    const state = staged.has(name) ? reported(name) : null;
    const waiting = waking.has(name) || (previous && previous.items.has(name));
    const awaiting = waiting && openhab.items.getItem(name, true) !== null;
    if ((state !== null || awaiting) && state !== String(value)) items.set(name, String(value));
  }
  if (items.size === 0) {
    if (previous) readBack(room);
    return;
  }
  // Repeating a choice keeps its unresolved input and its original deadline,
  // even after power is ON. A different choice waits for its own target values.
  const limit = Math.max(holdOf(room), Number.isFinite(holdMs) && holdMs > 0 ? holdMs : 0);
  const deadline = sameChoice ? previous.deadline : nowMs() + limit;
  const entry = { plan: target.plan, items, deadline };
  entry.timer = setTimeout(() => {
    if (holds.get(room.item) !== entry) return;
    holds.delete(room.item);
    readBack(room);
  }, Math.max(0, deadline - nowMs()));
  holds.set(room.item, entry);
}

// Every device the room powers for its upstream feed reports on: only then
// must its output find a display. A receiver bypassed on matrix sources (no
// feed input) does not gate matrix hot-plug checks.
function powered(room) {
  const req = room.stages.filter((stage) => stage.feed !== null);
  const list = req.length > 0 ? req : room.stages;
  return list.length > 0 && list.every((stage) => reported(stage.power) === 'ON');
}

// A read of a room's hot-plug Item; whether it changed if the room's display
// is missing from that output.
function plugRead(room, name) {
  const key = `${room.item} ${name}`;
  const entry = plugs.get(key) || { since: null, reports: 0, missing: false };
  plugs.set(key, entry);
  const before = entry.missing;
  const state = reported(name);
  if (state === 'ON') Object.assign(entry, { since: null, reports: 0, missing: false });
  else if (state !== 'OFF' || !powered(room)) Object.assign(entry, { since: null, reports: 0 });
  else {
    const now = nowMs();
    if (entry.since === null) entry.since = now;
    entry.reports += 1;
    if (entry.reports >= TABLE.hotplug.reports && now - entry.since >= TABLE.hotplug.absentMs) entry.missing = true;
  }
  return entry.missing !== before;
}

function unplugged(room, name) {
  const entry = name ? plugs.get(`${room.item} ${name}`) : undefined;
  return entry !== undefined && entry.missing && powered(room);
}

function rawRead(name) {
  return numericReads.has(name) ? stateOf(name) : reported(name);
}

function readOf(name) {
  if (!reads.has(name)) reads.set(name, { value: null, misses: 0, since: null, timer: null });
  return reads.get(name);
}

// The first read in a row that found nothing starts the hold; at its end
// the rooms that read the Item are read back, as at a second such read.
function missed(name, entry) {
  if (entry.since !== null) return;
  entry.since = nowMs();
  const expire = () => {
    entry.timer = null;
    if (entry.since === null || rawRead(name) !== null) return;
    const remaining = TABLE.reads[name] - (nowMs() - entry.since);
    if (remaining > 0) {
      entry.timer = setTimeout(expire, Math.ceil(remaining));
      return;
    }
    entry.value = null;
    entry.since = null;
    (readers.get(name) || []).filter(ready).forEach(readBack);
  };
  entry.timer = setTimeout(expire, TABLE.reads[name]);
}

// A read of an Item of TABLE.reads, changed or not: whether it ended the
// hold on an input, so that its rooms must be read back.
function read(name) {
  const entry = readOf(name), value = rawRead(name);
  if (value !== null) {
    if (entry.timer !== null) clearTimeout(entry.timer);
    Object.assign(entry, { value, misses: 0, since: null, timer: null });
    return false;
  }
  entry.misses += 1;
  missed(name, entry);
  return entry.misses === 2 && entry.value !== null;
}

// A room's choice: what its own Items read before it is not held for it.
function forget(room) {
  for (const name of [room.hdmi, room.audioHdmi, ...switchesOf(room).map((sw) => sw.item),
    ...(room.stages || []).flatMap((stage) => [stage.power, stage.input])]) {
    if (name && reads.has(name)) reads.get(name).value = null;
  }
}

// The value an Item shows, for the Source: its state, or while it is held
// after one missed read, the value read before it.
function held(name) {
  const value = rawRead(name);
  if (value !== null || !has(TABLE.reads, name)) return value;
  const entry = readOf(name);
  if (entry.value === null || entry.misses >= 2) return null;
  missed(name, entry);
  return nowMs() - entry.since < TABLE.reads[name] ? entry.value : null;
}

// Numeric readback helper for port/switch Items (never loses numberOf normalization
// even for rooms passed directly to shown() in unit tests).
function heldNumber(name) {
  const value = stateOf(name);
  if (value !== null || !has(TABLE.reads, name)) return value;
  const entry = readOf(name);
  if (entry.value === null || entry.misses >= 2) return null;
  missed(name, entry);
  return nowMs() - entry.since < TABLE.reads[name] ? entry.value : null;
}

function unavailable(room, item, value, reason = value === null ? 'unavailable' : 'unsupported_input') {
  const check = room.diagnosis && room.diagnosis.checks[item];
  if (check) room.readbackProblem = { version: 1, ...check, item, reason,
    // Only an input the room's devices declare they read back
    // (READBACK_INPUTS); never arbitrary device strings or response bodies.
    reported: value !== null && room.diagnosis.reported.includes(value) ? value : null };
  return 'UNDEF';
}

function knownStageInput(stage, value) {
  return value === stage.feed
    || has(stage.readback, value)
    || Object.values(stage.bySource || {}).includes(value);
}

function selected(room, choice, inputs = room.inputs[choice]) {
  // Feed overrides change the connector, not where a source is cabled.
  // Validate downstream inputs after its upstream source is identified.
  const expected = inputs || [];
  const expectedItems = new Set(expected.map(([item]) => item));
  for (const stage of room.stages) {
    if (!expectedItems.has(stage.input)) continue;
    const power = held(stage.power);
    if (power === 'OFF') return PARTIAL;
    if (room.audioHdmi && power !== 'ON') return unavailable(room, stage.power, null);
  }
  for (const [item, want] of expected) {
    const value = held(item);
    if (value !== String(want)) {
      if (value !== null) {
        const stage = room.stages.find((s) => s.input === item);
        if (stage && knownStageInput(stage, value)) return PARTIAL;
      }
      return unavailable(room, item, value);
    }
  }
  return choice;
}

// What a follower's leader's HDMI output shows, as the follower's own
// readback names it ('' for an input the follower does not take); null
// while the matrix does not say. For the follower's Source alone (shown),
// an input held after one missed read (heldNumber()).
function leaderShows(room, shown = false) {
  const input = shown ? heldNumber(room.sync.hdmi) : stateOf(room.sync.hdmi);
  return input === null ? null : has(room.readback, input) ? room.readback[input] : '';
}

// A follower whose zone is on its leader's input shows the leader's output.
function syncedShown(room, input) {
  const choice = leaderShows(room, true);
  const sync = choice !== null && has(room.sync.choices, choice) ? room.sync.choices[choice] : null;
  if (!sync) return unavailable(room, room.sync.hdmi, heldNumber(room.sync.hdmi));
  if (sync.value !== input) return unavailable(room, room.sync.input, input);
  return selected(room, choice, sync.inputs);
}

function shown(room) {
  const stages = room.stages || [];
  const postSw = switchesOf(room).find((sw) => sw.receiver !== undefined && sw.receiver !== null);
  if (postSw) {
    const displays = stages.filter((stage) => stage.role === 'display');
    const receiver = stages.find((stage) => stage.role === 'receiver') || null;
    if (stages.length > 0) {
      const powers = stages.map((stage) => [stage, held(stage.power)]);
      if (powers.every(([, power]) => power === 'OFF')) return TABLE.off;
      if (!powers.some(([, power]) => power === 'ON')) {
        const unread = powers.find(([, power]) => power !== 'OFF');
        return unavailable(room, unread[0].power, null);
      }
    }
    let localMatchDisp = null;
    for (const disp of displays) {
      const dpower = held(disp.power);
      if (dpower === null) return unavailable(room, disp.power, null);
      if (dpower === 'OFF') continue;
      const dinp = held(disp.input);
      if (dinp === null) return unavailable(room, disp.input, null);
      if (has(disp.readback, dinp)) {
        const candidate = disp.readback[dinp];
        if (localMatchDisp !== null && localMatchDisp !== candidate) return PARTIAL;
        const result = selected(room, candidate);
        if (result !== candidate) return result;
        localMatchDisp = candidate;
        if (displays.length === 1) return candidate;
      }
    }
    if (localMatchDisp !== null) {
      const reqInputs = new Set((room.inputs[localMatchDisp] || []).map(([name]) => name));
      if (displays.some((disp) => !reqInputs.has(disp.input) && held(disp.power) === 'ON')) return PARTIAL;
      return localMatchDisp;
    }
    if (displays.some((disp) => held(disp.power) === 'OFF')) return PARTIAL;
    for (const disp of displays) {
      const dinp = held(disp.input);
      if (dinp === null) return unavailable(room, disp.input, null);
      if (dinp !== disp.feed && !Object.values(disp.bySource || {}).includes(dinp)) return unavailable(room, disp.input, dinp);
    }
    if (unplugged(room, postSw.hotplug)) return unavailable(room, postSw.hotplug, null, 'no_display');
    const swVal = heldNumber(postSw.item);
    if (swVal === null) return unavailable(room, postSw.item, null);
    if (swVal === postSw.receiver) {
      if (!receiver) return 'UNDEF';
      const rpower = held(receiver.power);
      if (rpower === 'OFF') return PARTIAL;
      if (rpower === null) return unavailable(room, receiver.power, null);
      const rinp = held(receiver.input);
      if (rinp === null) return unavailable(room, receiver.input, null);
      if (has(receiver.readback, rinp)) return selected(room, receiver.readback[rinp]);
      if (knownStageInput(receiver, rinp)) return PARTIAL;
      return unavailable(room, receiver.input, rinp);
    }
    const finishNonReceiver = (choiceVal) => {
      const expectedItems = new Set((room.inputs[choiceVal] || []).map(([name]) => name));
      if (receiver && expectedItems.has(receiver.input)) {
        const rpower = held(receiver.power);
        if (rpower === 'OFF') return PARTIAL;
        if (rpower !== 'ON') return unavailable(room, receiver.power, null);
      }
      return selected(room, choiceVal);
    };
    if (has(postSw.readback, swVal)) return finishNonReceiver(postSw.readback[swVal]);
    if (swVal !== postSw.matrix) return unavailable(room, postSw.item, swVal);
    if (!room.hdmi) return 'UNDEF';
    if (unplugged(room, room.hdmiHotplug)) return unavailable(room, room.hdmiHotplug, null, 'no_display');
    const hval = heldNumber(room.hdmi);
    if (hval === null || !has(room.readback, hval)) return unavailable(room, room.hdmi, hval);
    const choiceVal = room.readback[hval];
    if (choiceVal === TABLE.off) return PARTIAL;
    return finishNonReceiver(choiceVal);
  }
  if (stages.length > 0) {
    const powers = stages.map((stage) => [stage, held(stage.power)]);
    if (powers.every(([, power]) => power === 'OFF')) return TABLE.off;
    const anyOff = powers.some(([, power]) => power === 'OFF');
    const anyOn = powers.some(([, power]) => power === 'ON');
    if (anyOff) {
      if (anyOn) {
        for (const [stage, power] of powers) {
          if (power !== 'ON') continue;
          const inp = held(stage.input);
          if (inp !== null && has(stage.readback, inp)) {
            const candidate = stage.readback[inp];
            const reqInputs = new Set((room.inputs[candidate] || []).map(([name]) => name));
            const blockedByOff = powers.some(([other, otherPower]) => otherPower === 'OFF' && reqInputs.has(other.input));
            if (!blockedByOff && selected(room, candidate) === candidate) return candidate;
          }
        }
        return PARTIAL;
      }
      const unread = powers.find(([, power]) => power !== 'OFF');
      return unavailable(room, unread[0].power, null);
    }
    if (room.audioHdmi) {
      for (const [stage, power] of powers) {
        if (power !== 'ON') return unavailable(room, stage.power, null);
      }
    }
  }
  let localMatch = null;
  for (const stage of stages) {
    const input = held(stage.input);
    if (input === null) return unavailable(room, stage.input, null);
    if (has(stage.readback, input)) {
      const candidate = stage.readback[input];
      if (localMatch !== null && localMatch !== candidate) return PARTIAL;
      const result = selected(room, candidate);
      if (result !== candidate) return result;
      localMatch = candidate;
      const sameRole = stages.filter((other) => other !== stage && other.role && other.role === stage.role);
      if (sameRole.length === 0) return candidate;
      continue;
    }
    if (room.sync && stage.input === room.sync.input
        && Object.values(room.sync.choices).some((sync) => sync.value === input)) return syncedShown(room, input);
    if (input !== stage.feed && !Object.values(stage.bySource || {}).includes(input)) return unavailable(room, stage.input, input);
  }
  if (localMatch !== null) {
    const reqInputs = new Set((room.inputs[localMatch] || []).map(([name]) => name));
    if (stages.some((stage) => !reqInputs.has(stage.input) && held(stage.power) === 'ON' && stage.role === 'display')) {
      return PARTIAL;
    }
    return localMatch;
  }
  for (const sw of switchesOf(room)) {
    if (unplugged(room, sw.hotplug)) return unavailable(room, sw.hotplug, null, 'no_display');
    const input = heldNumber(sw.item);
    if (input !== null && has(sw.readback, input)) return selected(room, sw.readback[input]);
    // sw.matrix is null for a switch the upstream matrix does not feed; a
    // switch that does not answer must not pass for that input.
    if (input === null || input !== sw.matrix) return unavailable(room, sw.item, input);
  }
  if (!room.hdmi) return 'UNDEF';
  if (unplugged(room, room.hdmiHotplug)) return unavailable(room, room.hdmiHotplug, null, 'no_display');
  const input = heldNumber(room.hdmi);
  if (input === null || !has(room.readback, input)) return unavailable(room, room.hdmi, input);
  if (room.audioHdmi) {
    const audio = heldNumber(room.audioHdmi);
    if (audio !== input) return unavailable(room, room.audioHdmi, audio);
  }
  const choice = room.readback[input];
  if (choice === TABLE.off && stages.length > 0 && stages.some((stage) => held(stage.power) === 'ON')) {
    return PARTIAL;
  }
  return selected(room, choice);
}

// Posts and returns what the room shows; nothing while it is held.
function readBack(room) {
  if (holds.has(room.item)) return undefined;
  room.readbackProblem = null;
  const value = shown(room);
  if (room.diagnosis) {
    const item = openhab.items.getItem(room.diagnosis.item, true);
    const diagnosis = room.readbackProblem ? JSON.stringify(room.readbackProblem) : 'UNDEF';
    if (item && String(item.state) !== diagnosis) item.postUpdate(diagnosis);
  }
  const sourceItem = openhab.items.getItem(room.item, true);
  if (sourceItem !== null) sourceItem.postUpdate(value);
  lastShown.set(room.item, value);
  telemetry.shown(room.item, value);
  return value;
}

// A device of the room shows what the room's last choice sent it.
function heard(room, name, state) {
  const entry = holds.get(room.item);
  if (!entry || entry.items.get(name) !== String(state)) return;
  entry.items.delete(name);
  if (entry.items.size === 0) release(room);
}

// The input an output shows, or is about to after a command. An Item whose
// change is still queued already holds the new state; one the matrix does
// not answer for keeps its last read-back.
function target(hdmi) {
  if (pendingOf.has(hdmi)) return pendingOf.get(hdmi).input;
  const state = numberOf(reported(hdmi));
  return state !== null ? state : (showing.get(hdmi) ?? null);
}

// The other outputs on the input, the latest chooser last; outputs whose
// choice this script did not see come first.
function watching(input, except) {
  const order = chosen.get(input) || [];
  const overrides = EDID.overrides?.[input];
  return Object.entries(TABLE.rooms)
    .filter(([id, room]) => room.hdmi && room.hdmi !== except && (pendingOf.get(room.hdmi)?.departing === input
      || (target(room.hdmi) === input && (!overrides || usesOwnFeed(id, room, input)))))
    .map(([, room]) => room.hdmi)
    .sort((a, b) => order.indexOf(a) - order.indexOf(b));
}

// An output can still be switched to an input after its room turned off,
// chose a local source, or synced to its leader's feed. A pending route
// counts from the command, before its stage or matrix readbacks arrive.
function usesOwnFeed(id, room, input) {
  const intent = intents.get(id);
  if (pendingOf.has(room.hdmi) || holds.has(room.item)) return !intent?.synced;
  const choice = room.readback[input];
  const shows = lastShown.get(room.item);
  if (shows && shows !== 'UNDEF' && shows !== choice) return false;
  const sync = room.sync?.choices[choice];
  if (!sync) return true;
  const receiver = reported(room.sync.input);
  return receiver === null ? !intent?.synced : receiver !== sync.value;
}

// Validation requires all concurrent overrides of this input to agree.
function overrideFor(input, outputs) {
  const overrides = EDID.overrides?.[input];
  return overrides ? overrides[outputs.find((item) => has(overrides, item))] : undefined;
}

function departingOverride(id, room) {
  if (!EDID?.overrides || !room.hdmi) return null;
  const pending = pendingOf.get(room.hdmi);
  if (pending?.departing) return pending.departing;
  const before = numberOf(reported(room.hdmi)) ?? showing.get(room.hdmi);
  return EDID.overrides[before]?.[room.hdmi] !== undefined && usesOwnFeed(id, room, before) ? before : null;
}

// The input's EDID code: what this script gave it lately, else what the
// matrix last reported.
function current(input) {
  const last = given.get(input);
  if (last && nowMs() - last.at < RECENT_MS) return last.code;
  const state = stateOf(EDID.inputs[input]);
  return state !== null ? state : (last ? last.code : null);
}

// A command's copy is written every time; any other write is skipped when
// this script gave the input that code moments ago.
function give(input, code, always, routeId = null) {
  const last = given.get(input);
  if (!always && last && last.code === String(code) && nowMs() - last.at < RECENT_MS) return;
  const item = EDID.inputs[input];
  // When lifecycle's executor owns this EDID field, enqueue it directly into
  // the actor's ordered broker BEFORE lifecycle.flush() dispatches the HDMI
  // output switch, avoiding the async openHAB event-bus race.
  if (executor && typeof executor.command === 'function' && typeof executor.hasField === 'function' && executor.hasField(item)) {
    if (executor.command(item, String(code), routeId ? { route: routeId } : {}) === false) return;
  } else {
    send(item, code);
  }
  given.set(input, { code: String(code), at: nowMs() });
}

function choose(input, hdmi) {
  chosen.set(input, (chosen.get(input) || []).filter((item) => item !== hdmi).concat([hdmi]));
}

function claimEdid(input, hdmi, refresh, routeId = null) {
  const own = EDID.overrides?.[input]?.[hdmi];
  const inherited = own === undefined && EDID.overrides?.[input]
    ? overrideFor(input, watching(input, hdmi)) : undefined;
  const code = own ?? inherited ?? EDID.outputs[hdmi];
  if ((refresh && inherited === undefined) || current(input) !== String(code)) give(input, code, refresh, routeId);
  choose(input, hdmi);
}

// The output gives up its claim on the input: the input keeps its code
// while that suits a room still showing it, else takes the code of the
// latest of them to choose it; with none, `idle` (null leaves it).
function handOver(input, hdmi, idle, routeId = null) {
  chosen.set(input, (chosen.get(input) || []).filter((item) => item !== hdmi));
  const others = watching(input, hdmi);
  if (others.length === 0) {
    if (idle !== null) give(input, idle, false, routeId);
    return;
  }
  const code = current(input);
  const override = overrideFor(input, others);
  if (override === undefined && EDID.overrides?.[input]?.[hdmi] === undefined
      && others.some((item) => String(EDID.outputs[item]) === code)) return;
  const next = override ?? EDID.outputs[others[others.length - 1]];
  if (code !== String(next)) give(input, next, false, routeId);
}

function leave(input, hdmi, routeId = null) {
  if (has(EDID.inputs, input)) handOver(input, hdmi, EDID.idle, routeId);
}

// Drop the output's pending switch; unless it was to `keep`, the room
// leaves that input.
function settle(hdmi, keep, routeId = null) {
  const entry = pendingOf.get(hdmi);
  if (!entry) return;
  pendingOf.delete(hdmi);
  if (entry.input !== keep) leave(entry.input, hdmi, routeId);
}

// A choice switches the room's output to `input` and gives the input the
// room's code. A synced route (claim false) gives none: the follower shows
// its leader's output, so it only drops a claim of its own (unclaimEdid).
function commandEdid(room, input, claim, departing, routeId = null) {
  settle(room.hdmi, input, routeId);
  if (!claim) unclaimEdid(room, input, departing === input, routeId);
  else if (has(EDID.inputs, input)) {
    claimEdid(input, room.hdmi, true, routeId);
  }
  if (stateOf(room.hdmi) !== input) pendingOf.set(room.hdmi, { input, departing });
  else if (departing && departing !== input) leave(departing, room.hdmi, routeId);
}

// A follower that syncs while it holds a claim on the input, made on its
// own route before its leader's output showed the source, hands it back to
// the rooms showing it. One that never claimed the input writes nothing.
function unclaimEdid(room, input, usedOverride, routeId = null) {
  if (has(EDID.inputs, input) && ((chosen.get(input) || []).includes(room.hdmi)
      || (usedOverride && current(input) === String(EDID.overrides[input][room.hdmi]))))
    handOver(input, room.hdmi, null, routeId);
}

// A follower whose sync ended while its own output stays on the source now
// shows that output: the input gets its code unless it has it already.
function reclaimEdid(room, input, routeId = null) {
  if (!has(EDID.inputs, input) || target(room.hdmi) !== input) return;
  claimEdid(input, room.hdmi, false, routeId);
}

// A read-back acts only when it is a command's switch arriving: the room
// then leaves the input it showed before. Any other read-back, including a
// switch made elsewhere while a command is pending, writes nothing.
function confirmEdid(room, after) {
  if (after === null) return;
  const hdmi = room.hdmi;
  const before = showing.get(hdmi) ?? null;
  showing.set(hdmi, after);
  const entry = pendingOf.get(hdmi);
  if (!entry || entry.input !== after) return;
  pendingOf.delete(hdmi);
  if (before !== null && before !== after) leave(before, hdmi);
  if (entry.departing && entry.departing !== before && entry.departing !== after) leave(entry.departing, hdmi);
}

// Optional ownership and execution layer. Only serializable data crosses
// device contexts; the controller never waits for device/network I/O.
let lifecycle = null;
let executor = null;
if (TABLE.lifecycle) {
  const io = require('thermite-routing-io');
  executor = io.create(TABLE.lifecycle);
  const journal = io.nativeJournal('coordinator', 1048576);
  const managed = TABLE.lifecycle.resources;
  const manual = new Map();
  lifecycle = require('thermite-routing-lifecycle').createCoordinator(TABLE.lifecycle, {
    dispatch: (operation, report) => executor.dispatch(operation, (event) => report(event)),
    probe: (query, report) => executor.probe(query, (event) => report(event)),
    store: journal,
    journalPath: journal.path,
    // Monotonic deadlines are local to a process. Restored commands are
    // observational and inactive, so no old deadline is interpreted anew.
    now: nowMs,
    setTimer: (callback, delay) => setTimeout(() => callback(), delay),
    clearTimer: (timer) => clearTimeout(timer),
    changed: () => executor.invalidateStale(),
    onManualReady: (entry) => {
      if (entry && manual.has(entry.token)) executor.authorizeLegacy(entry.token);
    },
    // Planner faults (error) and expired route deadlines (warn).
    log: console,
    onStatus: (status) => {
      for (const [id, endpoint] of Object.entries(status.endpoints)) {
        const item = openhab.items.getItem(`loc_${id}_source_lifecycle`, true);
        if (!item) continue;
        // Public diagnostics expose outcomes, never executor tickets or
        // arbitrary provider responses, nor the planner's synced route keys.
        const route = endpoint.choice === null ? { choice: null, synced: false }
          : choiceOf(TABLE.rooms[id], endpoint.choice);
        const value = JSON.stringify({ version: 1, choice: route.choice, synced: route.synced, generation: endpoint.generation,
          status: endpoint.status, waiting: endpoint.waiting || [], reasons: endpoint.reasons || [],
          pathReady: endpoint.pathReady, logicalOff: endpoint.logicalOff, endpointInactive: endpoint.endpointInactive,
          active: endpoint.active, yielded: endpoint.yielded, cleanup: endpoint.cleanup,
          failures: endpoint.failures, fault: status.fault });
        if (String(item.state) !== value) item.postUpdate(value);
        const room = TABLE.rooms[id];
        if (endpoint.status === 'failed' && room && holds.has(room.item)) {
          release(room);
          if (ready(room)) readBack(room);
        }
      }
      if (lifecycle) telemetry.touch();
    },
  });
  const sourcesOf = (resources) => {
    const sources = new Set(resources.flatMap((name) => Object.values(managed[name].uses || {}).flat()));
    resources.forEach((name) => { if (managed[name].source) sources.add(managed[name].source); });
    for (const consumer of TABLE.lifecycle.consumers || []) {
      if (resources.some((name) => has(consumer.requirements, name))) sources.add(consumer.source);
    }
    return [...sources];
  };
  const yieldRooms = (ids) => {
    for (const id of ids) {
      const room = TABLE.rooms[id];
      // A room yielded to a manual command is not moved for zone sync.
      intents.delete(id);
      release(room);
      telemetry.cancel(room.item);
      const previous = resends.get(id);
      if (previous) previous.timers.forEach((timer) => clearTimeout(timer));
      resends.delete(id);
      // Yield is not a room Off command or authority to change EDIDs.
      if (room.hdmi) pendingOf.delete(room.hdmi);
    }
  };
  executor.onLegacy((event, defer) => {
    const batched = typeof lifecycle.beginBatch === 'function';
    const flushAfter = (fn) => {
      if (typeof defer === 'function') defer(fn);
      else fn();
    };
    if (event.type === 'retired' && event.recovered === true) {
      // The actor proved all old work on this key (event.resource: on that
      // independent property) terminal while holding the same admission
      // lock. Release only orphaned transient command holds; stable
      // manual-effect pins and current proposals remain protective.
      // The proof names the ticket last retired or recovered: a manual
      // command whose unknown outcome recovery resolved is finished too.
      if (batched) lifecycle.beginBatch();
      try {
        if (event.token && manual.has(event.token)) {
          manual.delete(event.token);
          if (typeof lifecycle.cancelManual === 'function') lifecycle.cancelManual(event.token);
          lifecycle.releaseHold(event.token);
        }
        // A field the planner does not manage (an EDID input, a matrix port
        // no route uses) has nothing of its own there: its device's
        // readiness follows once nothing on it is fenced.
        const field = event.resource || null;
        if (field && !(has(managed, field) && managed[field].key === event.key)) return;
        const status = lifecycle.snapshot();
        for (const [id, hold] of Object.entries(status.holds)) {
          const staleUncertain = manual.has(id) && manual.get(id).uncertain === true;
          if (id.startsWith('legacy-') && (!manual.has(id) || staleUncertain) && hold.resources.length &&
              hold.resources.every((name) => (field ? name === field : managed[name].key === event.key))) {
            if (staleUncertain) {
              manual.delete(id);
              if (typeof lifecycle.cancelManual === 'function') lifecycle.cancelManual(id);
            }
            lifecycle.releaseHold(id);
          }
        }
        // Live actor state proves no flight, quarantine or unknown result
        // there, and overflow revoked any ticket that lost its callback. That
        // ends the planner quarantines there whose reasons are in its table
        // (QUARANTINE_REASONS); recovery stays observational.
        lifecycle.recover(event.key, field ? { terminal: true, resource: field } : { terminal: true });
      } finally {
        if (batched) lifecycle.endBatch(false);
      }
      flushAfter(() => { if (typeof lifecycle.flush === 'function') lifecycle.flush(); });
    } else if (event.type === 'legacy') {
      // A manual command protects what it may change from routes until its
      // outcome is known: its whole device, or, for an independent field
      // (the actor says so), only that field, and nothing when the planner
      // does not manage it. Room-policy enforcement (`origin === 'repair'`)
      // holds only transiently during execution and never yields the room.
      const isRepair = event.origin === 'repair';
      let deferred = false;
      if (batched) lifecycle.beginBatch();
      try {
        const resources = event.independent === true
          ? (has(managed, event.resource) && managed[event.resource].key === event.key ? [event.resource] : [])
          : Object.keys(managed).filter((name) => managed[name].key === event.key);
        if (resources.length) lifecycle.hold(event.token, { resources, sources: sourcesOf(resources) });
        manual.set(event.token, event);
        if (!isRepair) {
          if (event.managed) {
            yieldRooms(lifecycle.takeover(event.resource, String(event.value), true));
          }
          for (const resource of event.effectResources || []) {
            if (!has(managed, resource) || managed[resource].key !== event.key) continue;
            yieldRooms(lifecycle.takeover(resource, null));
            // A key can change inputs or wake a player without a target value.
            // Keep one bounded protective pin per affected property. A subsequent
            // explicit route replaces it; a timer never converts it into idle.
            lifecycle.hold(`manual_effect:${resource}`, { resources: [resource], sources: sourcesOf([resource]) });
          }
        }
        if (event.managed && typeof lifecycle.deferManual === 'function') {
          deferred = lifecycle.deferManual(event.token, event.resource, String(event.value));
        }
        executor.invalidateStale();
      } finally {
        if (batched) lifecycle.endBatch(false);
      }
      flushAfter(() => {
        if (typeof lifecycle.flush === 'function') lifecycle.flush();
        if (!deferred && manual.has(event.token)) executor.authorizeLegacy(event.token);
      });
    } else if (event.type === 'admitted') {
      const proposal = manual.get(event.token);
      if (proposal && proposal.managed) lifecycle.external({ ...proposal, value: String(proposal.value) });
    } else if (event.type === 'terminal' || event.type === 'uncertain') {
      const proposal = manual.get(event.token);
      if (proposal && proposal.managed) lifecycle.report(event);
      if (event.type === 'terminal') {
        if (typeof lifecycle.cancelManual === 'function') lifecycle.cancelManual(event.token);
        lifecycle.releaseHold(event.token);
        manual.delete(event.token);
      } else if (proposal) {
        proposal.uncertain = true;
      }
      // Unknown outcomes retain both the device quarantine and protection.
    }
  });
  openhab.rules.JSRule({ id: 'routing_lifecycle_events', name: 'Routing: receive ordered device outcomes',
    triggers: [openhab.triggers.ItemCommandTrigger(TABLE.lifecycle.io.wake)],
    execute: () => { executor.events(); telemetry.touch(); } });
  openhab.rules.JSRule({ id: 'routing_lifecycle_observations', name: 'Routing: observe managed properties',
    triggers: Object.keys(managed).map((name) => openhab.triggers.ItemStateChangeTrigger(name)),
    execute: (event) => lifecycle.observe(event.itemName, reported(event.itemName)) });
  if (typeof lifecycle.beginBatch === 'function') lifecycle.beginBatch();
  try {
    for (const name of Object.keys(managed)) lifecycle.observe(name, reported(name));
  } finally {
    if (typeof lifecycle.endBatch === 'function') lifecycle.endBatch(true);
  }
  executor.events();
}
try {
  require('@runtime').lifecycleTracker.addDisposeHook(() => {
    if (lifecycle) lifecycle.close();
    for (const entry of resends.values()) entry.timers.forEach((timer) => clearTimeout(timer));
    resends.clear();
    for (const entry of holds.values()) clearTimeout(entry.timer);
    holds.clear();
    for (const entry of reads.values()) if (entry.timer !== null) clearTimeout(entry.timer);
    reads.clear();
  });
} catch (_) {
  console.warn('routing: could not register its dispose hook');
}

// Steps the routing lifecycle executor does not manage.
function legacy(steps) {
  return !lifecycle ? steps : steps.filter(([name]) => !has(TABLE.lifecycle.resources, name));
}

// A refused claim names the property and the rooms that hold it.
function conflictOf(error) {
  const match = /^lifecycle resource conflict: (\S+) \(([^)]*)\)$/.exec(String(error && error.message));
  if (!match) return null;
  const rooms = match[2].split(',').map((id) => (has(TABLE.rooms, id) ? TABLE.rooms[id].label : id));
  return `${match[1]} is held by ${rooms.join(' and ')}`;
}

// Claims [[room id, planner route, route to put back], ...] atomically in one
// planner transaction. Pre-validates all claims before mutating or clearing
// holds so a conflict never corrupts follower state, and batches persistence
// and dispatch outside broker.lock (flushed immediately unless shouldFlush is
// false so route() can order EDID writes before HDMI output dispatch).
function claim(plans, routeId, shouldFlush = true) {
  executor.transaction(() => {
    if (typeof lifecycle.validateClaims === 'function') {
      lifecycle.validateClaims(plans.map(([id, plan]) => [id, plan]));
    }
    const batched = typeof lifecycle.beginBatch === 'function';
    if (batched) lifecycle.beginBatch();
    const done = [];
    try {
      for (const [id, plan, back] of plans) {
        lifecycle.request(id, plan, routeId);
        done.push([id, back]);
      }
      executor.invalidateStale();
    } catch (error) {
      for (const [id, back] of done.reverse()) lifecycle.request(id, back, routeId);
      if (done.length) executor.invalidateStale();
      throw error;
    } finally {
      if (batched) lifecycle.endBatch(false);
    }
  });
  if (shouldFlush && typeof lifecycle.flush === 'function') lifecycle.flush();
}

// Make after: a follower's choice is synced only while its leader chose the
// same source and the leader's output shows it.
function syncs(id, choice) {
  const room = TABLE.rooms[id];
  if (!room.sync || !has(room.sync.choices, choice)) return false;
  const leader = intents.get(room.sync.leader);
  return !!leader && leader.choice === choice && leaderShows(room) === choice;
}

// Zone sync moves a follower only while its room shows its last choice, or
// is on its way there (held): one turned off or switched elsewhere at its
// devices is never turned back on or switched back for another room.
function onRoute(id) {
  const room = TABLE.rooms[id];
  return holds.has(room.item) || lastShown.get(room.item) === intents.get(id).choice;
}

// A synced follower its room has left takes no further part until its next
// choice; its planner claims, its lease among them, end without a write.
function relinquish(id) {
  intents.delete(id);
  if (lifecycle) {
    executor.transaction(() => {
      const batched = typeof lifecycle.beginBatch === 'function';
      if (batched) lifecycle.beginBatch();
      try {
        lifecycle.relinquish(id);
        executor.invalidateStale();
      } finally {
        if (batched) lifecycle.endBatch(false);
      }
    });
    if (typeof lifecycle.flush === 'function') lifecycle.flush();
  }
}

// A follower's move onto or off its leader's output, once claimed: only its
// zone's input changes, and off it, its source's EDID follows.
function moved(id, target, routeId = null) {
  const room = TABLE.rooms[id];
  const departing = departingOverride(id, room);
  intents.set(id, { choice: target.choice, synced: target.synced });
  hold(room, target);
  sendDevices(room, legacy(target.inputs.filter(([name]) => name === room.sync.input)));
  if (EDID) {
    const input = String(room.choices[target.choice][0][1]);
    if (target.synced) unclaimEdid(room, input, departing === input, routeId);
    else reclaimEdid(room, input, routeId);
  }
  resend(id, room, target);
}

function follow(id, synced, routeId = null) {
  const room = TABLE.rooms[id];
  const target = routeOf(room, intents.get(id).choice, synced);
  if (lifecycle) {
    try {
      claim([[id, target.plan]], routeId, false);
    } catch (error) {
      const conflict = conflictOf(error);
      if (conflict === null) throw error;
      console.warn(`${room.label}: ${target.choice} was not ${synced ? 'synced with' : 'moved off'} `
        + `${TABLE.rooms[room.sync.leader].label}: ${conflict}`);
      return;
    }
  }
  moved(id, target, routeId);
  if (lifecycle && typeof lifecycle.flush === 'function') lifecycle.flush();
}

// Reconcile, at each read-back of a leader's output and after its choice:
// a synced follower whose source the output no longer shows goes back to its
// own route, an unsynced one syncs once it may; each is then read back.
// routeId: the leader's command id when its choice caused this.
function reconcile(leaderId, routeId = null) {
  for (const id of TABLE.rooms[leaderId].followers) {
    const room = TABLE.rooms[id];
    const intent = intents.get(id);
    const shows = leaderShows(room);
    if (intent && intent.synced && shows !== null && shows !== intent.choice) {
      if (onRoute(id)) follow(id, false, routeId);
      else relinquish(id);
    } else if (intent && !intent.synced && onRoute(id) && syncs(id, intent.choice)) follow(id, true, routeId);
    if (ready(room)) readBack(room);
  }
}

function route(id, room, command, routeId = null) {
  const choice = String(command);
  const target = routeOf(room, choice, syncs(id, choice));
  // Break before: each follower synced on another source goes back to its
  // own route before this choice is claimed or sent (put back if it is not),
  // or leaves if its room has.
  const synced = (room.followers || []).filter((other) => {
    const intent = intents.get(other);
    return intent && intent.synced && intent.choice !== choice;
  });
  synced.filter((other) => !onRoute(other)).forEach(relinquish);
  const breaking = synced.filter((other) => intents.has(other))
    .map((other) => [other, routeOf(TABLE.rooms[other], intents.get(other).choice, false)]);
  if (lifecycle) {
    // Claim the route before anything is sent: a refused claim must leave no
    // EDID, readback hold or unmanaged step behind for a route not taken.
    // Flush is deferred until after EDID writes are queued so EDID always
    // precedes the HDMI output switch.
    try {
      claim(breaking.map(([other, back]) => [other, back.plan, routeOf(TABLE.rooms[other], back.choice, true).plan])
        .concat([[id, target.plan]]), routeId, false);
    } catch (error) {
      const conflict = conflictOf(error);
      if (conflict === null) throw error;
      console.warn(`${room.label}: ${choice} was not routed: ${conflict}`);
      // Show what the room really shows instead of a choice that never ran.
      readBack(room);
      return;
    }
  }
  for (const [other, back] of breaking) moved(other, back, routeId);
  const departing = departingOverride(id, room);
  intents.set(id, { choice, synced: target.synced });
  const routeDeadline = lifecycle && typeof lifecycle.endpointDeadlineMs === 'function' ? lifecycle.endpointDeadlineMs(id) : null;
  telemetry.choose(id, choice, routeDeadline || holdOf(room));
  forget(room);
  hold(room, target, routeDeadline);
  const steps = room.choices[choice];
  const sleepSet = choice === TABLE.off && Array.isArray(room.sleep) && room.sleep.length ? new Set(room.sleep) : null;
  const afterSteps = room.after[choice];
  const sleepSteps = sleepSet ? afterSteps.filter(([name]) => sleepSet.has(name)) : [];
  const restAfter = sleepSteps.length ? afterSteps.filter(([name]) => !sleepSet.has(name)) : afterSteps;
  if (!lifecycle) {
    // Sleep dedicated sources before powering stages off or parking the matrix
    // so standby signaling does not race with display power-off.
    if (sleepSteps.length) sendDevices(room, sleepSteps);
    sendDevices(room, room.power[choice]);
    if (EDID && room.hdmi) commandEdid(room, String(steps[0][1]), !target.synced, departing, routeId);
    for (const [item, value] of steps) send(item, value);
    sendDevices(room, target.inputs);
    sendDevices(room, restAfter);
  } else {
    // Sleep unmanaged dedicated sources and queue EDID BEFORE flushing planner
    // writes so source standby and EDID negotiation precede stage/matrix writes.
    if (sleepSteps.length) sendDevices(room, legacy(sleepSteps));
    if (EDID && room.hdmi) commandEdid(room, String(steps[0][1]), !target.synced, departing, routeId);
    if (typeof lifecycle.flush === 'function') lifecycle.flush();
    sendDevices(room, legacy(room.power[choice]));
    sendDevices(room, legacy(steps));
    sendDevices(room, legacy(target.inputs));
    sendDevices(room, legacy(restAfter));
  }
  resend(id, room, target);
  // Make after: a follower on this choice syncs once the output shows it.
  if (room.followers) reconcile(id, routeId);
}

// After a (re)load: what a room last chose, from the planner's journal, else
// from what it shows; nothing is sent for it. A yielded room is left out.
function remember(id, room, shows, endpoint) {
  if (endpoint && endpoint.choice !== null) {
    if (!endpoint.yielded) intents.set(id, choiceOf(room, endpoint.choice));
  } else if (shows !== undefined && has(room.choices, shows)) {
    const sync = room.sync && has(room.sync.choices, shows) ? room.sync.choices[shows] : null;
    intents.set(id, { choice: shows, synced: !!sync && reported(room.sync.input) === sync.value });
  }
}

const journaled = lifecycle ? lifecycle.snapshot().endpoints : {};
for (const [id, room] of Object.entries(TABLE.rooms)) {
  openhab.rules.JSRule({
    id: `routing_${id}_command`,
    name: `${room.label}: route the chosen source`,
    triggers: [openhab.triggers.ItemCommandTrigger(room.item)],
    execute: (event) => {
      const choice = event.receivedCommand;
      const from = commandSource(event.eventSource);
      const source = `origin=${from.origin} route=${from.route || '-'}`;
      if (!has(room.choices, choice)) {
        // openHAB's events.log names the command; this line never repeats it.
        console.warn(`routing command room=${id} choice=- ${source} outcome=refused reason=unknown_choice`);
        return;
      }
      console.info(`routing command room=${id} choice=${choice} ${source}`);
      route(id, room, choice, from.route);
    },
  });
  if (room.hdmi) {
    openhab.rules.JSRule({
      id: `routing_${id}_readback`,
      name: `${room.label}: read the source back from the HDMI matrix`,
      triggers: [openhab.triggers.ItemStateChangeTrigger(room.hdmi)],
      execute: (event) => {
        readBack(room);
        if (EDID) confirmEdid(room, numberOf(event.newState));
        if (room.followers) reconcile(id);
      },
    });
  }
  if (room.audioHdmi) {
    openhab.rules.JSRule({
      id: `routing_${id}_audio_readback`,
      name: `${room.label}: read the source back from its audio matrix output`,
      triggers: [openhab.triggers.ItemStateChangeTrigger(room.audioHdmi)],
      execute: () => readBack(room),
    });
  }
  const roomSwitches = switchesOf(room);
  if (roomSwitches.length) {
    openhab.rules.JSRule({
      id: `routing_${id}_switch_readback`,
      name: `${room.label}: read the source back from the HDMI switch`,
      triggers: roomSwitches.map((sw) => openhab.triggers.ItemStateChangeTrigger(sw.item)),
      execute: () => readBack(room),
    });
  }
  const hotplugs = [room.hdmiHotplug, ...roomSwitches.map((sw) => sw.hotplug)].filter(Boolean);
  if (hotplugs.length) {
    openhab.rules.JSRule({
      id: `routing_${id}_hotplug_readback`,
      name: `${room.label}: read back whether its display is on its HDMI output`,
      // Every read counts, changed or not.
      triggers: hotplugs.map((item) => openhab.triggers.ItemStateUpdateTrigger(item)),
      execute: (event) => { if (plugRead(room, event.itemName)) readBack(room); },
    });
  }
  if (room.stages.length) {
    openhab.rules.JSRule({
      id: `routing_${id}_devices_readback`,
      name: `${room.label}: read the source back from its display and receiver`,
      triggers: room.stages.flatMap((stage) => [stage.power, stage.input])
        .map((item) => openhab.triggers.ItemStateChangeTrigger(item)),
      execute: (event) => {
        arrived(id, event.itemName, event.newState);
        heard(room, event.itemName, event.newState);
        readBack(room);
      },
    });
  }
  const numericWatched = [room.hdmi, room.audioHdmi, ...roomSwitches.map((sw) => sw.item), room.sync && room.sync.hdmi];
  for (const name of numericWatched) if (name) numericReads.add(name);
  const watched = numericWatched.concat(room.stages.flatMap((stage) => [stage.power, stage.input]));
  for (const name of watched) {
    if (name && has(TABLE.reads, name)) readers.set(name, (readers.get(name) || []).concat([room]));
  }
  if (ready(room)) {
    if (room.hdmi) showing.set(room.hdmi, stateOf(room.hdmi));
    for (const name of watched) {
      if (name && has(TABLE.reads, name) && !reads.has(name)) {
        const value = rawRead(name);
        if (value !== null) reads.set(name, { value, misses: 0, since: null, timer: null });
      }
    }
    remember(id, room, readBack(room), journaled[id]);
  } else {
    console.warn(`${room.label}: its Items are not there yet; it is read back at the matrix's first poll`);
  }
}
if (readers.size) {
  openhab.rules.JSRule({
    id: 'routing_reads',
    name: 'Routing: count the reads of matrix outputs and HDMI switches that find nothing',
    // Every read counts, changed or not: a second miss leaves the Item UNDEF.
    triggers: [...readers.keys()].map((name) => openhab.triggers.ItemStateUpdateTrigger(name)),
    execute: (event) => {
      if (read(event.itemName)) readers.get(event.itemName).filter(ready).forEach(readBack);
    },
  });
}
telemetry.touch();
