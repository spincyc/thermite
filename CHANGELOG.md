# Changelog

## 0.1.0.dev0 — Unreleased

The portable application remains a development build. Its version and verified
file manifest identify an exact release. Private sites pin that release;
`init`, explicit upgrades and retained releases preserve configuration and
rollback. The unified deployment workflow uses a separate committed private site.

- `thermite tui` now works against a site's opt-in plain-HTTP Guest port
  (`--url http://HOST:13600` or bare `--url HOST:13600` without `--ca-file`)
  with no certificate or login, matching the Guest web UI: Home and Remotes
  only, same-origin `Origin` header on Node POSTs, and never sending a
  credential or silently downgrading an explicit `https://` URL.
- A room's `hdmi_switch` now accepts optional `off_input` to choose which
  switch input is parked on Off (overriding the default `receiver_input` or
  `matrix_input`), and post-receiver switches with multiple non-receiver inputs
  sharing a receiver audio-return input (e.g. a switch-local streamer plus
  `matrix_input`) now enforce forward HDMI-loop prevention via `forbids` on the
  receiver audio-return input instead of overwriting a single `requires` value.
- Post-receiver HDMI switches with receiver audio return now enforce
  bidirectional HDMI-loop prevention in routing lifecycle (`forbids`):
  returning the switch to `receiver_input` (for a receiver-local source or
  Off park) waits until the receiver is verified off or off its audio-return
  input before switching.
- Added the `yoke_ywp` integration for Yoke USB-over-Ethernet endpoints over
  YWP/1 UDP multicast (`239.121.111.107:9753`, ADR 0023 transmitted-bytes
  HMAC-SHA256 using `$OPENHAB_SECRETS/yoke-psk`) and generic `usb_endpoint`
  routing on `routing.sources.<source>` (controlled consumer) and
  `routing.rooms.<room>` (producer) with exclusive lifecycle claiming,
  automatic unpair on release, room-policy conflict checking, diagnostics,
  and topology reporting.
- HDFury VRROOM (`vrroom_telnet`) now supports 2-output matrix mode
  (`config.vrroom_telnet.mode: matrix`), rendering independent
  `<id>_tx0_input` and `<id>_tx1_input` Items driven with `set inseltx0` and
  `set inseltx1` and checking both `RX0` and `RX1` for idle nightly reboots.
- A room's `hdmi_switch` can now sit downstream of its `receiver` via
  `receiver_input`: matrix sources route through `matrix_input` directly to
  the display (using `receiver.input` as an HDMI audio-return leg when set,
  or bypassing the receiver when omitted), receiver-local sources route
  through `receiver_input`, and Off parks the switch back on `receiver_input`
  so external receiver routes keep passing through.
- Fixed nondeterministic ordering of USB matrix consumer paths in routing
  lifecycle compilation (`seen_usb_matrices` set iteration) that could cause
  the rendered `conf/` digest to differ between `thermite test boot` and
  `thermite upgrade` when a room spans multiple USB matrices.
- `thermite logs` prints every Thermite service's log as one list, merged
  by time: the runtime's openhab.log with its rotations, and each other
  service's journal. `--since` and `--until` take `1h`, `today` or
  `2026-11-21 14:00`; components (`runtime`, `gateway`, `events` ...),
  `--level`, `--grep`, `-f` and `--json` narrow and shape it, and secrets
  print as `***`. `thermite logs --sandbox` (with `--userdata DIR` for a
  sandbox started with its own) replaces `thermite sandbox logs`.
- `thermite bugreport` collects what `thermite version`, `status` and
  `history` say, the last day of logs and the system's facts into one
  owner-only archive, with secrets as `***`.
- A command that reads the running installation (`status`, `history`,
  `logs`, `bugreport`, `device`, `pair`, `reboot`, `cameras`, `version`)
  runs on a server with `--url ssh://[USER@]HOST[:PORT][/SITE]`, over SSH,
  with its output and exit status here. `THERMITE_URL` names that server by
  default. `tui`, `remote`, `handheld` and `access` take it as their
  gateway, an https URL as it is or the host of an `ssh://` one, and
  `thermite tui` then opens a selected site's installed gateway before
  `https://thermite:13601`.
- The verbs say the same thing the same way:
  - `thermite check [house|build|lint]` replaces `thermite validate`
    (`check house`) and `thermite lint` (`check lint`). It runs every step
    it is given, even after one finds a problem, unless the house file is
    invalid. It exits 1 for a problem in the site's files, the house
    file's included, and 2 only when it cannot check: a wrong switch, or
    a file missing or unreadable.
  - `thermite status` takes in `thermite health`. Plain status adds the
    runtime's checks (Things, Items not NULL or UNDEF, thermite's rules
    enabled, add-ons) and the installed gateway's services to its
    problems. It reads Things as installation readiness does: a device
    offline or not initialized is a warning (`warnings` in `--json`) and
    a Thing configuration error a problem. `status --runtime` (with
    `--sandbox` or `--runtime-url URL` for another runtime), strict
    about every Thing as health was, and `status --installation` run the
    checks alone; the installer's last check is `status --installation`.
  - `thermite rollback --restore-state` replaces `thermite revert`.
  - A device is a positional DEVICE: `matrix-settings DEVICE` replaces
    `--device ID`; `pair` with no DEVICE lists every Sony TV's pairing and
    `pair DEVICE --status` reads one (`--check` before).
  - `--state` is `--state-dir` for `status` and `history` and
    `--state-file` for `remote`, `tui` and `handheld`;
    `--runtime-token-file` is `--token-file` for `install`, `upgrade` and
    `cameras`; `cameras --url` is `--runtime-url`.
  - `--yes` gives `upgrade`, `uninstall` and `rollback` their one approval
    up front; it is refused with `--purge` and `--restore-state`, which ask
    you to type the installation root. An upgrade whose selected release
    predates `--yes` in its host phase stops before the pin commit, with
    the site and host unchanged.
  - `--json` is new on `check`, `matrix-settings`, `reboot`, `pair` and
    `sandbox status`, and on the dry runs `install -n`, `upgrade -n`,
    `uninstall -n` and `rollback -n`; every `--json` prints one line.
  - The old verbs and spellings warn on stderr and work until the next
    release.
- A WiiM speaker that follows another in a multiroom group reports what
  its group's leader plays in the metrics (Listening, Speakers and What
  played), not idle. A follower reads stopped while its leader plays.
  Each WiiM gains read-only Group ID and Group Leader Items from the
  status it already polls; the activity feed leaves them out.

- A room whose display is not cabled to the HDMI output it names no
  longer shows the source that output is switched to. An HDMI matrix
  confirms a switch of an output with nothing on it all the same: the
  AVPro confirmed every switch of the output a house file named for its
  TV while the TV was on another. A matrix that reports each output's
  hot-plug (BK-808 `allconnect`, AVPro `GET OUT<n> HPD`) now has a
  read-only Switch Item per output, `<id>_output<N>_hotplug`, defined once
  for both in `oh_integrations._hotplug`. When two reads in a row, a
  minute or more apart, find no display on a room's output while every
  device the room powers reports on, its Source is unknown, and the remote
  says "no display on output N" and asks you to check the cable and the
  output the house file names. One read the matrix drops, a display
  waking, or a room that is off never counts. An AVPro SET counts as
  answered only by a line naming the input it sent, not by a route from
  before or one another controller made.
- A room's Source rides out one read its matrix or HDMI switch misses. A
  BK-808 leaves its Items UNDEF for one poll many times a day, and each
  time the rooms it feeds showed an unknown Source and a readback
  problem. Such a room now keeps showing the input read before until the
  next read, a second read that finds nothing, or one and a half polls,
  whichever comes first; then its Source is unknown as before. An input
  read before the room's last choice is never kept, so it never confirms
  a choice, and nothing but the Source and its readback problem waits.
- A VRROOM whose web page hangs can restart by itself, by day as well:
  give it `reboot: when_hung`, or `nightly_and_when_hung` for both. Once
  its web page has missed five polls in a row while its telnet port still
  answers, thermite restarts it as soon as each room that shows it is
  Off, at most once an hour. Only a device whose integration can tell
  when it hangs, and that a room lists as its `hdmi_switch` or `usb`, can
  opt in. Its last reboot says `by: hung`; `thermite reboot` lists it as
  restarting when hung, `when_hung` in `--json`.

- An AVPro HDMI matrix keeps its one telnet session through the 30-second
  diagnostic reads. A reply that misses its window, now 500 ms rather than
  150 ms, ends that cycle's reads. `GET OUT0 VS` then clears the late reply
  from the session instead of a reconnection. A matrix that answered late
  had been given a new session every 30 seconds, and an AC-MX-44X locked up
  (TCP 23 closing at once) after about 900 of them.

- A room whose HDMI switch the master matrix does not feed, such as an
  AVPro output in front of a TV, names that switch when it does not
  answer. The remote then says which device has no current report, not
  "waiting for device diagnostics".

- A room can set `edid_by_source` for individual HDMI matrix sources.
  Its EDID stays on the source's input while the room uses that feed,
  including when another room selects the same source. When the room
  leaves, the remaining viewer's EDID or the configured idle EDID returns.
- A room with separate HDMI matrix outputs for its screen and receiver can
  set `hdmi_audio_scaler` by source. Selecting a computer can now send
  audio-only to the receiver while the screen keeps its own video route.
  Other sources and Off restore the matrix's configured scaler.
  `thermite matrix-settings --apply` skips the routing-controlled scaler.
- Signal & audio follows explicit audio forks (`audio_link`), keeps known
  audio endpoints visible when their wiring is unknown, and follows the
  confirmed synced route even when the source name stays the same. Passive
  observers can qualify ports and zones; ambiguous device pairs are refused.
  Every hop reports its measurement coverage. Formats, link status, EDID
  capabilities, settings and track metadata have distinct meanings. Missing
  telemetry, malformed replies, no signal, silence, stale data and readings
  from a different input no longer collapse into one "Unavailable" label.
  Values without acquisition times stay age unknown, and old readings cannot
  become current after switching routes or losing the connection.
  Native VRROOM and projector observations share their existing control
  connection; the WiiM's track metadata never claims a measured optical format.
- A routed room may say what a source's signal carries to it
  (`routing.rooms.<room>.carries.<source>`): `display` for a picture alone
  (a computer whose sound stays with it), `audio` for sound alone, both
  where it is left out. A display source's path leaves out the room's
  `audio` device, which plays none of it: the Signal diagnostics, the
  remotes' Topology and `thermite device` label such a path "display only"
  ("audio only" the other way), and the device is not required while the
  room shows that source. `audio_input` names the input of the room's
  `audio` device its route feeds (optical, for a streaming amplifier on
  its HDMI switch's audio out). While the room shows a source of picture
  alone and the device is on that input, what it plays with no track
  named is no sound: the boards and the checks read it idle, and the
  remotes' Listen shows Nothing playing with Play off, as a soundbar's
  silent TV input; until the room's Source or the input is first read,
  what it plays is unknown rather than sound. An amplifier so fed no
  longer shows Playing while its desk shows a computer.
- The remote's room information reads at a glance now. A room's devices are
  a line each, its name with what it is beside it and what of the room it
  drives (Screen, Volume) as a badge, instead of a two-column table with a
  row of two cells per device. Signal & audio drops its five tables and
  their repeated Report/Value/Age headings for the same arrangement in the
  browser and the terminal: a reading is a line, its label and its value,
  under the name of the device that reports it, whose readings' age is said
  once, and stale values and ages say so; what a device did not report, or
  what is unavailable, is one quiet line naming the readings rather than a
  row each. Each of the five groups (current video, current audio, the
  configured path, EDID capabilities, processing and settings) closes to
  its heading, which counts the readings it holds; the two current ones
  stay open, and the choice is kept. In the terminal a click on a group's
  heading opens or closes it, `d` again shows all of the signal and then
  less, and the panel beside the remote takes the height the groups need.
- An AVPro Edge AC-MX-44X HDMI matrix (`avpro_telnet`) can restart
  nightly too, as its own web page's Reboot button restarts it: `SET RBT`
  over telnet restarts its controller with its routes kept, and its web
  server is then sent the network module's restart (`c s reboot`). It
  answers again in about 20 seconds, and Control4 reconnects by itself. A
  new `<id>_reboot` Item, commanded `reboot`, sends it; until the matrix is
  read again 30 seconds later no read or switch is sent, and its outputs
  are UNDEF. `SET RST` and the web page's factory reset are never sent.
  Nothing the matrix reports shows an output in use, so it restarts only
  while each room that shows one of its outputs
  (`routing.rooms.<room>.hdmi_switch`) is Off, and `generate` refuses
  `reboot: nightly` on a matrix no room shows. A matrix whose telnet port
  and web page have already stopped answering cannot take the command:
  the nightly restart heads off such a lockup, and does not cure one.
- A rule of Thermite's that was switched off in the runtime's own pages
  stayed off through every restart and install, and nothing reported it:
  the device it reads or drives just went quiet (a room showing "Source
  unknown", for one). `thermite health` now fails on a disabled Thermite
  rule and names it, and every install, upgrade and rollback switches
  Thermite's rules back on just before its final health check, as does a
  rerun with nothing to change. Rules made in the runtime's own pages are
  left as they are.
- The gateway runs in the pinned Python image too
  (`thermite-access.service` is now a quadlet), so nothing of an
  installed release depends on the host's Python. Commands run from a
  release (`access bootstrap`, `setup`, `reset-admin`, `audit`) run in
  the gateway's container with `sudo podman exec`, as
  `docs/installation.md` shows, and need the gateway running. The
  previous application installed over this layout is refused and rolled
  back: use `thermite revert`.
- An upgrade that drops a unit it had enabled (as the next one does for the
  policy worker and the callback relay) no longer fails while setting the
  installed version aside with "sync: error opening '.../links/...partial': No
  such file or directory". The upgrade rolled back cleanly; run it again.
- Site schema 1 is retired. A site whose `thermite-site.json` says version 1
  (the older layout, which committed its generated `conf/`, `metrics/` and
  `deploy/`) is refused by name by `thermite check`, `install`, `upgrade`,
  `init --upgrade` and every other command that reads the site, before anything
  is stopped or changed. Commit 8557d79cffa6 is the last that reads it:
  `thermite upgrade --config DIR --revision
  8557d79cffa6859daa499843aa824b404fc37c25` rewrites the manifest as version 2,
  and a plain `thermite upgrade` continues from there. `thermite rollback` to a
  site commit from before the version-2 manifest is refused by name as well (it
  was refused before, as pinning another release); to run that commit's house
  again, commit its `instance/` and `versions.json` on top of HEAD. A site at
  schema 2 sees no change: the same install steps and commands, and the same
  generated files. See docs/packaging.md, "Retired site schema".
- For contributors: `make check-static` runs a linter (ruff) and a
  type checker (mypy) over the Python, with the tools pinned by hash
  in requirements-static.txt; the Check workflow requires it. A
  device, a room and the house file are typed (`Device`, `Room`,
  `HouseFile` in lib/oh_inventory.py), so a misspelt key in a checked
  module is found before a test runs. `make check` is as it was.
- The policy worker and the Sonos callback relay run as containers of
  the pinned Python image (`thermite-access-worker.service`,
  `thermite-access-callbacks.service`, quadlets in
  `/etc/containers/systemd`): read-only root, no capability, the service
  account's UID and GID. Their Python environment is built by the image
  at each install, without a network, from wheels the install first puts
  in the site's `build/sandbox/downloads/wheels/` and checks against the
  hashes in `lib/requirements-site.txt`; a host without a network is told
  the directory and the command that fills it on another machine. A
  distribution upgrade that changes the host's Python no longer stops
  schedules, locks and Sonos callbacks. The gateway itself,
  `thermite-access.service`, still runs on the host's Python: after such
  an upgrade run `thermite install --config /srv/site --restart-runtime`.
  An install commits only after it has seen both containers running the
  new release, and `thermite health` has a `Gateway:` line for the three
  services. A container's journal lines all have one priority: filter by
  text (`journalctl -u thermite-access-worker.service -g
  '^(WARNING|ERROR|CRITICAL) '`), not with `-p warning`.
- `thermite check` writes nothing. It validates the house file, builds
  `conf/`, `metrics/` and `deploy/` in memory from it, the host file and
  `versions.json`, and lints the site. It no longer generates into the
  site's ignored `conf/`, so a file an earlier version left there
  neither stops an upgrade nor is removed by one:
  `thermite generate --check` names it and `thermite generate --prune`
  removes it. `thermite validate` builds in memory too and reads no
  `conf/`: its `--conf` is gone, and a missing or stale `conf/` is
  `thermite generate --check`'s to report. The sandbox and a boot check
  run by hand still read `conf/`: run `thermite generate` first. A
  generated configuration that disagrees with its house file is now
  refused by every verb that builds one.
- With `--house FILE`, a theme file or IR profile the house names is
  read from beside FILE, not from the selected site's `instance/`.
- An upgrade that changes the openHAB pin no longer fails at random.
  openHAB's own update removes its bundle cache, and the first start
  after it could leave the add-ons installed and never started (eleven of
  twenty such starts when counted), so the upgrade failed its readiness
  wait and rolled back. The installation now gives userdata that has no
  cache an empty cache directory before the first start, and openHAB then
  installs everything with one server. A fresh install and an upgrade
  that keeps its cache are unchanged. When the add-on repository step
  empties the cache for a repaired binding, its line now names every
  bundle that could not stay.
- The docs site has a page of every key the house file may have:
  what it holds, what it is for and what reads it, `routing` included
  (house-file.html, linked from Get started). It is made from the
  declaration `thermite validate` checks the file against, so it
  names every key the file takes and none it refuses. The same
  declaration is published as a JSON Schema, house.schema.json, which
  an editor can check the file against as you type. `thermite
  validate` says what it said before; `version: true` is now refused,
  where it used to pass as 1.
- Two of a device's problem messages named openHAB; they say thermite:
  "is not paired or refuses thermite" and "answered in a way thermite
  does not understand", on the remotes, in `thermite device` and on
  the Devices dashboard.
- On a phone, the rows of a source's lock menu and a room control's
  buttons on Remotes are 44 px tall, as the other controls are. The
  last messages that spoke of "authentication" say "access settings"
  or accounts, and System writes "thermite host" in lower case.
- `thermite generate --prune` now removes a stale CEC, IR, HEOS or Sonos
  rule: these four generated rules were written without the generated
  header, so prune took them for your own files. The next
  `thermite generate` rewrites each of them once.
- `thermite validate` and `thermite generate` say plainly when a device
  lists an interface thermite does not have yet (`adb`, `relay`,
  `telnet`, `androidtv_shieldtv`): the name is accepted and nothing is
  generated for it, so nothing commands the device through it. The note
  changes no exit status.
- An install no longer carries the runtime's own page entry, and
  `thermite health --installation` no longer requires it: an install's
  pages always go through the gateway. The upgrade removes
  `automation/js/thermite_entry.js` and its helper from the runtime's
  configuration; a house whose own rules need no JavaScript also stops
  installing that add-on. The sandbox, which has no gateway, keeps the
  entry and the pages' direct mode. The house file's `access:` key is
  gone: remove it before upgrading (`thermite check` names it).
  `thermite remote` uses a runtime directly only with `--native` or
  `--sandbox`.
- `thermite access stage` is removed, with the `handoff.sh` and
  `activate.sh` it wrote: they installed the gateway's units outside
  the installation's manifest. `thermite install` and `upgrade` stage,
  migrate and start every gateway release; there is no separate
  staging or activation command.
- `thermite deploy` is removed. A deploy is a step of `thermite
  install`, `upgrade` and `rollback`, which ask once and record what
  they do. The step no longer asks a second time or writes its own
  start and end lines to the journal: `thermite history` is the
  record, and `journalctl -t thermite-deploy` shows nothing new.
- The web remote no longer sends the preview's sample house to every
  phone. The fakes behind `?backend=mock` (the sample house, its
  music library, Home's sample alerts, the sample pairing and the
  demo account) are files of their own (`*-mock.js`) that a page
  downloads only when opened with `?backend=mock`; `thermite remote
  --mock` loads them the same way. Home's and Remotes' scripts are
  about 39 kB smaller (9 kB as sent, compressed).
- The clients say "accounts" where they said "authentication":
  Security is "Accounts and access" on Home and in the menu. Where
  no account exists yet, Cameras points to Security to create the
  first administrator instead of asking to sign in.
- `make check-browser` opens every page of the example house in the
  system's Chromium, as a phone (390x844) and as a desktop
  (1440x900), behind the gateway's Content-Security-Policy header,
  and fails on a policy violation, an error, a page that scrolls
  sideways, a control under 44 px on the phone, or anything painted
  under the bar. It installs nothing and is not part of `make
  check`; it skips, saying why, without Chromium or with Node.js
  older than 22. The nightly Boot workflow runs it.
- The web remote on a phone: a room that is off says so and what to
  tap, where it showed an empty space; every control is at least
  44 px for a thumb (the bar's Watch/Listen switch and menu, source
  bubbles, Site's table heads and zoom, and the buttons, fields and
  weekdays of Room settings, Users and Account); the source strip
  and Site's tables show a chevron where more is out of sight; Site,
  Users and Account no longer repeat the bar's title in a heading;
  the Users table fits the screen; and "Not connected" on Home stays
  on one line.
- Install and upgrade validate the house file before commissioning
  the gateway's callbacks, as every other reader of it does; a house
  file with problems no longer reaches the runtime's settings first.
- `instance/host.yaml` is read as the house file is: unquoted text
  that the versions of YAML read differently (`no`, a port written
  with a leading zero, a date), a tag, and a key written twice are
  refused with the line and what to write. Nothing is read
  differently than before; `thermite generate` writes nothing from
  a host file it refuses, and `thermite upgrade` stops before it
  changes the site or the host.
- The Android TV and HEOS binding repairs are installed by `thermite
  install`, `upgrade` and `rollback` for every house that uses the
  binding, checked after the start, and recorded in the installed
  manifest; an install that would run the unrepaired binding rolls
  back. Nothing is installed by hand any more, and the maintenance
  programs under `lib/oh_androidtv_patch` are gone. The first install
  of a repair on a runtime that ran the unrepaired binding clears
  openHAB's bundle cache, so that start takes longer.
- openHAB's add-on files are pinned. `versions.json` lists, under
  `addons`, the files each add-on needs and their SHA-256; an install
  fetches and verifies them before it stops anything and openHAB
  installs its add-ons from a repository inside its own state, so a
  start downloads nothing. A private site must copy the `addons`
  entry from Thermite's `versions.json` into its own before
  upgrading, or the upgrade refuses and says so. `thermite sandbox
  fetch --pin-addons [ADDON ...]` writes the entry after a change of
  the openHAB pin or for a new add-on. A host without network access
  installs from a copy of `build/sandbox/downloads/addons`.
- Dashboards: on Devices, **Last problem** says which problem the
  remotes still show, in their words ("Does not answer", "Is busy"),
  where it read "Still shown" for any; it reads "Still shown" only on
  an installation whose exporter does not name the problem yet. A
  **Device** variable beside **Room** keeps the table, the Things not
  online and the commands to the devices you choose, and the link
  `thermite device ID` prints opens the board on that device and its
  room (`?var-room=…&var-device=…`).
- node_exporter runs as its own account, `thermite-node` (UID/GID 9000,
  one below the service account; `metrics: node_exporter_uid` in
  `instance/host.yaml` chooses another), no longer as `thermite`: with
  all of `/` mounted it could read every secret store of the runtime
  state. The access services' metrics directory `runtime/textfile` is
  now `2775` with `0644` files and is the only part of the runtime
  state mounted for it. The upgrade creates the account and stops
  before changing anything if 9000 belongs to another account. The
  account stays after uninstall, rollback and revert; `userdel
  thermite-node` removes it.
- Dashboards on a phone: the marks of service starts and deploys are
  always drawn and have no switches, which took a row above the first
  panel; Usage's opening note is short enough to read in full, where a
  phone showed its first line.
- Dashboards: Devices shows how the commands devices took ended, and
  whether a device's problem is one that holds now.
  - **Commands by outcome** counts the commands thermite's scripts took
    for the devices of the chosen rooms, an hour a bar: acknowledged or
    sent in green, refused or busy in amber, did not arrive in red,
    effect unknown in grey, dropped by the rule itself in slate.
    **Commands by device** lists each device that took a command in the
    selected range with how many, how many were not taken and the mean
    time to an outcome.
  - The **Problem** column is **Last problem**, and reads "Still shown"
    where it read "Reported": the remotes show what a device's last
    failed read or command met until the device takes a command, however
    long ago its cause went. A new **Reads** column says what holds now:
    whether the device answers thermite's own reads, the reading the
    "Cannot be read" check is made of. Reads that fail put a device
    among those in trouble at the top.
  - **Alerts firing** on House health says that it counts every firing
    alert, so it can be higher than the app's Home, which leaves out
    alerts another firing alert explains.
- Dashboards: a bar or a heatmap cell counts every event exactly once.
  - The bar charts on Switching & remotes and Host, and **Time to
    switch**, missed an event that fell between two bars' samples: one
    in 120 on the bars, one in 30 on the heatmap, and every schedule
    boundary, which happens on the hour. The newest bar could show 2
    for one event in its first two minutes. Both are exact now, and a
    service's restart inside a bar is still counted through.
  - **Waited before giving up** counts give-ups from the remotes'
    reports of them, not from the waits they sent along (at most 16 of
    each kind a report), and shows no mean wait where none was sent.
  - The histogram of those waits (`thermite_client_wait_seconds`) has
    bounds at 7.5 and 8.5 s in place of 8: a bound on the remotes'
    8-second timeout put every give-up in the bucket that ends at 16.
    Its `le="8.0"` series ends with this release; no dashboard or rule
    read it.
  - Devices: **Offline since** reads "Not in the last week" for a Thing
    that was online at no time in the week, where it said "Over a week
    ago".
- `thermite device ID` shows everything about one device in one place.
  What it is: its label, room, kind and address, the interfaces that
  observe and command it, the Things and Items generated for it, and the
  rooms' sources that pass through it. What watches it: each reading
  that says whether it answers, each health check and when a room needs
  it, or plainly that nothing does. What holds now: each reading's value
  and age, each check's state, the alerts about it, its problem in words
  with when it last read clear, its commands by outcome and what routing
  failed at it. Where to look next: its log lines, board and Things,
  filled in. See
  [look at one device](docs/installation.md#look-at-one-device).
  - The first two parts need only the house file. What holds now is read
    from Prometheus on the server; elsewhere the verb says that part
    needs the installation. It decides nothing itself: a missing reading
    is unknown, and while Prometheus does not answer the verb says so
    and exits 2. `--json` prints the same facts as data.
  - New series `thermite_device_problem_info{device,room,kind,code}`: the
    code a device's problem Item holds, one of its own codes or `other`.
- `gateway: {listen: [...]}` in `instance/host.yaml` chooses the
  addresses the HTTPS application binds, so a host with an address on
  a guest network need not serve sign-in there. Loopback is always
  bound as well. Unset, it listens on every IPv4 interface as before.
  The gateway's service descriptor is version 3 (`listen` replaces
  `bind_host`).
- `thermite access reset-admin --descriptor FILE --user NAME` recovers
  from a lost administrator password. Run on the host as the thermite
  service account, with the gateway running or stopped, it sets a new
  password on an existing account and makes it an active
  administrator. That account's sessions and tokens end; no other
  account, lock, setting or pairing changes; the security audit
  records `user.reset_admin`.
- Authentication is no longer a mode. Accounts exist or they do not,
  and what a guest (a client with no account) may do is settings of
  their own, each an administrator's on the Security page and none
  moving another: "Guests see the cameras" (new, off), "Guests see
  titles, artists and apps", and each room's lock.
  - Camera snapshots and live video now need an account unless "Guests
    see the cameras" is on. After this upgrade no guest sees the
    cameras, also on a site where authentication was off and so showed
    them to everyone: create the first administrator on Security
    (`thermite access setup`), then sign in or turn the setting on.
  - Nothing else changes on upgrade. Where authentication was off,
    guests keep titles, stored schedules are kept but disabled and
    manual holds released, since none applied, and existing accounts
    can sign in again; where it was on, settings and locks stand.
  - Nothing turns accounts off, and the gateway starts without an
    administrator.
  - `GET /api/v1/security` answers `bootstrap_required`,
    `setup_available`, `guest_text` and `guest_cameras`; `POST` only
    creates the first administrator; `/api/v1/me` has no
    `auth_enabled`. A `thermite tui` of an earlier release on another
    computer must be upgraded to reach this gateway.
- The gateway, its worker and the callback relay no longer see the
  runtime state (openHAB's userdata, tokens, pairings); only the
  directory their metrics are written to.
- Every service now has a memory ceiling (`MemoryHigh=` and
  `MemoryMax=`); docs/service-account.md lists them with their basis.
  A service near its `MemoryHigh` is slowed, not killed.
- The production Karaf console no longer keeps openHAB's published
  password. The first install or upgrade makes a random one in
  `/etc/thermite/karaf-password` (root only); read it with `sudo cat`
  when you want the console. Do not edit or remove the file. A
  developer sandbox keeps the stock password.
- Grafana's container is given only its own admin password, no longer
  the directory that also holds the monitoring API token.
- Messages that told you to run `make openhab-test`,
  `make openhab-deploy` or `make openhab-sandbox-stop` now name the
  thermite command: `thermite test`, `thermite test boot`,
  `thermite install`, `thermite sandbox stop`.
- `thermite-atv-restart.path`, `thermite-metrics-restart.path` and
  their services are removed. They restarted the Apple TV helper, the
  exporter and Grafana after a deploy changed them, and every deploy
  now runs inside an install transaction that stops and starts all of
  Thermite. `thermite status` no longer lists them.
- `/etc/thermite/units.json` is gone: the installer recognizes its
  unit files by the digests in `/etc/thermite/installed.json`. The
  upgrade removes the file, and `thermite revert` puts it back with the
  version that wrote it. A unit file that matches neither the manifest
  nor what the site renders stops the run, as before.
- An installation from before the install engine (one that has
  `/etc/thermite/units.json` and no `/etc/thermite/installed.json`) is
  no longer upgraded in place: `thermite install`, `upgrade`,
  `rollback`, `uninstall` and `revert` print the missing-manifest
  recovery, which keeps the state and ends in `thermite install`.
- Terminal remote and installer: a light now says its state by its
  shape as well as its colour (● on, ○ off, ◐ switching, ! a problem,
  ? not confirmed, ◌ not connected), so it reads with `NO_COLOR`, on a
  console of 16 colours and in the focused row. On, switching and a
  problem have colours of their own in 256-colour terminals, where
  switching, a problem and the hotkeys were one colour. Without
  colour the focus is reverse video, where it was only bold.
- Home shows the house's firing alerts above its rooms: one sentence
  for what is firing, then each alert with its severity in a word,
  what it is, and its room, device and check by name; it opens to the
  full text and how long the alert has fired. A room an alert is about
  is marked in Home's list of rooms. Home reads the alerts when it is
  shown and every half minute while it is, for a Guest as for anyone;
  there is no toast and no sound.
  - "Nothing is firing." appears only while monitoring is evaluating
    its rules. When monitoring is stalled or does not answer, or the
    gateway does not, Home says that alerts cannot be read.
  - Alerts a viewer is not shown are counted: "and 2 more that are not
    shown here. An Admin sees those about the house as a whole."
  - `?backend=mock&alerts=firing` (also `admin`, `hidden`, `house`,
    `stalled`, `silent`, `unreachable`, `unanswered`) shows each state
    on the sample house.
- Health: which readings say whether a device answers is derived in one
  place, and a device none covers is named instead of passed over.
  - `thermite validate` prints a note (no problem, same exit status;
    `notes` in `--json`) for a device an interface commands with nothing
    reading whether it answers, and for a device with an address and no
    reading at all. The header of `prometheus.yml` lists the same.
  - A source commanded over the matrix's CEC had no check. It has a
    `thing` check on the Thing its keys go through, which is the Thing
    that must be ONLINE for its rule to send a key.
  - `<id>_online` is exported as `thermite_item_value{point="online"}`
    and shown as Ping on Devices. A `network_ping` Thing is no longer in
    `thermite_thing_online`: it is ONLINE while nothing answers its
    address. A ping is a reading and never a check.
- The house file is read as what it says. Unquoted text that the
  versions of YAML read differently is refused with its line and what
  to write, which is usually the same text in quotes: `on`, `off`,
  `yes` and `no` (true and false until now), a number with a leading
  zero (`010` was 8), `12:30` or a hardware address made of digits
  only (one number in base 60), a date, and number forms such as
  `1_000` and `1e5`. A key written twice in one mapping, of which the
  last was silently kept, is refused naming both lines. Nothing is
  read differently than before: a file either loads as it always did
  or is refused, and `thermite upgrade` refuses it before it changes
  the site or the host.
- More house files of the wrong shape are a message and exit status 2
  instead of a traceback: text or a null where routing lists its
  sources (with a BK808 matrix), `zones:` with nothing after it on a
  Denon or Marantz receiver, and a house with rooms and no `devices`.
- A command refused because another was still running in its room now
  says so, and that it was not sent. A request refused because one
  address had too many open at once, or because it arrived too
  slowly, says that it was not taken and to try again. These said
  "The action could not be completed." and "The access service could
  not answer."
- Remotes: what has failed stays on the screen for as long as it
  lasts, where it was a message that left after two seconds.
  - While the house is not heard, the alert line says "Not connected
    to thermite. Reconnecting…" and every light keeps its place and
    loses its colour. Home shows no source and says the same above its
    rooms, in place of its own "Live room reports unavailable".
  - A source that was chosen and sent but never reported by the room
    is named as not confirmed until the room reports something else or
    another choice is made.
  - A device's problem is said in words after its name ("Example Tv
    does not answer"), in the alert and in the activity log, from the
    house's own table of problem codes; the log no longer says "Device
    control unavailable" for every one.
  - The terminal and the handheld remote show the same sentences in
    their alert line.
  - In the terminal and on a handheld remote, while the house is not
    heard every light is one mark of its own (◌ in the terminal) in no
    state's colour: none says on, off or switching from a reading that
    is no longer current. The terminal's Home shows "Unknown" for each
    room. A source that was chosen and never confirmed has a "?" on
    its own bubble.
- A page left open across an upgrade now replaces itself. `thermite
  generate` gives the pages' files one build and writes it into every
  page; the gateway repeats the build of the pages it serves on each
  event stream, and a page that hears another build than its own
  reloads, once for each build, so the installed phone app needs no
  reload button. If the reload brings the same page again, the page
  says once that it could not load the new version and asks to be
  closed and opened again. Remotes and Pairing no longer read their
  own files again every minute, a check that could not see an upgrade
  behind the gateway.
- Alertmanager is removed; the gateway's alert feed was its only
  reader. Port 13612 stays unused. `metrics: alertmanager_port` in
  `instance/host.yaml` is no longer accepted.
- Alerts are no longer sent anywhere: they are for the thermite app's
  Home to show, from the gateway's feed. ntfy and the notification
  adapter are removed (units, images, ports 13613 and 13614, which stay
  unused), with the Phone delivery tile, the ntfy row on System and the
  alerts that only watched delivery. `metrics: ntfy_port` and
  `notifications_port` in `instance/host.yaml` are no longer accepted.
- The gateway serves the house's firing alerts at `GET /api/v1/alerts`,
  read from Prometheus on this machine: catalogue text and house ids
  only, inhibited alerts held back, and a `monitoring` state that tells
  an empty list from monitoring that is not answering or not
  evaluating. Alerts about a room or a device go to everyone who may
  read the site; alerts about the house as a whole to whoever may read
  System.
- `thermite revert` and the rollback of an unfinished transaction put
  the runtime token, Grafana password, runtime credentials and gateway
  profile back in the site the command names. After the site directory
  had been moved they recreated the old directory, wrote copies of
  those files there and left the site's own as the upgrade wrote them.
- The recovery printed for a missing or damaged
  `/etc/thermite/installed.json` now works. Its last step, `thermite
  install`, had refused for ever while `/srv/thermite` held state, and
  the steps before it did not name the boot links in
  `multi-user.target.wants`, the AppArmor licence file or
  `/etc/thermite/units.json`. The install now takes up the state that
  stayed, and the printed text names every path to move aside.
- Only one command at a time runs an install transaction for a site. A
  second `install`, `upgrade`, `uninstall`, `rollback` or `revert`
  started while one ran had found its transaction open and rolled it
  back under it. It now names the command in progress, its process and
  when it started, changes nothing and exits with status 1, and
  `thermite status` reports the transaction as in progress
  (`in_progress` in `--json`).
  - SIGTERM and SIGHUP (a `kill`, a shutdown, a dropped SSH session) no
    longer end the run wherever it stands. A root command still running
    is waited for, then an open transaction is rolled back in the same
    run with `sudo -n`. With sudo's default, terminal-bound credentials
    a hangup cannot authenticate: the transaction stays open until the
    command is run again, so run an upgrade over SSH inside `tmux` or
    `screen`. Ctrl-C is unchanged.
  - From the moment a transaction begins, the run validates sudo's
    credentials every minute, so the commit or rollback after a long
    native wait does not ask for the password again.
- A house file of the wrong shape is now always a message and exit
  status 2, never a traceback. `devices:` with nothing under it is
  refused ("devices must be a list of devices; write `devices: []` for
  a house with none"), and a list or a mapping where `routing` names a
  device or a source is reported as not being one. `thermite remote`,
  `thermite control4` and `thermite cameras` now validate the house
  file like every other verb and refuse one with problems; `reboot`,
  `pair` and `matrix-settings` print those problems as `generate` does,
  each after the file's name. One loader reads the house file for all
  of them, and a test changes every value of the example house in turn
  to hold that.
- Commands: every command a device's rule takes is recorded when it
  ends. openHAB's journal has one line for it, `command device=<id>
  item=<Item> command=<value> outcome=<outcome> code=<code> ms=<n>`, a
  warning unless the device took it; see
  [trace a command](docs/installation.md#trace-a-command).
  - `<id>_problem` now exists for every device a rule commands and holds
    one of eight codes (`unreachable`, `no_answer`, `refused`, `busy`,
    `not_ready`, `auth`, `protocol`, `other`), each with fixed words,
    until the device takes a command again. The gateway passes the code
    through; it no longer answers "Device control unavailable" for
    every problem.
  - A device's problem is not a health check: it stays on `<id>_problem`
    until the device takes a command, so it would alert long after its
    cause had gone. A device its rule reads (Sony TVs and projectors,
    Apple TV, AVPro and Vrroom matrices) has a `reads` check instead,
    "Cannot be read": failing while the rule's own reads meet
    `unreachable`, `no_answer`, `auth`, `protocol` or `other`, over with
    the next read that answers, unknown while the rule asks the device
    nothing. A device whose rule only sends is checked by its Thing and
    control port. New series
    `thermite_device_read_ok{device,room,kind,integration}`.
  - Metrics count each device's commands and the time they took by
    outcome: `thermite_device_commands_total` and
    `thermite_device_command_seconds_total`.
  - A routing step's `exc=` names a `native_*` code where it printed
    `Error`.
- The switch that selects a site is spelled `--config`. `--site` is no
  longer documented or shown in help; the launcher still takes it, for a
  release from before this one that checks a version it has put back.
- A switch must be spelled in full. `thermite lint --confi DIR` had been
  accepted and the directory ignored, so the command ran against
  whichever site the working directory or `THERMITE_SITE` selected; it is
  now refused as an unrecognized argument, like any shortened switch of
  any verb.
- Thermite's own commands for a site (a health check after a rollback,
  a revert, the Apple TV and Control4 helpers) say `--config`, the
  documented switch, where they still said `--site`.
- Two tests no longer fail by chance: one took a pairing code's digits
  in a log line's clock reading for a leak, and one gave a loaded host
  0.07 seconds to answer.
- Dashboards: every chart uses the six documented colours, and the
  panels that misled on real data are corrected.
  - A failure draws red, a warning amber and a plain measure tan on
    every chart; Grafana's own palette, which could draw an error green,
    is gone. Label values that reached the reader raw (`probe_failed`,
    `web locks_timeout`) are words.
  - The seven bar charts on Switching & remotes, and btrfs errors on
    Host, count each event once: a bar is the events of its own hour.
    They plotted a rolling hour at every step, so 16 source changes
    summed to 481.
  - **Since yesterday evening** and **Switch time by room** cover 18:00
    yesterday to now. Grafana had ignored their range and shown the
    dashboard's.
  - House health has two rows of tiles that stay readable with Grafana's
    menu docked, **Needs attention now** right under the house's tiles,
    and the alerts firing on the first screen; its usage timelines moved
    to Usage. **Phone delivery** reads "No subscribers" in amber while
    nobody is subscribed, instead of a green "Last delivered".
  - Devices lists devices in trouble first, then those needed now;
    **Offline since** is that of the Thing offline longest; one timeline
    of every room each for sources, power and speakers replaces a panel
    per room; **Room**, at the top, keeps the dashboard to the rooms you
    choose. On a phone the device, its Thing and its port come first.
    Tiles and rooms link to the dashboard that says more.
  - Switching & remotes: **Waited before giving up** is a table of
    give-ups and mean waits (the chart read a constant 15.6 s for a real
    8 s); the policy worker's passes and its oldest locked-room check
    have a chart each.
  - Host: **Metrics textfiles age** shows the three access services'
    files against the 120 seconds after which their metrics count as
    stopped, without the deploy file's age of hours.
  - openHAB runtime: the busiest topics and rules are tables; the Things
    timeline shows the 12 that were away longest; **Thread pool use**
    leaves out the pool that is busy by design.
  - Usage: a bar of time is full at the whole selected range, not at the
    largest bar, and rooms where no speaker played are left out.
- A first `thermite install` that rolled back can be run again. It had
  refused with "Thermite's files are installed here, but
  /etc/thermite/installed.json is missing or damaged": the rollback left
  the install engine's own `/srv/thermite/.transaction/` and, once native
  preparation had run, `runtime/deploy/service-account.json`. The receipt
  is now part of what a transaction sets aside and puts back, so the
  rollback of a first install leaves only `.transaction/`, which no
  longer counts as an installation.
- An install transaction now commits only after `thermite health
  --production --installation` passed. A failing check had been reported
  and the new version committed all the same, with exit status 0; it now
  rolls back in the same run, as documented (exit status 3 or 4). Device
  warnings still never fail the check. Because the check runs just after
  the start, `--installation` now gives add-ons, monitoring, Music
  Assistant and the web entry the `--settle` window (120 seconds by
  default) that Things still initializing had: it polls while any of them
  fails and reports what still fails when the window ends. A Thing
  configuration error fails at once, and `--settle 0` takes one snapshot.
- The gateway no longer lets one address hold all of its requests. One
  peer (an IPv4 address or an IPv6 /64) has at most 40 requests in
  flight, its 8 event streams among them; its next is answered 429 while
  other peers are served. Before, 100 connections that sent a head and no
  body made every other request a 503.
  - A request whose body has not arrived 10 seconds after its head is
    answered 408, and a connection whose peer acknowledges or reads
    nothing for 30 seconds is dropped. Event streams are not cut by
    either.
  - Each refusal logs one rate-limited warning: `peer_busy` or
    `body_overdue` with the peer's digest.
- A command waits at most 8 seconds for its rooms' and devices' locks
  and is then refused 503 `runtime_busy`, never sent late. Before, it
  queued behind a slow device call for as long as that took, after its
  client had given it up.
- A test holds the gateway's cap on one address's event streams to the
  alert that reads it: a cap lowered below a browser's six HTTP/1.1
  connections would have kept ThermiteRemoteStarved from ever firing.
- Alerts: a device that fails while its room uses it stays that room's
  failure. A room's devices were required only while its source readback
  named a source that uses them, and a device that stops answering takes
  the readback with it, so its check stopped being required and
  ThermiteCheckFailing never fired.
  - A room that no longer reports its source keeps the one it last
    reported, for three days at most (`thermite:zone_source`). One that
    reports Off needs none of its devices from that moment, and one not
    read since Thermite started needs none either.
  - ThermiteControlUnknown ("A room in use cannot be read") fires per
    required check with no reading for ten minutes and carries its room,
    zone, device and check, as ThermiteCheckFailing does. It had fired on
    control health as a whole, named nothing, and fired whenever an idle
    room's devices slept. A room's source check is required only while
    the room is in use, and a room's unread checks are held back while
    one of its checks is failing.
  - `thermite:check` gains `scope`: `control`, or `monitoring` for
    Prometheus's scrapes, node_exporter's reading of systemd and Grafana.
    Monitoring checks no longer count against control health or fire
    ThermiteCheckFailing: a failed scrape is ThermiteScrapeFailed's,
    which now watches Prometheus's own job too, and the others are
    ThermiteMonitoringBroken's.
  - ThermiteServiceMetricsStale, a warning: the gateway, the policy
    worker or the callback relay is running but has not rewritten its
    metrics textfile for five minutes.
- Terminal remote: every button of a remote can be pressed from the
  keyboard. In Watch's remote pane `n` and `N` move the focus to the
  next and previous button and Space presses it; the arrows stay the
  D-pad and Enter OK. Before, 130 of the 249 buttons across the remote
  layouts needed the mouse, and the help described a Tab and Space that
  did something else.
  - A remote taller than its pane draws its keys on one row each. Where
    rows are still hidden the pane says **PgUp/Dn scroll**, and a button
    the focus moves to is scrolled into view. In an 80 by 24 terminal
    three of the fourteen layouts still scroll (eleven did, one hiding
    51 rows, with no hint).
  - A key the installer's terminal fails on is said in its status line
    and the installer goes on; it ended the installer before. The
    terminal refuses, at start and by name, a controller that lacks a
    method it calls.
  - `thermite remote --help` shows an HTTPS `--url` example; the plain
    HTTP one it showed is refused.
- Remotes: a device remote's labelled keys are laid out in their columns
  again. The gateway's Content-Security-Policy dropped the inline style
  that carried each group's column count, so every group was one column
  and a TV remote's number pad was twelve full-width keys.
  - A message (toast) on a phone or tablet opens below the bar, clear of
    an iPhone's status bar; the bar had covered its title.
  - `?choose=<source>` in a Remotes address is honoured only with
    `?backend=mock`, so no link can switch a room.
  - Cameras, Site, Pair devices and Remotes no longer ship the header,
    links and theme button that the shared frame replaced and hid.
- A refused deploy names the site by its own path instead of one site's
  private directory.
- Command line: `--config DIR` (or `--site DIR`) now means the private site
  in every verb and action. The `access` service actions (`serve`, `worker`,
  `callbacks`, `verify`, `migrate`, `setup`, `bootstrap`, `prune`, `audit`,
  `music-tidal`) name their release's service descriptor with `--descriptor
  FILE` instead of `--config FILE`. `access audit`, `access prune` and
  `access music-tidal` could not run: the launcher took their descriptor for
  the site, as it did for any service action after `-qv`. An upgrade writes
  the gateway's units with the new switch; each unit runs its own release's
  program, so a rollback or revert keeps the old pair.
- A nightly workflow, Boot, generates the example house and runs `thermite
  test boot` on it, so generated configuration is loaded into the pinned
  openHAB every night, which the tests never do.
- The copies in `web/remote/` of the files `thermite generate` writes itself
  are checked against the example house's and are current again: `house.js`
  has `speakers` and `speakerRooms`, `activity.json` each Item's `power`.
  `python -m tests.test_remote_samples --write` rewrites a stale copy.
- Tests: `tests/generated_output.sha256` records the SHA-256 of every file
  `thermite generate` writes for the example house, a house for each
  integration and a routed house. `make check` fails, naming the files,
  when a change alters them; `python -m tests.test_generated_output
  --write` rewrites the record, and `--out DIR` writes the files to compare
  two commits.
- Network shares: `shares:` in `instance/host.yaml` names SMB/CIFS and NFS
  shares that Thermite mounts, such as the NAS that holds the Music
  libraries. Install, upgrade, rollback, revert and uninstall handle them
  like Thermite's other units; `/etc/fstab` stays the owner's.
  - Each is a native mount unit in `thermite.target`, read-only unless
    `writable`, `nosuid`, `nodev` and `nofail`, with a 30-second mount
    timeout. One on a named server waits, at most 60 seconds after the
    network is online, for that name to resolve
    (`thermite-share-gate@<server>.service`), so a NAS whose name resolves
    late is still mounted at boot and a missing one never holds it up.
  - An SMB share's login is asked for once and kept in the site's ignored
    `var/`; the install copies it, root's alone, to `/etc/thermite`. Its
    files belong to the `thermite` account.
  - Install adds `cifs-utils` and the NFS client to the packages it checks
    for a host with shares, and both ISO images ship them.
  - A declaration with a bad name, path, server or version, a mount point
    outside `/mnt` and `/media`, shared or nested, or one another unit
    already mounts is refused before anything stops. See
    [network shares](docs/installation.md#network-shares).
- Music: a host whose `instance/host.yaml` has `music:` runs Music
  Assistant 2.10.12, pinned by digest, as `thermite-music.service` in
  `thermite.target`. Install, upgrade, uninstall, `status` and `health`
  handle it like the other containers; a host without `music:` gets nothing
  of it.
  - It runs as the `thermite` account with no capabilities, on the host's
    network, with its state in `runtime/music/` and the named libraries
    mounted read-only and never relabelled.
  - Each start pins its API to 127.0.0.1 and its streams to every address
    on Thermite's ports in `settings.json`, keeping every other setting; a
    new state sets up no providers of its own. The native firewall table
    closes the API's port to the LAN too.
  - An upgrade that changes its image copies its state aside first, since
    Music Assistant cannot downgrade; one that removes `music:` removes the
    unit and keeps the state. `thermite generate --prune` removes its
    generated units from `deploy/`.
  - A private site pins it in its own `versions.json`; generating refuses a
    `music:` host whose site does not.
  - [Music](docs/music.md) covers mounting the libraries, the ports, AirPlay's
    timing without PTP, and backups.
- Music, the gateway's half: on a host with `music:`, the gateway drives
  Music Assistant for thermite's pages at `/api/v1/music` (the speakers and
  what they play, search, browse, an album's, artist's or playlist's page,
  queues, play (shuffled, or an album or playlist from one of its tracks),
  transport, volume, grouping, cover art and an event stream), with a
  device command's locks
  and trail for each speaker and its group. The policy worker claims Music
  Assistant for thermite, renews its token and keeps its providers and
  libraries; an Admin signs it into TIDAL from the gateway or with
  `thermite access music-tidal`.
- Metrics: speakers have what displays have. Each WiiM or Sonos speaker
  the remotes' Listen controls keeps its playing state as a
  `thermite_item_value` with `point="playing"`: 2 while it plays a track,
  1 while it plays sound no track names (a soundbar's TV audio, line-in),
  0 while idle, paused or stopped, and unknown while it does not answer
  or a Thing of it is not online.
  - A Sonos Arc on its TV input reads as playing whatever its TV sends,
    and a TV that is off may keep its link open with silence. While its TV
    audio format reads `noSignal` or `silence` and it names no track, the
    Arc is idle: on the boards, in the checks, and in the remotes' Listen,
    where its room had shown Playing, whatever Music Assistant says. Its
    Play key there resumes Music Assistant's queue, where it had paused
    the TV input; without Music it is off, as in the Sonos app.
  - Its Thing, and its control port where one is probed, are checks of
    its own room. They are required while it is in use: it played in the
    last 30 minutes, or was playing when it stopped answering (for up to
    a day). A speaker that stops answering mid-track fires
    ThermiteCheckFailing until it answers again; an idle one that sleeps
    never does. A routed room's `audio` device is checked for both, so
    while its room uses it and it plays, a failure of it shows twice.
  - House health gains **Speakers ready**, how many answer, and
    **Listening through the day**, each room's speakers playing, playing
    TV or line-in, or idle.
  - Devices shows each speaker's playing beside its room's power and
    source, and counts it as needed now while it is in use.
  - Usage gains a Listening row: the same timeline and **Where listening
    time went**, the time each room's speakers played a track. A house of
    speakers alone, with no routed rooms, now shows what played and its
    listening there.
- Remotes, web and terminal, is one remote for watching and listening.
  One Watch | Listen switch (`Y`), on Home and Remotes alike, chooses the
  rooms their lists hold: Watch the rooms with a screen, with their
  sources; Listen the rooms with speakers (a routed room's own, then each
  room of speakers alone: a WiiM or Sonos under `control` that no routed
  room owns), each saying what plays there. On the web it is two icons, a
  screen and a note, on Remotes beside the room's name. The choice is
  kept, the same on both pages; a room of one kind alone, opened from a
  link, brings its kind. Watch is the remote it was.
  Listen shows the room's speakers, what the chosen one plays and its
  controls, and a lock on a routed room locks the speakers it owns.
  Watch's volume caption names the room's speaker and opens it in Listen.
  A speaker Music Assistant cannot reach, that reports nothing itself,
  says "Not answering" rather than "…". A locked room's padlock has its
  own column, between the room and its source, and a room's light (on,
  off or a problem) follows its source: in Remotes at the row's right
  edge, the source right-aligned against it. Home's light shows a room
  whose source cannot be read in the problem colour.
- Music, on Listen: TIDAL and the NAS libraries on the Sonos and WiiM
  speakers, alone or grouped: search, browse and the queue (a sheet, or
  the right column on a wide screen), with Play now, Play next and Add to
  queue. An artist, album or playlist opens as a page over the tab it was
  found on, and Back returns there: an artist's top tracks, albums, EPs
  and singles, compilations and similar artists; an album's or playlist's
  tracks, an album's by number, with Play, Shuffle and Play from here; a
  track leads to its album and its artists. Transport, position and
  volume; grouping that says why a speaker
  could not join, and which Music Assistant was asked to group but has not
  confirmed; and an Admin's TIDAL sign-in. A Guest kept from free text
  sees no titles, covers or library. Every screen of the terminal remote
  now gives CJK, emoji and accented text the columns a terminal draws it
  in.
- A speaker, on Listen: each WiiM or Sonos speaker or streamer under
  `control`, routed by a room or not, with or without Music Assistant:
  - what plays: title, artist and album, the service, its length and format;
  - the transport keys, volume, mute and input;
  - in Info, its power and settings by section: play mode, EQ and its
    preset, bass and treble, loudness, subwoofer, surround and height
    levels, night and speech modes, and the status light, as each device
    has them; then what it reports about itself.
  A setting shows only while the device reports it and where it applies.
  A change shows at once until the device reads it back. Guests may use it
  without signing in.
  - A WiiM now reads its album, length, service, sample rate and bit depth,
    and controls its play mode, EQ, EQ preset, subwoofer level and status
    light. It also reports its firmware, a waiting update, its temperatures,
    its remote's battery, internet and subwoofer, polled every 60 s on a
    second Thing. The activity log leaves out the readings that drift with
    every poll.
  - A WiiM Mini, a new `audio_streamer` kind, gets the same controls with
    the inputs it has (Wi-Fi, Bluetooth, line in) and without the subwoofer
    and temperatures it lacks. A WiiM's `model` is now `Amp Pro` (kind
    `streaming_amp`) or `Mini` (kind `audio_streamer`); `generate` refuses
    any other model, or a kind its model is not. An audio streamer counts
    as its room's sound wherever a streaming amplifier does: listening
    levels, and the locks of a room routed there.
  - A Sonos Arc or Amp reads back its sound settings, and an Amp's remote
    no longer offers TV audio.
  - The gateway takes a speaker's commands at
    `POST /api/v1/devices/<id>/commands`, each checked against the device's
    actions and the locks of the rooms it serves. A room owns its `audio`
    device and the soundbars and streaming amplifiers in its own room. When
    any room that owns the device is locked, the gateway refuses the command
    (`device_locked`). A locked room that only shares the device refuses
    just what would disturb what it shows.
- What is playing: each device whose integrations report it gets two
  Items, `<id>_playing_app` and `<id>_playing_title`. A rule joins them
  from those reports:
  - a SHIELD: the app on screen, named from its package, and the title its
    Google Cast session sends, with the series, season and episode
    (newly read);
  - a Cast receiver: its app and title;
  - a Sonos or WiiM player: its track and artist while it plays.
  A home screen, the screen saver or a device that reads off counts as
  nothing playing. A value that goes away is kept for 15 seconds, so a
  cast session's brief drops do not flicker.
  The web and terminal remotes show what a room's source plays: under the
  source bubbles, under each room's name, and after the source on Home.
  Guests see it only while Guests may see titles.
  The exporter keeps it as `thermite_playing_timestamp_seconds`, the
  time of each reading, with app and title labels and the routing zones
  showing it. The Usage dashboard gains **What rooms played**, one row
  per title a room showed through the day, and a table of everything
  played, with its rooms, first and last reading and time played.
- Nightly reboots: a device with `reboot: nightly` in the house file
  restarts each night at the house file's `reboots: {time: "HH:MM"}`
  (03:00 without it), one device at a time, from the screen back to the
  sources, two minutes apart. Only devices thermite can restart without
  cutting their power can opt in: an HDFury VRROOM over telnet, and a
  Denon or Marantz receiver over its own HEOS CLI (`heos://system/reboot`,
  which restarts at least its network module). A device is restarted
  only while it answers and is idle: a receiver with every zone off, a
  VRROOM whose input has no signal, as its web page reports, or whose web
  page has hung, which the restart cures. Thermite
  then waits up to 5 minutes for it to stop answering and answer again,
  and logs each outcome. `thermite reboot DEVICE` restarts one now past
  the same checks and reports how it went; `thermite reboot` lists each
  device's last reboot.
  - An OREI UKM-404 USB matrix (`ukm404_http`) can opt in too. It is sent
    `set_system_reboot`, which is what its own web page's Reboot button
    sends, and it keeps each port's host. Nothing it reports shows a port
    in use, so it restarts only while every room whose USB ports it
    switches is Off; `generate` refuses `reboot: nightly` on a matrix no
    room lists. That restarts its controller, in about half a second, but
    not the network module in front of it, which keeps answering, so its
    Items cannot show the restart: thermite listens on the matrix's
    console (TCP port 8000) from before the command, sending nothing, and
    counts it back once the console prints `initialization finished!` and
    its ports still read a poll later; it skips a matrix whose console does
    not open. Its
    `<id>_reboot` Item writes through a write-only channel
    that sends nothing for any other command. In the read-only copy that
    channel shares the ports' poll, and the read-only copy now guards the
    Items of every channel that was write-only, since openHAB's HTTP
    binding refreshes a channel's poll after any command to it.
- A new critical alert, ThermiteThingStuck, fires for each device Thing
  that openHAB has left neither online nor offline (unknown, initializing
  or uninitialized) for fifteen minutes: one whose binding failed as
  openHAB started, which a restart of thermite-openhab.service brings up,
  or whose settings are wrong. A device asleep is offline and does not
  fire it. When nine HTTP Things stayed unknown for 30 hours after
  openHAB's YAML loader lost its start-up race, nothing said so: the one
  house-wide incomplete-telemetry alert was already firing for another
  device.
- `thermite upgrade --revision` takes a commit hash abbreviated as `git log
  --oneline` prints it. GitHub sends only whole hashes, so the upgrade
  fetches the official branches and resolves the abbreviation among them;
  one no branch holds stops the run before anything changes, where the
  fetch failed and the run then claimed a retained site commit and
  offered to resume the same failing command. A stopped run now says a
  site release commit is retained only when it made one, and its Resume
  command names the fetched commit in full.
- `make check` runs the tests in parallel, one worker process per CPU, in
  about a minute where it took over five on a four-core host; `make check
  JOBS=1` runs them serially, as before. A worker keeps to one test class
  while that class has tests left, so each class sets up once per worker,
  and classes start longest first by the durations of the previous run,
  kept in `.scratch/test-durations.json`. Failures print as `unittest -q`
  prints them, in discovery order. `thermite package` and `thermite docs
  export --with-code` run faster: they scan each file for credentials once
  rather than once for every check of the same files, and the docs site
  draws each size of terminal once; what they write is unchanged.
- An upgrade prints one line per stage. Fetching the application,
  preparing its Python environment and pinning it in the site are stages
  of their own, whose git, pip and validation output shows only on
  failure (or with `-v`); the site update no longer prints advice meant
  for a manual `thermite init --upgrade`. Within the transaction, a stage
  no longer prints a "[ .. ]" line before its mark: that line now comes
  only before a sudo password prompt, and none when sudo still holds the
  password. The install engine's JSON replies and the gateway helper's
  output stay hidden unless they fail: the earlier change that kept only
  the engine's warnings showed its replies too. The room table shows only
  when the room is short, or with `-v`, and the gateway's verified URLs
  and trust certificate only on a first install, or with `-v`.
- Grafana updates the House health board again. Its uid changed from
  `thermite-house` to `thermite-house-health` on 2026-11-04, and Grafana,
  whose file provisioning may not delete a board, could never save
  house.json under the new one: it logged "deprecatedInternalID ... is
  already in use" every 30 seconds and kept its stored board as it was
  before. The board is `thermite-house` again.
- The terminal remote shows "Rooms through the day", the House board's
  timeline: `h` on Home or Remotes, or the link below Home's rooms, opens
  one row per room with its confirmed source over the last 24 hours (a
  source in tan with its name, Off in slate, Unknown in grey, a dot for no
  data) and, for the room chosen with Up and Down, its latest runs. It
  reads a new gateway endpoint, GET `/api/v1/history/rooms`, when it opens
  and every minute while open, and operates nothing. The gateway answers
  from the house's own Prometheus on loopback with the board's own
  queries, which the compiled contract names (`history`); no client
  chooses a query. Guests, Members and Admins read the same answer, as
  they read the same sources from the event streams; the plain-HTTP Guest
  listener does not serve it. Without an answer from Prometheus it is 503
  `history_unavailable`. Gateway request metrics count it as route
  `history`.
- "Rooms through the day" no longer names a source the room did not
  report for a few minutes after Prometheus restarts. Prometheus marks no
  series stale across its own restart, so a value's series that ended
  kept its last sample for up to five minutes beside the one that
  replaced it, and the board summed the two: Unknown beside a source read
  as the source numbered one lower, and an Off beside an Unknown read as
  Unknown. The House and Usage boards now take the larger, a value the
  readback did report.
- An upgrade whose openHAB start loses a start-up race in openHAB 5.2.3's
  YAML loader recovers instead of rolling back after the 15-minute
  readiness allowance. The race (a `ConcurrentModificationException` in
  its log) leaves Things built without their channels' item types; the
  HTTP binding then polls nothing and those Things stay UNKNOWN until
  openHAB restarts. Native readiness now counts such a Thing as a known
  first-start symptom, and its one reviewed restart repairs it. Only the
  symptoms' own Things time that restart: another device going on and off
  line no longer holds it off.
- A rollback whose sudo prompt goes unanswered no longer goes on to the
  engine, nor says Thermite stays stopped: it says nothing was rolled
  back and the transaction stays open, perhaps with the new version
  running, for the next run to roll back. Only the engine's own stuck
  rollback says Thermite stays stopped; when the engine did not run to
  its end, it may be.
- Install, upgrade and rollback output stays behind each numbered stage's
  spinner: the install engine's steps, image pulls and the native firewall
  commands no longer print their output (systemd's "Created symlink" and
  the like) unless they fail. The engine's warnings, such as a target that
  would not start, still show. A rollback, the record of it in history, the
  old version's health, and the release cleanup after a commit run as
  numbered stages too, continuing the run's numbers, instead of printing
  each command.
- The activity feed shows free text as it is (a title, an artist, an app,
  a playback state, a TV's audio format) where it said "Value hidden".
  Titles, artists, apps and audio formats already reached clients as text;
  playback states, players and transport replies now do too, up to 192
  printable characters without a sensitive word, instead of a keyed hash.
  Guests see it all, unless an Admin turns off "Guests see titles, artists
  and apps" on the Security page (PUT `/api/v1/security/guests`); a Guest's
  stream then carries none of those Items, a Guest's read of one is refused,
  and open Guest streams reopen without them. The setting is on by default,
  is audited, and binds only while authentication is on.
- The remotes' activity feed no longer lists every Item's first report
  after openHAB starts (a change from NULL), which filled it at each
  upgrade with "Reported" lines nobody caused. Nor does it list a reading
  losing its value while the power it needs reads Off, as a TV's input,
  volume and mute do in standby: the power's own "Reported: Off" says it.
  A reading that loses its value with its device on is still Unknown. The
  feed and the metrics take that power from one place,
  `oh_integrations.powered()`.
- A reading with no value is no longer called unavailable, which claimed a
  communication failure it could not know. While the power it needs reads
  Off, its device's or its receiver zone's, it is
  `thermite_item_device_off`: a TV in standby has no input, volume or mute.
  Otherwise it is `thermite_item_unknown` (was `thermite_item_unavailable`):
  not reported yet, or not answered; Thing status and the checks say which.
  "Rooms through the day" shows a room with no readback as Unknown. A
  receiver's integration names each zone's power through a new optional
  `powered_by(device)` hook; a device with one power Item needs none.
- A locked room with a passive display (`passive: true`) is now verified
  once everything else on its route reads back, and the policy page says
  so. It used to stay degraded ("needs attention") for as long as it was
  locked, since the display can never be read. The display is still
  reported, as `passive_endpoint:<id>` in the status's `limitations`, and
  a change on the rest of the route still degrades it and is put back.
- The policy worker saves a locked room's status only when it changes, or
  every 10 s, as intended, also while a repair waits out its backoff. A
  status then differed from the last at every pass in how many seconds
  the repair still waited (`retry_seconds`), so it was saved again each
  time. The saved count still ends when the repair is due.
- The warmed openHAB userdata `thermite test` boots from is named after
  the add-ons and settings `addons.cfg` asks for, no longer its whole text,
  so rewording an add-on's reason no longer rebuilds it and downloads the
  same add-ons again. Templates warmed before this are built once more.
- The remotes notice a dead event stream. The gateway's heartbeat, sent
  after 5 s without a frame, is now a data frame that a browser shows to
  the page, where it used to be a comment a browser hides. The web remote,
  the terminal remote, the pairing page and the handheld bridge reconnect
  a stream that has shown nothing for 15 s, and a page shown again (the
  iPhone app back from the background) reconnects at once if its stream
  has been silent that long. Each reconnection's snapshot now replaces
  what the remote knew: a value the gateway does not have shows as
  unknown, where it used to keep its value from before the gap. A room
  command or lock switch the gateway has not answered after 15 s (All off:
  30 s; a pairing request: 15 s) is aborted and the remote says it may
  still take effect, where it used to wait for ever. Client telemetry no
  longer counts while a page is hidden, nor a wait that spanned a hidden
  page. A page that hides sends its counts as a keepalive request and keeps
  them until it is answered; it used to send a beacon and forget them once
  the beacon was queued, so they were lost if it never arrived.
- `thermite_policy_reconcile_age_seconds` stays while a locked room's lock
  cannot be held (`unavailable`), and keeps growing until the worker
  verifies the lock again. It used to vanish then, so Switching & remotes'
  "Oldest locked-room check" left out exactly the rooms whose locks were
  not being checked, and the age started again from 0 once the lock was
  held, though nothing had verified it.
- Every series the exporter and the remote gateway write is now read
  somewhere. The Devices board lists the Things that are not online and in
  what status, so a sleeping device (Offline) reads apart from one whose
  binding or settings are wrong (Uninitialized); the series is now
  `thermite_thing_status_info`, after `thermite_thing_status`. The openHAB
  runtime board shows how long the runtime takes to answer the exporter's
  REST reads, against the 8 seconds after which it counts as not
  answering, and how old the thingHandler pool's last sample is. Switching
  & remotes shows the gateway's requests in flight against its limit of
  100, how long event streams last before they end, the runtime changes
  the gateway takes and the frames it sends to remote pages, and, among
  event stream failures, streams that fell behind and were sent a fresh
  snapshot and failures of the gateway's own feed from the runtime.
  `thermite_openhab_endpoint_up` is gone: `thermite_openhab_up` reads 0
  when either REST read fails, and the exporter's log says which.
- A routing zone's source Item names its zone in Prometheus:
  `thermite_item_info` and `thermite_item_unknown` of `loc_<zone>_source`
  carry `zone`, as `thermite:check` and the routing series do. They had only
  `room`, and a room may have two zones, such as a receiver's zone 2 at a
  desk: a check joined with its source on `room` found both of the room's
  sources, which Prometheus refuses. Join a check and its source
  `on(zone)`.
- A matrix port whose command got no answer now stops only that port. A
  BK-808 output or EDID input, a UKM-404 device port and an AVPro output
  each declare themselves `independent` in their integration, since each
  request names its one port; an unknown outcome on one quarantines it
  alone, across a reload, until a read of it answers about a minute
  later, and every other room on the matrix goes on switching. A manual
  command to one of these ports, an EDID change among them, likewise
  keeps routes off that port alone while it is out, and off nothing when
  no route uses the port. It used to stop the whole matrix, so one lost
  answer or one manual command held every room on it.
- A route's deadline now covers the declared settle times of what it
  writes: 30 s plus, for each property it writes, the longest settle away
  from the value, the value's own settle and the same for what that value
  needs first, at most 300 s more. A route that turns the Sony projector
  on and selects its input has 120 s. Every route used to have 30 s, so
  one waiting on a projector to warm up expired with its input unset.
- A device that declines a routed write because it is busy is now sent it
  again, after the wait it asks for (at least 1 s, at most 300 s), until
  the route's deadline, and only while that route is still the room's
  current one. A Sony projector asked to turn off while it warms up, or on
  while it cools, or to change input while it warms up, now answers busy
  and is asked again a tenth of its declared settle later (6 s while
  warming, 3 s while cooling); a Sony TV whose input change fails with a
  JSON-RPC error just after it was turned on, while its content API is
  still starting, is asked again 3 s later. Such a write used to fail its
  route at once. A refusal still fails the route, and a write whose
  outcome is unknown still quarantines its device.
- A Sony TV now declares that turning on may take 30 s to settle (its
  content API starts after its power state reads on), and reads as still
  turning on while that API answers with an error, so a route waits for it
  before it reads or writes the input. Not yet timed on hardware.
- A routing actor that replaces one that died mid-command, after a reload,
  now ends that command as unknown, so its device recovers after a minute
  and new commands go on. The replacement used to leave the dead actor's
  command on the device, which then took no command until openHAB
  restarted.
- The HDFury VRROOM is now controlled over its telnet API, by a new
  integration, `vrroom_telnet` (TCP 2222). Its web server sometimes hangs,
  resetting every request, while telnet still answers. A rule keeps one
  connection to the switch, reads TX0's input every 10 s and posts it, and
  reads it again within a second when the switch says a stream changed
  (its `ipinterrupt` setting, which the rule turns on when a connection
  finds it off). The rule waits for the VRROOM's answer to a switch, the
  new `insel` line or `insel err`, before it reads it back, so the routing
  executor now tells a switch it took from one it refused and one it did
  not answer; that wording comes from the firmware's strings, not a
  recorded session. A new `<id>_reboot` Item, commanded `reboot`, sends `set
  reboot`: the VRROOM restarts in about 15 s with its settings kept and no
  power cycle. Nothing sends it unasked, and each one is logged.
  `vrroom_http` now only observes: it reads the diagnostics snapshot once a
  minute instead of every 10 s, now with each input's +5 V, the outputs'
  hot-plug and the eARC and ARC states, and has no input Item. A house
  file that lists `vrroom_http` under control is refused; list it under
  observe and `vrroom_telnet` under control. `thermite test routing` drives
  the VRROOM over telnet, against a stand-in that answers what it knows,
  refuses with `insel err`, ignores anything else and says `int` after a
  change; the check fails a rule that sends the ipinterrupt setup twice on
  one connection or turns on a setting already on.
- Each integration the routing lifecycle drives now declares its fields
  itself, through a new `fields(device)` hook: the values each can be
  commanded with, how a write is acknowledged, how long it may take to
  show and how many manual commands its device's actor may hold. The
  routing core no longer names any integration, so a new kind of device
  needs only its own module. A Denon or Marantz receiver's routing actor
  is now its integration's own rule, `denonmarantz_http_<id>.js`, in
  place of `thermite_routing_io_<id>.js`; it sends and reads exactly what
  the old one did, and is rendered for every receiver under control (it
  does nothing in a house without the routing lifecycle). A room's Source
  readback problem now reports a receiver's input when it is one the
  room's devices read back (`SAT/CBL`, say) rather than leaving it out,
  and leaves out any other value, where it used to pass any number,
  `hdmiN` or `tv`. Every actor's fields, values, settle times and hold
  limits are unchanged.
- A Sony projector or AVPro matrix read while a reload has loaded its rule
  before its Items now posts the Items that are there and keeps its
  connection, as the Apple TV and Sony TV rules already did. It used to
  count the missing Item as the device failing: it closed the connection,
  logged that the device does not answer, backed it off for the next polls
  and failed the rule. The four script integrations now share their
  posting, failure logging, backoff, kept connections and command rule
  (`lib/oh_integrations/_device.js`); nothing else changes.
- A house with several HEOS receivers has one HEOS bridge, named for the
  receiver it connects to: the one marked `heos_bridge: true`, else the
  first HEOS receiver in the house file. Every receiver's HEOS transport
  player is on that bridge, with its own player ID. Each receiver used to
  get a bridge of its own, against the binding's guidance that one bridge
  serves the whole HEOS network, so the house held a command connection,
  an event connection, a keepalive and, once it was quiet for two hours, a
  reconnect loop per receiver. The other bridges disappear when the house
  is next generated. A receiver's HEOS player is now OFFLINE while the
  receiver hosting the bridge is unreachable. `heos_bridge` on more than
  one device, or on one without `heos`, is refused.
- A house with no HDMI matrix, each source cabled straight to its room's
  display or receiver, now validates, generates, routes and gets its
  metrics and dashboards. `thermite generate` used to refuse it
  (`routing.hdmi_matrix: 'None' is not a device id`), and its routing
  could not be compiled without a matrix. `routing.hdmi_matrix` and
  `routing.hdmi_off_input` are now needed only when a source has an
  `hdmi_input`, a room an `hdmi_output` or the house `routing.edid`, and
  `routing.usb_off_host` only when a room has USB matrix ports.
- A gateway that has been reconnecting to the runtime's event feed for five
  minutes fires ThermiteGatewayFeedDown (critical) and turns House health's
  Remotes tile red, "Not live": every remote page shows states as they were
  until it reconnects. The gateway reported the feed's state, but nothing
  read it. The openHAB runtime board gains an "Items missing" tile (Items
  the generated configuration has that the runtime does not), and
  Switching & remotes' "Event stream failures" shows the streams the gateway
  refused at its per-client or total limit; both were exported and shown
  nowhere. The callback relay no longer exports
  `thermite_callbacks_last_received_timestamp_seconds`: callbacks arrive
  only when devices change, so the time of the last one said nothing about
  the relay, and `thermite_callbacks_total{outcome="forwarded"}` counts them.
- `thermite_item_unknown` covers every Item the exporter keeps: a
  power, volume, mute, input or problem Item that is NULL or UNDEF reads 1
  there, as a selection Item does. Only selection Items used to; any other
  Item without a value just had no series, the same as one openHAB does
  not have, so "this device cannot be read" was told two ways.
- "Remotes gave up" counts only requests remotes stopped waiting for
  (timeouts), as the Remotes tile and ThermiteRemoteTimeouts do, on House
  health's "Since yesterday evening" and on Switching & remotes, as does
  "Waited before giving up". They used to count event stream failures too,
  so every gateway restart, which drops each remote's stream, read as
  remotes giving up. Stream failures and refusals have their own "Event
  stream failures" panel on Switching & remotes.
- House health's "Needs attention now" has a Zone column, and "Alerts
  firing" (also on the Host board) Zone and Check columns. A room with two
  zones, such as a desk and a TV, used to list two identical rows when both
  failed the same check, and two failing checks of one device were two
  identical alert rows.
- House health's "Since yesterday evening" reads Unknown, not 0, for source
  changes, slow or missed changes and device failures while routing's
  telemetry in the runtime is unreadable, and ThermiteRoutingTelemetryUnavailable
  (warning) fires once the routing executor's status or routing's counts
  have been invalid for five minutes. A broken telemetry Item used to read
  as a quiet evening: every count 0, in green. A house without a routing
  executor, where nothing counts device failures, no longer shows a
  Device failures count of 0.
- The Devices board shows a receiver whose zones serve different rooms in
  each of those rooms: zone 2's power in the room zone 2 plays in, the main
  zone's where it plays, each row named for its zone ("· Zone 2"). It used
  to be one row on the receiver's own room that read On while any zone was
  on, so the room listening to zone 2 showed no receiver at all. A power
  Item that one room's route needs shows in that room; one that several
  rooms need, or none, stays in its device's room.
- A house without the remote gateway no longer shows "Gateway down" in red
  on House health's Remotes tile, nor the gateway Down under the Host
  board's Service probes. Prometheus probes the gateway in every house, and
  the probe fails where nothing listens; only ThermiteGatewayDown asked
  whether thermite-access.service exists. The tile and the row now ask the
  same: without the gateway the tile reads Unknown and the row is absent.
- The Devices table lists only devices. It used to end with seven rows with
  no room or name, Needed now "Yes", one for each house-wide check (openHAB,
  the exporter, node_exporter, Prometheus, blackbox, the Apple TV helper and
  Grafana), since those checks name a job or service as their device.
- A room whose lock cannot be held for ten minutes fires
  ThermitePolicyUnenforced (critical): its policy cannot be read, it
  conflicts with another room over shared hardware, openHAB does not answer
  the worker's reads, or a change on its devices has not been put back. A
  reading that is only too old to trust, as from a receiver that reports only
  when it changes, leaves the lock held. Nothing alerted before;
  only the "Locked rooms" count showed it. Each zone's state is
  `thermite_policy_room_state{zone,state}`, and
  `thermite_policy_reconcile_age_seconds` labels the zone `zone`, as every
  other series does, instead of `room`. A locked room with a passive
  display (`passive: true`) now counts as locked and verified when the rest
  of its route reads back; it used to count as unavailable for as long as
  it was locked. An unlocked room beside an unreadable policy counts as
  unlocked, not unavailable.
- Prometheus names a routing zone one way: `thermite:check{zone}` (and so
  ThermiteCheckFailing's `zone`) is the zone's id, `theater`, as in the
  routing telemetry. It used to be the zone's source Item,
  `loc_theater_source`, so a check never joined the routing series on
  `zone`. New `thermite_zone_info{zone,room,label}` and
  `thermite_room_info{room,label}` (with `house` for the house-wide checks)
  give each zone's and room's name to `on(zone) group_left(label)` and
  `on(room) group_left(label)`. A check's `room` is the room using the
  device, which may not be the device's own: join `thermite_device_info` on
  `device` alone.
- The dashboards judge a source change against the house's own routing
  deadline, the one routing.js uses: 15 seconds, or longer when a room's
  receiver is read more slowly (20 seconds with a Denon or Marantz receiver).
  "Switch time by room" turns red at that deadline and amber at half of it,
  and "Slow or missed" and the Deadline outcome say how long it is. They
  used to say 15 seconds and turn red at 15 seconds in every house, so a
  change that routing still counted as on time could read as failed.
- The dashboards count the first source change of each room, and the first
  routing failure of each device, after routing.js loads (an openHAB restart
  or a deploy). The exporter wrote a room's switch-time series only once
  routing had counted that outcome, and a device's failure series only once
  it had failed, so `increase()` took each series' first event for the
  series appearing and counted nothing: "Since yesterday evening" and
  Switching & remotes missed it. Every routing zone and outcome, and every
  device the routing executor commands with every failure reason, now reads
  0 from routing's first report on. "Switch time by room" lists only the
  rooms with a confirmed change in its range, so a room without one has no
  row instead of a NaN median, and an idle house reads "No source changes".
- Grafana's "Rooms through the day" and "Source mix" name each source as
  the remotes do (`routing.sources.<id>.label`), adding the device's room
  where two sources share a name: "Apple TV (Theater)". They used to show the
  device's inventory name and model, such as "Theater (AppleTV14,1)".
- A source switch that an AVPro HDMI matrix refuses with `CMD ERR` (or
  `NO SUPPORT`) fails at once as refused by the device. It used to count as
  applied: the routing executor re-read the matrix for about 6 seconds and
  then called the switch unconfirmed. A switch the matrix does not answer
  is now unknown, and the matrix is held until a read recovers it, even when
  the read after it succeeds, since the matrix may still switch late; it used
  to count as applied. A switch it answers is applied even when the read
  after it fails, and the executor reads again; that used to hold the matrix
  for at least a minute.
- A locked room that uses an AVPro HDMI matrix (avpro_telnet) or a Sony TV
  under IP control (sony_ip_control) no longer shows Unknown 30 seconds
  after that device last changed. Their rules posted a reading only when it
  changed, and the room policy worker counts a reading not updated for 30
  seconds as unknown, so a room that stayed as it was could be neither
  verified nor repaired. Every poll now posts each reading, changed or not:
  each matrix output's input every 10 seconds, and each TV's input, volume
  and mute every 15 seconds (UNDEF in standby). A TV's problem and pairing
  status are still posted only when they change. Rules that wait for a
  change, such as the routing planner's, see no more events than before.
- A room whose devices cannot be read keeps its row in "Rooms through the
  day", grey and labelled Unknown, for as long as its readback is NULL
  or UNDEF. The exporter dropped those states, so a room whose HDMI switch
  had stopped answering for a day vanished from the panel. The exporter
  now writes `thermite_item_unknown` for any selection Item it cannot
  read; a gap now means only that there was no data.
- A receiver whose zones serve different rooms is checked per zone: each
  room's power check reads only the zone that room listens to. Every room
  on the receiver used to need all of its zones on, so a room playing on
  zone 2 while the main zone's room was off read as failing, turned the
  dashboards' control health red and fired ThermiteCheckFailing although
  nothing was wrong.
- A locked room is put back when one of its devices shows something no route
  uses, such as a Sony TV's home screen or apps (`tv`) or a receiver input
  outside the room's sources. Such a value used to be dropped: the room
  stayed Verified for up to 30 seconds, then Unknown for good, and was never
  repaired, so one press of Home on the remote defeated the lock. Any fresh
  value other than the route's own is now a mismatch, repaired with the
  route's value only; NULL, UNDEF and an empty or overlong value stay
  Unknown. A matrix output reporting `3.0` matches `3`.
- Routing: a room synced with its leader (`receiver.sync_with`) no longer
  rewrites the EDID of the source both rooms show. Choosing the source the
  leader shows used to give the source the follower's EDID, so the source
  renegotiated: the leader's picture went blank and both screens got the
  follower's mode; leaving it wrote the leader's EDID back, a second blank.
  A synced choice now writes no EDID, and a follower that claimed the source
  while the leader's output was still switching hands the claim back as it
  syncs. When the sync ends and the follower stays on the source, the
  source takes the follower's EDID as its zone changes input, since its own
  receiver input then carries the picture. Room locks follow: a follower
  whose window starts on the source its locked leader shows is no longer
  refused as a shared-resource conflict; another room locked on that source
  still refuses it.
- Under the routing lifecycle, a device whose command was cut short by a
  deploy that changed the routing configuration is usable again as soon as
  its device script answers, as after any restart. It used to stay blocked
  until a second reload, and a manual change to a device (a remote, a key
  press) stopped protecting it at that deploy. The same now holds for a
  command the planner could not hand over or whose start was reported out
  of order. The planner and routing.js now share one list of these reasons.
- Under the routing lifecycle, an Item that briefly shows another value or
  UNDEF (a late update, a failed poll) no longer stalls a route or leaves a
  finished one looking not ready. Such a value used to discard the
  planner's own reading with nothing to read it again: a projector's input
  was never selected after a stale power OFF, and one UNDEF made a done
  route's status not ready for good. The planner now reads the device once
  more, only for a property a route rests on and once per change of the
  Item, again at each step while the projector is still starting up or
  cooling down, until it settles; it writes nothing on that account.
- A room locked with a Sony projector on ADCP no longer turns Unknown 30
  seconds after the projector last changed: the sony_adcp rule now posts
  every Item on each 15-second read, changed or not, and the room policy
  counts a reading for 30 seconds from its last update. It used to post a
  value only when it changed.
- Under the routing lifecycle, a Sony projector on ADCP that is slow to
  turn on or off is waited for. Off pressed while an accepted On had not
  shown yet used to read standby, send nothing, and leave the projector on
  once the On landed; a route used to fail with an unconfirmed power write
  instead of selecting the input; On during cooling was refused. Now an
  accepted power command is waited for until the projector shows it (at
  most 60 seconds for On, 30 for Off), startup and cooling are waited out,
  and the projector is read every few seconds meanwhile; only then is its
  next power or input command sent. A route's deadline moves with the wait,
  by at most 5 minutes. A wait still open at a reload is resumed, also when
  the reload changed the routing configuration (for at most the new wait),
  and a power command whose result was lost (routing reloaded while the
  projector was answering, or its event queue overflowed) is waited for
  once the projector answers again. A power command sent directly to the
  projector's Item still goes out at once; if it reads back while an
  earlier On or Off is still waited for, routing keeps waiting instead of
  trusting that reading, so a later Off still turns the projector off once
  the On lands. A projector still starting up when its wait ends is used
  anyway and logged once at warn (`routing settle ... outcome=still_moving`).
  Integrations declare these waits per field (`SETTLE`, and transition
  reads); fields without one behave as before.
- A locked room whose receiver or projector changes by itself, such as one
  turning back on in a room locked Off, is repaired as soon as the device
  reports it, however long the room has shown Unknown. Every Unknown pass
  used to push the next repair out, up to a minute, so by the time it was
  due the device's report was older than the 30 seconds a reading counts,
  and nothing was sent: a room locked Off could stay on for hours. Only
  repair writes now count toward the backoff, and each Item backs off on
  its own: 2, 5, 10, then 20 seconds between repeated repairs, starting
  again after a minute without one. A remote or CEC that undoes every
  repair is answered less and less often, down to once every 20 seconds,
  even when the room verifies in between; there it used to be answered
  within seconds every time. A stale reading still never verifies a room or
  triggers a repair. A device that reports only when it changes (the
  denonmarantz binding) is Unknown 30 seconds after
  each change, and one already wrong when the worker starts is repaired once
  it next reports.
- `thermite access login`, `logout` and `status` need no private site, as
  `thermite tui` needs none: they take `--url` as `HOST`, `HOST:PORT` or
  `https://HOST:PORT` and trust the gateway as `thermite tui` does (on the
  server, its installed certificate), so `thermite access login --url
  thermite.example:13601 --user USER` works from any directory. They used to
  stop with "select a private site with --config DIR". With `--config DIR`
  and no `--url` they still use that site's installed gateway. The server's
  own `access` subcommands still check the site.
- `thermite upgrade` installs the new version as one install transaction. It
  prepares packages, the boot test and the account, pulls every pinned image
  and shows the room it needs while Thermite keeps running; too little room
  refuses the upgrade before anything stops. Then the install engine, run as
  root from a copy pinned at begin, guards the boot, stops Thermite, sets the
  installed version aside under `/srv/thermite/.transaction/<id>/`, and the
  new version is switched in, checked by `thermite health --production
  --installation` and committed to `/etc/thermite/installed.json`. Any
  failure from begin on rolls back in the same run: the previous version runs
  again, the site's pin commit is undone, `thermite history` shows "rolled
  back", and the owner command is switched only after a commit. Exit statuses
  say how it ended: 0 committed, 1 refused, 2 not started (Thermite's files
  without a manifest, nothing to roll back or revert to, invalid
  arguments), 3 rolled back, 4 rolled back but unhealthy, 5 rollback stuck,
  130 interrupted. Any command that runs a transaction first finishes or
  rolls back an unfinished one, then stops and says so; `thermite status`
  reports one and names the command. The first transaction describes an
  installation from before the engine from `/etc/thermite/units.json`;
  Thermite's files without either manifest are refused, before anything
  stops, with the recovery steps (docs/installation.md#a-missing-manifest).
  A rollback stuck after the engine's commands were run by hand (`rollback
  --print`) is closed by rerunning the command, which checks what is back.
- The first upgrade runs under the owner command from before the install
  engine. When it stops or rolls back, that command says "A completed site
  release commit is retained so the same command can resume": unless the
  transaction is still open (exit status 5, or 130 after it began), the pin
  commit was undone instead, as the upgrade says just before, also when it
  stops before the transaction begins. After
  that first transaction rolls back, the old version's own `thermite
  install` refuses while `/srv/thermite/.transaction/` holds it: run
  `thermite upgrade` again, or remove that directory as root first
  (docs/installation.md#a-missing-manifest). The rollback says so.
- `thermite install` is the same install transaction, and so is `install
  --clean`: after you type the state path, it moves the state trees under
  `runtime/` aside whole and clears the deploy records and local credential
  copies inside the transaction, and deletes them only at the commit; a
  failure puts them back. A gateway whose callback relay was deferred
  activates it in one more transaction in the same run. A fresh install that
  rolls back leaves nothing installed. New `thermite install --yes` approves
  the run up front for an unattended install, from a system unit with
  standard input at `/dev/null`: nothing reads standard input, its sudo
  commands run with `sudo -n`, and any other question is answered no. It is
  refused with `--clean` (docs/installation.md#an-unattended-install).
- `thermite uninstall` is an install transaction of its own: the engine sets
  aside the units, links, native-port filter and AppArmor policy, leaves the
  state in place and records the installation as not installed, so a later
  install finds it. It used to keep the gateway's units and the filter and
  print how to remove them. `--purge` asks you to type the installation root,
  moves `runtime/` and `access/` aside, and its commit removes them, the
  manifest, the images and every transaction, including the site's
  `var/transaction/`.
- `thermite rollback [COMMIT]` installs an earlier site commit as an install
  transaction of that commit, with its boot test, units, images, filter and
  gateway, committed only once its health passes; the site's branch does not
  move. It used to redeploy the configuration alone. `--force` and `--state`
  are gone; a commit pinned by another application release is refused.
- New `thermite revert` puts back the version the last install or upgrade set
  aside, with its state as it was then, as its own transaction. It says that
  everything written since is lost and asks you to type the installation
  root; a site with uncommitted changes is refused before that. Inside the
  transaction the site's branch goes back to the commit before the
  upgrade's pin commit, so the previous version checks its health with its
  own application (a site still pinning the new release would have run the
  new release's health instead); a rollback puts the pin commit back. Once
  it commits, `~/.local/bin/thermite` selects the previous application,
  whichever run finishes the commit. Likewise a purge's commit removes the
  site's `var/transaction/` and every commit prunes the older gateway
  releases even when a rollback or the next run finishes it.
- Each commit keeps only the current and the previous gateway release,
  application environment and container images, and removes older ones.
  Gateway releases staged before the install engine are removed at the first
  commit, except the one the old version ran. `runtime/backups/` is never
  pruned.
- Upgrades no longer take tar backups: Thermite's state backups under
  `runtime/backups/` (`*-openhab-*.tar.gz`) and the gateway's identity tars
  under `access/backups/` are no longer written or read, and the printed
  restore advice is gone. Existing archives stay where they are; delete them
  when you no longer need them. The set-aside version is the way back.
- The gateway's served TLS certificate, key and callback map live at fixed
  paths in `access/inputs/`, and each run stages a release named after its
  transaction, `access/releases/<id>`. The gateway keeps no resume journal of
  its own. A gateway whose identity state is not in
  `access/state`, or whose callback relay has no exact map to keep, is
  refused while the install prepares, before anything stops.
- The Arch installer ISO boots into Thermite's own installer instead of
  archinstall's menus: a terminal that looks like `thermite tui`, on the
  console and, with `thermite iso build --authorized-key FILE`, over SSH
  with that key alone. It asks for the network (joining open, WPA2, WPA3 or
  hidden Wi-Fi if needed; the installed host joins the network the live
  system is joined to), a host name (`thermite`, or `thermite-2` when that
  already answers on mDNS), the owner and root passwords, region, disk
  (erased only after its name is typed back, and only if it is still the
  disk the review showed), Btrfs or ext4 and `linux-lts` or `linux`, then
  runs archinstall 4.5 unattended and shows its progress; a failed run can
  be retried from the review. The installed host has SSH for `wheel` only,
  without root logins (and without passwords when the image has a key), sudo
  for `wheel`, mDNS names, zram swap, a capped journal, `smartd` when its
  disk reports SMART data, an announced terminal fallback, and its answers
  and logs in `/var/log/thermite-install`. On its first boot it creates an
  empty house (`thermite init --empty`, also new) and runs `thermite install
  --yes` as the owner, into its log and the journal, then removes its
  temporary sudo rule (also at every boot, in case the power failed) and
  disables itself; logins show its progress. The image bundles Node.js
  26.13.0 LTS and blessed 0.1.81, pinned in `iso/inputs.json` like the base
  image, and every package it installs comes from one tiered
  `iso/packages.json`.
- The installer ISO's first-boot guide asks for your equipment and time zone
  in `instance/host.yaml`, not a state directory, which the fixed
  `/srv/thermite` layout removed. The Arch image's login profile puts
  `~/.local/bin` first on PATH, so after `thermite install` switches
  `~/.local/bin/thermite`, `thermite` runs that verified application rather
  than the image's frozen `/usr/local/bin/thermite`, and install no longer
  warns about the launcher on PATH. Its live preflight checks exactly the
  packages archinstall will install, read from `arch-config.json` (it missed
  runc and util-linux), and the guide lists the same ones. The README
  `thermite init` writes into a new site says `thermite install` deploys the
  native services and HTTPS gateway in one run, not that accounts and TLS
  need separate commissioning.
- Every install transaction stops all of Thermite, `systemctl stop
  thermite.target thermite.slice`, before the engine sets anything aside,
  checks that nothing in the slice still runs, and then starts every service
  again. A rerun with nothing to change only checks health and stops
  nothing. This replaces restarting only the services whose units changed,
  and the listener record: nothing reads the site's `var/listeners.json` any
  more; delete it. openHAB's offline preparation no longer stops services
  itself, and Grafana stays stopped until monitoring starts. A failure after
  the stop rolls the transaction back; nothing else starts Thermite again,
  and the native-port boundary keeps no `var/native-boundary/previous.nft`
  journal of its own any more. One left there means an earlier release's
  port change did not finish: the next install or upgrade applies the
  filter afresh, and a rollback puts back the live table it found, so
  delete the file once that commits. A test holds every unit
  Thermite installs to `PartOf=thermite.target`, `Slice=thermite.slice` and
  being wanted by the target alone; the native-port boundary, which only
  loads the firewall rules, stays outside both.
- The gateway's allowed hosts, listening address and timezone come from the
  host and `instance/host.yaml` on every run. An upgrade adopted them from the
  release it replaced, so a renamed or readdressed host kept its first names
  and a changed timezone never reached the gateway. When the host's name or
  LAN address no longer matches the served certificate, the run reissues it
  from the same private authority, and clients need no change.
- Sonos events keep reaching openHAB after an install or upgrade. jUPnP's
  callback proxy port, the relay's 13615, is now generated configuration:
  `conf/services/upnp.cfg` sets it for a house with Sonos devices, so
  openHAB starts with it. Commissioning set it through REST while openHAB
  ran, which restarted jUPnP, and openHAB then answered every forwarded
  NOTIFY with HTTP 501 until it was restarted. Commissioning now only reads
  the port back and fails, naming the file, if openHAB does not use it.
  The live sandbox, which has no relay, leaves the file out.
- The plain-HTTP Guest port is 13600, the HTTPS application 13601, and
  every other listener follows them, one port up from before: native
  HTTP/HTTPS 13602/13603, Grafana 13611, the Sonos callback relay 13615
  (docs/ports.md). A site's `instance/host.yaml`
  sets `http_port: 13602` and `https_port: 13603` before upgrading. When any
  listener port changes, install and upgrade stop all of Thermite before
  installing the new units, so none starts on a port another still holds. The
  managed firewall's rule file is recognized by the ports it lists, so one
  an earlier allocation wrote is replaced, and an adopted Sonos callback map
  keeps its verified routes on the new callback port and native upstream.
  Bookmarks, home-screen apps and terminals move to https://HOST:13601.
- An upgrade adopts a gateway whose unit repeats a list directive, as
  every unit staged since the gateway wrote its metrics files does (two
  `ReadWritePaths=` lines); it refused such a unit as ambiguous. Only
  `User`, `Group` and `WorkingDirectory`, which identify the release, must
  appear once.

- `thermite handheld` serves battery handheld remotes: ESP32-S3 boards on
  their own ESP-NOW link to a USB base station, each a thin client of a
  remote session the bridge runs on the house model, layouts and backend the
  web and terminal remotes use. `serve` runs the bridge (`--mock`, and
  `--listen` for the desktop simulator), `enroll` gives a remote its own key
  over USB, `list` and `forget` manage them. Frames are AES-256-CCM sealed
  end to end; the base holds no keys (handheld/PROTOCOL.md). The firmware for
  the Waveshare ESP32-S3-Touch-LCD-2.8, M5Stack StickS3, OMOTE Rev5 and
  OpenRemote Rev6, the base's, and the simulator are in handheld/firmware,
  outside releases; none has yet run on hardware. A `qemu` board runs the
  real firmware in Espressif's QEMU against the bridge, enrolled and driven
  over its console (tests/test_handheld_qemu.py, opt-in).
- A terminal remote's telemetry reports its kind, `tui`, as the gateway
  requires; it sent its own label (`tui/<host>`), and the gateway refused
  every report.

- `thermite test boot` reaches no device: its copy of conf/ addresses every
  device and the Apple TV helper at the limited broadcast address, which
  the kernel refuses before a packet leaves, gives every Sonos Thing a
  UDN no player has, and leaves UPnP no network. It still proves conf/
  loads and every Thing gets a handler; `--require-online`, which could no
  longer pass, is gone (`thermite health` checks devices). The sandbox
  still reads the matrices and the devices' HTTP APIs but holds no HEOS,
  Cast, Android TV remote or Sonos session, and runs without UPnP.

- A Denon or Marantz receiver is polled every 15 s instead of every 5 s,
  and its signal and volume-display readings every 30 s instead of 10 s;
  the receiver closes every HTTP connection, so each poll's requests were
  about 107 new connections a minute between two receivers, now about 35.
  A change made on its front panel or from Control4 shows within 15 s.
  The routing lifecycle still reads its power and input back right after
  switching them. A volume or mute it was sent is read back only at its
  next poll, up to 18 s later (its control's readBack), so the remote steps
  from and shows the value it sent for 19 s instead of for 3 s and 6 s.
  routing.js holds a choice's Source until the slowest receiver or display
  can have read it back (20 s with such a receiver, else 15 s; without the
  lifecycle that is the binding's poll), and the remote waits a second
  longer.
- A WiiM is polled every 30 s instead of every 10 s, each poll a new TLS
  connection; a command is still read back a second later. The metrics no
  longer probe its HTTPS port either.
- Monitoring readiness and `thermite health` no longer count a device port
  Prometheus has not probed yet since it started as down.

- The metrics probe each device's control ports every 2 minutes instead
  of every 30 s; each probe is a new connection to a device its integration
  already polls. They no longer probe an Android TV's remote port (6466) or
  a Cast receiver's control port (8009): each probe cost the device a TLS
  handshake it never got, and the Thing's status already shows it reachable.

- A Sony projector on ADCP gets one connection, kept open, instead of a new
  one every 15 s and another per command. Its state is read on it every
  15 s, well inside its 60 s connection time-out, and commands are sent on
  it. A connection it closed or lost while idle (its time-out, a standby, a
  power cycle) is replaced at once, and a first request it leaves
  unanswered while waking from low-power standby is asked again. A projector that stops
  answering, or closes the connection while answering, is UNDEF and
  reconnected after 15 and 30 s, then every minute; a command connects at
  once. Nothing else connects to it: the sandbox and the boot check no
  longer read it beside the runtime, and the metrics no longer probe its
  port. It answers one request at a time, across controllers too.

- An AVPro matrix gets one telnet connection, kept open as AVPro's own
  control drivers keep theirs, instead of a new one every 5 s. Its routing
  is read on it every 10 s and switches are sent on it. A matrix that stops
  answering, or closes the connection, is UNDEF and reconnected after 10,
  20 and 40 s, then every minute; a switch connects at once. Nothing else
  connects to it: the sandbox and the boot check no longer read it beside
  the runtime, and the metrics no longer probe its port. The matrix serves
  few telnet sessions, and Control4 may keep one.

- Volume is each audio device's own number on its own scale, from its minimum
  to the maximum the device itself allows, in its own steps and unit: 0-98 in
  0.5 steps on a Denon or Marantz receiver (or dB as its display is set),
  0-100 in 1s on a Sonos, WiiM or Sony TV, and the binding's 0-100 % on an
  Android TV. The web and terminal remotes show that number and step by it (a
  WiiM's keys now move 1, not 2); the gateway accepts exactly that scale and
  refuses anything else, and openHAB's profiles and rules drop an off-scale
  value instead of clamping it. Nothing is normalized across rooms or devices.
  The `volume_max` device key is removed: a house file that still sets it is
  refused as an unknown key; a limit set on the device itself is the device's.

- Remotes provide an administrator-only manual room lock that captures the
  current reported source or Off and persists until unlocked. Manual holds
  survive restarts, preserve schedules, and take precedence while active.
  Guests can use unlocked remotes without signing in in either authentication
  mode. Locked rooms keep the normal layout with a visible lock indication
  and disabled controls; management, camera snapshots and live video still
  require a signed-in account while authentication is on.

- Security-relevant change: with Guests able to control every unlocked room in
  both authentication modes, roles, Viewer, custom roles and per-account room
  grants restricted nothing and are removed. Accounts are either ordinary
  accounts, which add camera media while authentication is on, or
  administrators, who manage locks, schedules, users, pairing and the system.
  The upgrade keeps existing administrators and makes every other account an
  ordinary one; the roles API and role editor are gone.
- Unlocking a room always succeeds; a schedule that no longer validates is kept
  disabled, and unlocking into an active window applies it once unless the room
  already shows its source. One unreadable policy no longer stops enforcement in
  unrelated rooms, and `thermite access prune` removes policies for rooms no
  longer in the house.
- The gateway throttles sign-in per user and device pair and delays, rather than
  locks out, a username; room commands no longer evict the security audit;
  server and worker errors are logged; event streams are capped; responses carry
  a Content-Security-Policy, `Allow` and `Retry-After`; SQLite runs in WAL mode.
- The HTTPS gateway serves HTTP/2, so several open remote pages no longer
  starve each other. Over HTTP/1.1 a browser shares six connections per origin
  between its tabs, and two visible remotes' event streams held all six, so
  policy reads, commands and assets queued until controls paused. The gateway
  now runs on Hypercorn instead of Uvicorn, with the same certificate, 100
  requests in flight (each HTTP/2 stream counting alone), 5 s keep-alive and a
  15 s shutdown deadline; WebSocket handshakes are refused.
- The web and terminal remotes no longer pause controls while a room's lock
  status is unknown. Commands are sent unless the room is known to be locked,
  and the server still refuses them in a locked room. After a refusal the
  remote reads the lock again. If the lock can't be read, the remote shows
  "Room lock status unknown" instead of "Control is paused".
- The gateway caches its web files. Generated pages already name each script,
  style and icon with a hash of its contents; the gateway now serves those URLs
  as immutable for a year when the hash matches and otherwise asks the browser
  to revalidate. Shared files carry an ETag and answer unchanged requests with
  304, and static text is gzipped. Pages that need a signed-in principal, house
  data and administrative files are still never stored or compressed. The
  gateway no longer logs Django's synchronous-iterator warning for every file
  it serves.
- The HDMI and USB matrices, the VRROOM and the Dr. HDMI are polled every 10 s
  instead of every 2 s, with a 2 s timeout instead of 3 s. A switch made at a
  front panel or a vendor web page can take up to 10 s to show; choices made in
  Thermite are still read back about a second after they are sent. One poll no
  longer overlaps the next on the matrices' one-at-a-time web API, and a matrix
  that sends headers but no answer shows as offline rather than online with
  unknown state. These Things send about a fifth of the events they did.
- The room policy worker compiles each room's route for a choice once and
  reuses it, instead of compiling it again on every step and boundary check.
- An openHAB-only change repairs ownership of only openHAB's trees; a missing
  service-account receipt, account or state directory still repairs them all.
  openHAB's unit wants the native-port boundary instead of
  requiring it, so reapplying the boundary no longer restarts openHAB; openHAB
  still loads the same rules before every start and never starts without them.
  The metrics exporter and notifications run under an init (`catatonit`, now
  installed on Ubuntu) and stop on SIGTERM instead of being killed.
- openHAB's Java heap is capped at 1.5 GiB, and a heap that still runs out
  exits so systemd restarts openHAB; the sandbox uses the same options.
- Quieter logs: Grafana logs warnings, keeps its search-manifest watcher to
  errors and no longer loads the 13 bundled data source plugins Thermite does
  not use; ntfy logs warnings; `thermite.slice` drops the deprecated
  `CPUAccounting=` (cgroup v2 always accounts CPU). The thingHandler telemetry
  rule changes its observed time once per 15 s sample instead of twice, about
  5,800 fewer events.log lines a day.
- Commands are traceable. Every command from Remotes, the terminal, Guests,
  All off and the policy worker gets an 8-character ID and one journal line
  naming its origin, the client's own label, the account and credential, the
  request, room, item, value, outcome (the lock that refused it, or openHAB's
  HTTP status or exception class) and duration. openHAB records the ID as the
  command's event source, and the routing rule logs each device step and
  missed deadline under it. Audit rows also go to the journal, and
  `thermite access audit` reads them; requests that change something or fail,
  event streams, worker boundaries, repairs and phase changes are logged, and
  every response carries `X-Request-Id`. Addresses appear only as a keyed
  digest and pairing values never. Token sign-ins are audited as password
  sign-ins with their peer, lock and Security changes name their peer, a
  terminal's token is named after its host, and a denied sign-in records an
  existing account's ID instead of the typed name. openHAB's own log
  (openhab.log, with the pairing filter) also reaches the journal under
  `thermite-openhab.service`; events.log stays a file. Each deploy writes a
  start and an end line (`journalctl -t thermite-deploy`), and `thermite
  history --details` shows the paths it changed, what became of each reload
  and restart, the upgrade's state backup and the gateway release it
  activated, with the release it replaced and its identity backup. Every
  unit logs under its own name instead of `env` or `systemctl`. "Trace a
  command" in the installation guide lists the searches. The next install
  or upgrade reruns native preparation once to route the log, restarting
  openHAB.
- openHAB's logs leave its private userdata for `runtime/logs/`
  (`/srv/thermite/runtime/logs`): directory 2750 and its logs 0640, group
  `thermite`, so the group reads openhab.log, events.log and their rotations
  without sudo, and nothing else in `runtime/` gains access. Every Log4j2 file
  appender sets `filePermissions`, which also covers rotations, and the
  pairing filter still drops pairing codes on every logger. The next install
  or upgrade reruns native preparation once to apply it, restarting
  openHAB; logs written before it stay where they were (see the installation
  guide's host layout). Upgrade backups no longer include the logs.
- Live updates: each page holds one event stream, `/api/v1/events/remote`,
  `/home` or `/pair`, whose first message is a snapshot of what the page
  shows, so opening or reconnecting a page no longer reads every room, control
  and problem one request at a time. The gateway holds one openHAB
  subscription for all of them, wildcard by verb, and keeps each Item's
  latest value; Home and Topology follow only room sources. A slow client is
  resynchronized, never buffered without bound; while openHAB is unavailable
  pages say so and resync when it returns. `/rest/events` is gone from the
  gateway, and a browser or terminal may hold 8 streams (was 12) and the
  gateway 48 (was 64). The policy worker subscribes with one wildcard too.
- Monitoring answers "is the house OK?" first. House health, the new Grafana
  home page, shows six tiles (control, rooms ready, remotes, alerts, phone
  delivery, host), what needs attention now in plain words, every room's
  source through the day and switching since yesterday evening; Switching &
  remotes, Devices (one row per device), openHAB runtime, Host and Usage
  follow. Colour means one thing everywhere, and state timelines show their
  words again instead of "9+". Control health is now derived from one
  `thermite:check` series per room, device and check, and alerts form a fixed
  catalogue: a failing check alerts per room after five minutes, and new
  alerts cover the gateway (probed over HTTPS with its own authority), starved
  or timing-out remotes, quarantined routing, a stalled policy worker, down or
  flapping services, broken monitoring and btrfs space, with critical and
  warning severities and inhibition behind a runtime or gateway outage. The
  gateway, policy worker and callback relay write their own metrics to
  node_exporter textfiles (never `/metrics` on the LAN listener), remotes
  report what they gave up waiting for through `POST /api/v1/telemetry`, and
  the exporter adds the routing executor's switch times, outcomes, failures
  and resends. `monitor: optional` keeps a device you know is broken out of
  control health. Phone delivery is unchanged.
- A locked room no longer blocks shared sources in other rooms: another room is
  refused only what would change the locked room's route, such as driving a
  device it is showing. Lock and Unlock live under Info on Remotes; the remote
  itself shows only the lock state.
- Web layout: below 1180 pixels one bar holds the menu, the page title, the
  page's actions and the mark at the right. On Remotes the room name with ▾
  replaces "Remotes" and Info and Log leave the room row for the bar; the
  light/dark switch moves into the menu, and phones no longer repeat the title,
  or Home's mark and tagline, under it. The desktop sidebar is 128 pixels without
  the wordmark, and a 60-pixel rail until Remotes shows its right panels at 1200;
  without those panels the rooms list keeps a panel's width. A phone on its side
  gets the whole remote, keys beside volume. Installed iPhone apps draw every
  page under the translucent status bar with the safe-area inset in the bar, not
  below it, and the remote clears the home indicator.
- Host layout: everything Thermite keeps under `/srv` lives in one root-owned
  installation root, `/srv/thermite`, a Btrfs subvolume where its parent is
  Btrfs: `runtime/` holds the service's state (and is the `thermite` account's
  home), `access/` the HTTPS gateway. `instance/host.yaml` no longer takes
  `state_root`; an optional `root` moves the whole installation. The gateway
  root is no longer derived by appending `-access`. `uninstall --purge` removes
  only `runtime/`, and install and upgrade refuse an existing root holding
  anything else. Existing installs are moved by hand before upgrading; there is
  no automatic migration.
- Remotes: a locked room shows a padlock on the bubble for what it shows, Off
  included, greys out every other bubble, and explains the lock (with a
  schedule's end) when the padlocked bubble is selected; the separate lock line
  is gone. Administrators can right-click or long-press a source or Off on the
  web, or right-click it or press `o` in the terminal, to lock the room on it:
  another source is chosen first and the room is locked only once it reports
  that source, and the lock API's optional `desired` refuses with 409
  `room_state_changed` if the room no longer shows it. While a room is locked,
  its keys and controls are greyed too. A room that is Off now selects Off and
  shows no remote until a device bubble is chosen.
- Room lists show a padlock after a locked room's source, and their labels say
  how it is locked: Home, and the Remotes room list in the browser and the
  terminal. The gateway's new `GET /api/v1/locks` reports every room's lock in
  one read, which clients poll only while a room list is on show.
- Security-relevant, opt-in: `guest_http` in `instance/host.yaml` opens a
  plain-HTTP Guest port on the gateway (13626 by default, extending the
  allocation to 13600–13626) for phones on a guest network. It binds only the
  listed addresses, closes connections from outside `clients`, and serves Home
  and Remotes as a Guest only: no sign-in, cookies, credentials, cameras,
  pairing or administration, with Origin and JSON checks on controls. Locks
  apply as over HTTPS. `thermite status` lists its addresses and install
  checks them. See [Guest access over plain HTTP](docs/installation.md#guest-access-over-plain-http)
  for the trade-offs.
- Remotes: `routing.rooms.<id>.audio` names the device a room's Volume and
  Mute drive, such as the streaming amplifier beside a passive desk monitor or
  a soundbar in a room nested under a Building. Validation requires one with a
  volume thermite controls, in a room the room covers or its own receiver or
  display. Since the remote model came from the house file alone, such rooms
  showed "No audio", though the gateway accepted the device's volume. Without
  `audio`, a receiver on a zone of its own no longer gives its room the main
  zone's volume; its display's is used. A room under a Building lists, and its
  gateway accepts, the devices in rooms nested in it. The Sonos volume and
  access callback tests the private site dropped are restored, with fictional
  devices.
- `gateway: {port: N}` in `instance/host.yaml` moves the HTTPS application off
  13600, the default. A moved gateway frees 13600 for `guest_http.port`; every
  other collision is still refused. Install and upgrade take the port from the
  host file, never from the release being replaced, so an upgrade closes the
  old listener, binds the new one and checks HTTPS readiness there; the Guest
  page's sign-in link, `thermite access stage`, `thermite remote`'s fallback
  and `thermite status` use it too. `thermite tui` and its bare `--url HOST`
  follow the selected site's port (13600 without a site), and say so plainly
  when a port answers plain HTTP. Bookmarks, home-screen apps and saved
  terminal logins are per address: see
  [moving the HTTPS application](docs/ports.md#moving-the-https-application).
- Routing: rooms on different zones of one receiver can share a source cabled
  to the receiver itself: list it under each room's `receiver.sources` on its
  input. Each room switches and powers only its own zone, so either can turn
  off without taking the other's picture; the source is never synced, never one
  room's sleep source, and under `idle: standby` sleeps only once no room uses
  it. Validation refuses rooms on one receiver that disagree about which input
  such a source is on, or that put another signal on it.
- Routing: a receiver zone can follow another room's zone of the same
  receiver (`receiver.sync_with: ROOM`). While both rooms show the same matrix
  source, the follower's zone takes the leader's input, so both screens show
  one picture. The follower falls back to its own matrix output before the
  leader changes (break before) and syncs only once the leader's output shows
  the source (make after); a follower turned off or switched elsewhere at its
  own devices is left alone. Under the lifecycle planner a synced route leases
  the leader's output, so it is neither moved nor parked while either room
  uses it. Room locks accept the synced input.
- `thermite tui` runs the terminal remote on any computer with thermite
  installed, with no private site: it reads the house from the gateway, opens
  `https://thermite:13600` by default, and takes `--url` as `HOST`,
  `HOST:PORT` or an https URL. `--ca-file` trusts a copy of the server's
  `tls-cert.pem` once and is remembered for that address; on the server, the
  installed gateway's authority is used automatically. An unreachable,
  unresolvable or untrusted gateway gets a two-line explanation.
- Remotes: the terminal locks and unlocks a room with `K`; web keyboard
  shortcuts obey locks; the lock control states its reason and last error;
  schedule locks show their end time; one failed status refresh no longer pauses
  controls; a Guest asking for an account-only page is not signed out; browser
  live updates reconnect after a gateway restart; source bubbles are announced
  as buttons rather than tabs.
- Installs and upgrades share one native readiness allowance
  (`--native-timeout`) across startup, a settle before gateway commissioning,
  commissioning and final readiness. Dropped native reads retry until the
  deadline and writes never repeat; bridged and initializing Things are
  pending, only configuration errors fail fast, and Things still initializing
  at the final check are warnings. A failed or crash-looping unit ends a wait.
- A run that fails after stopping services restarts them; Ctrl-C lets the host
  phase clean up. Unit ownership is recorded in `/etc/thermite/units.json`, so
  timezone and template changes no longer block upgrades. After a failed
  upgrade the installed command runs the pinned release, the Resume line names
  the fetched commit, and re-pinning an older release needs `--allow-downgrade`.
  Application environments install from a hashed lock and are rebuilt after a
  Python upgrade. Legacy unit namespaces, site launchers and renamed-verb
  aliases are removed.
- Root helpers refuse symlinked or hard-linked native configuration and never
  write through it. The HTTPS gateway uses a private certificate authority with
  an 825-day server certificate that renews automatically; a legacy self-signed
  certificate is replaced once, with a notice to trust the new authority on each
  client. `host.yaml` is validated before any unit is generated, and
  interrupted deploys stay tracked for cleanup.
- House files are validated strictly: unknown or mistyped keys get "did you
  mean" hints, and missing, unparsable or invalid house and host files exit 2
  with `file:line:col`. `mac` is optional except for Sonos; `notes` and
  `control4` are accepted documentation keys. `validate` runs every generate
  check, `generate --prune` removes outdated generated files, and `status`,
  `discover` and `ir-profile` have real `--json` output and exit codes.
  `docs export` no longer deletes the Markdown it builds from.
- The sandbox's read-only configuration fails closed: every Item on a
  commanding channel is guarded whatever its binding, and a rule without a SEND
  declaration is refused.
- Routing quarantines a device only when a command may have been sent without
  an answer; an unreachable or refusing device fails only that route, and
  quarantine clears itself after a fresh read. HEOS reads the receiver in its
  verified AppCommand format, and Android TV pairing no longer loops on a failed
  restore or reports a transient PIN state as unpaired.
- Vendor facts (probe and discovery ports, remote layouts, readback inputs,
  device keys, Control4 validation, the Android TV handler pool) live in their
  integration modules; generated output is unchanged. Denon and Marantz
  receivers report their selected input in room diagnostics.
- The build backend reads `[project]` and builds sdists; CI runs the checks on
  Python 3.11-3.14 for pushes and pull requests, and docs publish only after it
  passes. The Ubuntu ISO installs `python3-venv`.

- `thermite install --config DIR` deploys the complete stack and `thermite
  upgrade --config DIR` updates the application, native services, monitoring,
  HTTPS gateway and identity schema in one approved run. The stable command
  switches only after readiness; failed runs retain their candidate and backups.
- Installation checks firewall access, policy ownership and kernel rule support
  before stopping services or replacing units. Failed firewall inspection now
  shows its diagnostic and explains recovery when kernel modules are missing.
- Gateway commissioning writes the callback port in jUPnP's required integer
  string format and repairs an earlier decimal-string value on retry. Timeout
  errors identify the stalled operation; failed runs only claim an identity
  backup when that backup has actually been recorded.
- Runtime, native add-on and monitoring readiness use the successful polling
  result to complete their step. A redundant request can no longer turn a
  successful wait into an immediate failure during startup; later checks still
  query the running services.
- Final native readiness now follows gateway commissioning and service
  activation, then requires ten seconds of complete, stable initialization.
  Readiness and final health share the same Thing policy. Brief REST and Sonos
  handler reloads caused by commissioning are polled within their deadlines;
  authentication and configuration failures still stop deployment. A real
  isolated openHAB/jUPnP lifecycle regression covers configuration readback,
  handler recovery and unchanged credentials without restarting the JVM.
- Gateway deployment adopts existing authority and TLS, backs up stopped identity
  state before migrations, verifies callback routes and seals native ingress.
  Local terminal clients discover the verified HTTPS endpoint and certificate;
  installation grants no household role. New sites start with Security off.

- Thermite is the canonical application repository. New private sites track only
  configuration and an exact release pin; deployment derives runtime files from
  committed inputs using that release, including rollback.
- Denon/Marantz routing status requests use the receiver's accepted XML wire
  format, restoring power and input probes before source changes and Off.
- Root and `/overview/` open Thermite Home while native sign-in callbacks and
  deliberate runtime administration remain available. The web and terminal
  share navigation and a System view with explicit Advanced tools access;
  local monitoring interfaces retain their loopback bindings. System metadata
  is administrator-only in authenticated mode and loads without polling.

- Fresh installation provisions private internal runtime access automatically,
  with durable interrupted-setup recovery and no native account/token pages.
  Existing credentials are retained; advanced token import is explicit.
- Installation validates configuration without rerunning the developer test
  suite. Deployment authenticates before writing and distinguishes failed
  administrative checks from missing pairing-log protection.
- Installation completion reports device pairing/connectivity warnings while
  still requiring healthy runtime handlers, configuration and monitoring.
  Ordinary health checks continue to fail for unavailable devices.
- Daemons and containers use the `thermite-` namespace, with a shared
  `thermite.target` and `thermite.slice`. Legacy registrations migrate only
  after ownership checks; independent application accounts are never renamed.
- Installation uses concise status and confirmation output by default.
  Noninteractive administrative commands resume progress animation after
  authentication; `--verbose` keeps command details and routine output.
- Access release and state parents must be protected from service-account
  replacement before staging executes or writes application files. Existing
  shared parents need the documented permission migration.
- Access releases include a protected activation script for first installation
  and upgrades, with an explicit service cutover and running-release check.
- Upgrade backups are published only after successful archive creation, with
  completion evidence required for reuse. Interrupted and legacy unverified
  archives are retained without authorizing a migration.
- Upgrade planning includes missing prerequisites, and approved upgrades carry
  their approval through native startup recovery.
- Startup HTTP reads enforce the remaining deadline through response headers
  and bodies, including token validation.
- Arch Linux is the primary server example and default installer ISO base,
  using native guided disk and account setup. Ubuntu Server remains an
  alternative. Both ISO variants bundle the application.
- Published CPU, RAM, storage and network planning requirements for the full
  stack, with a repeatable fictional-house acceptance recipe.
- Installation checks generated files and private Git before changing the
  host. Cold boot checks share one startup budget across cache preparation,
  console readiness, authentication and graceful cache shutdown.
- Missing container images download before service startup, with visible
  progress, so first-time transfers do not consume systemd's launch timeout.
- Fresh native userdata builds its initial cache without add-ons and waits
  for the priming JVM to exit. Authenticated readiness checks add-ons, Thing
  handlers and metrics before proceeding; incomplete cache preparation fails
  closed and preserves its diagnostic marker.
- Failed access staging removes its partial release while preserving previous
  releases and persistent state. Environment failures retain a private diagnostic
  log; retry with a new plan directory after correcting the cause.
- Access staging saves a private, reviewable ownership script that the owner
  can resume, followed by service-user verification before activation.
- Access staging requires a trusted operator plan. Its custody helper rejects
  replaced paths and applies ownership through file descriptors, keeping
  handoff replay inside the reviewed release and state manifest.
- Access service units now use directive-specific systemd path escaping,
  including literal spaces, quotes and environment-variable characters.
- The policy worker configures its identity database before importing models
  in a fresh service process.
- Gateway shutdown drains active requests and closes event streams within a
  bounded cleanup window before systemd's stop deadline.
- Installation waits for native authentication during startup before offering
  to replace a saved API token; successful retries preserve the credential.
- Boot report collection retries temporary REST registration outages within
  its startup deadline and reports terminal query failures without a traceback.
  [Installation handoff](docs/installation-handoff.md) records artifact-specific
  guest coverage and remaining verification limits.
- A contiguous listener allocation at 13600–13625, starting with the site's
  HTTPS service and including each runtime's loopback shutdown control.
  Existing installations need the documented port migration.
- Updated documentation with screenshots of the web and terminal remotes,
  captured from the fictional example.
- Application services run as `thermite:thermite`, including native container
  startup. Existing Thermite IDs and data are preserved; conflicting legacy
  account names require administrator review before migration. Deployed files
  receive explicit ownership and permissions.
- Compact shared web navigation and improved Sony standby and command-error
  handling.
- Ordered control and error snapshots: older reads cannot overwrite newer
  native events, including unchanged-value events and reconnects.
- Apple TV commands are attempted once after dispatch; a lost acknowledgement
  reports uncertainty instead of automatically repeating a toggle or skip.
- Native HEOS receiver playback, gated by a fresh main-zone power/input read.
- Sixteen finite source CEC requests through an explicitly wired BK-808, plus
  optional model-verified Global Caché IR profiles for wider disc remote support.
  Physical player acceptance and learned IR codes remain commissioning steps.
- Handler-pool telemetry, actionable Prometheus rules, Alertmanager, a finite
  notification adapter and self-hosted ntfy. New services require owner
  installation; phone delivery is a separate endpoint/subscription setup.
- A reproducible, pinned Android TV connection lifecycle repair, with bounded
  connection opening and cancellation. Ordinary deployment does not activate
  this native binding replacement; it requires controlled owner maintenance.
- A reproducible, pinned HEOS binding reconnect repair for openHAB 5.2.3. Each
  reconnect closes the previous telnet sockets and their reader threads, and a
  quiet event stream is no longer reset on every heartbeat after two hours.
  `make check` fails when the openHAB pin moves, with instructions to retire or
  rebase the patch. Activation is a controlled owner step, as for Android TV.
- Explicit route ownership with optional unused-USB parking and last-consumer
  source standby. Independent device actors execute concurrently, while shared
  sources, AVR zones and manual controls retain protection. Route readiness,
  endpoint deactivation and cleanup are reported separately; event-driven
  reconciliation adds no polling loop.
- Label network reachability as Reachable / No response in the activity feed,
  keeping ping observations distinct from a device's reported power.
- Clear inherited directory set-ID bits during installation so private-state
  permission repair completes on existing installations.
- Keep the native HEOS bridge's optional-account diagnostic visible as a
  warning for online, account-free local transport, rather than blocking boot.
- Ask once per install, upgrade or uninstall run, including nested deployment
  ownership handoff. Show the direct native token-creation page and distinguish
  retained administrator accounts from first-run setup.

Security activation remains an explicit site choice. Installing this release
neither enables accounts nor commissions physical devices.
