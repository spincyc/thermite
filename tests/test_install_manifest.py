"""Each install step declares what it installs; together they are the set
an install transaction collects and the engine records.

Fictional site and host; nothing on this host is read or changed.
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import DEFAULT, Mock

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

import oh_apparmor  # noqa: E402
import oh_deploy as deploy  # noqa: E402
import oh_units  # noqa: E402
from oh_install import changeover, engine, ingress, manifest, steps  # noqa: E402
from oh_install.model import Step  # noqa: E402
from oh_install.system import Stat, System  # noqa: E402
from tests.test_deploy import HOST, MUSIC_HOST, VERSIONS  # noqa: E402

ROOT = Path("/srv/thermite-fixture")
UNITS = Path("/etc/systemd/system")


def context(root=ROOT, base=HOST):
    host = {**base, "root": str(root)}
    prepared = {name: deploy.Blob(text.encode()) for name, text in deploy.render_units(VERSIONS, host).items()}
    prepared["conf/services/addons.cfg"] = deploy.Blob(b"binding = http\n")
    return steps.Context(Path("/home/owner/fixture-site"), VERSIONS, host, "b" * 40, "c" * 64, "house",
                         "192.0.2.10", prepared=prepared, application={"version": "1.0", "digest": "d" * 64})


def system(*, apparmor=True, present=()):
    found = Mock(spec=System)
    found.read_bytes.side_effect = lambda path: (b"Y\n" if apparmor else b"N\n") if path == oh_apparmor.MODULE_ENABLED else None
    found.lexists.side_effect = lambda path: Path(path) in present
    # Optional helper/music state dirs are found only where present names them.
    found.stat.side_effect = lambda path: None if Path(path) in (
        ROOT / "runtime/music", ROOT / "runtime/climate/secrets", ROOT / "runtime/appliances/secrets",
        ROOT / "runtime/power/secrets",
    ) and Path(path) not in present else DEFAULT
    return found


def declared(apparmor=True, present=(), host=HOST):
    ctx = context(base=host)
    return {item.path: item for item in manifest.desired(changeover.switching(ctx, None),
                                                         system(apparmor=apparmor, present=present), ROOT)}


class Inventory(unittest.TestCase):
    def test_every_installed_unit_drop_in_and_wants_link_is_declared(self):
        items = declared()
        for target in deploy.host_units(HOST).values():
            with self.subTest(target=target):
                self.assertEqual(items[target].cls, "unit")
        self.assertEqual(items[Path("/etc/systemd/system/thermite-openhab.service.d/50-container-lifecycle.conf")].unit,
                         oh_units.RUNTIME, "a drop-in names the unit it extends")
        self.assertEqual(items[Path("/etc/containers/systemd/thermite-openhab.container")].unit, oh_units.RUNTIME)
        # The gateway and its worker are containers too: the quadlet and
        # lifecycle drop-in of each, which a release's stage writes and the
        # gateway step installs.
        for name in (oh_units.ACCESS, oh_units.ACCESS_WORKER):
            quadlet = Path("/etc/containers/systemd") / (name.removesuffix(".service") + ".container")
            self.assertEqual((items[quadlet].cls, items[quadlet].unit), ("unit", name))
            self.assertEqual(items[UNITS / (name + ".d") / "50-container-lifecycle.conf"].unit, name)
            self.assertNotIn(UNITS / name, items, "no host unit of a contained service")
        links = {path: item.target for path, item in items.items() if item.cls == "link"}
        self.assertEqual(links, {
            UNITS / "multi-user.target.wants" / ingress.UNIT: ingress.UNIT_FILE,
        }, "the boot target's own link is the guard's, never an item; a quadlet's generator enables it")

    def test_no_step_declares_the_unit_record_earlier_releases_wrote(self):
        # The upgrade from one of them sets it aside with what it no longer
        # declares; a rollback or a revert puts it back.
        self.assertNotIn(manifest.UNIT_RECORD, declared())
        self.assertFalse([path for path, item in declared().items() if path.parent == manifest.UNIT_RECORD.parent
                          and path.suffix == ".json"])

    def test_boundary_firewall_and_confinement_carry_their_live_classes(self):
        items = declared()
        self.assertEqual((items[ingress.RULE_FILE].cls, items[ingress.RULE_FILE].apply_unit), ("nft", ingress.UNIT))
        self.assertEqual(items[ingress.UNIT_FILE].cls, "unit")
        self.assertEqual({path: items[path].cls for path in (oh_apparmor.POLICY, oh_apparmor.CONFIG, oh_apparmor.LICENSE)},
                         {oh_apparmor.POLICY: "apparmor", oh_apparmor.CONFIG: "file", oh_apparmor.LICENSE: "file"})
        without = declared(apparmor=False)
        self.assertEqual(without[oh_apparmor.CONFIG].cls, "file")
        self.assertNotIn(oh_apparmor.POLICY, without, "a disabled AppArmor installs no policy")

    def test_state_is_migrated_trees_records_and_shared_logs(self):
        runtime, access = ROOT / "runtime", ROOT / "access"
        classes = {path: item.cls for path, item in declared().items() if engine.below(path, ROOT)}
        self.assertEqual(classes, {
            **{runtime / name: "tree" for name in ("conf", "userdata", "addons", "metrics", "exporter/app", "atv/app",
                                                   "atv/venv", "atv/secrets", "secrets", "monitoring/grafana",
                                                   "monitoring/secrets")},
            **{runtime / "deploy" / name: "file" for name in ("deployed.json", "deployed.pending.json",
                                                               "service-account.json")},
            **{runtime / name: "shared" for name in ("logs", "backups", "deploy/history", "textfile")},
            runtime / "monitoring/prometheus": "shared-pinned",
            access / "releases": "versioned", access / "state": "tree", access / "inputs": "tree",
            access / "tls-cert.pem": "file", access / "backups": "shared",
        })
        prometheus = declared()[runtime / "monitoring/prometheus"]
        self.assertEqual((prometheus.image, prometheus.value), ("prometheus", VERSIONS["prometheus"]["image"]["digest"]))

    def test_music_is_its_unit_and_its_state_copied_aside_when_its_image_changes(self):
        music, state = deploy.INSTALLED[deploy.MUSIC_QUADLET], ROOT / "runtime/music"
        items = declared(host=MUSIC_HOST)
        self.assertEqual({path: items[path].cls for path in deploy.host_units(MUSIC_HOST).values()},
                         {path: "unit" for path in deploy.host_units(MUSIC_HOST).values()})
        self.assertEqual(items[music].unit, oh_units.MUSIC)
        self.assertNotIn(UNITS / "thermite.target.wants" / oh_units.MUSIC, items, "its generator enables a quadlet")
        self.assertEqual((items[state].cls, items[state].image, items[state].value),
                         ("shared-pinned", "music_assistant", VERSIONS["music_assistant"]["image"]["digest"]))
        self.assertIn("music_assistant", manifest.pins(context(base=MUSIC_HOST)))
        without = declared()
        for path in (*(deploy.INSTALLED[source] for source in deploy.MUSIC_UNITS), state):
            self.assertNotIn(path, without)
        self.assertNotIn("music_assistant", manifest.pins(context()))
        # Once music: goes, its state stays where it is, never deleted.
        self.assertEqual(declared(present=(state,))[state].cls, "shared")
        engine.check_items([item.to_json() for item in declared(host=MUSIC_HOST).values()], str(ROOT), recorded=False)

    def test_the_callback_relay_is_declared_once_its_map_exists(self):
        relay = Path("/etc/containers/systemd/thermite-access-callbacks.container")
        lifecycle = UNITS / "thermite-access-callbacks.service.d/50-container-lifecycle.conf"
        # As a release before the containers installed it: a host unit, which
        # the upgrade from one sets aside with its link.
        earlier = UNITS / oh_units.ACCESS_CALLBACKS
        self.assertFalse({relay, lifecycle, earlier} & set(declared()))
        for present in (ROOT / "access/inputs/callbacks.json", relay, earlier):
            with self.subTest(present=present):
                items = declared(present=(present,))
                self.assertEqual((items[relay].cls, items[relay].unit), ("unit", oh_units.ACCESS_CALLBACKS))
                self.assertEqual((items[lifecycle].cls, items[lifecycle].unit), ("unit", oh_units.ACCESS_CALLBACKS))
                self.assertNotIn(earlier, items)
                self.assertNotIn(UNITS / "thermite.target.wants" / oh_units.ACCESS_CALLBACKS, items)
                engine.check_items([item.to_json() for item in items.values()], str(ROOT), recorded=False)

    def test_the_set_is_what_the_engine_accepts(self):
        items = [item.to_json() for item in declared().values()]
        tools = {name: f"/usr/bin/{name}" for name in engine.TOOLS}
        self.assertEqual(engine.validate_desired({"kind": "upgrade", "tools": tools, "items": items}, str(ROOT))["items"],
                         sorted(items, key=lambda item: item["path"]))

    def test_conflicting_or_nested_declarations_are_refused(self):
        class Declares(Step):
            def __init__(self, *items):
                self.items = items

            def desired(self, system):
                return list(self.items)

        tree = manifest.Item(ROOT / "runtime/conf", "tree")
        cases = ((Declares(tree), Declares(manifest.Item(tree.path, "shared")), "both tree and shared"),
                 (Declares(tree), Declares(manifest.Item(tree.path / "x", "file")), "items never nest"),
                 (Declares(manifest.Item(Path("/etc/passwd"), "file")), "outside what Thermite may own"))
        for *declaring, words in cases:
            with self.subTest(words=words), self.assertRaisesRegex(manifest.ManifestError, words):
                manifest.desired(declaring, system(), ROOT)
        self.assertEqual(manifest.desired([Declares(tree), Declares(tree)], system(), ROOT), [tree])


class Links(unittest.TestCase):
    def test_wants_links_come_from_our_own_install_section(self):
        text = "[Unit]\nPartOf=thermite.target\n\n[Install]\nWantedBy=thermite.target\n"
        self.assertEqual(manifest.wants_links(text, oh_units.ACCESS), [manifest.link(oh_units.ACCESS)])
        self.assertEqual(manifest.wants_links(deploy.render_target(), oh_units.TARGET), [],
                         "the target is wanted by multi-user.target: the boot guard")
        self.assertEqual(manifest.wants_links("[Unit]\nWantedBy=thermite.target\n", "x"), [],
                         "only [Install] says what enabling links")


class Installed(unittest.TestCase):
    def test_a_missing_manifest_is_none_and_a_damaged_one_refuses(self):
        found = system()
        self.assertIsNone(manifest.installed(found, ROOT))
        found.read_bytes.side_effect = lambda path: b"{}"
        with self.assertRaisesRegex(manifest.ManifestError, "is damaged"):
            manifest.installed(found, ROOT)
        found.read_bytes.side_effect = lambda path: None
        found.lexists.side_effect = lambda path: True
        with self.assertRaisesRegex(manifest.ManifestError, "cannot be read"):
            manifest.installed(found, ROOT)

    def test_presence_probes_only_fixed_paths(self):
        found = system(present=(ingress.RULE_FILE,))
        found.directory_entries.return_value = []
        self.assertEqual(manifest.thermite_present(context(), found), [ingress.RULE_FILE])
        probed = {Path(call.args[0]) for call in found.lexists.call_args_list}
        self.assertTrue(all(path.is_absolute() and "*" not in str(path) for path in probed))
        found.directory_entries.assert_called_once_with(ROOT)
        found.listdir.assert_not_called()

    def test_presence_is_state_in_the_root_never_the_engines_transactions(self):
        found = system()
        for entries, present in ((None, []), ([".transaction"], []), ([".transaction", "runtime"], [ROOT]),
                                 (["access"], [ROOT])):
            found.directory_entries.return_value = entries
            self.assertEqual(manifest.thermite_present(context(), found), present, entries)

    def test_recovery_names_the_stop_the_moves_and_the_install(self):
        text = manifest.missing_recovery(context())
        for words in ("systemctl stop thermite.target thermite.slice", "/etc/thermite-native.nft",
                      "thermite install --config /home/owner/fixture-site", "Nothing was changed",
                      "#a-missing-manifest"):
            self.assertIn(words, text)

    def test_tools_are_found_only_in_the_engines_program_directories(self):
        found = system()
        found.stat.side_effect = lambda path: Stat(0, 0, 0o755, False, 0) if str(path).startswith("/usr/sbin/") else None
        found.which.return_value = "/usr/local/bin/podman"
        self.assertEqual(manifest.tools(found), {name: f"/usr/sbin/{name}" for name in engine.TOOLS})
        engine.check_tools(manifest.tools(found))
        found.stat.side_effect = lambda path: (Stat(0, 0, 0o755, False, 0) if str(path).startswith("/usr/bin/")
                                               and path.name != "podman" else None)
        self.assertIsNone(manifest.tools(found)["podman"], "never from PATH outside the program directories")
        found.stat.side_effect = lambda path: None
        with self.assertRaisesRegex(manifest.ManifestError, "no systemctl program"):
            manifest.tools(found)

    def test_transaction_ids_are_the_engines(self):
        self.assertRegex(manifest.transaction_id(lambda: 1793873700), r"^20261105T\d{6}Z-[0-9a-f]{6}$")
        self.assertTrue(engine.ID.fullmatch(manifest.transaction_id()))


if __name__ == "__main__":
    unittest.main()
