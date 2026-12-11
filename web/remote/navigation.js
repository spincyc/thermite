/* Shared view names and hierarchy; navigation never operates a device. */
(function (global) {
  "use strict";
  const pages = [
    { id: "home", screen: "home", key: "F1", label: "Home", href: "home.html", top: true, guest: true },
    { id: "remotes", screen: "remote", key: "F2", label: "Remotes", href: "./", top: true, module: true, guest: true,
      detail: "Watch and listen in every room", note: "Pair devices from the Remotes menu", compact: "Rooms, devices & pairing" },
    { id: "pairing", screen: "pairing", key: "F6", label: "Pair devices", href: "pair.html", parent: "remotes", auth: true },
    { id: "security", screen: "security", key: "F3", label: "Security", href: "security.html", top: true, module: true,
      detail: "Accounts and access", note: "Accounts, locks and schedules", compact: "Accounts & access" },
    { id: "cameras", screen: "cameras", key: "F4", label: "Cameras", href: "cameras.html", top: true, module: true,
      detail: "Camera status and viewing", note: "Open a camera when you need it", compact: "Status & viewing" },
    { id: "site", screen: "topology", key: "F5", label: "Site", href: "topology.html", top: true, module: true,
      detail: "Configured video and USB connections", note: "Explore without switching a source", compact: "Configured connections" },
    { id: "climate", screen: "climate", key: "F11", label: "Climate", href: "climate.html", top: true, module: true, guest: true,
      detail: "Zones, schedules and hydronic plant", note: "Named presets, time-of-day schedules and boiler plant", compact: "Zones, presets & plant" },
    { id: "appliances", screen: "appliances", key: "F12", label: "Appliances", href: "appliances.html", top: true, module: true, guest: true,
      detail: "Refrigeration and kitchen appliances", note: "Zones, SuperCool/SuperFrost, IceMaker and modes", compact: "Fridges, freezers & modes" },
    { id: "power", screen: "power", key: "W", label: "Power", href: "power.html", top: true, module: true, guest: true,
      detail: "Smart plugs and electrical loads", note: "Local switches, metering and load checks", compact: "Smart plugs & loads" },
    { id: "system", screen: "system", key: "F10", label: "System", href: "system.html", top: true, system: true },
    { id: "settings", screen: "settings", key: "F7", label: "Room settings", href: "settings.html", account: true, auth: true },
    { id: "users", screen: "users", key: "F8", label: "Users", href: "users.html", parent: "system", admin: true, account: true },
    { id: "access", screen: "account", key: "F9", label: "Account", href: "access.html", account: true }
  ].map(entry => Object.freeze({ ...entry, path: {
    home: "/", remotes: "/remotes/", pairing: "/pairing/", security: "/security/",
    cameras: "/cameras/", site: "/site/", climate: "/climate/", appliances: "/appliances/", power: "/power/",
    system: "/system/", settings: "/room-settings/", users: "/users/", access: "/account/"
  }[entry.id] }));
  // Generated pages carry this marker. Source previews keep relative links.
  function hosted(location = global.location) {
    if (!location || !/^https?:$/.test(location.protocol)) return false;
    if ((location.pathname || "").startsWith("/static/remote/")) return true;
    return global.document?.documentElement?.dataset?.thermiteHosted === "true";
  }
  function asset(name) { return (hosted() ? "/static/remote/" : "") + name; }
  // What the sample fakes is in files of its own (*-mock.js), which no
  // phone loads: a page names its own in its head before this script
  // (<link rel="thermite-mock">), and they are written into it, to run in
  // order before its deferred scripts, only for ?backend=mock or a source
  // preview, which has no house (README.md).
  function mocked(location = global.location) {
    return new URLSearchParams(location?.search || "").get("backend") === "mock" || !hosted(location);
  }
  function loadMocks(document) {
    if (!document || document.readyState !== "loading" || typeof document.write !== "function" || !mocked()) return;
    document.querySelectorAll('link[rel="thermite-mock"]').forEach((link) => {
      const address = link.getAttribute("href") || "";
      // Only a file of this site's, as the generator writes its address.
      if (/^(?:\/static\/remote\/)?[a-z-]+-mock\.js(?:\?v=[0-9a-f]+)?$/.test(address)) document.write('<script defer src="' + address + '"><\/script>');
    });
  }
  loadMocks(global.document);
  function canonical(path) {
    const page = pages.find(entry => entry.path === path || "/static/remote/" + (entry.href === "./" ? "" : entry.href) === path
      || entry.id === "remotes" && path === "/static/remote/index.html");
    return page?.path || null;
  }
  function allowed(entry, access) {
    // The plain-HTTP Guest listener serves Home and Remotes only (oh_identity/guest.py).
    if (access?.guestOnly) return entry.guest === true;
    if (entry.auth && access?.accountsExist && !access.accountsExist()) return false;
    if (entry.id === "pairing" && access?.has && !access.has("pairing.manage")) return false;
    if (entry.system) return Boolean(access && (access.native || access.canEdit()));
    if (entry.account && access?.native) return false;
    return !entry.admin || Boolean(access && access.canEdit());
  }
  // target: the room Remotes and Room settings open on.
  function href(id, search = "", target) {
    const page = pages.find(entry => entry.id === id) || pages[0], params = new URLSearchParams();
    const backend = new URLSearchParams(search).get("backend");
    if (["mock", "native"].includes(backend)) params.set("backend", backend);
    const key = { remotes: "room", settings: "room" }[id];
    if (key && typeof target === "string" && /^[a-z][a-z0-9_]{0,79}$/.test(target)) params.set(key, target);
    return (hosted() ? page.path : page.href) + (params.size ? "?" + params.toString() : "");
  }
  const api = { pages: Object.freeze(pages), allowed, href, hosted, canonical, asset, mocked };
  global.ThermiteNavigation = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
