/* Dense account/policy views and local admin forms. No runtime Item commands. */
"use strict";
const { fit, wrap } = require("./grid");
const clean = (value) => String(value == null ? "" : value).replace(/[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, "").slice(0, 240);
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
function create(client, house, changed) {
  const state = { kind: "account", room: null, loading: false, error: "", users: [], policy: null, form: null };
  let generation = 0, ruleSerial = 0;
  function ruleId(prefix) { const ids = [...state.form.data.daily_off, ...state.form.data.locks].map((rule) => rule.id); let id; do { id = prefix + "-" + (++ruleSerial); } while (ids.includes(id)); return id; }
  const canEdit = () => client && client.canEdit();
  // Only a routed room has a schedule: from a room of speakers alone, the one shown last, else the first.
  const routed = (id) => house.rooms.some((entry) => entry.id === id);
  async function open(kind, room) {
    state.kind = kind; state.room = [room, state.room].find(routed) || house.rooms[0]?.id || null; state.form = null;
    state.loading = true; state.error = ""; const turn = ++generation; changed();
    try {
      if (!client || client.native) return;
      if (kind === "security") { await client.loadSecurity(); return; }
      await client.ready();
      if (!client.accountsExist()) return;
      if (kind === "settings") {
        state.policy = null;
        if (!state.room) return;
        const value = await client.loadPolicy(state.room);
        if (turn === generation) state.policy = value;
      }
      else if (kind === "users" && canEdit()) {
        const users = await client.json("/api/v1/users");
        if (turn === generation) state.users = users.users;
      }
    } catch (error) { if (turn === generation) state.error = error.message; }
    finally { if (turn === generation) { state.loading = false; changed(); } }
  }
  function content(g, width, ctx) {
    let y = 0;
    const line = (text, style = "dim") => wrap(clean(text), Math.max(4, width - 2)).forEach((part) => g.put(1, y++, part, style));
    const item = (label, action, extra, disabled) => {
      const key = "access:" + action + ":" + (extra == null ? "" : extra), hit = { kind: "access-action", key, focus: true, action, id: extra, label };
      const style = disabled ? "dim" : ctx.ui.focusVisible && ctx.ui.focus === key ? "row.focus" : "link";
      if (style === "row.focus") g.fill(0, y, width, 1, style);
      g.put(1, y, fit(label, width - 2).trimEnd(), style);
      if (!disabled) g.hit(0, y, width, 1, hit); y++;
    };
    if (state.error) { line(state.error, "alert"); y++; }
    if (state.loading) { line("Reading access settings…"); return y; }
    if (!client || client.native) { line("Native testing mode has no accounts. Configure and open the thermite gateway, then create the first administrator in Security for accounts, pairing, locks and schedules."); return y; }
    if (state.kind === "security") {
      const mode = client.security();
      line(mode ? (mode.bootstrap_required ? "No accounts yet" : "Accounts exist") : "Access settings unavailable", "strong");
      if (mode) line("Guests " + (mode.guest_cameras ? "see" : "do not see") + " the cameras; they " + (mode.guest_text ? "see" : "do not see") + " titles, artists and apps.");
      line("Accounts and what guests see are set in your browser:"); line(client.origin + "/security/", "link"); y++;
      if (mode?.bootstrap_required) {
        line("Complete the HTTPS gateway setup and restrict direct runtime access before relying on accounts or room locks.");
        line("For first setup, generate a short-lived code on the thermite host:");
        line("thermite access setup --descriptor /path/to/access/config.json");
        line("Run the staged release as the thermite service account, using its access configuration.");
        line("Enter that code and create an administrator on the Security page.");
      } else line("Changing what guests see needs an administrator: sign in as one in the browser first.");
      y++;
      line("To elevate terminal access, quit and run thermite access login --url " + client.origin + " --user ADMIN, then reopen the remote.");
      line("An administrator can make an account an administrator in Users (F8); that user must sign in again.");
      return y;
    }
    if (!client.security()) { line("Access settings unavailable. Reopen the remote after the access service is ready."); return y; }
    if (!client.accountsExist()) {
      line("No accounts yet", "strong");
      line("Basic remote controls are available without signing in. Create the first administrator in Security (F3) for cameras, accounts, device pairing, locks and room schedules."); return y;
    }
    if (state.kind === "account") {
      if (client.guestOnly) {
        line("Guest · plain-HTTP Guest port", "strong");
        line("Use the remotes in unlocked rooms. Locked rooms remain visible.");
        const secure = client.secureSite?.();
        if (secure) {
          line("To sign in, lock rooms or manage the site, use the HTTPS gateway:");
          line("thermite access login --url " + secure + " --user ADMIN");
          line("thermite tui --url " + secure);
        }
        return y;
      }
      const user = client.current(); line(user?.is_guest ? "Guest · no sign-in required" : user ? "Signed in as " + user.username : "Not signed in", "strong");
      if (user?.is_guest) {
        line("Use the remotes in unlocked rooms. Locked rooms remain visible.");
        line("To lock rooms or manage the site, sign in as an administrator:");
        line("thermite access login --url " + client.origin + " --user ADMIN");
        line("Then reopen the remote."); return y;
      }
      if (!user) { line("Run thermite access login for this address, then reopen the remote."); return y; }
      line(user.can_edit ? "Administrator" : "Account · unlocked rooms and camera media");
      line("To switch or elevate access, quit and run thermite access login --url " + client.origin + " --user ADMIN, then reopen the remote.");
      if (!user.can_edit) line("An administrator can make your account an administrator in Users; then sign in again.");
      y++;
      item("Room settings · F7", "settings"); if (canEdit()) item("Users · F8", "users");
      item("Sign out this terminal", "logout"); return y;
    }
    if (state.kind === "settings") {
      if (!house.rooms.length) { line("No rooms configured."); return y; }
      const room = house.rooms.find((room) => room.id === state.room), saved = state.policy, policy = saved?.config;
      line(room?.label || "Room", "strong");
      line(saved?.effective ? saved.effective.locked ? saved.manual_lock ? "Locked · until unlocked" : "Locked by schedule" : "Unlocked" : "Current policy not reported");
      line("Timezone: " + (policy?.timezone || "Site timezone"));
      const stamp = saved?.enforcement?.updated_at;
      line("Verification: " + (({ verified: "Verified", degraded: "Needs attention", unknown: "Unknown" })[saved?.enforcement?.state] || "Not reported")
        + (typeof stamp === "string" && Number.isFinite(Date.parse(stamp)) ? " · " + new Date(stamp).toLocaleString() : " · time unknown"));
      y++; if (!canEdit()) line("Read-only schedule values", "dim");
      line(policy?.enabled ? "Schedule enabled" : "Schedule disabled", "strong");
      (policy?.daily_off || []).forEach((rule) => line("Off " + rule.time + " · " + rule.days.map((day) => DAYS[day]).join(" ")));
      (policy?.locks || []).forEach((rule) => {
        line(rule.start + "–" + rule.end + " · " + rule.days.map((day) => DAYS[day]).join(" "));
        line("  Hold " + sourceLabel(rule.desired) + " · unlock: " + (rule.unlock === "leave" ? "leave as is" : sourceLabel(rule.unlock)));
      });
      y++; item("Edit schedule", "edit-policy", null, !canEdit() || !saved || !room); item("Reload schedule", "settings");
      y++; line("Choose a room", "strong"); house.rooms.forEach((room) => item(room.label, "room", room.id)); return y;
    }
    if (!canEdit()) { line("Only administrators can manage users."); return y; }
    line("Anyone can use unlocked rooms. Accounts also view camera media; administrators manage the site.");
    g.put(1, y++, fit("Username", Math.min(24, Math.floor(width / 3))) + "  " + fit("Access", 13) + " Status", "strong");
    state.users.forEach((user) => item(fit(clean(user.username), Math.min(24, Math.floor(width / 3))) + "  " + fit(user.admin ? "Administrator" : "Account", 13) + " " + (user.active ? "Active" : "Disabled"), "edit-user", user.id));
    item("+ Add user", "new-user"); return y;
  }
  function sourceLabel(id) { return id === "off" ? "Off" : house.sources[id]?.label || id; }
  const field = (key, label, object, property, type = "text", options) => ({ key, label, type, options, get: () => object[property], set: (value) => { object[property] = value; } });
  function fields() {
    const form = state.form; if (!form) return [];
    const data = form.data, rows = [];
    if (form.kind === "user") {
      rows.push(field("username", "Username", data, "username"), field("password", form.id ? "New password (blank keeps it)" : "Password", data, "password", "password"),
        field("admin", "Administrator", data, "admin", "boolean"), field("active", "Active", data, "active", "boolean"));
    } else {
      rows.push(field("enabled", "Schedule enabled", data, "enabled", "boolean"));
      const room = house.rooms.find((room) => room.id === state.room), sources = [["off", "Off"], ...(room?.sources || []).map((id) => [id, sourceLabel(id)])];
      for (const kind of ["daily_off", "locks"]) data[kind].forEach((rule, index) => {
        for (const key of kind === "daily_off" ? ["time"] : ["start", "end", "desired", "unlock"]) rows.push(field(kind + ":" + index + ":" + key,
          (kind === "daily_off" ? "Off " : "Lock ") + (index + 1) + " · " + ({ time: "time", start: "start", end: "end", desired: "hold", unlock: "after unlock" })[key], rule, key,
          ["desired", "unlock"].includes(key) ? "choice" : "time", key === "unlock" ? [["leave", "Leave as is"], ...sources] : sources));
        DAYS.forEach((day, dayId) => rows.push({ key: kind + ":" + index + ":day:" + dayId, label: "  " + day, type: "boolean", get: () => rule.days.includes(dayId), set: (value) => { rule.days = rule.days.filter((id) => id !== dayId); if (value) rule.days.push(dayId); } }));
        rows.push({ key: "remove:" + kind + ":" + index, label: "Remove " + (kind === "daily_off" ? "daily off " : "lock ") + (index + 1), type: "remove", get: () => "", set: () => data[kind].splice(index, 1) });
      });
    }
    return rows;
  }
  function formContent(g, width, ctx) {
    let y = 0; const form = state.form; if (!form) return y;
    const line = (text, style) => wrap(clean(text), width - 2).forEach((part) => g.put(1, y++, part, style || "dim"));
    line(form.kind === "policy" ? "Times use the site timezone. ↑↓ fields, ←→ choices; type to edit." : "↑↓ fields, ←→ choices; type to edit.");
    if (form.kind === "user") line("Changing administration signs the user out everywhere; they must sign in again.");
    fields().forEach((entry) => {
      const key = "access-field:" + entry.key, active = ctx.ui.focus === key && ctx.ui.focusVisible;
      let value = entry.get();
      if (entry.type === "password") value = "•".repeat(Math.min(24, value.length));
      else if (entry.type === "boolean") value = value ? "[x]" : "[ ]";
      else if (entry.type === "choice") value = entry.options.find((choice) => choice[0] === value)?.[1] || "Choose…";
      line(entry.label + (entry.type === "remove" ? "" : ": " + value), active ? "row.focus" : "base");
      g.hit(0, y - 1, width, 1, { kind: "access-field", key, field: entry.key, focus: true, label: entry.label });
    });
    if (state.error) line(state.error, "alert");
    const action = (label, id) => { const key = "access:" + id; g.put(1, y++, label, ctx.ui.focusVisible && ctx.ui.focus === key ? "row.focus" : "link", { kind: "access-action", action: id, key, focus: true, label }); };
    if (form.kind === "policy") { action("+ Add daily off", "add-off"); action("+ Add lock window", "add-lock"); }
    action(state.loading ? "Saving…" : "Save", "save"); action("Cancel", "cancel"); return y;
  }
  function edit(kind, existing) {
    if (!canEdit()) return;
    if (kind === "policy" && (!state.room || !state.policy)) return;
    state.error = "";
    const data = kind === "user" ? { username: "", admin: false, active: true, ...existing, password: "" }
      : { version: 1, enabled: false, daily_off: [], locks: [], ...state.policy?.config };
    state.form = { kind, id: existing?.id, data: JSON.parse(JSON.stringify(data)) }; changed();
  }
  async function save() {
    if (!state.form || state.loading || !canEdit()) return;
    const form = state.form, value = JSON.parse(JSON.stringify(form.data)), turn = generation;
    if (form.kind === "policy" && (!state.room || !state.policy)) return;
    delete value.id;
    if (form.kind === "user") { if (!value.password) delete value.password; form.data.password = ""; }
    state.loading = true; changed();
    try {
      if (form.kind === "policy") await client.savePolicy(state.room, state.policy.revision, value);
      else await client.json("/api/v1/users" + (form.id ? "/" + form.id : ""), form.id ? "PATCH" : "POST", value);
      if (turn !== generation) return;
      state.form = null; await open(state.kind, state.room);
    } catch (error) { if (turn === generation) state.error = error.message; }
    finally { if (turn === generation) { state.loading = false; changed(); } }
  }
  function activate(hit) {
    if (hit.kind === "access-field") {
      const entry = fields().find((entry) => entry.key === hit.field); if (!entry || !canEdit()) return;
      if (entry.type === "boolean") entry.set(!entry.get());
      else if (entry.type === "choice") entry.set(entry.options[(entry.options.findIndex((choice) => choice[0] === entry.get()) + 1) % entry.options.length][0]);
      else if (entry.type === "remove") entry.set(); changed(); return;
    }
    switch (hit.action) {
      case "room": return open("settings", hit.id);
      case "settings": return open("settings", state.room);
      case "users": return open("users");
      case "edit-user": return edit("user", state.users.find((user) => user.id === hit.id));
      case "new-user": return edit("user");
      case "edit-policy": return edit("policy");
      case "save": return save();
      case "cancel": state.form = null; changed(); break;
      case "add-off": state.form.data.daily_off.push({ id: ruleId("daily"), time: "22:00", days: [0, 1, 2, 3, 4, 5, 6] }); changed(); break;
      case "add-lock": state.form.data.locks.push({ id: ruleId("lock"), start: "23:00", end: "07:00", days: [0, 1, 2, 3, 4, 5, 6], desired: "off", unlock: "leave" }); changed(); break;
      case "logout": client.logout().catch(() => {}).finally(changed); break;
    }
  }
  function key(ch, event, hit) {
    if (!state.form || !hit || hit.kind !== "access-field") return false;
    const entry = fields().find((field) => field.key === hit.field); if (!entry) return false;
    if (["left", "right"].includes(event.name) && entry.type === "choice") {
      const index = entry.options.findIndex((choice) => choice[0] === entry.get()); entry.set(entry.options[(index + (event.name === "left" ? -1 : 1) + entry.options.length) % entry.options.length][0]); changed(); return true;
    }
    if (["text", "time", "password"].includes(entry.type)) {
      if (event.name === "backspace") { entry.set(entry.get().slice(0, -1)); changed(); return true; }
      if (typeof ch === "string" && ch.length && !event.ctrl && !event.meta && !/[\x00-\x1f\x7f-\x9f]/.test(ch)) {
        if (entry.type !== "time" || /^[0-9:]+$/.test(ch)) entry.set((entry.get() + ch).slice(0, entry.type === "password" ? 1024 : entry.type === "time" ? 5 : 150)); changed(); return true;
      }
    }
    return false;
  }
  return { native: !client || client.native, guestOnly: Boolean(client?.guestOnly), secureSite: () => client?.secureSite?.() || null, accountsExist: () => Boolean(client?.accountsExist()), has: (permission) => Boolean(client?.has(permission)), state, open, content, formContent, activate, key, cancel: () => { generation++; state.loading = false; if (state.form?.data) state.form.data.password = ""; state.form = null; }, canEdit };
}
module.exports = { create };
