"""The house file is closed and typed, its problems exit 2, and the house
verbs report what they find the same way."""
import contextlib
import copy
import io
import ipaddress
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))
import oh_cli
import oh_discover
import oh_docs
import oh_inventory
import oh_paths
import oh_render
from oh_cli import discover, status
from oh_conf import House

EXAMPLE = oh_inventory.load(AREA / "instance/devices.yaml")
DOCUMENTS = [AREA / "README.md", AREA / "FAQ.md", *sorted((AREA / "docs").glob("*.md")),
             *sorted((AREA / "site/pages").glob("*.md"))]
FENCED = re.compile(r"^```ya?ml\n(.*?)^```", re.MULTILINE | re.DOTALL)


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            mock.patch.object(oh_paths, "require_compatible"):
        code = oh_cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class Scratch(unittest.TestCase):
    def setUp(self):
        scratch = AREA / ".scratch/test-house-config"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def house(self, data, name="devices.yaml") -> Path:
        path = self.root / name
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path


class Loading(Scratch):
    def test_missing_and_unparsable_files_are_config_errors_with_their_position(self):
        with self.assertRaisesRegex(oh_inventory.ConfigError, r"nothing\.yaml: cannot be read"):
            oh_inventory.load(self.root / "nothing.yaml")
        with self.assertRaises(oh_inventory.Unreadable):
            oh_inventory.load(self.root / "nothing.yaml")
        broken = self.house("version: 1\ndevices: [\n  - a\n")
        with self.assertRaises(oh_inventory.ConfigError) as caught:
            oh_inventory.load(broken)
        self.assertEqual((caught.exception.line, caught.exception.column), (3, 3))
        self.assertTrue(str(caught.exception).startswith(f"{broken}:3:3: is not YAML"))

    def test_every_house_verb_exits_2_naming_the_file(self):
        """check exits 1 for a house file with a problem, which it found; 2
        for one it could not read, as every verb does."""
        broken = self.house("version: 1\nrooms: {\n")
        invalid = self.house({**EXAMPLE, "devices": [{**EXAMPLE["devices"][0], "model": 900}]}, "invalid.yaml")
        for argv in (["generate", "--check", "--house"], ["check", "house", "--house"], ["dhcp-reservations", "--house"]):
            for path in (self.root / "missing.yaml", broken, invalid):
                with self.subTest(argv=argv, path=path.name):
                    code, _, err = run(*argv, str(path))
                    self.assertEqual(code, 1 if argv[0] == "check" and path != self.root / "missing.yaml" else 2)
                    self.assertTrue(err.startswith(f"thermite {argv[0]}: {path}"), err)
                    self.assertNotIn("Traceback", err)


class Closed(unittest.TestCase):
    def problems(self, change):
        data = copy.deepcopy(EXAMPLE)
        change(data)
        return oh_render.validate(data)

    def test_the_example_is_valid(self):
        self.assertEqual(oh_render.validate(copy.deepcopy(EXAMPLE)), [])

    def test_unknown_keys_and_names_are_refused_with_a_hint(self):
        cases = (
            (lambda d: d.update(rooom={}), "unknown top-level key 'rooom'; did you mean rooms?"),
            (lambda d: d["devices"][0].update(modle="X"), "example_tv: unknown key 'modle'; did you mean model?"),
            (lambda d: d["devices"][0]["controls"].update(observe=["sony_rst"]),
             "unknown observe integration 'sony_rst'; did you mean sony_rest?"),
            (lambda d: d["devices"][0]["controls"].update(observe=["sony_ip_control"]),
             "unknown observe integration 'sony_ip_control'; it is a control integration"),
            (lambda d: d["devices"][0]["controls"].update(obsrve=[]), "did you mean observe?"),
            (lambda d: d["devices"][0].update(room="example_wst"), "did you mean example_west?"),
        )
        for change, expected in cases:
            with self.subTest(expected=expected):
                self.assertTrue(any(expected in problem for problem in self.problems(change)), self.problems(change))

    def test_owner_documentation_keys_are_text(self):
        # Real sites annotate devices with notes and the driver `thermite control4 summary` suggests.
        def documented(data):
            data["devices"][0].update(notes="Wall-mounted; IR blaster behind the bar.", control4="tv_ip_sony.c4z")
        self.assertEqual(self.problems(documented), [])
        self.assertTrue(any("notes 7 must be text" in problem for problem in self.problems(lambda d: d["devices"][0].update(notes=7))))

    def test_wrong_types_are_problems_not_crashes(self):
        cases = (
            (lambda d: d.update(devices={"example_tv": {}}), "devices must be a list"),
            (lambda d: d["devices"].append("example_tv"), "devices[5]: must be a mapping"),
            (lambda d: d["devices"][0].update(model=900), "example_tv: model 900 must be text"),
            (lambda d: d["devices"][0].update(id=["x"]), "must be text"),
            (lambda d: d["devices"][0]["controls"].update(observe="sony_rest"), "controls.observe must be a list"),
            (lambda d: d["devices"][0]["controls"].update(observe=[{"x": 1}]), "unknown observe integration"),
            (lambda d: d["devices"][0].update(controls=["sony_rest"]), "controls must be a mapping"),
            (lambda d: d.update(later=["x"]), "later[0]: must be a mapping"),
            (lambda d: d.update(services="network"), "services must be a list"),
            (lambda d: d["rooms"]["example_west"].update({"in": ["x"]}), "is not another room id"),
            (lambda d: d["rooms"]["example_west"].update(tag={"x": 1}), "is not an openHAB Location tag"),
            (lambda d: d.update(control4={"rooms": {"Den": ["x"]}}), "which is not in rooms"),
        )
        for change, expected in cases:
            with self.subTest(expected=expected):
                found = self.problems(change)
                self.assertTrue(any(expected in problem for problem in found), found)

    def test_mac_is_optional_and_sonos_derives_udn_from_mac_or_explicit_config(self):
        data = copy.deepcopy(EXAMPLE)
        del data["devices"][0]["mac"]
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        self.assertEqual(oh_inventory.without_mac(house), ["example_tv"])
        self.assertNotIn("example-tv", [row[0] for row in oh_inventory.reservations(house)])
        self.assertEqual(oh_discover.compare(house, {})["no_mac"], ["example_tv"])
        sonos = {"id": "den_speaker", "room": "example_west", "kind": "soundbar", "ip": "192.0.2.30",
                 "model": "Arc", "controls": {"observe": ["sonos"]}}
        data["devices"].append(sonos)
        self.assertTrue(any("config.sonos.udn or the device's mac" in p for p in oh_render.validate(data)))
        sonos["config"] = {"sonos": {"udn": "RINCON_02000000003001400"}}
        self.assertEqual(oh_render.validate(data), [])

    def test_every_device_example_in_the_docs_validates(self):
        examples = [(document, block) for document in DOCUMENTS for block in FENCED.findall(document.read_text())
                    if re.search(r"^devices:", block, re.MULTILINE)]
        self.assertTrue(examples)
        for document, block in examples:
            with self.subTest(document=document.name):
                data, refused = oh_inventory.read(block)
                self.assertEqual(refused, [])
                data.setdefault("version", 2)
                self.assertEqual(oh_render.validate(data), [])


class Validate(Scratch):
    def stranger(self):
        """The Sony integration, rendering one Thing more: of no device, at no
        device's address."""
        from oh_integrations import sony_ip_control as sony
        render = sony.render

        def with_a_stranger(device, house, out):
            render(device, house, out)
            out.things["http:url:stranger"] = {"configuration": {"baseURL": "http://192.0.2.250/"}}
        return mock.patch.object(sony, "render", with_a_stranger)

    def test_it_builds_what_the_house_generates_and_reads_or_writes_no_conf(self):
        house = self.house(EXAMPLE)
        code, out, _ = run("check", "house", "--house", str(house), "--json")
        report = json.loads(out)["house"]
        self.assertEqual((code, report["status"], report["problems"]), (0, "ok", []))
        built = oh_render.build(House(copy.deepcopy(EXAMPLE)))
        self.assertEqual((report["devices"], report["things"], report["items"]),
                         (len(EXAMPLE["devices"]), *(len(table) for table in oh_render.objects(built)[:2])))
        self.assertGreater(report["things"], 0)
        self.assertEqual([path.name for path in self.root.iterdir()], ["devices.yaml"])
        # The switch went with the conf/ it named.
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exit_:
            oh_cli.main(["check", "house", "--house", str(house), "--conf", str(self.root / "conf")])
        self.assertEqual(exit_.exception.code, 2)
        self.assertIn("--conf", err.getvalue())
        themed = self.house({**EXAMPLE, "theme": "no-such-theme"}, "themed.yaml")
        code, out, _ = run("check", "house", "--house", str(themed), "--json")
        self.assertEqual((code, json.loads(out)["house"]["status"], json.loads(out)["status"]), (1, "invalid", "problems"))
        self.assertTrue(json.loads(out)["house"]["problems"][0].startswith("theme:"))

    def test_a_build_that_disagrees_with_the_house_is_its_problem_and_generate_writes_none_of_it(self):
        house, conf = self.house(EXAMPLE), self.root / "conf"
        problems = ["conf/yaml/sony_ip_control.yaml: Thing http:url:stranger: 'stranger' is not a device id in "
                    "instance/devices.yaml"]
        things = len(oh_render.objects(oh_render.build(House(copy.deepcopy(EXAMPLE))))[0])
        with self.stranger():
            code, out, _ = run("check", "house", "--house", str(house), "--json")
            report = json.loads(out)["house"]
            self.assertEqual((code, report["status"], report["problems"]), (1, "problems", problems))
            # Counted with the Thing that is the problem: the report is of what was built.
            self.assertEqual(report["things"], things + 1)
            code, out, err = run("check", "house", "--house", str(house))
            self.assertEqual((code, err.splitlines()[0]), (1, f"thermite check: {problems[0]}"))
            self.assertIn(" 1 problems", out)
            code, out, err = run("generate", "--house", str(house), "--conf", str(conf), "--root", str(self.root))
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err.splitlines(), [f"thermite generate: {problems[0]}",
                                            "thermite generate: what the house file generates disagrees with it, in 1 "
                                            "place; nothing done"])
        self.assertEqual([path.name for path in self.root.iterdir()], ["devices.yaml"])

    def test_a_device_nothing_watches_is_named_in_a_note_that_is_no_problem(self):
        house = self.house(EXAMPLE)
        code, out, err = run("check", "house", "--house", str(house))
        note = ("example_computer: it has an address and nothing reads whether it answers; list network_ping under "
                "its controls.observe to have it pinged")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, f"thermite check: note: {note}\n")
        self.assertTrue(out.endswith(" 0 problems, 1 note\n"), out)
        code, out, _ = run("check", "house", "--house", str(house), "--json")
        report = json.loads(out)["house"]
        self.assertEqual((code, report["status"], report["notes"]), (0, "ok", [note]))
        pinged = copy.deepcopy(EXAMPLE)
        next(device for device in pinged["devices"]
             if device["id"] == "example_computer")["controls"] = {"observe": ["network_ping"]}
        code, out, _ = run("check", "house", "--house", str(self.house(pinged, "pinged.yaml")), "--json")
        report = json.loads(out)["house"]
        # Its own build has the ping Thing, whatever conf/ a site still holds: no problem, and no note.
        self.assertEqual((code, report["status"], report["notes"]), (0, "ok", []))
        self.assertEqual(report["things"], len(oh_render.objects(oh_render.build(House(copy.deepcopy(EXAMPLE))))[0]) + 1)


class Planned(Scratch):
    """An integration name thermite holds for later is valid and renders
    nothing: check house and generate both say so of each one a device lists."""

    def planned(self):
        data = copy.deepcopy(EXAMPLE)
        next(device for device in data["devices"]
             if device["id"] == "example_computer")["controls"] = {"control": ["adb", "relay", "adb"]}
        return data

    def notes(self, verb):
        return "".join(f"thermite {verb}: note: example_computer: {name} under controls.control is an integration "
                       "thermite does not have yet: the name is accepted and renders nothing (no Thing, Item, rule, "
                       "check or alert), so nothing commands the device through it\n" for name in ("adb", "relay"))

    def test_every_planned_name_is_one_the_house_file_may_use_and_no_integration(self):
        import oh_integrations
        self.assertEqual(set(oh_integrations.PLANNED), set(oh_integrations.PHASES))
        built = {module.NAME for module in oh_integrations.REGISTRY}
        for phase, names in oh_integrations.PLANNED.items():
            self.assertFalse(names & built, phase)
            self.assertLessEqual(names, oh_integrations.allowed()[phase])
        device = {"id": "den_device", "controls": {"observe": ["network_ping"], "control": ["relay", "sonos", "adb"]}}
        self.assertEqual(oh_integrations.planned(device), [("control", "relay"), ("control", "adb")])
        self.assertEqual(oh_integrations.planned({"id": "den_device"}), [])

    def test_generate_names_each_one_and_renders_nothing_for_it(self):
        house, conf = self.house(self.planned()), self.root / "conf"
        argv = ["generate", "--house", str(house), "--conf", str(conf), "--root", str(self.root)]
        code, out, err = run(*argv)
        self.assertEqual((code, err), (0, self.notes("generate")))
        self.assertTrue(out.endswith(", 2 notes\n"), out)
        # Said again by each later run, and by the check that changes nothing.
        code, out, err = run(*argv, "--check")
        self.assertEqual((code, err), (0, self.notes("generate")))
        self.assertTrue(out.endswith(", 2 notes\n"), out)
        # A house that lists none is told nothing, and has every Thing and Item this one has.
        plain = self.root / "plain"
        code, out, err = run("generate", "--house", str(self.house(EXAMPLE, "plain.yaml")),
                             "--conf", str(plain / "conf"), "--root", str(plain))
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("note", out.splitlines()[-1])
        self.assertEqual(oh_render.objects(oh_render.build(House(self.planned())))[:2],
                         oh_render.objects(oh_render.build(House(copy.deepcopy(EXAMPLE))))[:2])

    def test_check_house_names_each_one_in_a_note_that_is_no_problem(self):
        code, out, err = run("check", "house", "--house", str(self.house(self.planned())))
        self.assertEqual((code, err), (0, self.notes("check")))
        self.assertTrue(out.endswith(" 0 problems, 2 notes\n"), out)


class Generate(Scratch):
    def test_prune_removes_only_stray_files_with_the_generated_header(self):
        house, conf = self.house(EXAMPLE), self.root / "conf"
        argv = ["generate", "--house", str(house), "--conf", str(conf), "--root", str(self.root)]
        self.assertEqual(run(*argv)[0], 0)
        (conf / "old.yaml").write_text("# Generated by bin/thermite generate; do not edit.\n")
        (conf / "mine.txt").write_text("the owner's notes\n")
        code, _, err = run(*argv)
        self.assertEqual(code, 1)
        self.assertIn("conf/old.yaml: nothing generates it now; an earlier generate wrote it; "
                      "thermite generate --prune removes it", err)
        self.assertIn("conf/mine.txt: nothing generates it now; thermite generate writes conf/ whole", err)
        code, out, _ = run(*argv, "--prune")
        self.assertEqual(code, 1)
        self.assertIn("removed conf/old.yaml", out)
        self.assertFalse((conf / "old.yaml").exists())
        self.assertTrue((conf / "mine.txt").exists())
        (conf / "mine.txt").unlink()
        self.assertEqual(run(*argv, "--check")[0], 0)

    def test_prune_removes_the_remote_pages_copy_of_a_file_a_later_release_dropped(self):
        # The page's files are copied unmarked; the remote's directory is its own.
        house, conf = self.house(EXAMPLE), self.root / "conf"
        argv = ["generate", "--house", str(house), "--conf", str(conf), "--root", str(self.root)]
        self.assertEqual(run(*argv)[0], 0)
        (conf / "html/remote/audio.css").write_text(".audio { display: grid; }\n")
        (conf / "html/mine.html").write_text("<p>the owner's page</p>\n")
        code, _, err = run(*argv)
        self.assertEqual(code, 1)
        self.assertIn("conf/html/remote/audio.css: nothing generates it now; an earlier generate wrote it; "
                      "thermite generate --prune removes it", err)
        code, out, err = run(*argv, "--prune")
        self.assertEqual(code, 1)
        self.assertIn("removed conf/html/remote/audio.css", out)
        self.assertFalse((conf / "html/remote/audio.css").exists())
        self.assertIn("conf/html/mine.html: nothing generates it now; thermite generate writes conf/ whole", err)
        self.assertTrue((conf / "html/mine.html").exists())

    def test_prune_removes_the_page_entry_an_earlier_release_generated(self):
        # Its script carries the header; its helper is a binary in a directory
        # of its own. thermite check prunes before every install and upgrade.
        import oh_entry
        house, conf = self.house(EXAMPLE), self.root / "conf"
        argv = ["generate", "--house", str(house), "--conf", str(conf), "--root", str(self.root)]
        self.assertEqual(run(*argv)[0], 0)
        for path, data in oh_entry.files().items():
            self.assertFalse((conf / path).exists())
            (conf / path).parent.mkdir(parents=True, exist_ok=True)
            (conf / path).write_bytes(data if isinstance(data, bytes) else data.encode())
        self.assertEqual(run(*argv)[0], 1)
        code, out, _ = run(*argv, "--prune")
        self.assertEqual(code, 0)
        for path in oh_entry.files():
            self.assertIn(f"removed conf/{path}", out)
            self.assertFalse((conf / path).exists())
        self.assertEqual(run(*argv, "--check")[0], 0)

    def test_prune_removes_music_assistants_units_once_the_host_has_no_music(self):
        import oh_deploy
        import oh_units
        house, conf = self.house(EXAMPLE), self.root / "conf"
        argv = ["generate", "--house", str(house), "--conf", str(conf), "--root", str(self.root)]
        self.assertEqual(run(*argv)[0], 0)
        versions, host = oh_deploy.load(AREA)
        self.assertNotIn("music", host)
        units = oh_deploy.render_units(versions, {**host, "music": {}})
        for name in oh_deploy.MUSIC_UNITS:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(units[name])
        code, _, err = run(*argv)
        self.assertEqual(code, 1)
        self.assertIn(f"{oh_deploy.MUSIC_QUADLET}: nothing generates it now; an earlier generate wrote it; "
                      "thermite generate --prune removes it", err)
        self.assertEqual(run(*argv, "--check")[0], 1)
        code, out, _ = run(*argv, "--prune")
        self.assertEqual(code, 0)
        self.assertIn(f"removed {oh_deploy.MUSIC_QUADLET}", out)
        self.assertFalse((self.root / oh_deploy.CONTAINER_DROPINS[oh_units.MUSIC]).parent.exists())
        self.assertTrue((self.root / oh_deploy.QUADLET).exists())
        (self.root / oh_deploy.MUSIC_QUADLET).write_text("[Container]\n")
        code, _, err = run(*argv, "--prune")
        self.assertEqual(code, 1)
        self.assertIn(f"{oh_deploy.MUSIC_QUADLET}: nothing generates it now; move the file out of deploy/ or delete it",
                      err)
        self.assertTrue((self.root / oh_deploy.MUSIC_QUADLET).exists())


class Reservations(Scratch):
    def test_no_reservation_is_no_crash_and_a_missing_mac_is_named(self):
        data = copy.deepcopy(EXAMPLE)
        for device in data["devices"]:
            del device["mac"]
        code, out, err = run("dhcp-reservations", "--house", str(self.house(data)))
        self.assertEqual(code, 1)
        self.assertIn("0 reservations, 5 devices without a mac", out)
        self.assertIn("example_tv: no mac in the house file", err)
        code, out, _ = run("dhcp-reservations", "--house", str(self.house(EXAMPLE, "full.yaml")), "--csv")
        self.assertEqual((code, out.splitlines()[0]), (0, "alias,mac,ip"))


class Dispatch(unittest.TestCase):
    def test_the_site_check_follows_parsing_and_each_verbs_own_flag(self):
        refused = mock.patch.object(oh_paths, "require_compatible", side_effect=oh_paths.SiteError("wrong site"))
        err = io.StringIO()
        with refused as check, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            for argv in (["check", "-h"], ["help", "check"], ["check", "house", "--house", "x", "--help"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as exit_:
                    oh_cli.main(argv)
                self.assertEqual(exit_.exception.code, 0)
            with self.assertRaises(SystemExit) as exit_:
                oh_cli.main(["check", "--no-such-switch"])
            self.assertEqual(exit_.exception.code, 2)
            check.assert_not_called()
            with self.assertRaises(SystemExit) as exit_:
                oh_cli.main(["check"])
            self.assertEqual(exit_.exception.code, 2)
            self.assertIn("thermite: wrong site", err.getvalue())
            check.assert_called_once()
        self.assertFalse(oh_cli.VERBS["theme"].site)
        self.assertTrue(oh_cli.VERBS["generate"].site)
        self.assertFalse(oh_cli._site_check)

    def test_the_overview_names_no_deprecated_command_or_literal_port(self):
        text = oh_cli.overview()
        self.assertNotIn("deploy --dry-run", text)
        self.assertIn("metrics/", oh_cli.VERBS["generate"].summary)


class Lint(Scratch):
    def test_every_make_target_cited_in_code_must_exist(self):
        makefile = self.root / "Makefile"
        makefile.write_text("check:\n\ttrue\nupgrade:\n\ttrue\nsandbox-start:\n\ttrue\nX := 1\n")
        doc = self.root / "README.md"
        doc.write_text("Run `make check` or `make upgrade CONFIG=/x`, and make sure it works.\n"
                       "```sh\nsudo make -C ./src nothing\nmake sandbox-*\n```\n"
                       "`make X` is a variable, not a target.\n")
        problems = oh_docs.stale_targets(makefile, [doc])
        self.assertEqual([p.split(": ", 1)[1] for p in problems],
                         ["make target nothing is not defined", "make target X is not defined"])
        documents = [d for d in DOCUMENTS if d.exists()]
        self.assertEqual(oh_docs.stale_targets(AREA / "Makefile", documents), [])


class Reports(Scratch):
    def test_ir_profile_prints_text_and_json_only_with_json(self):
        from oh_integrations import globalcache_ir
        profile = {"model": "UBP-X800M2", "commands": {"play": "x"}, "pending": ["eject"], "missing": ["home"]}
        with mock.patch.object(globalcache_ir, "load_profile", return_value=profile):
            code, out, _ = run("ir-profile", "profile.json")
            self.assertEqual(code, 0)
            self.assertIn("verified play", out)
            self.assertIn("transmitted nothing", out)
            code, out, _ = run("ir-profile", "profile.json", "--json")
        self.assertEqual(json.loads(out)["verified"], ["play"])
        self.assertEqual(len(out.splitlines()), 1)

    def test_status_exits_1_on_drift_or_runtime_down_and_has_json(self):
        # The runtime's own checks are tests/test_status_verb.py's.
        args = SimpleNamespace(state_dir=self.root, revision=None, json=True, no_runtime_checks=True)
        record = {"commit": "a" * 40, "subject": "s", "conf": {}}
        patches = (mock.patch.object(status.deploy, "read_record", return_value=record),
                   mock.patch.object(status.deploy, "resolve", return_value="a" * 40),
                   mock.patch.object(status.deploy, "drift", return_value={"modified": [], "missing": [], "foreign": []}),
                   mock.patch.object(status.deploy, "installed_units", return_value=[]),
                   mock.patch.object(status.deploy, "service_states", return_value={"thermite.service": "active"}),
                   mock.patch.object(status.deploy, "production_url", return_value="http://127.0.0.1:1"),
                   mock.patch.object(status.deploy, "lan_address", return_value=None),
                   mock.patch.object(status.deploy, "hostname", return_value="fixture"),
                   mock.patch.object(status.deploy, "metrics_installed", return_value=False),
                   mock.patch.object(status.deploy, "deploys", return_value=[]))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(status.deploy, "State", return_value=SimpleNamespace(
                record=self.root / "record", conf=self.root / "conf", atv_app=self.root / "a",
                metrics=self.root / "m", exporter_app=self.root / "e")))
            version = stack.enter_context(mock.patch.object(status.deploy, "openhab_version", return_value="5.0"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(status.show(args, {}), 0)
            report = json.loads(out.getvalue())
            self.assertEqual((report["problems"], report["runtime"]["version"]), ([], "5.0"))
            version.return_value = None
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(status.show(args, {}), 1)
            self.assertEqual(json.loads(out.getvalue())["problems"], ["runtime http://127.0.0.1:1: not answering"])

    def test_discover_refuses_a_wide_sweep_and_saves_only_when_asked(self):
        # Documentation networks only (RFC 5737): a /22 and the /16 around it.
        narrow = ipaddress.IPv4Network("198.51.100.0/22")
        wide = narrow.supernet(new_prefix=16)
        self.assertIsNone(oh_discover.sweep_refusal(narrow, False))
        self.assertIn("--network", oh_discover.sweep_refusal(wide, False))
        self.assertIsNone(oh_discover.sweep_refusal(wide, True))
        house = self.house(EXAMPLE)
        quiet = {"neighbours": {"192.0.2.10": EXAMPLE["devices"][0]["mac"]}, "load_oui": {}, "probe_ports": {},
                 "ssdp_search": {}, "sddp_search": {}, "ddp_search": {}, "avahi_browse": [], "parse_avahi": {}}
        with contextlib.ExitStack() as stack:
            for name, value in quiet.items():
                stack.enter_context(mock.patch.object(discover.discover, name, return_value=value))
            stack.enter_context(mock.patch.object(discover.discover, "local_interface",
                                                  return_value=("192.0.2.2", wide)))
            sweep = stack.enter_context(mock.patch.object(discover.discover, "ping_sweep"))
            stack.enter_context(mock.patch.object(discover, "AREA", self.root))
            code, _, err = run("discover", "--house", str(house))
            self.assertEqual(code, 2)
            self.assertIn("more than a /22", err)
            sweep.assert_not_called()
            code, out, _ = run("discover", "--house", str(house), "--network", "192.0.2.0/24", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["missing"], ["example_computer", "example_display", "example_matrix",
                                                          "example_player"])
            self.assertFalse((self.root / "var").exists())
            code, out, _ = run("discover", "--house", str(house), "--no-ping", "--save")
            self.assertEqual(len(list((self.root / "var/discovery").glob("*/scan.json"))), 1)


class Phase0Regressions(unittest.TestCase):
    def test_sub_room_routing_aliases_validate_cross_check_and_render(self):
        from oh_features import overview, remote_activity
        data = copy.deepcopy(EXAMPLE)
        data["routing"]["rooms"]["west_desk"] = {
            "room": "example_west", "label": "West Desk", "hdmi_output": 3, "sources": ["example_computer"]}
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        conf = oh_render.build(house)
        pages = conf.yaml[overview.FILE].pages["overview"]
        self.assertIn("loc_west_desk_source", json.dumps(pages))
        feed = remote_activity.manifest(house, conf)["items"]
        self.assertEqual(feed["loc_west_desk_source"]["room"], "West Desk")
        bad = copy.deepcopy(data)
        bad["routing"]["rooms"]["West-Desk"] = bad["routing"]["rooms"].pop("west_desk")
        self.assertTrue(any("not snake_case" in problem for problem in oh_render.validate(bad)))

    def test_extension_device_and_house_keys_are_shape_checked_even_when_unused(self):
        cases = (
            lambda d: d["devices"][0].update(config={"sony_ip_control": {"speaker_audio": "yes"}}),
            lambda d: d["devices"][0].update(config={"bk808_http": 123}),
            lambda d: d["devices"][0].update(config={"heos": {"pid": []}}),
            lambda d: d["devices"][0].update(config={"ir": "bad"}),
            lambda d: d["devices"][0].update(config={"bk808_cec": "bad"}),
            lambda d: d["devices"][0].update(config={"unifi_protect": 123}),
            lambda d: d["devices"][0].update(config={"sonos": {"udn": 123}}),
            lambda d: d["devices"][0].update(config={"denonmarantz_http": {"zones": "two"}}),
            lambda d: d.update(protect={"host": 123}),
            lambda d: d.update(control4={"director": 123}),
            lambda d: d.update(theme=123),
            lambda d: d.update(diagnostics="yes"),
        )
        for index, mutate in enumerate(cases):
            data = copy.deepcopy(EXAMPLE)
            mutate(data)
            with self.subTest(case=index):
                self.assertTrue(oh_inventory.validate(data), f"inventory accepted case {index}")
                self.assertTrue(oh_render.validate(data), f"render accepted case {index}")

    def test_devices_via_rejects_self_reference_and_cycles(self):
        self_ref = copy.deepcopy(EXAMPLE)
        self_ref["devices"].append({"id": "loop_dev", "room": "example_west", "kind": "tv", "via": "loop_dev"})
        self.assertTrue(any("cannot refer to itself" in problem for problem in oh_inventory.validate(self_ref)))
        cycle = copy.deepcopy(EXAMPLE)
        cycle["devices"] += [
            {"id": "gw_a", "room": "example_west", "kind": "controller", "via": "gw_b"},
            {"id": "gw_b", "room": "example_west", "kind": "controller", "via": "gw_a"},
        ]
        problems = oh_inventory.validate(cycle)
        self.assertTrue(any("via forms a cycle" in problem for problem in problems), problems)

    def test_denonmarantz_zones_1_3_4_and_all_off_multi_zone(self):
        from oh_features import all_off
        from oh_integrations import denonmarantz_http
        for zones in (1, 3, 4):
            data = {
                "version": 2,
                "rooms": {"den": {"label": "Den", "tag": "Room"}},
                "devices": [{
                    "id": "den_avr", "room": "den", "kind": "avr", "make": "Marantz", "model": "CINEMA 40",
                    "ip": "192.0.2.60", "config": {"denonmarantz_http": {"zones": zones}},
                    "controls": {"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]},
                }],
            }
            house = House(data)
            conf = oh_render.build(house)
            items = conf.yaml[denonmarantz_http.FILE].items
            expected_zones = range(2, zones + 1)
            for z in range(2, 5):
                if z in expected_zones:
                    self.assertIn(f"den_avr_zone{z}_power", items)
                    self.assertIn(f"den_avr_zone{z}_input", items)
                    self.assertIsNotNone(denonmarantz_http.stage(data["devices"][0], z))
                    self.assertIn(f"den_avr_zone{z}_input", denonmarantz_http.powered_by(data["devices"][0]))
                    self.assertIn(f"den_avr_zone{z}_power", denonmarantz_http.fields(data["devices"][0]))
                else:
                    self.assertNotIn(f"den_avr_zone{z}_power", items)
                    self.assertNotIn(f"den_avr_zone{z}_input", items)
                    self.assertIsNone(denonmarantz_http.stage(data["devices"][0], z))
            expected_all_off = [["den_avr_main_power", "OFF"],
                                *([f"den_avr_zone{z}_power", "OFF"] for z in expected_zones)]
            self.assertEqual(all_off.commands(house), expected_all_off)

    def test_all_off_and_controls_pick_first_matching_remote_provider(self):
        from oh_features import all_off
        from oh_testing import controls
        data = copy.deepcopy(EXAMPLE)
        house = House(data)
        first = SimpleNamespace(NAME="first_remote", stage=None, diagnostics=None,
                                remote=lambda d: {"power": f"{d['id']}_first_power"} if d["id"] == "example_player" else None)
        second = SimpleNamespace(NAME="second_remote", stage=None, diagnostics=None,
                                 remote=lambda d: {"power": f"{d['id']}_second_power"} if d["id"] == "example_player" else None)
        with mock.patch.object(all_off.integrations, "defining", return_value=[first, second]):
            cmds = all_off.commands(house)
        self.assertIn(["example_player_first_power", "OFF"], cmds)
        self.assertNotIn(["example_player_second_power", "OFF"], cmds)
        with mock.patch.object(controls.integrations, "defining",
                               side_effect=lambda hook: [first, second] if hook == "remote" else []), \
                mock.patch.dict(controls.STAND_INS, {"first_remote": lambda m, d: SimpleNamespace(server=None)}):
            check = controls.Check(house)
        self.assertIs(check.controls["example_player"][0], first)

    def test_cross_check_indexed_network_and_prefix_matching(self):
        data = {
            "version": 2,
            "rooms": {"living_room_main": {"label": "Living Room", "tag": "Room"}},
            "devices": [
                {"id": "living_room_tv", "room": "living_room_main", "ip": "192.0.2.10", "kind": "tv",
                 "controls": {"observe": ["network_ping"]}},
                {"id": "living_room_box", "room": "living_room_main", "ip": "192.0.2.11", "kind": "streamer",
                 "controls": {"observe": ["network_ping"]}},
            ],
        }
        house = House.unchecked(data)
        things = {
            "network:pingdevice:living_room_tv": {"file": "conf/yaml/network.yaml",
                                                  "body": {"configuration": {"hostname": "192.0.2.10"}}},
        }
        items = {
            "loc_living_room_main": {"file": "conf/yaml/house.yaml", "body": {}},
            "loc_living_room_main_source": {"file": "conf/yaml/routing.yaml", "body": {}},
            "living_room_tv": {"file": "conf/yaml/house.yaml", "body": {}},
            "living_room_tv_online": {"file": "conf/yaml/network.yaml", "body": {}},
            "loc_unknown_room_source": {"file": "conf/yaml/routing.yaml", "body": {}},
            "stray_widget_power": {"file": "conf/yaml/other.yaml", "body": {}},
        }
        problems = oh_inventory.cross_check(house, things, items)
        self.assertIn("living_room_box: observes network_ping but has no network Thing", problems)
        self.assertTrue(any("loc_unknown_room_source" in p for p in problems), problems)
        self.assertTrue(any("stray_widget_power" in p for p in problems), problems)
        self.assertFalse(any("living_room_tv" in p for p in problems), problems)
        self.assertFalse(any("loc_living_room_main" in p for p in problems), problems)


class SchemaV2(Scratch):
    """Schema v2 device.timing, derived defaults, capability decoupling, and unifi_protect observe."""

    def test_device_timing_propagates_to_lifecycle_io_room_policy_and_ports(self):
        from oh_features.routing import lifecycle_io
        from oh_integrations import androidtv_googletv, avpro_telnet, bk808_http, denonmarantz_http, sony_adcp
        from oh_room_policy import expected_plan

        data = copy.deepcopy(EXAMPLE)
        # Override settle & poll_s on example_tv and example_matrix
        data["devices"][0]["timing"] = {"settle": {"ON": 18000}}
        data["devices"][4]["timing"] = {"poll_s": 25}
        self.assertEqual(oh_render.validate(data), [])
        caps = lifecycle_io.capabilities(data["devices"])
        self.assertEqual(caps["example_tv_power"]["field"]["settle"], {"ON": 18000, "OFF": 15000})
        self.assertEqual(caps["example_matrix_output1_input"]["field"]["feedback"]["interval_s"], 25)
        # Room policy plan max_age reflects the overridden poll_s (2 * 25 + 10 = 60.0, up from 30.0)
        plan = expected_plan(data, "example_east", "example_computer")
        out2 = next(f for f in plan.fields if f.item == "example_matrix_output2_input")
        self.assertEqual(out2.max_age, 60.0)

        # timing.port overrides integration default ports
        avr = {"id": "den_avr", "room": "example_west", "kind": "avr", "ip": "192.0.2.60",
               "timing": {"port": 18080}, "controls": {"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}}
        avpro = {"id": "den_avpro", "room": "example_west", "kind": "hdmi_matrix", "ip": "192.0.2.61",
                 "timing": {"port": 2323}, "controls": {"control": ["avpro_telnet"]}}
        proj = {"id": "den_proj", "room": "example_west", "kind": "projector", "ip": "192.0.2.62",
                "timing": {"port": 53599}, "controls": {"observe": ["sony_adcp"], "control": ["sony_adcp"]}}
        atv = {"id": "den_atv", "room": "example_west", "kind": "streamer", "ip": "192.0.2.63",
               "timing": {"port": 6470}, "controls": {"control": ["androidtv_googletv"]}}
        port_house = {"version": 2, "rooms": {"example_west": {"label": "West", "tag": "Room"}},
                      "devices": [avr, avpro, proj, atv]}
        self.assertEqual(oh_render.validate(port_house), [])
        built = oh_render.build(House(port_house))
        self.assertEqual(built.yaml[denonmarantz_http.FILE].things["denonmarantz:avr:den_avr"]["config"]["httpPort"], 18080)
        self.assertEqual(built.yaml[androidtv_googletv.FILE].things["androidtv:googletv:den_atv"]["config"]["googletvPort"], 6470)
        self.assertIn('"port":2323', built.files[avpro_telnet.rule_path(avpro)])
        self.assertIn('"port":53599', built.files[sony_adcp.rule_path(proj)])

        # Invalid timing values are rejected cleanly
        for bad_timing in ({"settle": {"ON": 0}}, {"settle": {"ON": 300001}}, {"poll_s": 0}, {"poll_s": 4000}, {"port": 70000}):
            with self.subTest(timing=bad_timing):
                bad = copy.deepcopy(EXAMPLE)
                bad["devices"][0]["timing"] = bad_timing
                self.assertTrue(oh_inventory.validate(bad))
        self.assertEqual(bk808_http.ports(data["devices"][4]), (8, 8))

    def test_sonos_optional_udn_and_model_profile_decoupling(self):
        from oh_access import native_boundary
        from oh_integrations import sonos

        mac = bytes((2, 0, 0, 0, 0, 42)).hex(":")
        expected_udn = sonos.udn(mac)
        # UDN omitted -> derived from mac automatically; custom model with model_profile: soundbar
        bar = {"id": "den_bar", "room": "example_west", "kind": "soundbar", "make": "Sonos", "model": "Custom Bar",
               "ip": "192.0.2.42", "mac": mac, "config": {"sonos": {"model_profile": "soundbar"}},
               "controls": {"observe": ["sonos"], "control": ["sonos"]}}
        # MAC omitted -> explicit config.sonos.udn accepted; Beam inferred as soundbar
        beam = {"id": "den_beam", "room": "example_west", "kind": "soundbar", "make": "Sonos", "model": "Beam",
                "ip": "192.0.2.43", "config": {"sonos": {"udn": "RINCON_02000000002B01400"}},
                "controls": {"observe": ["sonos"], "control": ["sonos"]}}
        data = {"version": 2, "rooms": {"example_west": {"label": "West", "tag": "Room"}}, "devices": [bar, beam]}
        self.assertEqual(oh_render.validate(data), [])
        self.assertEqual(sonos.udn(bar), expected_udn)
        self.assertEqual(sonos.remote_of(bar), "sonos")
        self.assertEqual(sonos.remote_of(beam), "sonos")
        built = oh_render.build(House(data))
        self.assertEqual(built.yaml[sonos.FILE].things["sonos:Arc:den_bar"]["config"]["udn"], expected_udn)
        self.assertEqual(built.yaml[sonos.FILE].things["sonos:Arc:den_beam"]["config"]["udn"], "RINCON_02000000002B01400")
        # Descriptor routes work both with MAC-derived UDN and UDN-without-MAC.
        xml = (f'<root xmlns="{native_boundary.DEVICE_NAMESPACE}"><device><UDN>uuid:{expected_udn}</UDN>'
               '<serviceList><service><serviceId>urn:sonos-com:serviceId:DeviceProperties</serviceId>'
               '<eventSubURL>/DeviceProperties/Event</eventSubURL></service></serviceList></device></root>').encode()
        self.assertTrue(native_boundary.descriptor_routes(xml, bar))
        xml_beam = xml.replace(expected_udn.encode(), b"RINCON_02000000002B01400")
        self.assertTrue(native_boundary.descriptor_routes(xml_beam, beam))

    def test_ir_emitter_via_inheritance_and_profile_decoupling(self):
        import oh_conf
        from oh_integrations import globalcache_ir

        instance = self.root / "instance"
        (instance / "ir").mkdir(parents=True)
        profile = {"version": 1, "make": "Panasonic", "model": "DP-UB820", "source": "fictional fixture",
                   "commands": {"play": {"code": "38000,1,1,24,24", "verified": True}}}
        (instance / "ir/panasonic.json").write_text(json.dumps(profile), encoding="utf-8")
        data = {
            "version": 2,
            "rooms": {"den": {"label": "Den", "tag": "Room"}},
            "devices": [
                {"id": "rack_ir", "room": "den", "kind": "control4_controller", "make": "Global Cache",
                 "model": "iTach IP2IR", "ip": "192.0.2.50"},
                {"id": "den_disc", "room": "den", "kind": "disc_player", "make": "Panasonic", "model": "DP-UB820",
                 "ip": "192.0.2.51",
                 "config": {"ir": {"via": "rack_ir", "connector": 2, "profile": "ir/panasonic.json"}},
                 "controls": {"control": ["ir"]}},
                {"id": "den_disc_via", "room": "den", "kind": "disc_player", "make": "Panasonic", "model": "DP-UB820",
                 "via": "rack_ir",
                 "config": {"ir": {"connector": 3, "profile": "ir/panasonic.json"}},
                 "controls": {"control": ["ir"]}},
            ],
        }
        with oh_conf.instance_at(instance):
            self.assertEqual(oh_render.validate(data), [])
            house = House(data)
            for ident in ("den_disc", "den_disc_via"):
                disc = house.by_id[ident]
                self.assertEqual(disc["config"]["ir"]["ip"], "192.0.2.50")
                self.assertEqual(disc["config"]["ir"]["model"], "iTach IP2IR")
            files = oh_render.render(house)
            self.assertIn("192.0.2.50", files[globalcache_ir.FILE])
            self.assertIn('"id":"den_disc"', files[globalcache_ir.RULE])
            self.assertIn('"id":"den_disc_via"', files[globalcache_ir.RULE])

    def test_bk808_cec_derives_matrix_and_input_from_routing_without_hardcoded_models(self):
        from oh_integrations import bk808_cec

        data = {
            "version": 2,
            "rooms": {"den": {"label": "Den", "tag": "Room"}},
            "devices": [
                {"id": "custom_matrix", "room": "den", "kind": "hdmi_matrix", "make": "OEM", "model": "Custom 4x4",
                 "ip": "192.0.2.60", "config": {"bk808_http": {"ports": [4, 4]}},
                 "controls": {"control": ["bk808_http"]}},
                {"id": "den_disc", "room": "den", "kind": "disc_player", "make": "Panasonic", "model": "DP-UB820",
                 "via": "custom_matrix", "controls": {"control": ["bk808_cec"]}},
            ],
            "routing": {
                "hdmi_matrix": "custom_matrix", "hdmi_off_input": 4, "usb_off_host": 4,
                "sources": {"den_disc": {"label": "Disc", "hdmi_input": 2}},
                "rooms": {"den": {"hdmi_output": 1, "sources": ["den_disc"]}},
            },
        }
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        disc = house.by_id["den_disc"]
        self.assertEqual(disc["config"]["bk808_cec"], {"matrix": "custom_matrix", "input": 2})
        self.assertEqual(bk808_cec.thing_uid(disc), "http:url:custom_matrix")
        files = oh_render.render(house)
        self.assertIn('\\"port\\":[0,1,0,0,0,0,0,0]', files[bk808_cec.RULE])

    def test_capability_decoupling_across_integrations_and_unifi_protect_observe(self):
        from oh_integrations import (
            androidtv_googletv,
            avpro_telnet,
            bk808_http,
            denonmarantz_http,
            pyatv_http,
            sony_adcp,
            sony_ip_control,
            unifi_protect,
        )

        data = {
            "version": 2,
            "protect": {"host": "192.0.2.1"},
            "rooms": {"den": {"label": "Den", "tag": "Room"}},
            "devices": [
                # Non-Apple pyatv_http on kind=tv
                {"id": "den_atv", "room": "den", "kind": "tv", "make": "Generic", "model": "Box",
                 "ip": "192.0.2.70", "controls": {"control": ["pyatv_http"]}},
                # Non-NVIDIA androidtv_googletv with custom remote_layout
                {"id": "den_gtv", "room": "den", "kind": "game_console", "make": "Onn", "model": "4K Pro",
                 "ip": "192.0.2.71", "config": {"androidtv_googletv": {"remote_layout": "nvidia_shield"}},
                 "controls": {"control": ["androidtv_googletv"]}},
                # Custom AVR model with explicit inputs & has_diagnostics
                {"id": "den_avr", "room": "den", "kind": "avr", "make": "Denon", "model": "Custom AVR",
                 "ip": "192.0.2.72", "config": {"denonmarantz_http": {"zones": 2, "inputs": ["BD", "GAME"],
                                                                       "has_diagnostics": True}},
                 "controls": {"observe": ["denonmarantz_http"], "control": ["denonmarantz_http"]}},
                # Custom ports on avpro_telnet and bk808_http
                {"id": "den_avpro", "room": "den", "kind": "hdmi_matrix", "model": "AC-MX-88X",
                 "ip": "192.0.2.73", "controls": {"control": ["avpro_telnet"]}},
                {"id": "den_bk", "room": "den", "kind": "hdmi_matrix", "model": "Custom Matrix",
                 "ip": "192.0.2.74", "config": {"bk808_http": {"ports": [4, 4]}},
                 "controls": {"control": ["bk808_http"]}},
                # Custom inputs on sony_ip_control and sony_adcp
                {"id": "den_tv", "room": "den", "kind": "tv", "make": "Sony", "model": "Custom TV",
                 "ip": "192.0.2.75", "config": {"sony_ip_control": {"speaker_audio": False, "inputs": ["hdmi1", "hdmi2"]}},
                 "controls": {"observe": ["sony_rest"], "control": ["sony_ip_control"]}},
                {"id": "den_proj", "room": "den", "kind": "projector", "make": "Sony", "model": "Custom Proj",
                 "ip": "192.0.2.76", "config": {"sony_adcp": {"inputs": ["hdmi1"]}},
                 "controls": {"observe": ["sony_adcp"], "control": ["sony_adcp"]}},
                # unifi_protect under observe with config.unifi_protect
                {"id": "front_cam", "room": "den", "kind": "doorbell", "ip": "192.0.2.77",
                 "config": {"unifi_protect": {"device_id": "0123456789abcdef01234567", "package_camera": True}},
                 "controls": {"observe": ["unifi_protect"]}},
            ],
        }
        self.assertEqual(oh_render.validate(data), [])
        house = House(data)
        self.assertEqual(androidtv_googletv.remote_of(house.by_id["den_gtv"]), "nvidia_shield")
        for kind in ("tv", "streamer", "console", "media_player"):
            self.assertEqual(androidtv_googletv.validate({"id": "g", "kind": kind, "ip": "192.0.2.71",
                                                          "controls": {"control": ["androidtv_googletv"]}}), [])
        self.assertIsNotNone(denonmarantz_http.diagnostics(house.by_id["den_avr"]))
        self.assertEqual(avpro_telnet.ports(house.by_id["den_avpro"]), (8, 8))
        self.assertEqual(bk808_http.ports(house.by_id["den_bk"]), (4, 4))
        self.assertEqual(sony_ip_control.fields(house.by_id["den_tv"])["den_tv_input"]["values"], ["hdmi1", "hdmi2"])
        self.assertEqual(sony_adcp.fields(house.by_id["den_proj"])["den_proj_input"]["values"], ["hdmi1"])
        self.assertIsNotNone(pyatv_http.remote(house.by_id["den_atv"]))
        self.assertEqual(unifi_protect.PHASE, "observe")
        # Listing unifi_protect under control is refused cleanly.
        bad_cam = copy.deepcopy(data)
        bad_cam["devices"][-1]["controls"] = {"control": ["unifi_protect"]}
        self.assertTrue(any("unifi_protect" in p for p in oh_render.validate(bad_cam)))


if __name__ == "__main__":
    unittest.main()
