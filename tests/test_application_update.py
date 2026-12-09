"""Unified acquisition runs against fixture Git repositories, never a host."""
from pathlib import Path
import importlib.util
import marshal
import subprocess
import struct
import sys
from unittest.mock import Mock, patch

from tests import test_source_upgrade as fixtures

import oh_application_update as application
import oh_release
import oh_source_upgrade as transaction


class ApplicationUpdate(fixtures.ApplicationFixture):
    def apply(self, operation="upgrade", **kwargs):
        self.previous_launcher = self.launcher.resolve()
        options = {"home": self.home, "approve": lambda: True, **kwargs}
        with self.simulated():
            return application.apply(operation, self.site, **options)

    def test_remote_default_fetches_main_only_after_approval(self):
        transaction.git(self.source, "branch", "-m", "main")
        approved = []
        def approve():
            self.assertFalse((self.home / ".local/share").exists())
            self.assertEqual(transaction.clean(self.repo), self.before)
            approved.append(True)
            return True
        with patch.object(application, "OFFICIAL_SOURCE", str(self.source)):
            self.assertEqual(self.apply(approve=approve), 0)
        self.assertEqual(approved, [True])
        fetch = next(args for args in self.calls if "fetch" in args)
        self.assertEqual(fetch[-1], "main")
        self.assertNotEqual(self.launcher.resolve(), self.old / "bin/thermite")

    def test_dry_run_is_read_only_and_does_not_fetch_or_ask(self):
        approve = Mock(side_effect=AssertionError("dry run asked for approval"))
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.repo.rglob("*") if p.is_file()}
        self.assertEqual(self.apply(dry_run=True, approve=approve), 0)
        self.assertFalse((self.home / ".local/share").exists())
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.repo.rglob("*") if p.is_file()})
        self.assertFalse(any("fetch" in args or "clone" in args or "pip" in args for args in self.calls))
        approve.assert_not_called()
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")

    def test_decline_changes_neither_application_nor_site(self):
        self.assertEqual(self.apply(source=self.source, approve=lambda: False), 1)
        self.assertFalse((self.home / ".local/share").exists())
        self.assertEqual(transaction.clean(self.repo), self.before)
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")

    def test_install_defaults_to_current_source_and_forwards_host_options(self):
        token = self.root / "private token"
        self.assertEqual(self.apply("install", program=self.source,
                                    runtime_token_file=token, host_args=("--clean", "--restart-runtime")), 0)
        child = next(args for args in self.calls if args[1:2] == ("install",))
        self.assertEqual(child[1:6], ("install", "--config", str(self.site), "--_host-phase", "--_run-approved"))
        self.assertEqual(child[6], "--_site-before", "the host phase undoes the pin if nothing commits")
        self.assertRegex(child[7], "^[0-9a-f]{40}$")
        self.assertEqual(child[8:], ("--clean", "--restart-runtime", "--runtime-token-file", str(token)))
        self.assertFalse(any("fetch" in args for args in self.calls))

    def test_yes_reaches_a_host_phase_that_takes_it(self):
        for operation in ("upgrade", "install"):
            with self.subTest(operation=operation):
                self.calls.clear()
                self.assertEqual(self.apply(operation, source=self.source, host_args=("--yes",)), 0)
                asked = [args for args in self.calls if args[1:2] == (operation,)]
                self.assertEqual(asked[0][2:], ("--config", str(self.site), "--help"), "before the pin")
                self.assertEqual(asked[1][-1], "--yes")

    def test_yes_stops_before_the_pin_where_the_selected_release_predates_it(self):
        self.host_help = "usage: thermite upgrade [--dry-run]\n  --dry-run  say what it would do\n"
        said = []
        with self.assertRaisesRegex(application.Unattended, "predates upgrade --yes"):
            self.apply(source=self.source, host_args=("--yes",), say=said.append)
        self.assertFalse(any("--_host-phase" in args or args[1:2] == ("init",) for args in self.calls))
        self.assertFalse(any(line.startswith("Resume: ") for line in said), "the same command would stop again")
        self.assertEqual(transaction.clean(self.repo), self.before)
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")

    def test_without_yes_nothing_asks_the_release_what_it_takes(self):
        self.assertEqual(self.apply(source=self.source), 0)
        self.assertFalse(any("--help" in args for args in self.calls))

    def test_install_current_verified_release_does_not_fetch_or_need_source_git(self):
        self.assertEqual(self.apply("install", program=self.new), 0)
        self.assertFalse(any("clone" in args or "fetch" in args for args in self.calls))
        locked, pip = [args for args in self.calls if "pip" in args]
        self.assertEqual(locked[-3:], ("--require-hashes", "-r", str(fixtures.AREA / application.REQUIREMENTS)))
        self.assertEqual(pip[-3:], ("--no-deps", "--no-build-isolation", str(self.new)))
        for call in (locked, pip):
            self.assertIn(str(self.home), call[0])
            self.assertIn("--isolated", call)

    def test_revision_override_packages_exact_commit_without_switching_source(self):
        selected = transaction.clean(self.source)
        (self.source / "README").write_text("later reviewed application\n")
        transaction.git(self.source, "add", "README")
        transaction.git(self.source, "commit", "-m", "Later fixture")
        later = transaction.clean(self.source)
        self.assertEqual(self.apply(source=self.source, revision=selected), 0)
        self.assertEqual(transaction.clean(self.source), later)
        pip = next(args for args in self.calls if "--no-deps" in args)
        self.assertEqual(transaction.clean(Path(pip[-1])), selected)

    def later_official_commit(self):
        """The official source, as main, with a commit after its first."""
        transaction.git(self.source, "branch", "-m", "main")
        first = transaction.clean(self.source)
        (self.source / "README").write_text("later reviewed application\n")
        transaction.git(self.source, "commit", "-am", "Later fixture")
        return first

    def test_an_abbreviated_official_commit_resolves_among_its_branches(self):
        first = self.later_official_commit()
        with patch.object(application, "OFFICIAL_SOURCE", str(self.source)):
            self.assertEqual(self.apply(revision=first[:7]), 0)
        pip = next(args for args in self.calls if "--no-deps" in args)
        self.assertEqual(transaction.clean(Path(pip[-1])), first)

    def test_an_abbreviation_no_official_branch_holds_stops_before_any_change(self):
        self.later_official_commit()
        said = []
        with patch.object(application, "OFFICIAL_SOURCE", str(self.source)), \
                self.assertRaisesRegex(application.UnknownRevision, "starts with 0000000; give a branch"):
            self.apply(revision="0000000", say=said.append)
        self.assertEqual(said[-1], "This run includes application acquisition, the site release commit, native "
                                   "services, the access gateway, sudo commands and readiness checks, as one "
                                   "install transaction that commits or rolls back.",
                         "a refusal needs no resume advice")
        self.assertEqual(transaction.clean(self.repo), self.before)
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")

    def test_a_stopped_run_resumes_the_fetched_commit_and_names_a_pin_only_once_committed(self):
        first = self.later_official_commit()
        for failure, pin in (("pip", False), ("host edit", True)):
            with self.subTest(failure=failure):
                self.fail = failure if failure == "pip" else None
                self.edit_during_host = failure == "host edit"
                said = []
                with patch.object(application, "OFFICIAL_SOURCE", str(self.source)), self.assertRaises((subprocess.CalledProcessError, ValueError)):
                    self.apply(revision=first[:7], say=said.append)
                stopped = next(line for line in said if line.startswith("The run stopped"))
                self.assertEqual("site release commit is retained" in stopped, pin)
                self.assertTrue(said[-1].startswith("Resume: "))
                self.assertTrue(said[-1].endswith("--revision " + first), "not the abbreviation, nor what it names later")
                transaction.git(self.repo, "reset", "--hard", self.before)

    def test_repeated_current_application_reuses_environment_and_keeps_launcher_and_commit(self):
        self.assertEqual(self.apply(source=self.source), 0)
        pin = transaction.clean(self.repo)
        # Reading the link may update its access time; the link itself, its
        # target and its times of change must stay.
        kept = lambda: (self.launcher.readlink(), self.launcher.lstat().st_ino,
                        self.launcher.lstat().st_mtime_ns, self.launcher.lstat().st_ctime_ns)
        launcher = kept()
        self.calls.clear()
        self.assertEqual(self.apply(source=self.source), 0)
        self.assertEqual(transaction.clean(self.repo), pin)
        self.assertEqual(kept(), launcher)
        self.assertFalse(any("pip" in args or "clone" in args for args in self.calls))
        self.assertTrue(any(args[1:2] == ("upgrade",) for args in self.calls), "readiness must still run")

    def test_concurrent_source_edits_stop_before_site_commit(self):
        self.change_source_during_build = True
        with self.assertRaisesRegex(ValueError, "local changes"):
            self.apply(source=self.source)
        self.assertEqual(transaction.clean(self.repo), self.before)
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")
        self.assertEqual((self.source / "README").read_text(), "concurrent source edit\n")

    def test_concurrent_site_edits_during_host_verification_keep_previous_launcher(self):
        self.edit_during_host = True
        with self.assertRaisesRegex(ValueError, "local changes"):
            self.apply(source=self.source)
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")
        self.assertEqual((self.site / "instance/host.yaml").read_text(), "concurrent host edit\n")

    def test_changed_launcher_during_host_verification_is_preserved(self):
        simulate = self.simulate
        other = self.root / "another owner command"
        other.write_text("owner change\n")
        def edit(*args, **kwargs):
            result = simulate(*args, **kwargs)
            if str(args[1]) == "upgrade":
                self.launcher.unlink()
                self.launcher.symlink_to(other)
            return result
        with patch.object(self, "simulate", side_effect=edit), self.assertRaisesRegex(ValueError, "owner command changed"):
            self.apply(source=self.source)
        self.assertEqual(self.launcher.resolve(), other)

    def test_damaged_retained_candidate_is_never_reused_or_selected(self):
        self.fail = "upgrade"
        self.assertEqual(self.apply(source=self.source), 1, "the host phase's outcome is the exit status")
        environment = next((self.home / ".local/share/thermite/application").glob("environment-*"))
        (environment / "runtime/bin/thermite").write_text("changed after staging\n")
        self.fail = None
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "differs from its release"):
            self.apply(source=self.source)
        self.assertEqual(self.launcher.resolve(), self.old / "bin/thermite")
        self.assertFalse(any(args[1:2] == ("upgrade",) for args in self.calls))

    def test_symlink_application_store_is_refused_before_approval(self):
        store = self.home / ".local/share/thermite/application"
        store.parent.mkdir(parents=True)
        store.symlink_to(self.source, target_is_directory=True)
        approve = Mock(side_effect=AssertionError("unsafe path asked for approval"))
        with self.assertRaisesRegex(ValueError, "symlinks"):
            self.apply(source=self.source, approve=approve)
        approve.assert_not_called()

    def test_site_change_while_waiting_for_approval_stops_before_acquisition(self):
        def approve():
            (self.repo / "owner edit").write_text("preserve\n")
            return True
        with self.assertRaisesRegex(ValueError, "local changes"):
            self.apply(source=self.source, approve=approve)
        self.assertFalse(any("clone" in args or "pip" in args for args in self.calls))
        self.assertEqual((self.repo / "owner edit").read_text(), "preserve\n")

    def test_candidate_verification_runs_inside_its_real_isolated_interpreter(self):
        environment = self.root / "verifier environment"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(environment)], check=True)
        package = (environment / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
                   / "site-packages/thermite_app")
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        runtime = package / "runtime"
        (runtime / "lib").mkdir(parents=True)
        files = {"lib/oh_release.py": Path(oh_release.__file__).read_bytes(),
                 "lib/oh_application_update.py": b"HOST_PHASE_PROTOCOL = 1\n"}
        for name, data in files.items():
            (runtime / name).write_bytes(data)
        (runtime / oh_release.FILE).write_bytes(oh_release.encoded(oh_release.create(files)))
        (environment / "bin/thermite").write_text("fixture launcher\n")
        source = runtime / "lib/oh_release.py"
        cache = Path(importlib.util.cache_from_source(str(source)))
        cache.parent.mkdir()
        info = source.stat()
        poisoned = compile("raise RuntimeError('UNHASHED_BYTECODE_EXECUTED')\n", str(source), "exec")
        cache.write_bytes(importlib.util.MAGIC_NUMBER + struct.pack("<III", 0, int(info.st_mtime) & 0xffffffff,
                                                                   info.st_size & 0xffffffff) + marshal.dumps(poisoned))
        release = application.verify(environment)
        self.assertEqual(release["digest"], oh_release.manifest(runtime)["digest"])
        (runtime / "lib/oh_application_update.py").write_text("HOST_PHASE_PROTOCOL = 2\n")
        with self.assertRaises(subprocess.CalledProcessError):
            application.verify(environment)

    def test_standard_installed_console_script_is_backed_up_and_adopted_after_success(self):
        self.launcher.unlink()
        content = b"#!/home/fixture/.local/share/thermite/venv/bin/python\n" + application.CONSOLE_SCRIPTS[0]
        self.launcher.write_bytes(content)
        self.launcher.chmod(0o755)
        self.assertEqual(self.apply(source=self.source), 0)
        self.assertTrue(self.launcher.is_symlink())
        backups = list((self.home / ".local/share/thermite/application").glob("previous-launcher-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), content)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o755)

    def test_failed_host_preserves_standard_console_script_in_place(self):
        self.launcher.unlink()
        content = b"#!/usr/bin/python3\n" + application.CONSOLE_SCRIPTS[1]
        self.launcher.write_bytes(content)
        self.launcher.chmod(0o755)
        self.fail = "upgrade"
        self.assertEqual(self.apply(source=self.source), 1, "the host phase's outcome is the exit status")
        self.assertFalse(self.launcher.is_symlink())
        self.assertEqual(self.launcher.read_bytes(), content)

    def test_standard_console_script_with_extra_user_code_is_preserved(self):
        self.launcher.unlink()
        content = b"#!/usr/bin/python3\n" + application.CONSOLE_SCRIPTS[1] + b"# customized\n"
        self.launcher.write_bytes(content)
        self.launcher.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "non-symlink launcher"):
            self.apply(source=self.source)
        self.assertEqual(self.launcher.read_bytes(), content)

    def test_deps_base_environment_is_reused_for_later_revision_with_same_requirements(self):
        original = self.simulate

        def simulate_with_python(*args, **kwargs):
            if args[1:3] == ("-m", "venv"):
                out = original(*args, **kwargs)
                py = Path(args[3]) / "bin/python"
                py.write_text("#!/bin/sh\n")
                py.chmod(0o755)
                return out
            if args[1:5] == ("-I", "-B", "-c", application.DEPS_PROBE):
                self.calls.append(tuple(map(str, args)))
                return application.PYTHON + "\n"
            return original(*args, **kwargs)

        self.simulate = simulate_with_python
        self.assertEqual(self.apply(source=self.source), 0)
        deps_dir = self.home / ".local/share/thermite/deps"
        self.assertTrue(deps_dir.is_dir(), "first candidate build should populate deps base cache")
        self.assertTrue(any(p.is_dir() for p in deps_dir.iterdir()))

        # Advance application source without changing requirements-app.txt.
        (self.source / "README").write_text("second revision with same deps\n")
        transaction.git(self.source, "commit", "-am", "Second revision")
        self.calls.clear()
        self.assertEqual(self.apply(source=self.source), 0)
        # Reused base skips `python -m venv` and dependency pip install; only --no-deps runs.
        self.assertFalse(any("-m" in args and "venv" in args for args in self.calls), self.calls)
        pip_calls = [args for args in self.calls if "pip" in args]
        self.assertEqual(len(pip_calls), 1, pip_calls)
        self.assertIn("--no-deps", pip_calls[0])
