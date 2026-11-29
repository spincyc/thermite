// Yoke USB-over-Ethernet endpoints over YWP/1 UDP multicast (lib/oh_integrations/yoke_ywp).
//
// Each rendered script owns one YWP/1 endpoint (producer or consumer). It joins
// the YWP/1 control multicast group (default 239.121.111.107:9753, TTL=1),
// verifies inbound frames using ADR 0023 transmitted-bytes HMAC-SHA256 with the
// site PSK from $OPENHAB_SECRETS/<pskFile>, enforces per-origin monotonic 64-bit
// nanosecond sequence numbers without float precision loss, posts endpoint state
// and pairing Items on every poll, and — for controlled consumers — sends
// authenticated pair/unpair intents with retries and waits for the matching ACK.
//
// When SEND is false (read-only sandbox/boot-check copies), no multicast socket
// is opened and no intent datagram is sent.
const DEVICES = null;
const YOKE = null;
const SEND = true;

const openhab = require('openhab');
let routingLifecycleActor = null;

// THERMITE_DEVICE
const { reading, withheld } = thermiteDevice;

const POLL = '0/5 * * * * ?';
const MAX_FRAME_BYTES = 1200;
const MAX_PSK_BYTES = 4096;
const MIN_PSK_BYTES = 32;
const MAX_SEQUENCE = 9223372036854775807n; // (1 << 63) - 1
const SEQ_FUTURE_MARGIN_NS = 3600000000000n; // 3600 s
const STALE_MS = 15000;
const STARTUP_GRACE_MS = 15000;
const COLLECT_MS = 2500;
const PROBE_MS = 3000;
const INTENT_DEADLINE_MS = 6000;
const RETRY_OFFSETS_MS = [0, 500, 1500, 3500];
const MAX_DRAIN = 64;
const MAX_REPLAY_ORIGINS = 128;
const NODE_ID_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const HEX_OR_EMPTY_RE = /^(?:[0-9a-f]{64})?$/;
const VALID_TYPES = new Set(['ann', 'int', 'ack', 'evt', 'bye']);
const VALID_STATES = new Set(['idle', 'pending', 'active', 'error']);
const ENVELOPE_KEYS = ['body', 'id', 'seq', 'sig', 't', 'ts', 'v'];
const health = thermiteDevice.health(6);

// --- Platform crypto / UTF-8 / secrets / multicast adapters ----------------

const _platform = (() => {
  const StandardCharsets = Java.type('java.nio.charset.StandardCharsets');
  const JString = Java.type('java.lang.String');
  const Mac = Java.type('javax.crypto.Mac');
  const SecretKeySpec = Java.type('javax.crypto.spec.SecretKeySpec');
  const MessageDigest = Java.type('java.security.MessageDigest');
  const SecureRandom = Java.type('java.security.SecureRandom');
  const System = Java.type('java.lang.System');
  const Paths = Java.type('java.nio.file.Paths');
  const Files = Java.type('java.nio.file.Files');
  const LinkOption = Java.type('java.nio.file.LinkOption');
  const InetAddress = Java.type('java.net.InetAddress');
  const InetSocketAddress = Java.type('java.net.InetSocketAddress');
  const MulticastSocket = Java.type('java.net.MulticastSocket');
  const DatagramPacket = Java.type('java.net.DatagramPacket');
  const NetworkInterface = Java.type('java.net.NetworkInterface');
  const SocketTimeoutException = Java.type('java.net.SocketTimeoutException');
  const rng = new SecureRandom();

  function toJsBytes(javaBytes) {
    const out = new Uint8Array(javaBytes.length);
    for (let i = 0; i < javaBytes.length; i += 1) out[i] = javaBytes[i] & 0xff;
    return out;
  }

  function toJavaBytes(bytes) {
    const arr = new Array(bytes.length);
    for (let i = 0; i < bytes.length; i += 1) arr[i] = bytes[i] > 127 ? bytes[i] - 256 : bytes[i];
    return Java.to(arr, 'byte[]');
  }

  function utf8Encode(str) {
    return toJsBytes(new JString(String(str)).getBytes(StandardCharsets.UTF_8));
  }

  function utf8Decode(bytes) {
    return String(new JString(toJavaBytes(bytes), StandardCharsets.UTF_8));
  }

  function hmacSha256Hex(keyBytes, msgBytes) {
    const mac = Mac.getInstance('HmacSHA256');
    mac.init(new SecretKeySpec(toJavaBytes(keyBytes), 'HmacSHA256'));
    const digest = mac.doFinal(toJavaBytes(msgBytes));
    let hex = '';
    for (let i = 0; i < digest.length; i += 1) {
      hex += ((digest[i] & 0xff) + 0x100).toString(16).slice(1);
    }
    return hex;
  }

  function constantTimeHexEqual(a, b) {
    if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) return false;
    return Boolean(MessageDigest.isEqual(
      new JString(a).getBytes(StandardCharsets.US_ASCII),
      new JString(b).getBytes(StandardCharsets.US_ASCII),
    ));
  }

  function randomHex(numBytes) {
    const buf = Java.to(new Array(numBytes).fill(0), 'byte[]');
    rng.nextBytes(buf);
    let hex = '';
    for (let i = 0; i < buf.length; i += 1) hex += ((buf[i] & 0xff) + 0x100).toString(16).slice(1);
    return hex;
  }

  function readSecretBytes(filename) {
    const dir = String(System.getenv('OPENHAB_SECRETS') || '/secrets');
    const path = Paths.get(dir, filename);
    if (!Files.exists(path, LinkOption.NOFOLLOW_LINKS)) {
      throw thermiteDevice.failure(`Yoke PSK file absent: ${filename}`, 'auth');
    }
    if (!Files.isRegularFile(path, LinkOption.NOFOLLOW_LINKS)) {
      throw thermiteDevice.failure(`Yoke PSK must be a regular file: ${filename}`, 'auth');
    }
    const size = Number(Files.size(path));
    if (size > MAX_PSK_BYTES) {
      throw thermiteDevice.failure(`Yoke PSK exceeds ${MAX_PSK_BYTES} bytes`, 'auth');
    }
    const mtime = Number(Files.getLastModifiedTime(path, LinkOption.NOFOLLOW_LINKS).toMillis());
    let raw = toJsBytes(Files.readAllBytes(path));
    if (raw.length > 0 && raw[raw.length - 1] === 0x0a) raw = raw.slice(0, raw.length - 1);
    if (raw.length < MIN_PSK_BYTES || raw.length > MAX_PSK_BYTES) {
      throw thermiteDevice.failure(`Yoke PSK length ${raw.length} outside ${MIN_PSK_BYTES}..${MAX_PSK_BYTES}`, 'auth');
    }
    return { bytes: raw, mtime };
  }

  function ipv4Address(literal) {
    const parts = String(literal).split('.');
    if (parts.length !== 4 || !parts.every((p) => /^\d+$/.test(p) && Number(p) <= 255)) {
      throw new Error(`invalid IPv4 literal: ${literal}`);
    }
    return InetAddress.getByAddress(Java.to(parts.map((p) => (Number(p) > 127 ? Number(p) - 256 : Number(p))), 'byte[]'));
  }

  function findDefaultInterface() {
    const ifaces = NetworkInterface.getNetworkInterfaces();
    while (ifaces && ifaces.hasMoreElements()) {
      const ni = ifaces.nextElement();
      if (!ni.isUp() || ni.isLoopback() || !ni.supportsMulticast()) continue;
      const addrs = ni.getInetAddresses();
      while (addrs.hasMoreElements()) {
        const addr = addrs.nextElement();
        if (addr.getAddress().length === 4 && !addr.isLoopbackAddress()) return ni;
      }
    }
    return null;
  }

  function openMulticast(group, port, ifaceLiteral) {
    const sock = new MulticastSocket(null);
    sock.setReuseAddress(true);
    sock.bind(new InetSocketAddress(port));
    const groupAddr = ipv4Address(group);
    const groupSock = new InetSocketAddress(groupAddr, port);
    let netIf = null;
    if (ifaceLiteral && ifaceLiteral !== '0.0.0.0') {
      netIf = NetworkInterface.getByInetAddress(ipv4Address(ifaceLiteral));
      if (!netIf) {
        sock.close();
        throw thermiteDevice.failure(`no interface with IPv4 ${ifaceLiteral}`, 'unreachable');
      }
      sock.setNetworkInterface(netIf);
      sock.joinGroup(groupSock, netIf);
    } else {
      netIf = findDefaultInterface();
      if (netIf) sock.setNetworkInterface(netIf);
      sock.joinGroup(groupSock, netIf);
    }
    sock.setTimeToLive(1);
    return {
      send(bytes) {
        const jBytes = toJavaBytes(bytes);
        sock.send(new DatagramPacket(jBytes, jBytes.length, groupAddr, port));
      },
      receive(timeoutMs) {
        sock.setSoTimeout(Math.max(1, Math.min(250, Math.ceil(timeoutMs))));
        const buf = Java.to(new Array(MAX_FRAME_BYTES + 1).fill(0), 'byte[]');
        const pkt = new DatagramPacket(buf, buf.length);
        try {
          sock.receive(pkt);
        } catch (e) {
          if (e instanceof SocketTimeoutException) return null;
          throw e;
        }
        const len = Number(pkt.getLength());
        const out = new Uint8Array(len);
        for (let i = 0; i < len; i += 1) out[i] = buf[i] & 0xff;
        return out;
      },
      close() {
        try { sock.leaveGroup(groupSock, netIf); } catch (_) {}
        try { sock.close(); } catch (_) {}
      },
    };
  }

  return {
    utf8Encode, utf8Decode, hmacSha256Hex, constantTimeHexEqual,
    randomHex, readSecretBytes, openMulticast,
  };
})();

// --- Pure YWP/1 wire codec (matches yoke/core/frames.py & ADR 0023) --------

function isWs(b) {
  return b === 0x20 || b === 0x09 || b === 0x0a || b === 0x0d;
}

function scanString(raw, pos) {
  const end = raw.length;
  if (pos >= end || raw[pos] !== 0x22) return -1;
  pos += 1;
  while (pos < end) {
    const b = raw[pos];
    if (b === 0x5c) { // backslash
      pos += 2;
      if (pos > end) return -1;
      continue;
    }
    if (b === 0x22) return pos + 1;
    if (b < 0x20) return -1;
    pos += 1;
  }
  return -1;
}

function scanScalar(raw, pos) {
  const end = raw.length;
  const start = pos;
  while (pos < end) {
    const b = raw[pos];
    if (isWs(b) || b === 0x7b || b === 0x7d || b === 0x5b || b === 0x5d || b === 0x3a || b === 0x2c || b === 0x22) break;
    pos += 1;
  }
  return pos > start ? pos : -1;
}

// Single-pass byte scanner over a YWP/1 JSON object:
// - excises the exact top-level `sig` member (ADR 0023 transmitted-bytes message)
// - extracts the exact raw decimal digits of top-level `seq` as a BigInt
// - rejects duplicate top-level keys
function scanEnvelope(raw, utf8Decode) {
  const end = raw.length;
  let pos = 0;
  let depth = 0;
  let expectKey = false;
  let prevComma = -1;
  let keyComma = -1;
  let keyAt = -1;
  let valueEnd = -1;
  let sigState = 0; // 0 idle, 1 saw "sig", 2 saw ':', 3 saw value
  let seqState = 0; // 0 idle, 1 saw "seq", 2 saw ':'
  let signedBytes = null;
  let seqText = null;
  let closed = false;
  const topKeys = new Set();

  while (pos < end) {
    while (pos < end && isWs(raw[pos])) pos += 1;
    if (pos >= end) break;
    if (closed) return null;

    const b = raw[pos];
    let tokKind = 0; // 1 string, 2 punct, 3 scalar
    let tokStart = pos;
    let tokEnd = -1;
    if (b === 0x22) {
      tokKind = 1;
      tokEnd = scanString(raw, pos);
    } else if (b === 0x7b || b === 0x7d || b === 0x5b || b === 0x5d || b === 0x3a || b === 0x2c) {
      tokKind = 2;
      tokEnd = pos + 1;
    } else {
      tokKind = 3;
      tokEnd = scanScalar(raw, pos);
    }
    if (tokEnd < 0) return null;
    pos = tokEnd;

    if (sigState === 1) {
      if (tokKind !== 2 || b !== 0x3a) return null;
      sigState = 2;
      continue;
    }
    if (sigState === 2) {
      if (tokKind !== 1) return null;
      valueEnd = tokEnd;
      sigState = 3;
      continue;
    }
    if (sigState === 3) {
      if (tokKind === 2 && b === 0x2c) {
        if (signedBytes !== null) return null;
        signedBytes = new Uint8Array(keyAt + (end - tokEnd));
        signedBytes.set(raw.subarray(0, keyAt), 0);
        signedBytes.set(raw.subarray(tokEnd), keyAt);
      } else if (tokKind === 2 && b === 0x7d) {
        if (keyComma < 0 || signedBytes !== null) return null;
        signedBytes = new Uint8Array(keyComma + (end - valueEnd));
        signedBytes.set(raw.subarray(0, keyComma), 0);
        signedBytes.set(raw.subarray(valueEnd), keyComma);
      } else {
        return null;
      }
      sigState = 0;
    }

    if (seqState === 1) {
      if (tokKind !== 2 || b !== 0x3a) return null;
      seqState = 2;
      continue;
    }
    if (seqState === 2) {
      if (tokKind !== 3) return null;
      seqText = utf8Decode(raw.subarray(tokStart, tokEnd));
      seqState = 0;
      continue;
    }

    if (tokKind === 2) {
      if (b === 0x7b || b === 0x5b) {
        if (depth === 0 && b !== 0x7b) return null;
        depth += 1;
        expectKey = depth === 1;
      } else if (b === 0x7d || b === 0x5d) {
        depth -= 1;
        if (depth < 0) return null;
        if (depth === 0) closed = true;
      } else if (depth === 1 && b === 0x2c) {
        prevComma = tokStart;
        expectKey = true;
      }
    } else if (depth === 0) {
      return null;
    } else if (tokKind === 1 && depth === 1 && expectKey) {
      expectKey = false;
      let key;
      try { key = JSON.parse(utf8Decode(raw.subarray(tokStart, tokEnd))); } catch (_) { return null; }
      if (typeof key !== 'string' || topKeys.has(key)) return null;
      topKeys.add(key);
      if (key === 'sig') {
        keyAt = tokStart;
        keyComma = prevComma;
        sigState = 1;
      } else if (key === 'seq') {
        seqState = 1;
      }
    }
  }
  if (!closed || sigState !== 0 || seqState !== 0 || signedBytes === null || seqText === null) return null;
  if (!/^[1-9][0-9]{0,18}$/.test(seqText)) return null;
  const seq = BigInt(seqText);
  if (seq < 1n || seq > MAX_SEQUENCE) return null;
  return { signedBytes, seq };
}

function canonicalJson(value) {
  if (value === null) return 'null';
  const kind = typeof value;
  if (kind === 'boolean' || kind === 'string') return JSON.stringify(value);
  if (kind === 'bigint') return value.toString();
  if (kind === 'number') {
    if (!Number.isFinite(value)) throw new Error('nonfinite JSON number');
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (kind === 'object') {
    const keys = Object.keys(value).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(',')}}`;
  }
  throw new Error(`unsupported JSON value: ${kind}`);
}

function encodeYwpFrame(frameType, origin, seq, tsSec, body, pskBytes) {
  if (!VALID_TYPES.has(frameType)) throw new Error(`invalid frame type: ${frameType}`);
  if (!NODE_ID_RE.test(origin)) throw new Error(`invalid origin id: ${origin}`);
  if (typeof seq !== 'bigint' || seq < 1n || seq > MAX_SEQUENCE) throw new Error('invalid seq');
  if (typeof tsSec !== 'number' || !Number.isFinite(tsSec)) throw new Error('invalid ts');
  const unsigned = { body, id: origin, seq, t: frameType, ts: tsSec, v: 1 };
  const sig = pskBytes.length ? _platform.hmacSha256Hex(pskBytes, _platform.utf8Encode(canonicalJson(unsigned))) : '';
  const signed = { body, id: origin, seq, sig, t: frameType, ts: tsSec, v: 1 };
  const raw = _platform.utf8Encode(canonicalJson(signed));
  if (raw.length > MAX_FRAME_BYTES) throw new Error(`YWP frame exceeds ${MAX_FRAME_BYTES} bytes`);
  return raw;
}

function decodeYwpFrame(rawBytes, pskBytes) {
  if (!rawBytes || rawBytes.length > MAX_FRAME_BYTES) return { ok: false, reason: 'oversize' };
  const scanned = scanEnvelope(rawBytes, _platform.utf8Decode);
  if (!scanned) return { ok: false, reason: 'malformed' };
  let obj;
  try { obj = JSON.parse(_platform.utf8Decode(rawBytes)); } catch (_) { return { ok: false, reason: 'malformed' }; }
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return { ok: false, reason: 'malformed' };
  const keys = Object.keys(obj).sort();
  if (keys.length !== ENVELOPE_KEYS.length || keys.some((k, idx) => k !== ENVELOPE_KEYS[idx])) {
    return { ok: false, reason: 'malformed' };
  }
  if (obj.v !== 1) return { ok: false, reason: 'version' };
  if (typeof obj.t !== 'string' || !VALID_TYPES.has(obj.t)) return { ok: false, reason: 'malformed' };
  if (typeof obj.id !== 'string' || !NODE_ID_RE.test(obj.id)) return { ok: false, reason: 'malformed' };
  if (typeof obj.ts !== 'number' || !Number.isFinite(obj.ts)) return { ok: false, reason: 'malformed' };
  if (!obj.body || typeof obj.body !== 'object' || Array.isArray(obj.body)) return { ok: false, reason: 'malformed' };
  if (typeof obj.sig !== 'string' || !HEX_OR_EMPTY_RE.test(obj.sig)) return { ok: false, reason: 'auth' };
  if (!pskBytes.length) {
    if (!_platform.constantTimeHexEqual(obj.sig, '')) return { ok: false, reason: 'auth' };
  } else {
    const expected = _platform.hmacSha256Hex(pskBytes, scanned.signedBytes);
    if (!_platform.constantTimeHexEqual(obj.sig, expected)) return { ok: false, reason: 'auth' };
  }
  return {
    ok: true,
    frame: { type: obj.t, origin: obj.id, seq: scanned.seq, ts: obj.ts, body: obj.body },
  };
}

// --- Stateful YWP/1 endpoint controller ------------------------------------

const device = DEVICES[0];
const startedAt = Date.now();
let sock = null;
let cachedPsk = null;
let cachedPskMtime = -1;
let lastSentSeq = 0n;
const replaySeq = new Map();
let peer = null; // { state, detail, pairingProducer, pairingVersion, lastSeenMs }
let authDrops = 0;

function closeSocket() {
  if (sock) {
    const current = sock;
    sock = null;
    current.close();
  }
}

try {
  const runtime = require('@runtime');
  if (runtime && runtime.lifecycleTracker && typeof runtime.lifecycleTracker.addDisposeHook === 'function') {
    runtime.lifecycleTracker.addDisposeHook(() => closeSocket());
  }
} catch (_) {}

function getPsk() {
  if (YOKE.openMode) return new Uint8Array(0);
  const loaded = _platform.readSecretBytes(YOKE.pskFile);
  if (loaded.mtime !== cachedPskMtime || !cachedPsk) {
    cachedPsk = loaded.bytes;
    cachedPskMtime = loaded.mtime;
  }
  return cachedPsk;
}

function ensureSocket() {
  if (!SEND) return null;
  if (!sock) sock = _platform.openMulticast(YOKE.group, YOKE.port, YOKE.interface);
  return sock;
}

function nextSeq() {
  const nowNs = BigInt(Date.now()) * 1000000n;
  lastSentSeq = nowNs > lastSentSeq ? nowNs : lastSentSeq + 1n;
  return lastSentSeq;
}

function recordReplay(origin, seq, nowMs) {
  const nowNs = BigInt(nowMs) * 1000000n;
  if (seq > nowNs + SEQ_FUTURE_MARGIN_NS) return false;
  const prev = replaySeq.get(origin);
  if (prev !== undefined && seq <= prev) return false;
  if (!replaySeq.has(origin) && replaySeq.size >= MAX_REPLAY_ORIGINS) {
    const oldest = replaySeq.keys().next().value;
    if (oldest !== undefined) replaySeq.delete(oldest);
  }
  replaySeq.set(origin, seq);
  return true;
}

function parseVersion(raw) {
  if (!Array.isArray(raw) || raw.length !== 2) return null;
  const [count, author] = raw;
  if (typeof count !== 'number' || !Number.isInteger(count) || count < 0) return null;
  if (typeof author !== 'string') return null;
  if (count === 0 && author !== '') return null;
  if (count > 0 && !NODE_ID_RE.test(author)) return null;
  return [count, author];
}

function observeDatagram(rawBytes, pskBytes, nowMs) {
  const decoded = decodeYwpFrame(rawBytes, pskBytes);
  if (!decoded.ok) {
    if (decoded.reason === 'auth') authDrops += 1;
    return null;
  }
  const frame = decoded.frame;
  if (frame.origin === device.origin) return null;
  if (!recordReplay(frame.origin, frame.seq, nowMs)) return null;
  if (frame.origin !== device.nodeId) return frame;

  if (frame.type === 'ann') {
    const b = frame.body;
    const st = typeof b.state === 'string' && VALID_STATES.has(b.state) ? b.state : null;
    if (!st || b.role !== device.role || b.kind !== device.mediaKind) return frame;
    let detail = '';
    if (typeof b.err === 'string' && b.err) detail = thermiteDevice.cleanText(b.err, 192);
    else if (b.driver_status && typeof b.driver_status.detail === 'string') {
      detail = thermiteDevice.cleanText(b.driver_status.detail, 192);
    }
    let pairingProducer = null;
    let pairingVersion = [0, ''];
    if (device.role === 'consumer' && b.pairing && typeof b.pairing === 'object') {
      if (typeof b.pairing.producer === 'string' && NODE_ID_RE.test(b.pairing.producer)) {
        pairingProducer = b.pairing.producer;
      }
      const parsedVer = parseVersion(b.pairing.version);
      if (parsedVer) pairingVersion = parsedVer;
    }
    peer = { state: st, detail, pairingProducer, pairingVersion, lastSeenMs: nowMs };
    authDrops = 0;
  }
  return frame;
}

function drain(pskBytes, nowMs) {
  const link = ensureSocket();
  if (!link) return;
  for (let i = 0; i < MAX_DRAIN; i += 1) {
    const pkt = link.receive(1);
    if (!pkt) break;
    observeDatagram(pkt, pskBytes, nowMs);
  }
}

function isFresh(nowMs) {
  return Boolean(peer && nowMs - peer.lastSeenMs <= STALE_MS);
}

function postSnapshot(nowMs, unavailableReason = null) {
  const values = unavailableReason || !peer ? {} : {
    node_id: device.nodeId,
    role: device.role,
    state: peer.state,
    detail: peer.detail || '',
    ...(device.role === 'consumer' ? { producer: peer.pairingProducer || device.unpair } : {}),
  };
  reading(`${device.id}_ywp_signal`, JSON.stringify({
    version: 1,
    observedAt: nowMs,
    values,
    ...(unavailableReason ? { status: 'unavailable', reason: unavailableReason } : {}),
  }));
}

function postFreshReadings(nowMs) {
  reading(`${device.id}_state`, peer.state);
  reading(`${device.id}_detail`, peer.detail || 'UNDEF');
  if (device.control) {
    reading(`${device.id}_producer`, peer.pairingProducer || device.unpair);
  }
  postSnapshot(nowMs);
}

function postUnavailable(nowMs, code, message, snapReason) {
  health.failed(device.id, message, code);
  reading(`${device.id}_state`, 'UNDEF');
  reading(`${device.id}_detail`, 'UNDEF');
  if (device.control) reading(`${device.id}_producer`, 'UNDEF');
  postSnapshot(nowMs, snapReason);
}

function poll() {
  if (!SEND) return;
  const nowMs = Date.now();
  let pskBytes;
  try {
    pskBytes = getPsk();
  } catch (e) {
    const code = thermiteDevice.codeOf(e, 'auth');
    postUnavailable(nowMs, code, `${e && e.message ? e.message : e}`, 'auth');
    return;
  }
  try {
    drain(pskBytes, nowMs);
  } catch (e) {
    closeSocket();
    const code = thermiteDevice.codeOf(e, 'unreachable');
    postUnavailable(nowMs, code, `YWP/1 multicast I/O failed: ${e && e.message ? e.message : e}`, 'no_response');
    return;
  }
  if (isFresh(nowMs)) {
    health.answered(device.id, 'announcing over YWP/1 again');
    postFreshReadings(nowMs);
  } else if (nowMs - startedAt >= STARTUP_GRACE_MS || peer !== null) {
    const code = authDrops > 0 ? 'auth' : 'no_answer';
    const msg = code === 'auth'
      ? `received ${authDrops} unauthenticated YWP/1 frame(s); check ${YOKE.pskFile}`
      : `no YWP/1 announcement from ${device.nodeId} within ${STALE_MS / 1000}s`;
    postUnavailable(nowMs, code, msg, code === 'auth' ? 'auth' : 'no_response');
  }
}

function waitForAnnounce(pskBytes, waitMs) {
  const link = ensureSocket();
  if (!link) return false;
  const end = Date.now() + waitMs;
  while (Date.now() < end) {
    const nowMs = Date.now();
    if (isFresh(nowMs)) return true;
    const pkt = link.receive(Math.min(250, Math.max(1, end - nowMs)));
    if (pkt) observeDatagram(pkt, pskBytes, Date.now());
  }
  return isFresh(Date.now());
}

function validTarget(value) {
  if (!device.control) return false;
  const text = String(value);
  if (text === device.unpair) return true;
  return device.producers.includes(text) && text !== device.nodeId;
}

function sendIntent(targetValue) {
  if (!device.control) return { outcome: 'dropped', code: 'invalid' };
  const target = String(targetValue);
  if (!validTarget(target)) {
    console.warn(`${device.id}_producer: '${target}' is not an allowed producer or '${device.unpair}', dropped`);
    return { outcome: 'dropped', code: 'invalid' };
  }
  const op = target === device.unpair ? 'unpair' : 'pair';
  if (withheld(device, `sending YWP/1 ${op} (${device.nodeId} -> ${target})`)) {
    return { outcome: 'dropped', code: 'read_only' };
  }
  let pskBytes;
  try {
    pskBytes = getPsk();
  } catch (e) {
    const code = thermiteDevice.codeOf(e, 'auth');
    console.warn(`${device.id}: cannot send YWP/1 ${op}: ${e && e.message ? e.message : e}`);
    return { outcome: 'unsent', code };
  }
  let link;
  try {
    link = ensureSocket();
    drain(pskBytes, Date.now());
    if (!isFresh(Date.now())) waitForAnnounce(pskBytes, COLLECT_MS);
  } catch (e) {
    closeSocket();
    const code = thermiteDevice.codeOf(e, 'unreachable');
    console.warn(`${device.id}: YWP/1 socket unavailable before ${op}: ${e && e.message ? e.message : e}`);
    return { outcome: 'unsent', code };
  }

  const baseCount = peer ? peer.pairingVersion[0] : 0;
  const version = [baseCount + 1, `op-${_platform.randomHex(14)}`];
  const body = op === 'pair'
    ? { consumer: device.nodeId, op: 'pair', producer: target, version }
    : { consumer: device.nodeId, op: 'unpair', version };

  const t0 = Date.now();
  const hardDeadline = t0 + INTENT_DEADLINE_MS;
  let sends = 0;
  try {
    while (true) {
      const nowMs = Date.now();
      if (nowMs >= hardDeadline) break;
      if (sends < RETRY_OFFSETS_MS.length && nowMs >= t0 + RETRY_OFFSETS_MS[sends]) {
        const raw = encodeYwpFrame('int', device.origin, nextSeq(), nowMs / 1000, body, pskBytes);
        link.send(raw);
        sends += 1;
        if (sends === 1) console.info(`${device.id}: sent YWP/1 ${op} ${device.nodeId} -> ${target} v=[${version[0]},${version[1]}]`);
        continue;
      }
      const nextWake = sends < RETRY_OFFSETS_MS.length
        ? Math.min(hardDeadline, t0 + RETRY_OFFSETS_MS[sends])
        : hardDeadline;
      const pkt = link.receive(Math.min(250, Math.max(1, nextWake - nowMs)));
      if (!pkt) continue;
      const recvNow = Date.now();
      const frame = observeDatagram(pkt, pskBytes, recvNow);
      if (!frame || frame.origin !== device.nodeId) continue;
      if (frame.type === 'ack') {
        const ver = parseVersion(frame.body.version);
        if (ver && ver[0] === version[0] && ver[1] === version[1]) {
          if (frame.body.applied === true) {
            const wantProducer = op === 'pair' ? target : null;
            if (peer) {
              peer.pairingProducer = wantProducer;
              peer.pairingVersion = version;
              peer.lastSeenMs = recvNow;
            } else {
              peer = { state: 'pending', detail: '', pairingProducer: wantProducer, pairingVersion: version, lastSeenMs: recvNow };
            }
            health.answered(device.id, 'announcing over YWP/1 again');
            postFreshReadings(recvNow);
            return { outcome: 'applied', value: target };
          }
          const reason = typeof frame.body.reason === 'string' ? frame.body.reason : 'rejected';
          console.warn(`${device.id}: YWP/1 ${op} rejected: ${reason}`);
          return { outcome: 'refused', code: 'refused' };
        }
      } else if (frame.type === 'ann' && peer
          && peer.pairingVersion[0] === version[0] && peer.pairingVersion[1] === version[1]
          && (peer.pairingProducer || device.unpair) === target) {
        health.answered(device.id, 'announcing over YWP/1 again');
        postFreshReadings(recvNow);
        return { outcome: 'applied', value: target };
      }
    }
  } catch (e) {
    closeSocket();
    const code = thermiteDevice.codeOf(e, 'unreachable');
    console.warn(`${device.id}: YWP/1 ${op} failed: ${e && e.message ? e.message : e}`);
    return sends === 0 ? { outcome: 'unsent', code } : { outcome: 'unknown', code: 'no_answer' };
  }
  console.warn(`${device.id}: no YWP/1 ack for ${op} ${device.nodeId} -> ${target} within ${INTENT_DEADLINE_MS}ms (${sends} sent)`);
  return sends === 0 ? { outcome: 'unsent', code: 'unreachable' } : { outcome: 'unknown', code: 'no_answer' };
}

openhab.rules.JSRule({
  id: `yoke_ywp_${device.id}_poll`,
  name: `${device.id}: observe YWP/1 endpoint announcements`,
  triggers: [openhab.triggers.GenericCronTrigger(POLL)],
  execute: () => poll(),
});

if (device.control) {
  thermiteDevice.commandRule({
    id: `yoke_ywp_${device.id}_command`,
    name: `${device.id}: pair or unpair Yoke USB endpoint over YWP/1`,
    device: device.id,
    items: [`${device.id}_producer`],
    actor: () => routingLifecycleActor,
    direct: (event) => sendIntent(String(event.receivedCommand)),
  });
} else {
  // Observed producers still record read health into their tally Item so
  // metrics can track thermite_device_read_ok cleanly.
  thermiteDevice.recorder(device.id);
}

function routingProvider() {
  const producerItem = `${device.id}_producer`;
  function currentSample() {
    const nowMs = Date.now();
    if (!isFresh(nowMs)) throw Error('native_yoke_status_unavailable');
    return thermiteDevice.sample(peer.pairingProducer || device.unpair);
  }
  return {
    oneShot: () => false,
    has: (resource, value) => resource === producerItem && validTarget(value),
    execute: (resource, value) => {
      if (resource !== producerItem) return { outcome: 'unsent', code: 'invalid' };
      const done = sendIntent(value);
      if (done.outcome === 'dropped') return { outcome: 'unsent', code: done.code };
      if (done.outcome !== 'applied') return done;
      return thermiteDevice.applied(() => currentSample());
    },
    probe: (resource) => {
      if (resource !== producerItem) throw Error('unknown_yoke_resource');
      if (!SEND) throw Error('native_yoke_read_only');
      const pskBytes = getPsk();
      try {
        drain(pskBytes, Date.now());
        if (!isFresh(Date.now())) waitForAnnounce(pskBytes, PROBE_MS);
      } catch (e) {
        closeSocket();
        throw e;
      }
      const sample = currentSample();
      health.answered(device.id, 'announcing over YWP/1 again');
      postFreshReadings(Date.now());
      return sample;
    },
  };
}

// Set only by the routing lifecycle renderer on controlled consumers.
const ROUTING_EXECUTOR = null;
if (ROUTING_EXECUTOR && device.control) {
  routingLifecycleActor = require('thermite-routing-io').actor(
    ROUTING_EXECUTOR,
    routingProvider(),
    { readonly: !SEND, record: thermiteDevice.recorder(device.id) },
  );
}
