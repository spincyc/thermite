/* Same-origin identity client shared by the browser and terminal. No credential storage. */
(function (global) {
  "use strict";
  const MESSAGES = {
    login_required: "Sign in to thermite.", session_expired: "Your session has ended. Sign in again.",
    invalid_token: "Your terminal sign-in has ended. Run thermite access login again.",
    invalid_login: "The username or password was not accepted.", login_throttled: "Too many sign-in attempts. Try again later.",
    forbidden: "Your account does not allow this action.", room_locked: "This room is locked.",
    policy_locked: "This room is locked.", policy_unavailable: "Room lock status is unavailable. Try again in a moment.",
    device_locked: "A locked room is using this device or route, so it cannot change now.",
    room_state_unavailable: "Wait until the room reports a current source or Off before locking it.",
    room_state_changed: "The room changed before it could be locked. Check what it shows and try again.",
    runtime_unavailable: "Could not reach the room right now. Try again in a moment.",
    // Refused before anything ran: another command held the room or its devices for 8 s (oh_access.service).
    runtime_busy: "Another command was still running there, so this one was not sent. Try again.",
    // The gateway's front door, which answers in plain text: one address's 41st request at once, and a request whose body was overdue.
    too_many_requests: "thermite is answering too many requests from this address, so this one was not taken. Try again in a moment.",
    request_overdue: "The request did not reach thermite whole in time, so it was not taken. Try again.",
    revision_conflict: "The room policy changed. Review its current state and try again.", last_admin: "Keep at least one active administrator.",
    invalid_password: "Choose a stronger password.", invalid_policy: "Check the schedule times, days and sources.",
    invalid_user: "Check the username and password.",
    csrf_failed: "The sign-in form expired. Reload and try again.", access_unavailable: "Access service unavailable.",
    auth_disabled: "Create the first administrator in Security to use accounts, pairing, locks and schedules.",
    security_unavailable: "Access settings are unavailable. Try again when the access service is ready.",
    authorization_changed: "Your account permissions changed. Sign in again.",
    invalid_security: "Check the access settings and try again.",
    setup_required: "Generate a setup code on the thermite host before creating the first administrator.",
    invalid_setup_code: "The setup code was not accepted or has expired. Generate a new code on the thermite host.",
    already_initialized: "An administrator already exists for this site. Sign in as an administrator instead.",
    credential_expired: "Your terminal credential has expired. Run thermite access login again.",
    too_many_streams: "Too many live sessions are open right now. Close another tab or terminal and try again.",
    invalid_lock: "The lock request was not accepted. Reload and try again.",
    invalid_active: "Check whether the account is active and try again.",
    invalid_admin: "Check the account's administrator setting and try again.",
    history_unavailable: "Room history is unavailable right now.",
    media_unavailable: "Camera media is unavailable right now.",
    runtime_not_configured: "The runtime is not configured on this thermite host.",
    unknown_room: "thermite does not know that room.",
    body_too_large: "That request was too large for thermite to accept.",
    access_not_configured: "Access is not configured at this address.", invalid_response: "The access service could not answer.",
    client_timeout: "thermite did not answer in time. Try again in a moment.",
    command_unconfirmed: "thermite did not answer in time. The command may still take effect; check before trying again.",
    origin_mismatch: "The terminal credential belongs to a different address.", secure_connection_required: "Use your site’s HTTPS address to sign in.", connection_failed: "Could not reach thermite.",
    music_not_configured: "This thermite host has no music.", unknown_speaker: "thermite does not know that speaker.",
    invalid_ref: "That cannot be played or opened.", invalid_query: "thermite did not accept that search or page.",
    invalid_command: "thermite did not accept that command.", music_failed: "Music Assistant could not do that. Try again in a moment.",
    music_unavailable: "Music Assistant is not answering yet. It may be starting.",
    music_unclaimed: "Music Assistant belongs to someone else: reset it so thermite can claim it.",
    tidal_not_started: "No TIDAL sign-in is under way.",
    climate_forbidden: "Sign in with an account that can control climate.",
    climate_unavailable: "Climate control is unavailable right now. Try again in a moment.",
    climate_not_configured: "This thermite host has no climate devices.",
    climate_limit_clamped: "That temperature is outside this zone’s safety limits.",
    invalid_preset: "Check the preset name, scope and zone targets.",
    invalid_schedule: "Check the schedule days, times and presets.",
    invalid_event: "Check the event dates, preset and pre-heat hours.",
    zone_locked: "This zone is locked and cannot be changed right now.",
    unknown_zone: "thermite does not know that climate zone.",
    unknown_building: "thermite does not know that building.",
    unknown_preset: "thermite does not know that climate preset.",
    unknown_event: "thermite does not know that climate event.",
    tekmar_auth_failed: "Tekmar Cloud rejected that email or password. Check your credentials and try again.",
    tekmar_auth_required: "Sign in to Tekmar Cloud before syncing buildings.",
    tekmar_sync_conflict: "Could not match a building automatically. Check zone bus addresses or sync from CLI.",
    appliance_forbidden: "Sign in with an account that can control appliances.",
    appliance_unavailable: "Appliance control is unavailable right now. Try again in a moment.",
    appliance_not_configured: "This thermite host has no configured appliances.",
    appliance_limit_clamped: "That setting is outside this compartment’s allowed range.",
    unknown_appliance: "thermite does not know that appliance.",
    liebherr_auth_failed: "Liebherr SmartDevice HomeAPI rejected that API key. Check the key and try again.",
    liebherr_auth_required: "Enter a Liebherr SmartDevice HomeAPI key before syncing appliances.",
    liebherr_sync_conflict: "Could not match a Liebherr appliance automatically. Pick the cloud device or sync from CLI.",
    power_forbidden: "Sign in with an account that can control smart plugs.",
    power_unavailable: "Smart plug control is unavailable right now. Try again in a moment.",
    power_not_configured: "This thermite host has no configured smart plugs.",
    unknown_power_device: "thermite does not know that smart plug.",
    tuya_auth_failed: "The smart plug rejected the Tuya local key. Check the 16-character local key and protocol version.",
    tuya_commission_failed: "Smart plug commissioning failed. Check IP, Device ID, and 16-character local key."
  };
  // The gateway sends a stream frame at least this often: a heartbeat,
  // {"type":"heartbeat"}, while it has nothing else (oh_identity.streams.HEARTBEAT).
  const STREAM_HEARTBEAT_MS = 5000;
  const HEARTBEAT_FRAME = '{"type":"heartbeat"}';
  // How a stream's snapshot begins (oh_identity.hub): the one frame that
  // names the build of the pages the gateway serves.
  const SNAPSHOT_FRAME = '{"type":"snapshot"';
  // What a page whose files were replaced on the gateway does about it.
  // An installed phone app has no reload button, so the page reloads itself:
  // once for each build, remembered in the tab's storage, so that a reload
  // which brings the same page again (a cache in between) cannot become a
  // loop. "reload" the first time a build is heard; "say" when the reload
  // did not help or cannot be remembered; nothing after it has been said.
  const BUILD_KEY = "thermite.build", SAID = " said";
  const REPLACED = "thermite was updated, but this page could not load the new version by itself. Close thermite and open it again.";
  function replaced(build, storage) {
    let last = null, kept = false;
    try { last = storage.getItem(BUILD_KEY); } catch (_) { /* no storage */ }
    if (last === build + SAID) return null;
    const next = last === build ? build + SAID : build;
    try { storage.setItem(BUILD_KEY, next); kept = storage.getItem(BUILD_KEY) === next; } catch (_) { /* no storage */ }
    return kept && next === build ? "reload" : "say";
  }
  // How long a command (a room command, a lock switch) may go unanswered
  // before it is aborted and reported as unconfirmed. The gateway answers one
  // in well under a second, and its own call to openHAB gives up after 5 s
  // at each step (oh_identity.transport); 15 s is long past a healthy answer
  // and about as long as a choice waits to be read back (backend.js
  // confirmMs). All off, up to two waves of rooms on the gateway's four
  // command workers (oh_identity.batches), has twice as long.
  const COMMAND_DEADLINE_MS = 15000;
  // The gateway's front door refuses with a status and no code (oh_access.service Admission).
  const REFUSALS = { 408: "request_overdue", 429: "too_many_requests" };
  function problem(code, status) {
    const known = typeof code === "string" && Object.prototype.hasOwnProperty.call(MESSAGES, code);
    const error = new Error(known ? MESSAGES[code] : "The action could not be completed.");
    error.code = typeof code === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(code) ? code : "access_unavailable";
    error.status = status || 0;
    return error;
  }
  function returnTo(raw, origin) {
    const navigation = global.ThermiteNavigation || (typeof require === "function" ? require("./navigation") : null);
    const fallback = "/";
    let target; try { target = new URL(raw || fallback, origin + "/static/remote/"); } catch (_) { return fallback; }
    const path = navigation?.canonical(target.pathname);
    if (target.origin !== origin || target.username || target.password
        || !path || path === "/account/") return fallback;
    const safe = new URLSearchParams();
    for (const key of ["room", "source"]) { const value = target.searchParams.get(key); if (value && /^[a-z][a-z0-9_]{0,99}$/.test(value)) safe.set(key, value); }
    const theme = target.searchParams.get("theme"); if (["dark", "light"].includes(theme)) safe.set("theme", theme);
    return path + (safe.size ? "?" + safe.toString() : "");
  }
  // Everyone reads the site and controls unlocked rooms; climate and appliances are read-only
  // for LAN Guests; accounts add camera media and climate/appliance control; admins manage the site.
  const PERMISSIONS = [
    "site.read", "room.control", "climate.read", "appliance.read", "power.read",
    "camera.view", "climate.control", "appliance.control", "power.control",
    "settings.manage", "users.manage", "pairing.manage", "climate.manage", "appliance.manage", "power.manage"
  ];
  // An https: origin and nothing more, or null.
  function secureOrigin(value) {
    let url; try { url = new URL(value); } catch (_) { return null; }
    return url.protocol === "https:" && !url.username && !url.password && url.pathname === "/" && !url.search && !url.hash ? url.origin : null;
  }
  function principal(value) {
    if (!value || !Number.isInteger(value.id) || typeof value.username !== "string" || value.username.length > 150
        || /[\x00-\x1f\x7f-\x9f]/.test(value.username) || !Array.isArray(value.permissions)) throw problem("invalid_response");
    return { id: value.id, username: value.username, admin: value.admin === true,
      can_edit: value.can_edit === true, is_guest: value.is_guest === true, site: typeof value.site === "string" ? value.site : null,
      permissions: value.permissions.filter((permission) => PERMISSIONS.includes(permission)) };
  }
  // This client's label for the gateway's command trail (X-Thermite-Client):
  // web/<tab id>, kept for the tab's session, the terminal's tui/<host>, or a
  // handheld's handheld/<name>. The gateway logs it as a claim, never as authority.
  const CLIENT = /^(web|tui|handheld)\/[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/;
  const LOCKS_FRAME = '{"type":"locks"';
  function clientLabel(value) {
    if (typeof value === "string" && CLIENT.test(value)) return value;
    let id = null;
    try { id = global.sessionStorage.getItem("thermite.tab"); } catch (_) { /* no storage: one ID per page */ }
    if (typeof id !== "string" || !/^[0-9a-f]{8}$/.test(id)) {
      const bytes = new Uint8Array(4);
      if (global.crypto?.getRandomValues) global.crypto.getRandomValues(bytes);
      else bytes.forEach((_, index) => { bytes[index] = Math.floor(Math.random() * 256); });
      id = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
      try { global.sessionStorage.setItem("thermite.tab", id); } catch (_) { /* no storage */ }
    }
    return "web/" + id;
  }
  function create(options) {
    const config = options || {}, rawFetch = config.fetch || global.fetch.bind(global);
    const label = clientLabel(config.client);
    const base = (config.base || "").replace(/\/$/, ""), origin = new URL(base || global.location.href).origin;
    const legacy = config.native === true, mock = config.mock === true;
    // The plain-HTTP Guest listener: a Guest only, signing in on the HTTPS site.
    const guestOnly = !legacy && !mock && config.guest === true, secure = guestOnly ? secureOrigin(config.secure) : null;
    let token = guestOnly ? null : config.token || null;  // lint: allow — credential supplied by the caller
    const listeners = [], policies = Object.create(null), policyReads = Object.create(null), policyWrites = new Set(), policyFailures = new Set();
    const policyAt = Object.create(null), POLICY_EVERY = config.policyInterval || 5000, POLICY_GRACE = config.policyGrace || 15000;
    // What a room's lock display depends on; evaluated_at changes on every read.
    const policySignature = (value) => JSON.stringify([value.revision, value.manual_lock, value.can_lock, value.can_edit,
      { ...value.effective, evaluated_at: null }, value.enforcement]);
    let security = null, discovering = null, csrfCookie = null, probing = null;
    let user = null, csrf = null, loading = null, ended = false, policyRoom = null, authRevision = 0;
    let active = typeof document === "undefined" || document.visibilityState !== "hidden";
    // When the page was last shown: a wait that began before it spanned a
    // hidden (perhaps suspended) page, and is not counted.
    let visibleSince = active ? -Infinity : Infinity;
    // The build of the pages this client runs in (a page's
    // data-thermite-build; a terminal has none) beside the gateway's, which
    // every snapshot names. A page that was replaced on the gateway hears so
    // on its next stream, without a request of its own; config.onReplaced is
    // told once for each build the gateway names that is not the page's.
    const built = typeof config.build === "string" && config.build ? config.build : null; let heardBuild = null;
    function compareBuild(data) {
      if (!built || typeof data !== "string" || !data.startsWith(SNAPSHOT_FRAME)) return;
      let build; try { build = JSON.parse(data).build; } catch (_) { return; }
      if (typeof build !== "string" || build === built || build === heardBuild) return;
      heardBuild = build;
      if (config.onReplaced) config.onReplaced(build);
    }
    // The open event streams, each with its liveness watchdog (eventSource).
    const streams = new Set(), streamLiveness = config.streamLiveness || 3 * STREAM_HEARTBEAT_MS;
    // The watchdog times silence by the monotonic clock (performance.now,
    // in browsers and node alike), so a wall clock stepped back cannot hide a
    // dead stream; and by the wall clock as well, taking the longer, since a
    // phone's monotonic clock can stand still while the phone sleeps. A wall
    // clock stepped forward costs at most one needless reconnection.
    const monotonic = typeof global.performance?.now === "function" ? () => global.performance.now() : () => now();
    const stamp = () => ({ wall: now(), mono: monotonic() });
    const silence = (since) => Math.max(monotonic() - since.mono, now() - since.wall);
    // When the page was last shown, by the monotonic clock: a stream's
    // silence that began before it is not counted (record, visibleSince).
    let shownAt = active ? -Infinity : Infinity;
    const commandDeadline = config.commandDeadline || COMMAND_DEADLINE_MS;
    // Every room's lock in one read, for the room lists. The watched rooms'
    // detailed policies (policies) still decide whether their controls are held back.
    let lockRooms = null, locksAt = 0, locksWatched = false, lockReads = 0;
    const watchedRooms = new Map();
    function watchedRoomIds() {
      const ids = new Set(watchedRooms.keys());
      if (policyRoom) ids.add(policyRoom);
      return Array.from(ids);
    }
    function refreshWatchedPolicies() {
      const rooms = watchedRoomIds();
      if (!rooms.length) return Promise.resolve(null);
      if (rooms.length === 1) return client.loadPolicy(rooms[0]);
      return Promise.all(rooms.map((room) => client.loadPolicy(room).catch(() => null)));
    }
    const policyPoll = poller(refreshWatchedPolicies, () => watchedRoomIds().length > 0);
    const lockPoll = poller(() => client.loadLocks(), () => locksWatched);
    function handleLocksFrame(data) {
      if (legacy || mock || typeof data !== "string" || !data.startsWith(LOCKS_FRAME)) return;
      let frame; try { frame = JSON.parse(data); } catch (_) { return; }
      if (!frame || frame.type !== "locks") return;
      if (frame.rooms && typeof frame.rooms === "object" && !Array.isArray(frame.rooms)) {
        const next = Object.create(null);
        let valid = true;
        for (const [room, lock] of Object.entries(frame.rooms)) {
          if (!/^[a-z][a-z0-9_]{0,99}$/.test(room) || typeof lock?.locked !== "boolean") { valid = false; break; }
          next[room] = { locked: lock.locked, manual: lock.manual === true, until: typeof lock.until === "string" ? lock.until : null,
            reason: typeof lock.reason === "string" ? lock.reason : "" };
        }
        if (valid) {
          const changed = JSON.stringify(next) !== JSON.stringify(lockRooms);
          lockRooms = next; locksAt = Date.now();
          if (changed) notify("locks");
        }
      } else if (locksWatched && client.accountsExist() && active && !ended) {
        client.loadLocks().catch(() => null);
      }
      if (client.accountsExist() && active && !ended && watchedRoomIds().length > 0) {
        refreshWatchedPolicies().catch(() => null);
      }
    }
    // Reads now and again POLICY_EVERY after each answer, while the client is
    // active and wanted() holds; start() replaces any earlier loop.
    function poller(read, wanted) {
      let timer = null, generation = 0;
      const stop = () => { clearTimeout(timer); generation++; };
      return {
        stop,
        start() {
          stop(); const own = generation;
          const live = () => own === generation && active && !ended && wanted();
          if (legacy || mock || !client.accountsExist() || !live()) return Promise.resolve(null);
          const refresh = () => live() ? read().catch(() => null).finally(() => {
            if (live()) { timer = setTimeout(refresh, POLICY_EVERY); if (timer.unref) timer.unref(); }
          }) : undefined;
          return refresh();
        }
      };
    }
    // Client telemetry: what this client gave up on (timeouts, failed,
    // refused or silent event streams), which the gateway never sees. Counted
    // here (1000 a kind, the latest 16 waits in seconds) while the page is
    // shown; a wait that spanned a hidden page measured the page, not the
    // gateway, and is not counted. Posted to /api/v1/telemetry after the next
    // answered request, at most every 15 s and one at a time, or as the page
    // hides, as a keepalive request that may outlive the page. What is posted
    // is held until its answer: 2xx clears it, other 4xx drop it, and
    // 408/429/5xx, network failures and (but for the report as the page
    // hides) no answer within 10 s return it for later. A telemetry POST's
    // own failure is never recorded.
    const TELEMETRY = "/api/v1/telemetry", KINDS = ["policy_timeout", "locks_timeout", "command_timeout", "stream_error", "stream_refused", "snapshot_timeout"];
    // The gateway counts reports by kind (oh_identity.telemetry): web or tui, never a
    // client's own label (tui/<host> or handheld/<name>, which name it in the command trail).
    const rawClientKind = config.client ? String(config.client).split("/")[0] : typeof document === "undefined" ? "tui" : "web";
    const telemetryClient = rawClientKind === "web" || rawClientKind === "tui" ? rawClientKind : typeof document === "undefined" ? "tui" : "web",
      now = config.now || Date.now;
    let telemetry = Object.create(null), hopProtocol = "unknown", reporting = false, reportAfter = 0, throttledUntil = 0;
    const normalHop = (value) => { const hop = String(value || "").toLowerCase();
      return ["h2", "h2c"].includes(hop) ? "h2" : /^http\/1\.[01]$/.test(hop) ? "http/1.1" : /^h3(-|$)/.test(hop) ? "h3" : "unknown"; };
    // The request's own PerformanceResourceTiming, else the latest same-origin one.
    function nextHop(url) {
      const latest = (entries) => entries.filter((entry) => entry.nextHopProtocol).pop()?.nextHopProtocol;
      try {
        const timing = global.performance;
        return normalHop(url && latest(timing.getEntriesByName(new URL(url, origin + "/").href))
          || latest(timing.getEntriesByType("resource").filter((entry) => String(entry.name).startsWith(origin + "/"))));
      } catch (_) { return "unknown"; }
    }
    // seconds: from starting the request (queueing included) until giving up; omitted when meaningless.
    function record(kind, seconds, url, protocol) {
      if (legacy || mock || !KINDS.includes(kind) || !active) return;
      // A millisecond's grace for the arithmetic: a wait from the moment the page was shown counts.
      if (Number.isFinite(seconds) && now() - seconds * 1000 < visibleSince - 1) return;
      const entry = telemetry[kind] || (telemetry[kind] = { count: 0, waits: [] });
      entry.count = Math.min(1000, entry.count + 1);
      if (Number.isFinite(seconds)) entry.waits = entry.waits.concat(Math.round(Math.min(600, Math.max(0, seconds)) * 1000) / 1000).slice(-16);
      hopProtocol = protocol ? normalHop(protocol) : nextHop(url);
    }
    // Counts kind once if promise is still unsettled after ms; never cancels it.
    function overdue(kind, path, promise, ms) {
      const started = now(), timer = setTimeout(() => record(kind, (now() - started) / 1000, path), ms);
      if (timer.unref) timer.unref();
      return promise.finally(() => clearTimeout(timer));
    }
    function restore(events) {
      for (const [kind, sent] of Object.entries(events)) {
        const entry = telemetry[kind] || { count: 0, waits: [] };
        telemetry[kind] = { count: Math.min(1000, sent.count + entry.count), waits: sent.waits.concat(entry.waits).slice(-16) };
      }
    }
    async function flushTelemetry(leaving) {
      if (legacy || mock || !Object.keys(telemetry).length || now() < throttledUntil || !leaving && (reporting || now() < reportAfter)) return false;
      const events = telemetry, report = { client: telemetryClient, protocol: hopProtocol, events };
      telemetry = Object.create(null);
      // ASCII only, and about 1.1 KB at most (six kinds of 1000 with 16 waits
      // of 600 s), inside the gateway's 2048 bytes; the tests hold it there.
      const body = JSON.stringify(report);
      // Not sendBeacon: it reports only that a beacon was queued, and a
      // queued beacon may never be delivered. A keepalive request can outlive
      // the page too, and its answer says whether the counts arrived.
      if (!leaving) { reporting = true; reportAfter = now() + 15000; }
      // An ordinary report gives up after 10 s and keeps its counts. The one
      // sent as the page hides has no deadline: a phone may be suspended past
      // it, and an abort on resume could come before the answer the gateway
      // already sent, so the counts it took would go again. It ends with its
      // answer or a network failure (a quitting terminal waits a second).
      const controller = !leaving && typeof AbortController === "function" ? new AbortController() : null;
      const timer = leaving ? null : setTimeout(() => controller?.abort(), 10000);
      if (timer?.unref) timer.unref();
      try {
        const response = await raw(TELEMETRY, { method: "POST", keepalive: leaving === true, headers: { "Content-Type": "application/json" }, body,
          ...(controller ? { signal: controller.signal } : {}) }).catch(() => null);
        if (response && response.status < 400) return true;
        if (response && response.status < 500 && ![408, 429].includes(response.status)) return false;
        restore(events);
        if (response?.status === 429) {
          const wait = Number(response.headers?.get?.("Retry-After"));
          throttledUntil = now() + (Number.isFinite(wait) ? Math.min(3600, Math.max(15, wait)) : 60) * 1000;
        }
        return false;
      } finally { clearTimeout(timer); if (!leaving) reporting = false; }
    }
    // The demo account and its answers are access-mock.js's, a file no phone
    // loads: a page loads it when asked for the sample (navigation.js), the
    // terminal with --mock. One for each client, made when first needed.
    let demo = null;
    function fake() {
      if (demo) return demo;
      const make = global.ThermiteMocks && global.ThermiteMocks.access;
      if (!make) throw new Error("The demo account is not loaded. Open the page with ?backend=mock, which loads access-mock.js.");
      demo = make({ problem, PERMISSIONS });
      return demo;
    }
    const notify = (type, extra) => listeners.slice().forEach((fn) => fn({ type, user, security, ...extra }));
    function lost(code) {
      const guest = Boolean(user && user.is_guest);
      user = null; csrf = null; ended = true; authRevision++; policyPoll.stop(); lockPoll.stop();
      Object.keys(policies).forEach((id) => delete policies[id]); policyFailures.clear(); lockRooms = null;
      notify("unauthorized", { guest });
      if (config.onUnauthorized) config.onUnauthorized(code);
    }
    async function raw(path, init, publicRequest, clientOverride) {
      const target = new URL(path, origin + "/");
      if (target.origin !== origin || target.username || target.password) throw problem("origin_mismatch");
      const request = { ...(init || {}), credentials: token && !publicRequest ? "omit" : "same-origin", redirect: "error", cache: "no-store" };
      const headers = new Headers(request.headers || {});
      headers.set("X-Thermite-Client", clientOverride || label);
      if (token && !publicRequest) headers.set("Authorization", "Bearer " + token);
      const bearerRequest = token && !publicRequest;
      const unsafeMethod = !["GET", "HEAD"].includes((request.method || "GET").toUpperCase());
      if (!bearerRequest && !guestOnly && unsafeMethod && csrf) headers.set("X-CSRFToken", csrf);
      // Node fetch has no cookie jar. Retain only the gateway's CSRF cookie,
      // in memory, for anonymous same-origin controls; never browser sessions.
      // On the plain-HTTP Guest listener, browsers send Origin in place of a
      // CSRF cookie; Node sets the same same-origin Origin header.
      if (!global.location) {
        headers.delete("Cookie");
        if (!bearerRequest && !guestOnly && csrfCookie) headers.set("Cookie", csrfCookie);
        if (!bearerRequest && unsafeMethod) {
          if (guestOnly) headers.set("Origin", origin);
          else headers.set("Referer", origin + "/");
        }
      }
      request.headers = headers;
      let response;
      try { response = await rawFetch(target.href, request); } catch (_) { throw problem("connection_failed"); }
      if (response.ok && target.pathname !== TELEMETRY) flushTelemetry().catch(() => {});
      if (!global.location && ["/api/v1/security", "/api/v1/session"].includes(target.pathname)) {
        const cookies = response.headers?.getSetCookie?.() || [];
        for (const cookie of cookies.slice(0, 8)) {
          if (typeof cookie !== "string" || cookie.length > 1024) continue;
          const match = /^(thermite_[a-f0-9]{16}_csrf=[A-Za-z0-9]{32}(?:[A-Za-z0-9]{32})?)(?:;|$)/.exec(cookie);
          if (match) csrfCookie = match[1];
        }
      }
      return response;
    }
    function stale(revision) {
      if (revision === authRevision) return;
      const error = problem("session_expired", 401); error.stale = true; throw error;
    }
    // A Guest asking for an account-only resource has lost nothing; any other
    // 401 means the credential changed, or accounts exist where none did.
    const guestRefusal = (value) => Boolean(user && user.is_guest && value && value.error === "login_required");
    async function data(path, init, check, publicRequest, clientOverride, csrfRetried) {
      const revision = authRevision;
      const response = await raw(path, init, publicRequest, clientOverride);
      if (check) stale(revision);
      let value = null;
      try { value = await response.json(); } catch (_) { /* reported below */ }
      if (check) stale(revision);
      if (check && response.status === 401 && !guestRefusal(value)) lost("session_expired");
      if (value === null) throw problem(response.status === 401 ? "session_expired" : REFUSALS[response.status] || "invalid_response", response.status);
      // A rotated or expired CSRF token on a cookie-authenticated write can be
      // refreshed once from /api/v1/session without making the user reload.
      const method = ((init && init.method) || "GET").toUpperCase();
      if (!response.ok && response.status === 403 && value.error === "csrf_failed"
          && !csrfRetried && !publicRequest && !token && !guestOnly && !["GET", "HEAD", "OPTIONS"].includes(method)) {
        const refreshed = await firstRead("/api/v1/session").catch(() => null);
        if (check) stale(revision);
        if (refreshed && refreshed.csrf) {
          csrf = refreshed.csrf;
          return data(path, init, check, publicRequest, clientOverride, true);
        }
      }
      if (!response.ok) throw problem(response.status === 404 && ["/api/v1/session", "/api/v1/security"].includes(path) ? "access_not_configured" : value.error, response.status);
      return value;
    }
    // The reads every request and stream waits on first: the security
    // status, the session and who is signed in. Each gives up after
    // readTimeout as client_timeout, so a first load that hangs fails, and
    // the next request, or the stream its listener reopens, reads afresh
    // rather than waiting on it for good.
    function firstRead(path, check, publicRequest) {
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      let timer;
      return Promise.race([
        data(path, controller ? { signal: controller.signal } : null, check, publicRequest),
        new Promise((_, reject) => { timer = setTimeout(() => { controller?.abort(); reject(problem("client_timeout")); }, config.readTimeout || 8000); })
      ]).finally(() => clearTimeout(timer));
    }
    // The gateway has no authentication mode: an account exists or none does
    // yet (bootstrap_required), and what Guests see is two settings of their
    // own. enabled, which accountsExist() answers, is "an account exists":
    // only then is there anyone to sign in, hold a lock or administer.
    function securityStatus(value) {
      if (!value || typeof value.bootstrap_required !== "boolean" || typeof value.setup_available !== "boolean"
          || typeof value.guest_text !== "boolean" || typeof value.guest_cameras !== "boolean") throw problem("invalid_response");
      return { enabled: !value.bootstrap_required, bootstrap_required: value.bootstrap_required,
        setup_available: value.setup_available, guest_text: value.guest_text, guest_cameras: value.guest_cameras };
    }
    async function loadSecurity() {
      if (legacy) return null;
      if (mock) return security || (security = fake().security);
      if (!discovering) discovering = (async () => {
        const revision = authRevision, answer = await firstRead("/api/v1/security", false, true); stale(revision);
        security = securityStatus(answer);
        if (!security.enabled) ended = false;
        csrf = answer.csrf || null; notify("security"); return security;
      })().finally(() => { discovering = null; });
      return discovering;
    }
    async function ready() {
      if (legacy) return null;
      if (mock) { await loadSecurity(); user = fake().user; return user; }
      if (ended) throw problem("login_required", 401);
      if (user) return user;
      if (!loading) loading = (async () => {
        const mode = security || await loadSecurity(), revision = authRevision;
        if (mode.enabled && !token && !guestOnly && config.getToken) token = config.getToken();
        let me;
        if (mode.enabled && !token && !guestOnly) {
          const [sessionAnswer, meAnswer] = await Promise.all([firstRead("/api/v1/session"), firstRead("/api/v1/me", true)]);
          stale(revision);
          csrf = sessionAnswer.csrf;
          me = meAnswer;
        } else {
          me = await firstRead("/api/v1/me", true);
          stale(revision);
        }
        const answer = principal(me);
        user = answer; notify("change");
        if (client.accountsExist() && watchedRooms.size > 0) policyPoll.start();
        return user;
      })().catch((error) => { if (error.status === 401 && !ended && !error.stale) lost(error.code); throw error; })
        .finally(() => { loading = null; });
      return loading;
    }
    function makeFetchAuth(clientOverride) {
      return async function fetchAuth(url, init) {
        if (legacy || mock) return rawFetch(url, init);
        await ready();
        const target = new URL(url, config.base ? origin + "/" : global.document?.baseURI || origin + "/"), method = (init && init.method || "GET").toUpperCase();
        if (!client.has("pairing.manage") && (target.pathname === "/rest/items" && target.searchParams.get("metadata") === "pairing"
            || method === "POST" && target.pathname.startsWith("/rest/items/"))) throw problem("forbidden", 403);
        const revision = authRevision;
        const response = await raw(target.href, init, false, clientOverride);
        stale(revision);
        if (response.status === 401) {
          const body = user && user.is_guest && typeof response.clone === "function" ? await response.clone().json().catch(() => null) : null;
          stale(revision);
          if (guestRefusal(body)) throw problem("login_required", 401);
          lost("session_expired"); throw problem("session_expired", 401);
        }
        return response;
      };
    }
    const fetchAuth = makeFetchAuth();
    function makeJson(clientOverride) {
      return async function json(path, method, value, options) {
        await ready();
        if (legacy) throw problem("access_not_configured", 404);
        if (!client.accountsExist() && (/^\/api\/v1\/(users|tokens)(\/|$)/.test(path) || /\/(policy|lock)$/.test(path))) throw problem("auth_disabled", 403);
        if (mock) return fake().request(path, method || "GET", value);
        const init = { ...(options || {}), method: method || "GET", headers: { Accept: "application/json" } };
        if (value !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(value); }
        return data(path, init, true, false, clientOverride);
      };
    }
    const json = makeJson();
    // A JSON request that gives up after ms: its fetch is aborted, it rejects
    // with code and status 0 (no server answer), and kind, when given, is
    // counted. Nothing waits on it longer than ms, however the gateway fares.
    async function bounded(path, method, value, ms, code, kind, clientOverride) {
      await ready();
      const controller = typeof AbortController === "function" ? new AbortController() : null, started = now();
      let timer;
      const sendJson = clientOverride ? makeJson(clientOverride) : json;
      return Promise.race([
        sendJson(path, method, value, controller ? { signal: controller.signal } : {}),
        new Promise((_, reject) => { timer = setTimeout(() => {
          controller?.abort(); if (kind) record(kind, (now() - started) / 1000, path); reject(problem(code));
        }, ms); })
      ]).finally(() => clearTimeout(timer));
    }
    // A lock read that gives up after policyTimeout, so one hung request cannot
    // stall its poll. Giving up is client_timeout, counted as kind; the caller
    // shows the lock as unavailable.
    const timedGet = (path, kind) => bounded(path, "GET", undefined, config.policyTimeout || 8000, "client_timeout", kind);
    // A command aborted after commandDeadline rejects as command_unconfirmed:
    // the gateway may still have sent it, so the caller says so, never that it failed.
    const commandRequest = (path, method, value, ms, clientOverride) => bounded(path, method, value, ms || commandDeadline, "command_unconfirmed", undefined, clientOverride);
    function makeSavePolicy(clientOverride) {
      const sendJson = clientOverride ? makeJson(clientOverride) : json;
      return async function savePolicy(room, revision, value) {
        const saved = await sendJson("/api/v1/rooms/" + encodeURIComponent(room) + "/policy", "PUT", { revision, config: value });
        policies[room] = { ...policies[room], ...saved }; notify("policy");
        await client.loadPolicy(room); return saved;
      };
    }
    function makeSetRoomLock(clientOverride) {
      return async function setRoomLock(room, revision, locked, desired) {
        await ready();
        const authority = authRevision;
        if (!client.accountsExist()) throw problem("auth_disabled", 403);
        if (!client.canEdit() || policies[room]?.can_lock !== true) throw problem("forbidden", 403);
        if (policyWrites.has(room)) return null;
        policyWrites.add(room); policyReads[room] = (policyReads[room] || 0) + 1;
        try {
          const saved = await commandRequest("/api/v1/rooms/" + encodeURIComponent(room) + "/lock", "PUT",
            desired === undefined ? { revision, locked } : { revision, locked, desired }, undefined, clientOverride);
          stale(authority);
          if (saved.room !== room || !Number.isInteger(saved.revision) || typeof saved.effective?.allowed !== "boolean"
              || typeof saved.effective?.locked !== "boolean") throw problem("invalid_response");
          policies[room] = saved; policyAt[room] = Date.now(); policyFailures.delete(room); notify("policy"); return saved;
        } catch (error) {
          // A rejected/uncertain write never changes the displayed switch optimistically.
          policyWrites.delete(room);
          if (!error.stale && !ended) await client.loadPolicy(room).catch(() => {});
          throw error;
        } finally { policyWrites.delete(room); }
      };
    }
    function makeCommand(clientOverride) {
      return async function command(room, action, value) {
        await ready();
        if (!client.canControl(room)) throw problem(policies[room]?.effective?.reason === "policy_unavailable" ? "policy_unavailable" : "room_locked", 403);
        // A refusal means the lock shown may be out of date: read it again.
        const path = "/api/v1/rooms/" + encodeURIComponent(room) + "/commands";
        try { return await overdue("command_timeout", path, commandRequest(path, "POST", { action, value }, undefined, clientOverride), config.commandTimeout || 8000); }
        catch (error) { if ([403, 423].includes(error.status) || error.code === "policy_unavailable") client.loadPolicy(room).catch(() => {}); throw error; }
      };
    }
    function makeDeviceCommand(clientOverride) {
      return async function deviceCommand(device, action, value) {
        await ready();
        const path = "/api/v1/devices/" + encodeURIComponent(device) + "/commands";
        try { return await overdue("command_timeout", path, commandRequest(path, "POST", { action, value }, undefined, clientOverride), config.commandTimeout || 8000); }
        catch (error) { if ([403, 423].includes(error.status) && locksWatched) client.loadLocks().catch(() => {}); throw error; }
      };
    }
    function makeMusicRead(clientOverride) {
      return async function musicRead(path, ms) {
        await ready();
        return bounded("/api/v1/music" + path, "GET", undefined, ms || config.readTimeout || 8000, "client_timeout", undefined, clientOverride);
      };
    }
    function makeMusicCommand(clientOverride) {
      return async function musicCommand(path, value) {
        await ready();
        const target = "/api/v1/music/" + path;
        try { return await overdue("command_timeout", target, commandRequest(target, "POST", value, undefined, clientOverride), config.commandTimeout || 8000); }
        catch (error) { if ([403, 423].includes(error.status) && locksWatched) client.loadLocks().catch(() => {}); throw error; }
      };
    }
    function makeAllOff(clientOverride) {
      return async function allOff() {
        await ready();
        return commandRequest("/api/v1/all-off", "POST", {}, 2 * commandDeadline, clientOverride);
      };
    }
    function retainRoom(room) {
      if (typeof room !== "string" || !room) return () => {};
      let released = false;
      const wasEmpty = watchedRoomIds().length === 0;
      const prev = watchedRooms.get(room) || 0;
      watchedRooms.set(room, prev + 1);
      if (wasEmpty) {
        policyPoll.start().catch(() => null);
      } else if (prev === 0 && !legacy && !mock && client.accountsExist() && active && !ended) {
        client.loadPolicy(room).catch(() => null);
      }
      return function release() {
        if (released) return;
        released = true;
        const count = watchedRooms.get(room) || 0;
        if (count <= 1) watchedRooms.delete(room);
        else watchedRooms.set(room, count - 1);
        if (watchedRoomIds().length === 0) policyPoll.stop();
      };
    }
    function forClient(value) {
      const scoped = typeof value === "string" && CLIENT.test(value) ? value : label;
      if (scoped === label) return client;
      return Object.assign(Object.create(client), {
        clientLabel: scoped,
        fetch: makeFetchAuth(scoped),
        json: makeJson(scoped),
        savePolicy: makeSavePolicy(scoped),
        setRoomLock: makeSetRoomLock(scoped),
        command: makeCommand(scoped),
        deviceCommand: makeDeviceCommand(scoped),
        musicRead: makeMusicRead(scoped),
        musicCommand: makeMusicCommand(scoped),
        allOff: makeAllOff(scoped),
        forClient
      });
    }
    const client = {
      native: legacy, mock, guestOnly, base, origin, clientLabel: label, ready, fetch: fetchAuth, json, loadSecurity, record, flushTelemetry,
      forClient, retainRoom, addWatchedRoom: retainRoom, watchedRooms: () => Array.from(watchedRooms.keys()),
      // The HTTPS site's origin, which the Guest listener names; else null.
      secureSite: () => secure,
      security: () => security,
      accountsExist: () => mock || Boolean(security && security.enabled),
      current: () => user,
      subscribe(fn) { listeners.push(fn); return () => { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); }; },
      has(permission) { return legacy || Boolean(user && user.permissions && user.permissions.includes(permission)); },
      canEdit() { return client.accountsExist() && Boolean(user && user.can_edit); },
      // Only a known lock holds a command back. While a room's lock is unknown
      // (not read yet, or unreadable past the grace) commands are sent: the
      // server checks each one under the room lock and refuses it if locked.
      canControl(room) {
        if (legacy || mock) return true;
        return !client.accountsExist() || policies[room]?.effective?.allowed !== false;
      },
      policy(room) { return client.accountsExist() ? policies[room] || null : null; },
      // "checking" until the first answer for a room; a failed read stays "unavailable" until one succeeds.
      // Neither is a lock: canControl holds nothing back for them.
      policyStatus(room) { return !client.accountsExist() ? "off" : policies[room] ? "ready" : policyFailures.has(room) ? "unavailable" : "checking"; },
      async loadPolicy(room) {
        const sequence = policyReads[room] = (policyReads[room] || 0) + 1, authority = authRevision;
        try {
          const value = await timedGet("/api/v1/rooms/" + encodeURIComponent(room) + "/policy", "policy_timeout");
          stale(authority);
          if (sequence !== policyReads[room] || policyWrites.has(room)) return policies[room] || null;
          if (value.room !== room || !Number.isInteger(value.revision) || typeof value.effective?.allowed !== "boolean"
              || typeof value.effective?.locked !== "boolean") throw problem("invalid_response");
          if (policies[room] && policies[room].revision > value.revision) return policies[room];
          const changed = !policies[room] || policySignature(policies[room]) !== policySignature(value);
          const recovered = policyFailures.delete(room);
          policies[room] = value; policyAt[room] = Date.now();
          if (changed || recovered) notify("policy");
          return value;
        } catch (error) {
          // One slow or failed read keeps the last answer briefly; the server
          // still checks every command against the current policy.
          if (sequence === policyReads[room] && !policyWrites.has(room) && !error.stale
              && (!policies[room] || Date.now() - (policyAt[room] || 0) > POLICY_GRACE)) {
            delete policies[room]; policyFailures.add(room); notify("policy");
          }
          throw error;
        }
      },
      // GET /api/v1/locks: {rooms: {id: {locked, manual, until, reason}}}.
      async loadLocks() {
        const sequence = ++lockReads, authority = authRevision;
        try {
          const value = await timedGet("/api/v1/locks", "locks_timeout");
          stale(authority);
          if (sequence !== lockReads) return lockRooms;
          const rooms = value?.rooms, next = Object.create(null);
          if (!rooms || typeof rooms !== "object" || Array.isArray(rooms)) throw problem("invalid_response");
          for (const [room, lock] of Object.entries(rooms)) {
            if (!/^[a-z][a-z0-9_]{0,99}$/.test(room) || typeof lock?.locked !== "boolean") throw problem("invalid_response");
            next[room] = { locked: lock.locked, manual: lock.manual === true, until: typeof lock.until === "string" ? lock.until : null,
              reason: typeof lock.reason === "string" ? lock.reason : "" };
          }
          const changed = JSON.stringify(next) !== JSON.stringify(lockRooms);
          lockRooms = next; locksAt = Date.now();
          if (changed) notify("locks");
          return lockRooms;
        } catch (error) {
          // As with a policy, one failed read keeps the last answer briefly.
          if (sequence === lockReads && !error.stale && lockRooms && Date.now() - locksAt > POLICY_GRACE) { lockRooms = null; notify("locks"); }
          throw error;
        }
      },
      // A room's lock for the room lists: its detailed policy when read since
      // the summary, else the summary; null while neither is known.
      lockSummary(room) {
        const policy = client.policy(room);
        if (policy && (policyAt[room] || 0) >= locksAt) {
          return { locked: policy.effective.locked === true, manual: Boolean(policy.manual_lock),
            until: policy.effective.until || null, reason: policy.effective.reason || "" };
        }
        return client.accountsExist() && lockRooms?.[room] || null;
      },
      savePolicy: makeSavePolicy(),
      // desired, when given, is what the caller saw: the server locks only if the room still reads it.
      setRoomLock: makeSetRoomLock(),
      command: makeCommand(),
      // A device page's command. The server checks it against the locks of
      // the rooms that command the device; a refusal reads the locks again.
      deviceCommand: makeDeviceCommand(),
      // The house's music (oh_identity.music_api): a read gives up after ms
      // (readTimeout unless given) as client_timeout; a command (path below
      // /api/v1/music/) is bounded and refused as a device's.
      // The house's firing alerts, as this viewer is given them (oh_identity.alerts); it gives up as every read does.
      async alerts() { await ready(); return bounded("/api/v1/alerts", "GET", undefined, config.readTimeout || 8000, "client_timeout"); },
      async historyRooms() {
        if (legacy || mock || guestOnly) return null;
        try {
          await ready();
          return await bounded("/api/v1/history/rooms", "GET", undefined, config.readTimeout || 8000, "client_timeout");
        } catch (error) {
          if (error && (error.status === 404 || error.status === 503 || error.code === "history_unavailable" || error.code === "access_not_configured")) return null;
          return null;
        }
      },
      async tokens() {
        if (legacy) return [];
        await ready();
        const answer = await json("/api/v1/tokens", "GET");
        return Array.isArray(answer?.tokens) ? answer.tokens : [];
      },
      async createToken(name, days) {
        await ready();
        const payload = days != null && days !== "" ? { name: String(name || "").trim(), days: Number(days) } : { name: String(name || "").trim() };
        return json("/api/v1/tokens", "POST", payload);
      },
      async revokeToken(id) {
        await ready();
        return json("/api/v1/tokens/" + encodeURIComponent(String(id)), "DELETE");
      },
      musicRead: makeMusicRead(),
      musicCommand: makeMusicCommand(),
      watchRoom(room) { policyRoom = room; return policyPoll.start(); },
      // A room list on show asks for every room's lock; nothing is read otherwise.
      watchLocks(on) { locksWatched = Boolean(on); return lockPoll.start(); },
      // A page shown again (visibilitychange or pageshow, even with no hide
      // between) checks its streams at once: one that went silent while the
      // page was away, as a phone's can, is reopened now, not a watchdog later.
      setActive(value) {
        const next = Boolean(value);
        if (next && !active) { visibleSince = now(); shownAt = monotonic(); }
        active = next; policyPoll.start(); lockPoll.start();
        streams.forEach((stream) => stream.watch());
      },
      stop() { active = false; policyPoll.stop(); lockPoll.stop(); streams.forEach((stream) => stream.watch()); },
      allOff: makeAllOff(),
      async login(username, password) {
        const address = new URL(origin);
        if (guestOnly || address.protocol !== "https:" && !["127.0.0.1", "localhost", "[::1]"].includes(address.hostname)) throw problem("secure_connection_required");
        if (!(await loadSecurity()).enabled) throw problem("auth_disabled", 403);
        ended = false; user = null; authRevision++; const revision = authRevision;
        const session = await data("/api/v1/session"); csrf = session.csrf;
        const answer = await data("/api/v1/session", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password }) });
        stale(revision); user = principal(answer.user); csrf = answer.csrf; notify("change"); return user;
      },
      async tokenLogin(username, password, name) {
        if (legacy) throw problem("access_not_configured", 404);
        if (mock) { await loadSecurity(); user = fake().user; notify("change"); return user; }
        const address = new URL(origin);
        if (guestOnly || address.protocol !== "https:" && !["127.0.0.1", "localhost", "[::1]"].includes(address.hostname)) throw problem("secure_connection_required");
        if (!(await loadSecurity()).enabled) throw problem("auth_disabled", 403);
        ended = false; authRevision++; const revision = authRevision;
        const payload = { username: String(username || "").trim(), password: String(password || ""), name: String(name || label || "TUI").slice(0, 80) };
        const answer = await data("/api/v1/token-login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }, false, true);
        stale(revision);
        if (!answer || typeof answer.token !== "string" || !answer.user) throw problem("invalid_response");
        token = answer.token;  // lint: allow — credential minted by authenticated HTTPS token-login
        user = principal(answer.user);
        if (typeof config.saveToken === "function") {
          try {
            config.saveToken({
              version: 1,
              origin,
              token: answer.token,  // lint: allow — saved to owner-only 0600 credential file
              id: String(answer.id || ""),
              expires_at: String(answer.expires_at || "")
            });
          } catch (_) { /* keep live session even if disk store is unavailable */ }
        }
        notify("change");
        if (client.accountsExist() && watchedRooms.size > 0) policyPoll.start();
        if (locksWatched) lockPoll.start();
        return user;
      },
      async logout() {
        if (guestOnly) throw problem("secure_connection_required");
        try {
          if (legacy) throw problem("access_not_configured", 404);
          if (mock) return await fake().request("/api/v1/logout");
          if (!token) { const session = await data("/api/v1/session"); csrf = session.csrf; }
          return await data("/api/v1/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }, true);
        } finally {
          token = null;
          if (typeof config.clearToken === "function") {
            try { config.clearToken(); } catch (_) { /* ignore */ }
          }
          lost("login_required");
        }
      },
      async setSecurity(value) {
        if (legacy || mock) throw problem("access_not_configured", 404);
        await loadSecurity();
        const answer = await data("/api/v1/security", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) }, true);
        security = securityStatus(answer); token = null; lost("session_expired");
        csrf = answer.csrf || null; if (!security.enabled) ended = false;
        notify("security"); return security;
      },
      // An Admin's choice of whether Guests see free text: titles, artists, apps.
      async setGuestText(value) {
        if (legacy || mock) throw problem("access_not_configured", 404);
        security = securityStatus(await json("/api/v1/security/guests", "PUT", { guest_text: value }));
        notify("security"); return security;
      },
      // An Admin's choice of whether Guests see the cameras, as accounts do.
      async setGuestCameras(value) {
        if (legacy || mock) throw problem("access_not_configured", 404);
        security = securityStatus(await json("/api/v1/security/guests", "PUT", { guest_cameras: value }));
        notify("security"); return security;
      },
      clear: lost,
      // The gateway's event streams, each behind the client's credential and
      // a liveness watchdog, and each snapshot's build compared with the
      // page's (compareBuild). The gateway sends a frame at least every
      // STREAM_HEARTBEAT_MS, so a stream that shows none for streamLiveness
      // (three heartbeats) while the page is shown is dead, even when the
      // EventSource has not noticed (a phone back from the background, a
      // network that dropped without a word). It is closed, counted as a
      // stream_error and opened again at once; its listener sees an error
      // (readyState CONNECTING), then the new stream's open and snapshot, as
      // after a browser's own reconnection. Heartbeats reach no listener.
      eventSource(Source) {
        return class AuthorizedEvents {
          constructor(url) {
            this.url = url; this.readyState = 0; this.closed = false; this.source = null; this.heard = stamp(); this.timer = null;
            ready().then(() => {
              if (this.closed) return;
              const target = new URL(url, origin);
              if (target.origin !== origin) throw problem("origin_mismatch");
              streams.add(this);
              this.connect();
            }).catch((error) => { this.readyState = 2; if (this.onerror) this.onerror({ status: error.status || 0 }); });
            this.unsubscribe = client.subscribe((event) => { if (event.type === "unauthorized") this.close(); });
          }
          connect() {
            const url = this.url, source = new Source(url, token ? { headers: { Authorization: "Bearer " + token } } : undefined);  // lint: allow — Bearer scheme prefix; token comes from private custody
            this.source = source; this.heard = stamp(); this.watch();
            const current = () => this.source === source && !this.closed;
            let started = now(), opened = false;
            source.onopen = (event) => {
              if (!current()) return;
              this.readyState = 1; opened = true; this.heard = stamp();
              if (this.onopen) this.onopen(event);
            };
            source.onmessage = (event) => {
              if (!current()) return;
              this.heard = stamp();
              compareBuild(event?.data);
              handleLocksFrame(event?.data);
              if (event?.data !== HEARTBEAT_FRAME && this.onmessage) this.onmessage(event);
            };
            source.onerror = (event) => {
              if (!current()) return;
              this.readyState = source.readyState;
              // Only the terminal's EventSource sees a status: 429 is too_many_streams.
              record(event?.status === 429 ? "stream_refused" : "stream_error",
                opened || event?.status === 429 ? undefined : (now() - started) / 1000, url, source.protocol);
              started = now(); opened = false;
              // A stream closed for good is its listener's to reopen; one
              // reconnecting resets the watchdog from this error so it does not
              // immediately clobber the underlying EventSource's backoff.
              if (source.readyState === 2) { clearTimeout(this.timer); this.timer = null; }
              else { this.heard = stamp(); this.watch(); }
              if (event && [401, 403].includes(event.status)) lost("session_expired");
              // One credential probe per outage, however many streams report it.
              else if (active && !token && !probing) probing = firstRead("/api/v1/me", true).catch(() => {}).finally(() => { probing = null; });
              if (this.onerror) this.onerror(event);
            };
          }
          // Wakes when the stream would have been silent for streamLiveness,
          // and reconnects it if it was; never while the page is hidden.
          watch() {
            clearTimeout(this.timer); this.timer = null;
            if (this.closed || !this.source || this.source.readyState === 2 || !active) return;
            const left = streamLiveness - silence(this.heard);
            if (left <= 0) { this.stalled(); return; }
            this.timer = setTimeout(() => { this.timer = null; this.watch(); }, left);
            // A watchdog alone need not keep a terminal process alive.
            if (this.timer.unref) this.timer.unref();
          }
          stalled() {
            const source = this.source;
            this.source = null; this.readyState = 0; source.close();
            // A silence that began while the page was hidden measured the page,
            // not the gateway: the stream is reopened all the same, but not counted.
            if (this.heard.mono >= shownAt) record("stream_error", undefined, this.url, source.protocol);
            if (this.onerror) this.onerror({ type: "error", status: 0, stalled: true });
            if (!this.closed) this.connect();
          }
          close() {
            this.closed = true; this.readyState = 2; clearTimeout(this.timer); this.timer = null; streams.delete(this);
            if (this.source) this.source.close();
            if (this.unsubscribe) this.unsubscribe();
          }
          addEventListener(type, fn) { this["on" + type] = fn; }
        };
      }
    };
    return client;
  }
  const exported = { create, problem, returnTo, secureOrigin, replaced, MESSAGES, STREAM_HEARTBEAT_MS, COMMAND_DEADLINE_MS, client: null };
  global.ThermiteAccess = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
  if (typeof document === "undefined") return;
  const params = new URLSearchParams(location.search), nativeFetch = global.fetch.bind(global), NativeEvents = global.EventSource;
  const site = global.THERMITE_ACCESS_CONFIG;
  const siteNative = site && site.version === 1 && site.mode === "native";
  const siteGuest = site && site.version === 1 && site.mode === "guest";
  const client = exported.client = create({ fetch: nativeFetch, native: params.get("backend") !== "mock" && (params.get("backend") === "native" || siteNative), mock: params.get("backend") === "mock",
    guest: siteGuest, secure: siteGuest ? site.secure : null,
    build: document.documentElement?.dataset?.thermiteBuild,
    onReplaced(build) {
      let storage = null; try { storage = global.sessionStorage; } catch (_) { /* refused: said, not reloaded */ }
      const next = replaced(build, storage);
      if (next === "reload") { location.reload(); return; }
      const main = next && document.querySelector("main,.app");
      if (!main) return;
      const notice = document.createElement("p"); notice.className = "thermite-notice"; notice.setAttribute("role", "status");
      notice.textContent = REPLACED; main.before(notice);
    },
    onUnauthorized() {
      if (document.body && ["access", "security"].includes(document.body.dataset.thermitePage)) return;
      // A Guest listener page has no Account page to go to; a reload admits the Guest again.
      const text = client.guestOnly ? "Guest access changed. Reload this page to continue." : "Sign in to thermite to continue.";
      document.querySelectorAll("main,.app").forEach((main) => { const message = document.createElement("p"); message.textContent = text; main.replaceChildren(message); });
      if (!client.guestOnly && document.body && document.body.dataset.thermitePage !== "access") location.replace("/account/?next=" + encodeURIComponent(returnTo(location.href, location.origin)));
    } });
  if (!client.native && !client.mock) { global.fetch = client.fetch; if (NativeEvents) global.EventSource = client.eventSource(NativeEvents); }
  document.addEventListener("visibilitychange", () => {
    client.setActive(document.visibilityState !== "hidden");
    if (document.visibilityState === "hidden") client.flushTelemetry(true).catch(() => {});
  });
  global.addEventListener("beforeunload", () => client.setActive(false));
  global.addEventListener("pagehide", () => client.setActive(false));
  global.addEventListener("pageshow", () => client.setActive(document.visibilityState !== "hidden"));
})(globalThis);
