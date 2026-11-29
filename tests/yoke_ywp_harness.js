'use strict';
// Exercises lib/oh_integrations/yoke_ywp/yoke_ywp.js in Node against stubbed
// JDK multicast/crypto/filesystem APIs and a stub openHAB runtime.
// argv: yoke_ywp.js, shared.json (with _device.js under `yoke_ywp`).
const fs = require('fs'), vm = require('vm'), assert = require('assert'), crypto = require('crypto');
const { records } = require('./command_record.js');
const [ruleSource, sharedText] = process.argv.slice(2).map((p) => fs.readFileSync(p, 'utf8'));
const deviceSource = JSON.parse(sharedText).yoke_ywp;

const tests = [];
function test(name, fn) { fn(); tests.push(name); }

const SITE_KEY_HEX = '000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f';
const OTHER_KEY_HEX = '202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f';
const SITE_KEY = Buffer.from(SITE_KEY_HEX, 'hex');
const OTHER_KEY = Buffer.from(OTHER_KEY_HEX, 'hex');

function canonicalJson(value) {
  if (value === null) return 'null';
  const kind = typeof value;
  if (kind === 'boolean' || kind === 'string') return JSON.stringify(value);
  if (kind === 'bigint') return value.toString();
  if (kind === 'number') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(',')}}`;
}

function makeFrame(t, id, seq, ts, body, keyBuf = SITE_KEY) {
  const unsigned = canonicalJson({ body, id, seq, t, ts, v: 1 });
  const sig = keyBuf && keyBuf.length
    ? crypto.createHmac('sha256', keyBuf).update(Buffer.from(unsigned, 'utf8')).digest('hex')
    : '';
  return Buffer.from(canonicalJson({ body, id, seq, sig, t, ts, v: 1 }), 'utf8');
}

function makeHarness({
  device = {
    id: 'workstation_usb',
    nodeId: 'workstation-usb',
    role: 'consumer',
    mediaKind: 'usb',
    control: true,
    producers: ['lounge-usb', 'studio-usb'],
    origin: 'th-workstation-usb',
    unpair: 'none',
  },
  yoke = {
    group: '239.121.111.107',
    port: 9753,
    interface: '0.0.0.0',
    pskFile: 'yoke-psk',
    openMode: false,
  },
  send = true,
  pskBytes = Buffer.concat([SITE_KEY, Buffer.from('\n')]),
  routingExecutor = null,
  startNow = 1795630799000,
  onSend = null,
} = {}) {
  const clock = { now: startNow };
  const hooks = [];
  const rules = {};
  const logs = [];
  const posted = [];
  const sockets = [];
  const inbound = [];
  const sent = [];
  const secrets = new Map();
  if (pskBytes !== null) secrets.set(`/secrets/${yoke.pskFile}`, { bytes: Buffer.from(pskBytes), mtime: 1000, regular: true });
  let randCounter = 0;
  let capturedActor = null;

  class SocketTimeoutException extends Error {
    constructor() { super('timeout'); }
  }

  class JString {
    constructor(val, charset) {
      if (Buffer.isBuffer(val) || val instanceof Uint8Array || Array.isArray(val)) {
        const u8 = Uint8Array.from(val, (b) => b & 0xff);
        this._s = Buffer.from(u8).toString(charset === 'US-ASCII' ? 'ascii' : 'utf8');
      } else {
        this._s = String(val);
      }
    }
    getBytes(charset) {
      const buf = Buffer.from(this._s, charset === 'US-ASCII' ? 'ascii' : 'utf8');
      return Array.from(buf, (b) => (b > 127 ? b - 256 : b));
    }
    toString() { return this._s; }
    valueOf() { return this._s; }
  }

  const Java = {
    to(arr) { return Array.from(arr); },
    type(name) {
      switch (name) {
        case 'java.nio.charset.StandardCharsets':
          return { UTF_8: 'UTF-8', US_ASCII: 'US-ASCII' };
        case 'java.lang.String':
          return JString;
        case 'javax.crypto.spec.SecretKeySpec':
          return class SecretKeySpec {
            constructor(bytes, alg) {
              this.key = Buffer.from(Uint8Array.from(bytes, (b) => b & 0xff));
              this.alg = alg;
            }
          };
        case 'javax.crypto.Mac':
          return {
            getInstance(alg) {
              assert.equal(alg, 'HmacSHA256');
              let key = null;
              return {
                init(spec) { key = spec.key; },
                doFinal(bytes) {
                  const msg = Buffer.from(Uint8Array.from(bytes, (b) => b & 0xff));
                  const digest = crypto.createHmac('sha256', key).update(msg).digest();
                  return Array.from(digest, (b) => (b > 127 ? b - 256 : b));
                },
              };
            },
          };
        case 'java.security.MessageDigest':
          return {
            isEqual(a, b) {
              const ba = Buffer.from(Uint8Array.from(a, (x) => x & 0xff));
              const bb = Buffer.from(Uint8Array.from(b, (x) => x & 0xff));
              return ba.length === bb.length && crypto.timingSafeEqual(ba, bb);
            },
          };
        case 'java.security.SecureRandom':
          return class SecureRandom {
            nextBytes(buf) {
              randCounter += 1;
              for (let i = 0; i < buf.length; i += 1) buf[i] = ((randCounter * 17 + i) & 0xff) - 128;
            }
          };
        case 'java.lang.System':
          return { getenv: (k) => (k === 'OPENHAB_SECRETS' ? '/secrets' : null) };
        case 'java.nio.file.Paths':
          return { get: (dir, file) => `${dir}/${file}` };
        case 'java.nio.file.LinkOption':
          return { NOFOLLOW_LINKS: 'NOFOLLOW_LINKS' };
        case 'java.nio.file.Files':
          return {
            exists: (p) => secrets.has(p),
            isRegularFile: (p) => secrets.has(p) && secrets.get(p).regular,
            size: (p) => secrets.get(p).bytes.length,
            getLastModifiedTime: (p) => ({ toMillis: () => secrets.get(p).mtime }),
            readAllBytes: (p) => Array.from(secrets.get(p).bytes, (b) => (b > 127 ? b - 256 : b)),
          };
        case 'java.net.InetAddress':
          return {
            getByAddress: (bytes) => ({
              bytes: Uint8Array.from(bytes, (b) => b & 0xff),
              getAddress() { return this.bytes; },
              isLoopbackAddress() { return this.bytes[0] === 127; },
            }),
          };
        case 'java.net.InetSocketAddress':
          return class InetSocketAddress {
            constructor(a, b) { this.addr = a; this.port = b; }
          };
        case 'java.net.NetworkInterface':
          return {
            getByInetAddress: (addr) => ({ name: 'eth0', addr }),
            getNetworkInterfaces: () => {
              let done = false;
              return {
                hasMoreElements: () => !done,
                nextElement: () => {
                  done = true;
                  return {
                    isUp: () => true,
                    isLoopback: () => false,
                    supportsMulticast: () => true,
                    getInetAddresses: () => {
                      let d2 = false;
                      return {
                        hasMoreElements: () => !d2,
                        nextElement: () => {
                          d2 = true;
                          return { getAddress: () => new Uint8Array([192, 0, 2, 10]), isLoopbackAddress: () => false };
                        },
                      };
                    },
                  };
                },
              };
            },
          };
        case 'java.net.DatagramPacket':
          return class DatagramPacket {
            constructor(buf, len, addr, port) {
              this.buf = buf; this.len = len; this.addr = addr; this.port = port;
            }
            getLength() { return this.len; }
          };
        case 'java.net.SocketTimeoutException':
          return SocketTimeoutException;
        case 'java.net.MulticastSocket':
          return class MulticastSocket {
            constructor() {
              this.closed = false;
              this.joined = false;
              this.timeout = 0;
              this.ttl = 0;
              sockets.push(this);
            }
            setReuseAddress(v) { this.reuse = v; }
            bind(sa) { this.bound = sa; }
            setNetworkInterface(ni) { this.ni = ni; }
            joinGroup(groupSock, ni) { this.joined = true; this.groupSock = groupSock; this.joinNi = ni; }
            leaveGroup() { this.joined = false; }
            setTimeToLive(ttl) { this.ttl = ttl; }
            setSoTimeout(ms) { this.timeout = ms; }
            send(pkt) {
              if (this.closed) throw new Error('socket closed');
              const raw = Buffer.from(Uint8Array.from(pkt.buf.slice(0, pkt.len), (b) => b & 0xff));
              sent.push(raw);
              if (onSend) onSend(raw, { clock, inbound });
            }
            receive(pkt) {
              if (this.closed) throw new Error('socket closed');
              if (inbound.length) {
                const next = inbound.shift();
                const bytes = Buffer.isBuffer(next) ? next : Buffer.from(next);
                const n = Math.min(bytes.length, pkt.buf.length);
                for (let i = 0; i < n; i += 1) pkt.buf[i] = bytes[i] > 127 ? bytes[i] - 256 : bytes[i];
                pkt.len = n;
                return;
              }
              clock.now += this.timeout || 1;
              throw new SocketTimeoutException();
            }
            close() { this.closed = true; }
          };
        default:
          throw new Error(`unexpected Java.type: ${name}`);
      }
    },
  };

  const items = {
    [`${device.id}_state`]: 'NULL',
    [`${device.id}_detail`]: 'NULL',
    [`${device.id}_ywp_signal`]: 'NULL',
    [`${device.id}_problem`]: 'NULL',
    [`${device.id}_yoke_ywp_commands`]: 'NULL',
    ...(device.control ? { [`${device.id}_producer`]: 'NULL' } : {}),
  };
  const openhab = {
    items: {
      getItem(name, nullable) {
        if (!(name in items)) {
          if (nullable) return null;
          throw new Error(`Item ${name} does not exist`);
        }
        return {
          get state() { return items[name]; },
          postUpdate(value) { posted.push([name, String(value)]); items[name] = String(value); },
        };
      },
    },
    rules: { JSRule(rule) { rules[rule.id] = rule; } },
    triggers: { ItemCommandTrigger: (name) => ({ name }), GenericCronTrigger: (cron) => ({ cron }) },
  };

  const context = vm.createContext({
    require(name) {
      if (name === '@runtime') return { lifecycleTracker: { addDisposeHook: (fn) => hooks.push(fn) } };
      if (name === 'thermite-routing-io') {
        return {
          actor(config, provider, env) {
            capturedActor = { config, provider, env, legacyCalls: [] };
            return {
              legacy(item, command, secret, source) {
                capturedActor.legacyCalls.push({ item, command, secret, source });
              },
            };
          },
        };
      }
      assert.equal(name, 'openhab');
      return openhab;
    },
    console: {
      info: (m) => logs.push(['info', m]),
      warn: (m) => logs.push(['warn', m]),
      error: (m) => logs.push(['error', m]),
    },
    Date: { now: () => clock.now },
    Java, JSON, Map, Set, Object, String, Number, Boolean, Array, Error, Math, RegExp, BigInt, Uint8Array,
  });

  let text = send ? ruleSource : ruleSource.replace('const SEND = true;', 'const SEND = false;');
  text = text
    .replace('// THERMITE_DEVICE', () => deviceSource)
    .replace('const DEVICES = null;', `const DEVICES = ${JSON.stringify([device])};`)
    .replace('const YOKE = null;', `const YOKE = ${JSON.stringify(yoke)};`);
  if (routingExecutor !== null) {
    text = text.replace('const ROUTING_EXECUTOR = null;', `const ROUTING_EXECUTOR = ${JSON.stringify(routingExecutor)};`);
  }
  vm.runInContext(text, context);
  const record = records(logs, posted);
  const lastRecord = () => {
    const rows = record.recorded();
    assert.ok(rows.length > 0, 'expected at least one command record');
    const [level, item, command, outcome, code] = rows[rows.length - 1];
    return { level, item, command, outcome, code };
  };
  return {
    clock, hooks, rules, logs, posted, items, sockets, inbound, sent, secrets, record, lastRecord,
    get actor() { return capturedActor; },
    poll: () => rules[`yoke_ywp_${device.id}_poll`].execute(),
    command: (val) => rules[`yoke_ywp_${device.id}_command`].execute({
      itemName: `${device.id}_producer`, receivedCommand: String(val),
    }),
    decodeYwpFrame: (raw, key) => context.decodeYwpFrame(raw, key),
    encodeYwpFrame: (t, id, seq, ts, body, key) => context.encodeYwpFrame(t, id, seq, ts, body, key),
    dispose: () => { for (const fn of hooks) fn(); },
  };
}

// 1. Official YWP/1 wire & ADR 0023 authentication vectors (including 64-bit seq)
test('official YWP/1 ADR 0023 transmitted-bytes auth & rejection vectors', () => {
  const h = makeHarness();
  const utf8Ann = makeFrame('ann', 'rack-1', 1793000000000000001n, 1793000000.25, {
    err: null, kind: 'usb', media: { host: '192.0.2.10', port: 3240 },
    name: 'rack encoder café 山', pairing: null, role: 'producer', state: 'active',
  }, SITE_KEY).toString('utf8');
  const acceptVectors = [
    ['reference-ann-utf8', SITE_KEY, utf8Ann, 1793000000000000001n],
    ['reference-int', SITE_KEY,
      '{"body":{"consumer":"desk-a","op":"pair","producer":"rack-1","version":[3,"cli-7"]},"id":"rack-1","seq":1793000000000000002,"sig":"16a1a16272562369450c8d1c740b3bb46f9957f536cb54a59a0346e23a7272fa","t":"int","ts":1793000000.5,"v":1}',
      1793000000000000002n],
    ['reference-ack', SITE_KEY,
      '{"body":{"applied":true,"reason":"applied","version":[3,"cli-7"]},"id":"rack-1","seq":1793000000000000003,"sig":"64d762a2d688e94c14657bbe45f44f59a36fce224ef2e0ceed3e8f6c4e58b677","t":"ack","ts":1793000000.75,"v":1}',
      1793000000000000003n],
    ['reference-bye-open', new Uint8Array(0),
      '{"body":{},"id":"rack-1","seq":1793000000000000006,"sig":"","t":"bye","ts":1793000002.0,"v":1}',
      1793000000000000006n],
    ['thirdparty-printf-ts', SITE_KEY,
      '{"body":{},"id":"thirdparty","seq":1793000000000000007,"sig":"740c6bf2a77fe13754ac6a3f314bda80804e8ddffa92730d7c1c966b0bbfa770","t":"bye","ts":1793000000.0999999,"v":1}',
      1793000000000000007n],
    ['thirdparty-escaped-unicode', SITE_KEY,
      '{"body":{"err":null,"kind":"usb","media":null,"name":"caf\\u00e9 \\u5c71","pairing":null,"role":"producer","state":"idle"},"id":"thirdparty","seq":1793000000000000008,"sig":"40a8b4b9f9f4d02308ff5f7fb60030f575215f10cc8e2b24f1b44480d176e9ac","t":"ann","ts":1793000002.5,"v":1}',
      1793000000000000008n],
    ['thirdparty-whitespace-sig-first', SITE_KEY,
      '{\r\n  "sig" : "3cfcfcbf8fbcd5b506c1c557b343ff3a56ad6060b8eadf1f78ecfaae4f48205e",\r\n  "v" : 1,\r\n  "t" : "bye",\r\n  "id" : "thirdparty",\r\n  "seq" : 1793000000000000009,\r\n  "ts" : 1793000003,\r\n  "body" : { }\r\n}\r\n',
      1793000000000000009n],
    ['thirdparty-whitespace-sig-last', SITE_KEY,
      '{ "body": {}, "ts": 1793000003.5, "seq": 1793000000000000010, "id": "thirdparty", "t": "bye", "v": 1, "sig": "721dca2e8c85db2fc8da20391be3f757973841c4f289c099f860c69897e33efd" }',
      1793000000000000010n],
    ['thirdparty-escaped-sig-key', SITE_KEY,
      '{"body":{},"id":"thirdparty","seq":1793000000000000011,"\\u0073ig":"abcaf2eecd60b3c24527c55f3559c20452839df7f473d2a1a45734bb55b1e24d","t":"bye","ts":1793000004,"v":1}',
      1793000000000000011n],
    ['thirdparty-nested-sig-keys', SITE_KEY,
      '{"body":{"detail":{"sig":"inner"},"event":"started","sig":"x"},"id":"thirdparty","seq":1793000000000000012,"sig":"5b65446a9e0a7ad3f1a94d010618cbe9ee9faafb1d163b964c24dfc4144db8a6","t":"evt","ts":1793000004.5,"v":1}',
      1793000000000000012n],
  ];
  for (const [name, key, datagram, expectedSeq] of acceptVectors) {
    const res = h.decodeYwpFrame(new Uint8Array(Buffer.from(datagram, 'utf8')), new Uint8Array(key));
    assert.equal(res.ok, true, `${name} failed: ${res.reason}`);
    assert.equal(res.frame.seq, expectedSeq, `${name} seq precision mismatch`);
  }

  // Exact byte-for-byte encoder match against reference-int vector
  const encodedInt = h.encodeYwpFrame(
    'int', 'rack-1', 1793000000000000002n, 1793000000.5,
    { consumer: 'desk-a', op: 'pair', producer: 'rack-1', version: [3, 'cli-7'] },
    new Uint8Array(SITE_KEY),
  );
  assert.equal(
    Buffer.from(encodedInt).toString('utf8'),
    acceptVectors[1][2],
    'encodeYwpFrame output drifted from reference-int vector',
  );

  const rejectVectors = [
    ['tampered-body-byte', SITE_KEY, 'auth',
      '{\r\n  "sig" : "3cfcfcbf8fbcd5b506c1c557b343ff3a56ad6060b8eadf1f78ecfaae4f48205e",\r\n  "v" : 1,\r\n  "t" : "evt",\r\n  "id" : "thirdparty",\r\n  "seq" : 1793000000000000009,\r\n  "ts" : 1793000003,\r\n  "body" : { }\r\n}\r\n'],
    ['tampered-whitespace', SITE_KEY, 'auth',
      '{\r\n  "sig" : "3cfcfcbf8fbcd5b506c1c557b343ff3a56ad6060b8eadf1f78ecfaae4f48205e",\r\n  "v" :\t1,\r\n  "t" : "bye",\r\n  "id" : "thirdparty",\r\n  "seq" : 1793000000000000009,\r\n  "ts" : 1793000003,\r\n  "body" : { }\r\n}\r\n'],
    ['wrong-key', SITE_KEY, 'auth',
      '{"body":{},"id":"thirdparty","seq":1793000000000000013,"sig":"91a3cf11bdf84d0c65943b6d925a6c460d4dc6c6f5aa40a1f271a97de21e0bd9","t":"bye","ts":1793000005,"v":1}'],
    ['uppercase-hex-sig', SITE_KEY, 'auth',
      '{"body":{},"id":"thirdparty","seq":1793000000000000013,"sig":"74CD960336097D8FFF3A0269ECB7DAD1B6349212BF905E4B218D692178B2D8F8","t":"bye","ts":1793000005,"v":1}'],
    ['unsigned-on-keyed', SITE_KEY, 'auth',
      '{"body":{},"id":"rack-1","seq":1793000000000000006,"sig":"","t":"bye","ts":1793000002.0,"v":1}'],
    ['signed-on-open', new Uint8Array(0), 'auth',
      '{"body":{},"id":"rack-1","seq":1793000000000000005,"sig":"66dfe1bf7ae30bfb07b8db7ab0b70ea235b5032e725f2a6cadfafe93e0d14a3a","t":"bye","ts":1793000001.5,"v":1}'],
    ['nested-sig-excised', SITE_KEY, 'auth',
      '{"body":{"detail":{"sig":"inner"},"event":"started","sig":"x"},"id":"thirdparty","seq":1793000000000000014,"sig":"12b0e5c23cc851d559571cedcf26285291754e2a86c22689f52a031cce3bc5ea","t":"evt","ts":1793000005.5,"v":1}'],
    ['duplicate-key', new Uint8Array(0), 'malformed',
      '{"v":1,"v":1,"t":"bye","id":"thirdparty","seq":1793000000000000015,"ts":0,"body":{},"sig":""}'],
    ['nan-constant', new Uint8Array(0), 'malformed',
      '{"v":1,"t":"bye","id":"thirdparty","seq":1793000000000000016,"ts":NaN,"body":{},"sig":""}'],
    ['unknown-envelope-field', new Uint8Array(0), 'malformed',
      '{"body":{},"hop":1,"id":"thirdparty","seq":1793000000000000018,"sig":"","t":"bye","ts":0,"v":1}'],
    ['oversize', new Uint8Array(0), 'oversize',
      `{"body":{"pad":"${'a'.repeat(1201)}"},"id":"thirdparty","seq":1793000000000000017,"sig":"","t":"evt","ts":0,"v":1}`],
  ];
  for (const [name, key, reason, datagram] of rejectVectors) {
    const res = h.decodeYwpFrame(new Uint8Array(Buffer.from(datagram, 'utf8')), new Uint8Array(key));
    assert.equal(res.ok, false, `${name} should fail`);
    assert.equal(res.reason, reason, `${name} expected ${reason}, got ${res.reason}`);
  }
});

// 2. 64-bit seq precision & replay window enforcement
test('64-bit nanosecond seq precision distinguishes adjacent values and drops replays', () => {
  const h = makeHarness({
    device: {
      id: 'lounge_usb', nodeId: 'lounge-usb', role: 'producer',
      mediaKind: 'usb', control: false, producers: [], origin: 'th-lounge-usb', unpair: 'none',
    },
  });
  const s1 = 1795630799000037319n;
  const s2 = 1795630799000037320n; // equal to s1 if rounded to IEEE-754 float64!
  assert.equal(Number(s1), Number(s2));

  h.inbound.push(makeFrame('ann', 'lounge-usb', s1, 1795630799.0, {
    role: 'producer', kind: 'usb', state: 'idle', driver_status: { detail: 'ready' },
  }));
  h.poll();
  assert.equal(h.items.lounge_usb_state, 'idle');
  assert.equal(h.items.lounge_usb_detail, 'ready');
  assert.equal(h.items.lounge_usb_problem, 'UNDEF');
  assert.equal(JSON.parse(h.items.lounge_usb_yoke_ywp_commands).reads, 'ok');

  // Replay with identical s1 must be ignored (detail must NOT change to 'replayed')
  h.inbound.push(makeFrame('ann', 'lounge-usb', s1, 1795630799.1, {
    role: 'producer', kind: 'usb', state: 'error', err: 'replayed',
  }));
  h.poll();
  assert.equal(h.items.lounge_usb_state, 'idle');
  assert.equal(h.items.lounge_usb_detail, 'ready');

  // Adjacent +1n sequence number s2 MUST be accepted
  h.inbound.push(makeFrame('ann', 'lounge-usb', s2, 1795630799.2, {
    role: 'producer', kind: 'usb', state: 'active', driver_status: { detail: 'streaming' },
  }));
  h.poll();
  assert.equal(h.items.lounge_usb_state, 'active');
  assert.equal(h.items.lounge_usb_detail, 'streaming');

  // Future seq (> nowNs + 3600s) is dropped
  const farFuture = BigInt(h.clock.now) * 1000000n + 7200000000000n;
  h.inbound.push(makeFrame('ann', 'lounge-usb', farFuture, 1795637999.0, {
    role: 'producer', kind: 'usb', state: 'error', err: 'future',
  }));
  h.poll();
  assert.equal(h.items.lounge_usb_state, 'active');
});

// 3. Stale announcement, auth mismatch, missing PSK, recovery, dispose
test('stale window, wrong-key auth problem, missing PSK, recovery, and socket dispose', () => {
  const h = makeHarness({
    device: {
      id: 'lounge_usb', nodeId: 'lounge-usb', role: 'producer',
      mediaKind: 'usb', control: false, producers: [], origin: 'th-lounge-usb', unpair: 'none',
    },
  });
  // During startup grace (before 15s), silence does not raise a problem yet
  h.poll();
  assert.equal(h.items.lounge_usb_problem, 'UNDEF');

  // Receive wrong-key frames and pass startup grace -> reports auth problem
  h.inbound.push(makeFrame('ann', 'lounge-usb', 1795630799000000001n, 1795630799.0, {
    role: 'producer', kind: 'usb', state: 'idle',
  }, OTHER_KEY));
  h.clock.now += 16000;
  h.poll();
  assert.equal(h.items.lounge_usb_problem, 'auth');
  assert.equal(h.items.lounge_usb_state, 'UNDEF');
  assert.equal(JSON.parse(h.items.lounge_usb_ywp_signal).status, 'unavailable');
  assert.equal(JSON.parse(h.items.lounge_usb_ywp_signal).reason, 'auth');

  // Valid announcement recovers cleanly
  h.inbound.push(makeFrame('ann', 'lounge-usb', 1795630815000000002n, 1795630815.0, {
    role: 'producer', kind: 'usb', state: 'active', driver_status: { detail: 'bound 1-1.2' },
  }, SITE_KEY));
  h.poll();
  assert.equal(h.items.lounge_usb_problem, 'UNDEF');
  assert.equal(h.items.lounge_usb_state, 'active');
  assert.equal(JSON.parse(h.items.lounge_usb_ywp_signal).values.state, 'active');

  // Advance past STALE_MS (15s) -> goes no_answer + UNDEF
  h.clock.now += 16000;
  h.poll();
  assert.equal(h.items.lounge_usb_problem, 'no_answer');
  assert.equal(h.items.lounge_usb_state, 'UNDEF');
  assert.equal(JSON.parse(h.items.lounge_usb_yoke_ywp_commands).reads, 'no_answer');

  // Missing PSK file -> reports auth without throwing
  h.secrets.clear();
  h.poll();
  assert.equal(h.items.lounge_usb_problem, 'auth');

  // Dispose closes the multicast socket
  assert.equal(h.sockets.length, 1);
  assert.equal(h.sockets[0].closed, false);
  h.dispose();
  assert.equal(h.sockets[0].closed, true);
});

// 4. Direct commandRule: pair with retry + ACK, unpair confirmed by ANN, refusal, timeout, invalid
test('consumer pair with retry + ACK, unpair confirmed via ANN, refusal, timeout, invalid drop', () => {
  let attempt = 0;
  let mode = 'retry-then-ack';
  let peerSeq = 1795630799000000010n;
  const h = makeHarness({
    onSend(raw, { clock, inbound }) {
      const frame = JSON.parse(raw.toString('utf8'));
      assert.equal(frame.v, 1);
      assert.equal(frame.t, 'int');
      assert.equal(frame.id, 'th-workstation-usb');
      // Verify Thermite's transmitted-bytes HMAC signature!
      const decoded = h.decodeYwpFrame(new Uint8Array(raw), new Uint8Array(SITE_KEY));
      assert.equal(decoded.ok, true, 'sent intent must authenticate with site PSK');
      attempt += 1;
      peerSeq += 1n;
      if (mode === 'retry-then-ack') {
        if (attempt < 2) return; // drop first intent to test retry
        inbound.push(makeFrame('ack', 'workstation-usb', peerSeq, clock.now / 1000, {
          applied: true, reason: 'applied', version: frame.body.version,
        }));
      } else if (mode === 'ann-confirm') {
        // Lose the ACK, confirm via matching ANN!
        inbound.push(makeFrame('ann', 'workstation-usb', peerSeq, clock.now / 1000, {
          role: 'consumer', kind: 'usb', state: 'idle',
          pairing: { producer: null, version: frame.body.version },
        }));
      } else if (mode === 'refuse') {
        inbound.push(makeFrame('ack', 'workstation-usb', peerSeq, clock.now / 1000, {
          applied: false, reason: 'version_conflict', version: frame.body.version,
        }));
      }
      // mode === 'timeout' sends nothing back
    },
  });

  // Initial consumer announcement (unpaired, version [2, "cli-init"])
  h.inbound.push(makeFrame('ann', 'workstation-usb', 1795630799000000001n, 1795630799.0, {
    role: 'consumer', kind: 'usb', state: 'idle',
    pairing: { producer: null, version: [2, 'cli-init'] },
  }));
  h.poll();
  assert.equal(h.items.workstation_usb_producer, 'none');

  // Pair to lounge-usb: drops first send, succeeds on retry #2
  h.command('lounge-usb');
  assert.equal(attempt, 2);
  const sentPair = JSON.parse(h.sent[0].toString('utf8')).body;
  assert.equal(sentPair.op, 'pair');
  assert.equal(sentPair.consumer, 'workstation-usb');
  assert.equal(sentPair.producer, 'lounge-usb');
  assert.equal(sentPair.version[0], 3);
  assert.match(sentPair.version[1], /^op-[0-9a-f]{28}$/);
  assert.equal(h.items.workstation_usb_producer, 'lounge-usb');
  assert.equal(h.lastRecord().outcome, 'applied');

  // Unpair ("none") confirmed via ANN only (no ACK)
  mode = 'ann-confirm';
  attempt = 0;
  h.command('none');
  assert.equal(attempt, 1);
  const sentUnpair = JSON.parse(h.sent[h.sent.length - 1].toString('utf8')).body;
  assert.equal(sentUnpair.op, 'unpair');
  assert.equal(sentUnpair.version[0], 4);
  assert.equal('producer' in sentUnpair, false);
  assert.equal(h.items.workstation_usb_producer, 'none');
  assert.equal(h.lastRecord().outcome, 'applied');

  // Refused ACK -> outcome=refused code=refused
  mode = 'refuse';
  h.command('studio-usb');
  assert.equal(h.lastRecord().outcome, 'refused');
  assert.equal(h.lastRecord().code, 'refused');

  // Timeout (no reply) -> retries 4 times ([0, 500, 1500, 3500]) and returns unknown/no_answer
  mode = 'timeout';
  const beforeTimeout = h.sent.length;
  h.command('studio-usb');
  assert.equal(h.sent.length - beforeTimeout, 4);
  assert.equal(h.lastRecord().outcome, 'unknown');
  assert.equal(h.lastRecord().code, 'no_answer');

  // Unknown producer -> dropped invalid, 0 packets sent
  const beforeInvalid = h.sent.length;
  h.command('unknown-prod');
  assert.equal(h.sent.length, beforeInvalid);
  assert.equal(h.lastRecord().outcome, 'dropped');
  assert.equal(h.lastRecord().code, 'invalid');
});

// 5. Read-only mode opens zero sockets and sends nothing
test('SEND=false read-only mode opens no socket and withholds all intents', () => {
  const h = makeHarness({ send: false });
  h.poll();
  assert.equal(h.sockets.length, 0);
  h.command('lounge-usb');
  assert.equal(h.sockets.length, 0);
  assert.equal(h.sent.length, 0);
  assert.equal(h.lastRecord().outcome, 'dropped');
  assert.equal(h.lastRecord().code, 'read_only');
});

// 6. Routing lifecycle actor & routingProvider (has, probe, execute, legacy delegation)
test('routingProvider integrates with thermite-routing-io actor', () => {
  let peerSeq = 1795630799000000100n;
  const h = makeHarness({
    routingExecutor: { key: 'workstation_usb', io: { version: 1 }, fields: {} },
    onSend(raw, { clock, inbound }) {
      const frame = JSON.parse(raw.toString('utf8'));
      peerSeq += 1n;
      inbound.push(makeFrame('ack', 'workstation-usb', peerSeq, clock.now / 1000, {
        applied: true, reason: 'applied', version: frame.body.version,
      }));
    },
  });
  assert.ok(h.actor, 'routingLifecycleActor must be created when ROUTING_EXECUTOR is set');
  const p = h.actor.provider;
  assert.equal(p.oneShot('workstation_usb_producer'), false);
  assert.equal(p.has('workstation_usb_producer', 'lounge-usb'), true);
  assert.equal(p.has('workstation_usb_producer', 'none'), true);
  assert.equal(p.has('workstation_usb_producer', 'bogus'), false);
  assert.equal(p.has('other_item', 'lounge-usb'), false);

  // Direct item commands delegate to actor.legacy when actor is active
  h.command('lounge-usb');
  assert.equal(h.actor.legacyCalls.length, 1);
  assert.equal(h.actor.legacyCalls[0].command, 'lounge-usb');

  // Probe waits for an announce and returns owned native read sample
  h.inbound.push(makeFrame('ann', 'workstation-usb', 1795630799000000050n, 1795630799.0, {
    role: 'consumer', kind: 'usb', state: 'idle',
    pairing: { producer: null, version: [1, 'boot'] },
  }));
  const probed = p.probe('workstation_usb_producer');
  assert.equal(probed.value, 'none');
  assert.equal(probed.fresh, true);
  assert.equal(probed.basis, 'owned_native_read');

  // Execute pairs and returns applied + fresh sample of new producer
  const executed = p.execute('workstation_usb_producer', 'lounge-usb');
  assert.equal(executed.outcome, 'applied');
  assert.equal(executed.sample.value, 'lounge-usb');
  assert.equal(executed.sample.fresh, true);
  assert.equal(h.items.workstation_usb_producer, 'lounge-usb');
});

process.stdout.write(`${JSON.stringify({ passed: tests.length, tests })}\n`);
