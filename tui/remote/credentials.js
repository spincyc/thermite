/* Read and write owner-only per-origin personal tokens; never accept a token in argv or URLs. */
"use strict";
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");

function pathFor(address, environ) {
  if (!address) return null;
  let canonical;
  try {
    const parsed = new URL(address);
    if (parsed.protocol !== "https:") return null;
    canonical = parsed.origin;
  } catch (_) {
    return null;
  }
  const env = environ || process.env;
  const base = env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config");
  const digest = crypto.createHash("sha256").update(canonical).digest("hex");
  return path.join(base, "thermite", "sites", digest + ".json");
}

function read(file, address) {
  if (!file) return null;
  let descriptor;
  try {
    descriptor = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    const stat = fs.fstatSync(descriptor);
    if (!stat.isFile() || stat.size > 4096 || (stat.mode & 0o7777) !== 0o600
        || typeof process.getuid !== "function" || stat.uid !== process.getuid()) throw new Error();
    const data = JSON.parse(fs.readFileSync(descriptor, "utf8"));
    if (!data || data.version !== 1 || Object.keys(data).some((key) => !["version", "origin", "token", "id", "expires_at"].includes(key))
        || new URL(data.origin).protocol !== "https:" || new URL(address).origin !== data.origin || new URL(data.origin).origin !== data.origin
        || typeof data.token !== "string" || !/^thm_[A-Za-z0-9_-]{20,128}$/.test(data.token)
        || !Number.isFinite(Date.parse(data.expires_at)) || Date.parse(data.expires_at) <= Date.now()) throw new Error();
    return data;
  } catch (_) { throw new Error("Terminal credential unavailable. Run thermite access login for this address."); }
  finally { if (descriptor !== undefined) fs.closeSync(descriptor); }
}

function write(file, record) {
  if (!file || !record || record.version !== 1) return false;
  const dir = path.dirname(file);
  const parent = path.dirname(dir);
  fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  try { fs.chmodSync(parent, 0o700); fs.chmodSync(dir, 0o700); } catch (_) { /* ignore */ }
  const tmp = file + ".tmp." + process.pid + "." + crypto.randomBytes(6).toString("hex");
  const body = JSON.stringify({
    version: 1,
    origin: String(record.origin),
    token: String(record.token),  // lint: allow — saved to owner-only 0600 credential file
    id: String(record.id || ""),
    expires_at: String(record.expires_at || "")
  }) + "\n";
  let fd;
  try {
    fd = fs.openSync(tmp, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_NOFOLLOW, 0o600);
    fs.writeFileSync(fd, body, "utf8");
    fs.fchmodSync(fd, 0o600);
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    fs.renameSync(tmp, file);
    return true;
  } catch (_) {
    if (fd !== undefined) { try { fs.closeSync(fd); } catch (_e) { /* ignore */ } }
    try { fs.unlinkSync(tmp); } catch (_e) { /* ignore */ }
    return false;
  }
}

function remove(file) {
  if (!file) return;
  try { fs.unlinkSync(file); } catch (_) { /* ignore */ }
}

module.exports = { pathFor, read, write, remove };
