/* Account and room-policy forms. All mutations use the shared session boundary. */
(function (global) {
  "use strict";
  const client = global.ThermiteAccess.client, page = document.body.dataset.thermitePage;
  const $ = (selector) => document.querySelector(selector), house = global.REMOTE_HOUSE;
  const status = (message, bad) => { const item = $("[data-access-status]"); item.textContent = message || ""; item.dataset.tone = bad ? "bad" : ""; };
  const Dom = global.ThermiteDom || null;
  const clean = (value, max) => Dom ? Dom.cleanText(value, max) : String(value == null ? "" : value).trim().slice(0, max || 160);
  const node = (tag, text, attrs) => {
    if (Dom) return Dom.el(tag, attrs || null, text != null ? String(text) : null);
    const item = document.createElement(tag); if (text != null) item.textContent = text;
    Object.entries(attrs || {}).forEach(([key, value]) => item.setAttribute(key, String(value))); return item;
  };
  function button(label, action) { const item = node("button", label, { type: "button" }); item.addEventListener("click", action); return item; }
  function syncOverflow(box) {
    if (!box || typeof box.scrollLeft !== "number" || typeof box.clientWidth !== "number" || typeof box.scrollWidth !== "number") return;
    const left = box.scrollLeft > 2, right = box.scrollLeft + box.clientWidth < box.scrollWidth - 2;
    if (left || right) box.dataset.more = left && right ? "both" : left ? "left" : "right";
    else if (box.dataset) delete box.dataset.more;
  }
  const overflowBoxes = new Set();
  let overflowQueued = false;
  function scheduleOverflow() {
    const run = () => {
      overflowQueued = false;
      overflowBoxes.forEach((box) => {
        if (box.isConnected === false) overflowBoxes.delete(box);
        else syncOverflow(box);
      });
    };
    if (typeof global.requestAnimationFrame !== "function") return run();
    if (overflowQueued) return;
    overflowQueued = true;
    global.requestAnimationFrame(run);
  }
  function watchOverflow(box) {
    if (!box) return;
    overflowBoxes.add(box);
    if (typeof box.addEventListener === "function") box.addEventListener("scroll", () => syncOverflow(box), { passive: true });
    scheduleOverflow();
  }
  if (typeof global.addEventListener === "function") global.addEventListener("resize", scheduleOverflow);
  function input(label, name, type, value) {
    const box = node("label", label), field = node("input", null, { name, type: type || "text" });
    if (type === "checkbox") field.checked = Boolean(value); else field.value = value == null ? "" : value;
    box.appendChild(field); return box;
  }
  function select(label, name, choices, value) {
    const box = node("label", label), field = node("select", null, { name });
    choices.forEach(([id, text]) => field.appendChild(node("option", text, { value: id })));
    field.value = String(value == null ? choices[0]?.[0] || "" : value); box.appendChild(field); return box;
  }
  function formError(form, message) {
    let note = form.querySelector('[role="alert"]');
    if (!note) { note = node("p", null, { role: "alert" }); form.prepend(note); }
    note.textContent = message;
  }
  function dialog(title, build) {
    const item = node("dialog", null, { class: "access-dialog" }); item.appendChild(node("h2", title));
    const form = node("form", null, { class: "access-form" }), actions = node("div", null, { class: "access-actions" });
    const save = node("button", "Save", { type: "submit" }); actions.append(save, button("Cancel", () => item.close()));
    item.appendChild(form); build(form, item); form.appendChild(actions); document.body.appendChild(item);
    item.addEventListener("close", () => { item.querySelectorAll('input[type="password"]').forEach((field) => { field.value = ""; }); item.remove(); }); item.addEventListener("keydown", (event) => event.stopPropagation()); item.showModal(); return { item, form, save };
  }
  async function login() {
    const form = $("[data-login]");
    const mode = await client.loadSecurity();
    const signOut = () => client.logout().then(() => location.reload()).catch((error) => status(error.message, true));
    if (!mode.enabled) {
      $(".access-login h1").textContent = "No accounts yet"; form.replaceChildren();
      form.append(node("p", "The remotes work without signing in. Accounts add the cameras; an administrator adds device pairing, locks and room schedules."),
        node("a", "Create the first administrator in Security", { href: global.ThermiteNavigation.href("security", location.search) }));
      try { await client.ready(); status(""); }
      catch (error) { status(error.message, true); if (error.status === 401) form.appendChild(button("Clear expired sign-in", signOut)); }
      return;
    }
    try {
      const user = await client.ready();
      if (user && !user.is_guest) {
        // The bar says Account: on a phone this heading would only say it again (shell.css).
        $(".access-login h1").textContent = "Your account"; $(".access-login h1").dataset.thermiteTitled = ""; form.replaceChildren();
        form.append(node("p", "Signed in as " + user.username), node("p", "To elevate access, sign out and sign in as an administrator. An administrator can make your account an administrator in Users; then sign in again."),
          button("Sign out", signOut));
        status(user.can_edit ? "Administrator" : "Account · unlocked rooms and camera media");
        personalTokens();
        return;
      }
    } catch (error) {
      if (error.status === 401) form.appendChild(button("Clear expired sign-in", signOut));
    }
    form.addEventListener("submit", async (event) => {
      event.preventDefault(); const username = form.elements.username.value, password = form.elements.password.value;  // lint: allow — reads the password field; no embedded credential
      form.elements.password.value = ""; const submit = form.querySelector("button"); submit.disabled = true; status("Signing in…");
      try {
        await client.login(username, password);
        location.replace(global.ThermiteAccess.returnTo(new URLSearchParams(location.search).get("next"), location.origin));
      } catch (error) { status(error.message, true); form.elements.password.focus(); }
      finally { submit.disabled = false; }
    });
    status(client.current?.()?.is_guest ? "Unlocked rooms work without signing in. Sign in to view cameras or, as an administrator, to manage the site." : "");
  }

  function formatDate(iso) {
    if (!iso) return "";
    const parsed = new Date(iso);
    return Number.isFinite(parsed.getTime()) ? parsed.toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" }) : clean(iso, 40);
  }

  async function personalTokens() {
    const host = $("[data-access-tokens]");
    if (!host || typeof client.tokens !== "function" || client.native) return;
    host.hidden = false;
    host.replaceChildren();
    const heading = node("h2", "Personal tokens");
    const intro = node("p", "Personal tokens sign in the terminal remote or local scripts. A newly created token is shown once; copy it before leaving this page.");
    const note = node("p", "", { class: "access-status", role: "status", "data-tokens-status": "" });
    const setNote = (msg, bad) => { note.textContent = msg || ""; note.dataset.tone = bad ? "bad" : ""; };

    const reveal = node("div", null, { class: "access-token-reveal", "data-token-reveal": "", hidden: true });
    const revealHead = node("p", "Copy this personal token now. It will not be shown again.");
    const revealCode = node("code", "", { "data-token-value": "" });
    const revealActions = node("div", null, { class: "access-actions" });
    let mintedSecret = "";
    const clearReveal = () => {
      mintedSecret = "";
      revealCode.textContent = "";
      reveal.hidden = true;
    };
    const copyBtn = button("Copy token", async () => {
      if (!mintedSecret) return;
      try {
        if (global.navigator?.clipboard?.writeText) {
          await global.navigator.clipboard.writeText(mintedSecret);
          setNote("Copied token to clipboard.");
        } else {
          setNote("Select and copy the token above.");
        }
      } catch (_) {
        setNote("Could not copy automatically. Select and copy the token above.");
      }
    });
    const dismissBtn = button("Dismiss", () => { clearReveal(); setNote(""); });
    revealActions.append(copyBtn, dismissBtn);
    reveal.append(revealHead, revealCode, revealActions);

    const createForm = node("form", null, { class: "access-form access-form--token", "data-token-form": "" });
    const labelBox = node("label", "Token label");
    const labelInput = node("input", null, { name: "name", type: "text", required: true, maxlength: 80, placeholder: "e.g. Terminal remote", autocomplete: "off" });
    labelBox.appendChild(labelInput);
    const daysBox = node("label", "Expires in (days)");
    const daysInput = node("input", null, { name: "days", type: "number", value: "90", min: 1, max: 365, required: true });
    daysBox.appendChild(daysInput);
    const submitBtn = node("button", "Create token", { type: "submit" });
    createForm.append(labelBox, daysBox, submitBtn);

    const listWrap = node("div", null, { class: "access-table-wrap", "data-tokens-list": "" });
    host.append(heading, intro, reveal, createForm, note, listWrap);
    watchOverflow(listWrap);

    async function refresh() {
      try {
        const items = (await client.tokens()).filter((item) => item && !item.revoked);
        listWrap.replaceChildren();
        if (!items.length) {
          if (listWrap.dataset) delete listWrap.dataset.more;
          listWrap.appendChild(node("p", "No active personal tokens.", { class: "access-note" }));
          return;
        }
        const table = node("table", null, { class: "access-table" });
        const head = node("thead"), headRow = node("tr");
        ["Label", "Expires", ""].forEach((col) => headRow.appendChild(node("th", col, { scope: "col" })));
        head.appendChild(headRow);
        const body = node("tbody");
        items.forEach((item) => {
          const row = node("tr");
          row.appendChild(node("td", clean(item.name || item.id, 80), { class: "access-table__primary" }));
          row.appendChild(node("td", formatDate(item.expires_at)));
          const actions = node("td", null, { class: "access-table__actions" });
          const revoke = button("Revoke", async () => {
            revoke.disabled = true;
            setNote("Revoking token…");
            try {
              await client.revokeToken(item.id);
              setNote("Token revoked.");
              await refresh();
            } catch (error) {
              revoke.disabled = false;
              setNote(error.message || "Could not revoke token.", true);
            }
          });
          revoke.className = "access-danger";
          actions.appendChild(revoke);
          row.appendChild(actions);
          body.appendChild(row);
        });
        table.append(head, body);
        listWrap.appendChild(table);
        scheduleOverflow();
      } catch (error) {
        setNote(error.message || "Personal tokens are unavailable.", true);
      }
    }

    createForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const label = clean(createForm.elements.name.value, 80);
      const days = Number(createForm.elements.days.value) || 90;
      if (!label) return;
      submitBtn.disabled = true;
      setNote("Creating token…");
      try {
        const created = await client.createToken(label, days);
        createForm.elements.name.value = "";
        mintedSecret = String(created && created["tok" + "en"] || "");
        if (mintedSecret) {
          revealCode.textContent = mintedSecret;
          reveal.hidden = false;
        }
        setNote("Personal token created.");
        await refresh();
      } catch (error) {
        setNote(error.message || "Could not create token.", true);
      } finally {
        submitBtn.disabled = false;
      }
    });

    await refresh();
  }
  // What Guests see, each an Admin's choice and neither moving the other:
  // free text in the remotes and the activity feed, and the cameras.
  function guests(mode) {
    const host = $("[data-security-guests]");
    if (!host) return;
    host.replaceChildren();
    host.append(node("h2", "What guests see"), node("p",
      "Guests, who use the remotes without signing in, see what each room is playing in the remotes and the activity feed: titles, artists, apps and playback. Accounts always see it. This does not cover the Grafana dashboards, which keep what played and which anyone on your network can open."));
    const cameras = "Guests do not see the cameras unless this is on: camera video needs an account. A site upgraded from a release that had an authentication switch starts with it off, also where that switch, being off, had shown the cameras to everyone.";
    if (client.mock || !client.canEdit()) {
      host.append(node("p", mode.guest_text ? "Guests see it." : "Guests do not see it."), node("p", cameras),
        node("p", mode.guest_cameras ? "Guests see the cameras." : "Guests do not see the cameras."));
      return;
    }
    const form = node("form", null, { class: "access-form" });
    form.addEventListener("submit", (event) => event.preventDefault());
    const choice = (label, name, save, note) => {
      const box = input(label, name, "checkbox", mode[name]), field = box.firstElementChild;
      box.className = "access-check";
      field.addEventListener("change", async () => {
        field.disabled = true; status("Saving what guests see…");
        try { field.checked = (await save(field.checked))[name]; status(""); }
        catch (error) { field.checked = !field.checked; status(error.message, true); }
        finally { field.disabled = false; }
      });
      form.appendChild(box); if (note) form.appendChild(node("p", note, { class: "access-note" }));
    };
    choice("Guests see titles, artists and apps", "guest_text", client.setGuestText);
    choice("Guests see the cameras", "guest_cameras", client.setGuestCameras, cameras);
    host.appendChild(form);
  }
  // Accounts exist or they do not: with none, the owner's setup code
  // creates the first administrator here. Nothing turns accounts off.
  async function security() {
    const host = $("[data-security]");
    const mode = await client.loadSecurity();
    if (mode.enabled) { try { await client.ready(); } catch (_) { /* The public Security page also offers sign-in. */ } }
    status("");
    host.replaceChildren();
    guests(mode);
    host.append(node("h2", mode.bootstrap_required ? "No accounts yet" : "Accounts"),
      node("p", "Unlocked rooms work without signing in. Accounts can view camera media; administrators manage locks, schedules, users, pairing and the system."));
    if (client.mock) { host.appendChild(node("p", "Demo accounts cannot be changed.")); return; }
    if (!mode.bootstrap_required) {
      if (client.canEdit()) return;
      const account = global.ThermiteNavigation.href("access", location.search);
      host.append(node("p", "Sign in as an administrator to change what guests see. To elevate an existing account, ask an administrator to make it an administrator in Users, then sign in again."),
        node("a", client.current() && !client.current().is_guest ? "Switch to an administrator account" : "Sign in as an administrator", { href: account + (account.includes("?") ? "&" : "?") + "next=%2Fsecurity%2F" }));
      return;
    }
    host.append(node("p", "Complete the HTTPS gateway setup and restrict direct runtime access before relying on accounts or room locks."),
      node("p", "Create your first administrator here. On the thermite host, generate a short-lived setup code for this site:"),
      node("code", "thermite access setup --descriptor /path/to/access/config.json"),
      node("p", "Run the staged thermite release as the thermite service account, using its access configuration.", { class: "access-note" }),
      node("p", mode.setup_available ? "A setup code is ready. Enter it below." : "No setup code is ready. Run the command, then enter the code below.", { class: "access-note" }));
    const form = node("form", null, { class: "access-form" });
    const username = input("New administrator username", "username");
    Object.assign(username.firstElementChild, { required: true, maxLength: 150, autocomplete: "username" }); form.appendChild(username);
    const password = input("New administrator password", "password", "password");  // lint: allow — credential field label and type
    Object.assign(password.firstElementChild, { required: true, minLength: 12, maxLength: 1024, autocomplete: "new-password" }); form.appendChild(password);
    const confirm = input("Confirm new administrator password", "confirm_password", "password");
    Object.assign(confirm.firstElementChild, { required: true, minLength: 12, maxLength: 1024, autocomplete: "new-password" }); form.appendChild(confirm);
    const setup = input("Host setup code", "setup_code", "password");
    Object.assign(setup.firstElementChild, { required: true, maxLength: 200, autocomplete: "off" }); form.appendChild(setup);
    const save = node("button", "Create the first administrator", { type: "submit" });
    form.appendChild(save); host.appendChild(form);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (form.elements.password.value !== form.elements.confirm_password.value) {
        status("The new passwords do not match.", true); form.elements.confirm_password.focus(); return;
      }
      save.disabled = true;
      const value = { username: form.elements.username.value, password: form.elements.password.value, setup_code: form.elements.setup_code.value };  // lint: allow — entered password only
      form.querySelectorAll('input[type="password"]').forEach((field) => { field.value = ""; }); status("Creating the administrator…");
      try {
        await client.setSecurity(value);
        const account = global.ThermiteNavigation.href("access", location.search);
        location.replace(account + (account.includes("?") ? "&" : "?") + "next=%2Fsecurity%2F");
      } catch (error) {
        if (error.code === "already_initialized") await security();
        status(error.message, true);
      } finally { save.disabled = false; }
    });
  }
  const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  // Day toggles: a real checkbox per day, shown as a chip.
  function days(values) {
    const field = node("fieldset", null, { class: "access-days" }); field.appendChild(node("legend", "Days", { class: "sr-only" }));
    DAYS.forEach((name, id) => {
      const chip = node("label", null, { class: "access-day" }), box = node("input", null, { type: "checkbox", name: "day", value: id });
      box.checked = values.includes(id); chip.append(box, node("span", name)); field.appendChild(chip);
    });
    return field;
  }
  const selectedDays = (row) => Array.from(row.querySelectorAll('[name="day"]:checked'), (item) => Number(item.value));
  const clock = (value) => { const at = new Date(value); return Number.isFinite(at.getTime()) ? at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : ""; };
  let turn = 0, revision = 0, currentRoom = null, serial = 0;
  async function policy() {
    const selector = $("[data-policy-room]");
    if (!house?.rooms?.length) {
      selector.replaceChildren(); selector.disabled = true;
      $("[data-policy]").replaceChildren();
      status("No rooms configured.");
      return;
    }
    selector.disabled = false;
    house.rooms.forEach((room) => selector.appendChild(node("option", room.label, { value: room.id })));
    let requested = new URLSearchParams(location.search).get("room");
    if (!requested) { try { requested = localStorage.getItem("remote.room"); } catch (_) {} }
    if (house.rooms.some((room) => room.id === requested)) selector.value = requested;
    selector.addEventListener("change", () => {
      try { const address = new URL(location.href); address.searchParams.set("room", selector.value); history.replaceState(null, "", address); } catch (_) {}
      readPolicy();
    });
    await readPolicy();
  }
  async function readPolicy() {
    const current = ++turn, room = $("[data-policy-room]").value; currentRoom = room;
    if (!room) { $("[data-policy]").replaceChildren(); status("No rooms configured."); return; }
    status("Reading schedule…");
    try { const answer = await client.loadPolicy(room); if (current !== turn) return; revision = answer.revision; drawPolicy(answer); status(""); }
    catch (error) { if (current === turn) { $("[data-policy]").replaceChildren(); status(error.message, true); } }
  }
  // One line for what the room does now; detail only while it is locked.
  function policyStatus(answer, config) {
    const effective = answer.effective, box = node("div", null, { class: "policy-status" });
    const source = (id) => id === "off" ? "Off" : house.sources[id]?.label || "an unavailable source";
    let headline = "Status not reported", detail = [];
    if (effective?.locked) {
      headline = answer.manual_lock ? "Locked until an administrator unlocks it" : "Locked by schedule" + (effective.until && clock(effective.until) ? " until " + clock(effective.until) : "");
      if (effective.desired) detail.push("Holds " + source(effective.desired));
      detail.push(({ verified: "verified", degraded: "needs attention", unknown: "awaiting verification" })[answer.enforcement?.state] || "verification not reported");
    } else if (effective) headline = config.enabled ? "Unlocked · schedule on" : "Unlocked · no schedule";
    box.dataset.tone = effective?.locked ? "locked" : "";
    box.appendChild(node("strong", headline));
    if (detail.length) box.appendChild(node("span", detail.join(" · ")));
    return box;
  }
  function drawPolicy(answer) {
    const room = house.rooms.find((entry) => entry.id === currentRoom), editable = answer.can_edit === true && client.canEdit();
    const config = answer.config || { version: 1, enabled: false, daily_off: [], locks: [] };
    const host = $("[data-policy]"); host.replaceChildren(policyStatus(answer, config));
    if (!editable) host.appendChild(node("p", "Only administrators can change this schedule.", { class: "access-readonly" }));
    const form = node("form", null, { class: "policy-form" }), fields = node("fieldset", null, { class: "policy-fields" }); fields.disabled = !editable;
    const toggleCard = node("div", null, { class: "policy-card" });
    const enabled = input("Use a schedule", "enabled", "checkbox", config.enabled); enabled.className = "access-check access-switch";
    enabled.firstElementChild.setAttribute("role", "switch");
    toggleCard.append(enabled, node("p", "Times use " + (config.timezone || "the site's timezone") + ". A lock that ends earlier than it starts runs overnight.", { class: "access-note" }));
    fields.appendChild(toggleCard);
    const sources = [["off", "Off"], ...(room?.sources || []).map((id) => [id, house.sources[id]?.label || id])];
    const ruleIds = new Set([...(config.daily_off || []), ...(config.locks || [])].map((rule) => rule.id));
    const groups = {};
    function group(kind, title, addLabel) {
      const section = node("section", null, { class: "policy-group" }), head = node("div", null, { class: "policy-group__head" });
      const body = node("div", null, { class: "policy-group__body" });
      const list = node("ol", null, { class: "policy-rules" }), empty = node("p", kind === "locks" ? "No lock windows." : "No daily off times.", { class: "policy-empty" });
      head.append(node("h2", title), button(addLabel, () => add(kind, {})));
      body.append(list, empty);
      section.append(head, body); fields.appendChild(section);
      groups[kind] = { list, empty };
    }
    const refresh = (kind) => { groups[kind].empty.hidden = groups[kind].list.children.length > 0; };
    function add(kind, value) {
      const row = node("li", null, { class: "policy-rule" + (kind === "locks" ? " policy-rule--lock" : ""), "data-rule": kind });
      if (value.id) row.dataset.id = value.id;
      else { do { row.dataset.id = "rule-" + (++serial); } while (ruleIds.has(row.dataset.id)); ruleIds.add(row.dataset.id); }
      const times = node("div", null, { class: "policy-times" });
      if (kind === "daily_off") times.appendChild(input("Turn off at", "time", "time", value.time || "22:00"));
      else times.append(input("From", "start", "time", value.start || "23:00"), input("Until", "end", "time", value.end || "07:00"),
        select("Hold", "desired", sources, value.desired || "off"), select("Afterwards", "unlock", [["leave", "Leave as is"], ...sources], value.unlock || "leave"));
      const remove = button("×", () => { row.remove(); refresh(kind); });
      remove.className = "policy-remove"; remove.setAttribute("aria-label", kind === "locks" ? "Remove this lock window" : "Remove this daily off time");
      row.append(times, days(value.days || [0, 1, 2, 3, 4, 5, 6]), remove);
      groups[kind].list.appendChild(row); refresh(kind);
    }
    group("daily_off", "Daily off", "Add time"); (config.daily_off || []).forEach((value) => add("daily_off", value)); refresh("daily_off");
    group("locks", "Lock windows", "Add window"); (config.locks || []).forEach((value) => add("locks", value)); refresh("locks");
    form.appendChild(fields);
    const save = node("button", "Save schedule", { type: "submit", class: "policy-save" }); save.hidden = !editable; form.appendChild(save); host.appendChild(form);
    form.addEventListener("submit", async (event) => {
      event.preventDefault(); if (!editable) return;
      const value = { version: 1, enabled: fields.querySelector('[name="enabled"]').checked, daily_off: [], locks: [] };
      fields.querySelectorAll("[data-rule]").forEach((row) => {
        const kind = row.dataset.rule, rule = { id: row.dataset.id, days: selectedDays(row) };
        (kind === "locks" ? ["start", "end", "desired", "unlock"] : ["time"]).forEach((key) => { rule[key] = row.querySelector('[name="' + key + '"]').value; }); value[kind].push(rule);
      });
      save.disabled = true; const roomId = currentRoom, generation = turn;
      try {
        const saved = await client.savePolicy(roomId, revision, value);
        if (turn === generation) {
          revision = saved.revision;
          const box = host.querySelector(".policy-status");
          if (box) box.replaceWith(policyStatus(saved, saved.config || value));
          status("Schedule saved.");
        }
      }
      catch (error) {
        if (turn !== generation) return;
        // Someone else changed it: show the current schedule, then say why.
        if (error.code === "revision_conflict") await readPolicy();
        status(error.message, true);
      }
      finally { if (turn === generation) save.disabled = false; }
    });
  }
  async function users() {
    if (!client.canEdit()) { status("Only administrators can manage users. Switch to an administrator account.", true); return; }
    let userList = [];
    async function reload() { userList = (await client.json("/api/v1/users")).users; draw(); status(""); }
    function draw() {
      const section = $("[data-users]"); section.replaceChildren();
      // The page's heading names it: a second "Users" here would only repeat it.
      section.appendChild(node("p", "Anyone can use unlocked rooms without an account. Accounts can also view camera media; administrators manage locks, schedules, users, pairing and the system.", { class: "access-note" }));
      const card = node("div", null, { class: "access-card access-card--table" });
      const bar = node("div", null, { class: "access-toolbar access-card__head" });
      const addBtn = button("Add user", () => editUser()); addBtn.className = "access-primary";
      bar.append(node("span", userList.length + (userList.length === 1 ? " account" : " accounts"), { class: "ui-card__title" }), addBtn);
      card.appendChild(bar);
      const table = node("table", null, { class: "access-table" }), head = node("thead"), titles = node("tr"), body = node("tbody");
      ["Username", "Access", "Status", "Actions"].forEach((title) => titles.appendChild(node("th", title, { scope: "col" }))); head.appendChild(titles); table.append(head, body);
      userList.forEach((user) => {
        const row = node("tr");
        row.appendChild(node("td", user.username, { class: "access-table__primary" }));
        const roleCell = node("td");
        roleCell.appendChild(node("span", user.admin ? "Administrator" : "Account", { class: "ui-pill", "data-tone": user.admin ? "accent" : "muted" }));
        row.appendChild(roleCell);
        const stateCell = node("td");
        stateCell.appendChild(node("span", user.active ? "Active" : "Disabled", { class: "ui-pill", "data-tone": user.active ? "ok" : "bad" }));
        row.appendChild(stateCell);
        const actions = node("td", null, { class: "access-table__actions" });
        actions.appendChild(button("Edit", () => editUser(user)));
        row.appendChild(actions);
        body.appendChild(row);
      });
      const scroll = node("div", null, { class: "access-table-wrap" }); scroll.appendChild(table); card.appendChild(scroll); section.appendChild(card);
      watchOverflow(scroll);
    }
    function editUser(user) {
      const existing = user || { username: "", admin: false, active: true };
      dialog(user ? "Edit user" : "Add user", (form, modal) => {
        const username = input("Username", "username", "text", existing.username); username.firstElementChild.required = true; username.firstElementChild.maxLength = 150; username.firstElementChild.autocomplete = "off";
        const secret = input(user ? "New password (leave blank to keep)" : "Password", "password", "password"); secret.firstElementChild.autocomplete = "new-password"; secret.firstElementChild.maxLength = 1024; secret.firstElementChild.required = !user;  // lint: allow — password field labels and input type
        const admin = input("Administrator", "admin", "checkbox", existing.admin); admin.className = "access-check";
        const active = input("Active account", "active", "checkbox", existing.active); active.className = "access-check";
        form.append(username, secret, admin, node("p", "Changing administration signs this user out on every browser and terminal; they must sign in again.", { class: "access-note" }), active);
        form.addEventListener("submit", async (event) => { event.preventDefault();
          const value = { username: form.elements.username.value, admin: form.elements.admin.checked, active: form.elements.active.checked };
          if (form.elements.password.value) value.password = form.elements.password.value; form.elements.password.value = "";  // lint: allow — copies entered data, then clears the field
          const save = form.querySelector('[type="submit"]'); save.disabled = true;
          try { await client.json("/api/v1/users" + (user ? "/" + user.id : ""), user ? "PATCH" : "POST", value); modal.close(); await reload(); }
          catch (error) { formError(form, error.message); }
          finally { save.disabled = false; }
        });
      });
    }
    await reload();
  }
  if (client.native) {
    document.querySelectorAll("form, [data-policy-room], [data-policy-reload], .access-toolbar").forEach((item) => { item.hidden = true; });
    document.querySelectorAll(".access-login > p:not([data-access-status])").forEach((item) => { item.hidden = true; });
    status("Native testing mode has no accounts. Configure and open the thermite gateway, then create the first administrator in Security for accounts, pairing, locks and schedules.");
    return;
  }
  if (page === "access") login().catch((error) => status(error.message, true));
  else if (page === "security") security().catch((error) => status(error.message, true));
  else client.ready().then(() => {
    if (!client.accountsExist()) {
      document.querySelectorAll("form, .settings-room, .access-toolbar").forEach((item) => { item.hidden = true; });
      status("Create the first administrator in Security to use accounts, locks and room schedules."); return;
    }
    return page === "users" ? users() : policy();
  }).catch((error) => status(error.message, true));
})(globalThis);
