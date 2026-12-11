"""The listener allocation, generated consumers and configurable collision checks."""
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

AREA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AREA / "lib"))

import oh_atv
from oh_conf import House
import oh_deploy
import oh_host
import oh_metrics
import oh_logging
import oh_ports
import oh_public
import oh_render
import oh_sandbox
from oh_access import AccessError
from oh_access.service import CONFIG_VERSION, load_config
from oh_cli import docs
from oh_install import changeover, engine, steps
from oh_metrics import exporter


class Allocation(unittest.TestCase):
    def test_one_contiguous_run_with_distinct_application_anchor(self):
        # Plain-HTTP Guest controls on 13600, HTTPS on 13601, the rest increasing from there.
        self.assertEqual(tuple(oh_ports.DEFAULTS)[:2], ("guest_http", "access"))
        self.assertEqual((oh_ports.GUEST_HTTP_PORT, oh_ports.ACCESS_PORT), (13600, 13601))
        # One run but for the ports of removed listeners, which nothing takes:
        # the listeners after them stay where every installed host has them.
        removed = [13612, 13613, 13614]
        self.assertEqual(list(oh_ports.DEFAULTS.values()), [port for port in range(13600, 13632) if port not in removed])
        self.assertEqual([13600 + offset for offset, name in enumerate(oh_ports.NAMES) if name is None], removed)
        self.assertEqual((oh_ports.DEFAULTS["grafana"], oh_ports.CALLBACK_PORT), (13611, 13615))
        self.assertEqual(len(set(oh_ports.DEFAULTS.values())), len(oh_ports.DEFAULTS))
        self.assertEqual([oh_ports.DEFAULTS[name] for name in ("native_shutdown", "sandbox_shutdown", "boot_shutdown")],
                         [13624, 13625, 13626])
        self.assertEqual(tuple(oh_ports.DEFAULTS)[-5:], ("music", "music_stream", "climate", "appliances", "power"))
        self.assertEqual([oh_ports.DEFAULTS[name] for name in ("music", "music_stream", "climate", "appliances", "power")],
                         [13627, 13628, 13629, 13630, 13631])
        self.assertEqual(oh_ports.CLIMATE_PORT, 13629)
        self.assertEqual(oh_ports.APPLIANCES_PORT, 13630)
        self.assertEqual(oh_ports.POWER_PORT, 13631)

    def test_overrides_cannot_take_other_production_or_development_listeners(self):
        for host in ({"http_port": oh_ports.HTTPS_PORT},
                     {"https_port": oh_ports.DOCS_PORT},
                     {"metrics": {"grafana_port": oh_ports.HELPER_PORT}},
                     {"metrics": {"prometheus_port": 14040, "node_exporter_port": 14040}},
                     {"http_port": 14040, "metrics": {"exporter_port": 14040}},
                     {"music": {"port": oh_ports.HTTPS_PORT}},
                     {"music": {"port": 14040, "stream_port": 14040}},
                     {"http_port": oh_ports.CLIMATE_PORT},
                     {"http_port": oh_ports.APPLIANCES_PORT},
                     {"http_port": oh_ports.POWER_PORT},
                     *({"http_port": oh_ports.DEFAULTS[name]} for name in ("native_shutdown", "sandbox_shutdown", "boot_shutdown"))):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "collides"):
                oh_ports.effective(host)

    def test_custom_site_ports_are_allowed_and_strictly_typed(self):
        host = {"http_port": 14040, "https_port": 14041, "metrics": {"grafana_port": 14042}}
        self.assertEqual(oh_ports.effective(host)["http"], 14040)
        self.assertEqual(oh_metrics.ports(host)["grafana"], 14042)
        for value in (True, "13602", 0, 1023, 65536):
            with self.subTest(value=value), self.assertRaises(ValueError):
                oh_ports.effective({"http_port": value})
        for name in ("access", "callbacks"):
            with self.assertRaisesRegex(ValueError, "collides"):
                oh_ports.listener(name, 14040, upstream=14040)

    def test_gateway_port_moves_the_https_application_and_is_strictly_checked(self):
        host = {"timezone": "Etc/UTC", "http_port": 13602, "https_port": 13603, "uid": 9001, "gid": 9001}
        self.assertEqual(oh_ports.gateway_port(), oh_ports.ACCESS_PORT)
        self.assertEqual(oh_ports.gateway_port(host), 13601)
        moved = {**host, "gateway": {"port": 16301}}
        self.assertEqual(oh_host.validate(moved)["gateway"], {"port": 16301})
        self.assertEqual(oh_ports.effective(moved)["access"], 16301)
        self.assertEqual(oh_ports.gateway_port(moved), 16301)
        self.assertEqual(oh_metrics.gateway_address(moved), "127.0.0.1:16301")
        self.assertEqual(oh_metrics.gateway_address(host), "127.0.0.1:13601")
        # Native https_port stays the native runtime's own listener.
        self.assertEqual(oh_ports.effective(moved)["https"], 13603)
        self.assertEqual(oh_ports.gateway_port({**host, "gateway": None}), 13601)
        rejected = {
            "gateway: must be a mapping": [16301],
            "unknown gateway setting bind": {"port": 16301, "bind": "0.0.0.0"},
            "gateway.port: listener port": {"port": "16301"},
        }
        for value in (True, 0, 1023, 65536, None, 16301.0):
            with self.subTest(port=value), self.assertRaisesRegex(oh_host.HostError, "gateway.port: listener port"):
                oh_host.validate({**host, "gateway": {"port": value}})
        for reason, value in rejected.items():
            with self.subTest(reason=reason), self.assertRaisesRegex(oh_host.HostError, reason):
                oh_host.validate({**host, "gateway": value})

    def test_gateway_listen_chooses_the_https_addresses_and_always_keeps_loopback(self):
        host = oh_host.load(AREA / "instance/host.yaml")
        # Unset, every IPv4 interface, as before the setting existed.
        self.assertEqual(oh_ports.gateway_listen(), ["0.0.0.0"])
        self.assertEqual(oh_ports.gateway_listen({**host, "gateway": {"port": 16301}}), ["0.0.0.0"])
        chosen = {**host, "gateway": {"listen": ["192.0.2.10", "2001:DB8::10", "192.0.2.10"]}}
        self.assertEqual(oh_host.validate(chosen)["gateway"], chosen["gateway"])
        # Loopback first: the installer's readiness check and the monitoring probe use it.
        self.assertEqual(oh_ports.gateway_listen(chosen), ["127.0.0.1", "192.0.2.10", "2001:db8::10"])
        self.assertEqual(oh_ports.gateway_listen({"gateway": {"listen": ["192.0.2.10", "127.0.0.1"]}}),
                         ["127.0.0.1", "192.0.2.10"])
        self.assertEqual(oh_ports.gateway_port(chosen), oh_ports.ACCESS_PORT)
        for value in ("192.0.2.10", [], None, {"192.0.2.10": True}):
            with self.subTest(listen=value), self.assertRaisesRegex(oh_host.HostError, "gateway.listen must be a non-empty list"):
                oh_host.validate({**host, "gateway": {"listen": value}})
        for value in ("0.0.0.0", "::", "house.example.test", "192.0.2.0/24", "fe80::1%eth0",
                      "::ffff:192.0.2.10", 13601, None):
            with self.subTest(address=value), self.assertRaisesRegex(oh_host.HostError, "gateway.listen: .* is not one of this host's own IP addresses"):
                oh_host.validate({**host, "gateway": {"listen": ["192.0.2.10", value]}})

    def test_gateway_port_cannot_take_another_listener(self):
        host = {"timezone": "Etc/UTC", "http_port": 13602, "https_port": 13603, "uid": 9001, "gid": 9001}
        taken = {"native HTTP": 13602, "native HTTPS": 13603, "sandbox HTTP": 13616, "boot check": 13620,
                 "docs preview": oh_ports.DOCS_PORT, "default Guest port": oh_ports.GUEST_HTTP_PORT}
        for name, port in taken.items():
            with self.subTest(listener=name), self.assertRaisesRegex(oh_host.HostError, "collides"):
                oh_host.validate({**host, "gateway": {"port": port}})
        moved = {**host, "gateway": {"port": 16301}}
        for clash in ({"https_port": 16301}, {"metrics": {"grafana_port": 16301}},
                      {"guest_http": {"port": 16301, "listen": ["192.0.2.10"], "clients": ["192.0.2.0/24"]}}):
            with self.subTest(clash=clash), self.assertRaisesRegex(oh_host.HostError, "collides"):
                oh_host.validate({**moved, **clash})

    def test_explicit_upstream_cannot_free_the_selected_sites_configured_http_port(self):
        allocated = oh_ports.effective()
        with self.assertRaisesRegex(ValueError, "collides"):
            oh_ports.listeners({"access": oh_ports.HTTP_PORT}, upstream=14041, allocated=allocated)
        ports = oh_ports.listeners({"access": oh_ports.ACCESS_PORT}, upstream=14041, allocated=allocated)
        self.assertEqual(ports["http"], oh_ports.HTTP_PORT)
        self.assertIn(14041, ports.values())
        # Without a selected host, the explicit origin retains the direct API's
        # established override of the native HTTP default.
        self.assertEqual(oh_ports.listeners({"access": oh_ports.HTTP_PORT}, upstream=14041)["access"], oh_ports.HTTP_PORT)

    def test_stopped_console_configuration_preserves_other_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            userdata = Path(temporary)
            path = userdata / oh_ports.SHELL_CFG
            path.parent.mkdir()
            path.write_text("# console\nsshPort = 8101\nsshHost = 0.0.0.0\nsshIdleTimeout = 123\n")
            custom = userdata / oh_ports.CUSTOM_PROPERTIES
            preserved = "# custom\nkaraf.pid.file=${karaf.data}/tmp/karaf.pid\nkaraf.handle.sigterm=true\n"
            custom.write_text(preserved + "karaf.shutdown.port: 0\nkaraf.shutdown.host 0.0.0.0\nkaraf.shutdown.port = 9999\n")
            oh_ports.configure_native(userdata)
            first = path.read_bytes()
            configured = custom.read_bytes()
            self.assertTrue(oh_ports.native_configured_bytes(first))
            self.assertIn(b"sshIdleTimeout = 123\n", first)
            self.assertNotIn(b"0.0.0.0", first)
            self.assertTrue(oh_ports.shutdown_configured_bytes(configured))
            self.assertTrue(configured.startswith(preserved.encode()))
            self.assertEqual(configured.count(b"karaf.shutdown.port"), 1)
            self.assertNotIn(b"0.0.0.0", configured)
            oh_ports.configure_native(userdata)
            self.assertEqual(path.read_bytes(), first)
            self.assertEqual(custom.read_bytes(), configured)

    def test_listener_setup_ignores_independent_default_console_and_unused_http_default(self):
        def unrelated_listener(address, **kwargs):
            if address[1] in (8101, oh_ports.HTTP_PORT):
                return mock.MagicMock()
            raise ConnectionRefusedError()

        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(oh_ports.socket, "create_connection", side_effect=unrelated_listener) as connect, \
                mock.patch.object(oh_ports, "configure_native") as configure:
            userdata = Path(temporary)
            self.assertEqual(oh_ports.main([str(userdata), "--http-port", "14040"]), 0)
        self.assertEqual([call.args[0][1] for call in connect.call_args_list],
                         [14040, oh_ports.KARAF_PORT, oh_ports.SHUTDOWN_PORT])
        configure.assert_called_once_with(userdata, anchored=True)

    def test_exact_userdata_record_lock_blocks_running_legacy_instance_but_not_foreign_instance(self):
        script = """
import sys
from unittest import mock
sys.path.insert(0, sys.argv[1])
import oh_ports
with mock.patch.object(oh_ports.socket, 'create_connection', side_effect=ConnectionRefusedError):
    raise SystemExit(oh_ports.main([sys.argv[2]]))
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "thermite"
            (target / "etc").mkdir(parents=True)
            console, custom = target / oh_ports.SHELL_CFG, target / oh_ports.CUSTOM_PROPERTIES
            console.write_text("sshPort=8101\nsshHost=0.0.0.0\n")
            custom.write_text("karaf.lock.dir=${karaf.data}/tmp\n")
            before = console.read_bytes(), custom.read_bytes()
            (target / "tmp").mkdir()
            lock = target / "tmp/lock"
            lock.touch()
            foreign = root / "independent-openhab/tmp/lock"
            foreign.parent.mkdir(parents=True)
            foreign.touch()
            for active, blocked in ((lock, True), (foreign, False)):
                with self.subTest(active=active), active.open("r+b") as descriptor:
                    fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    child = subprocess.run([sys.executable, "-c", script, str(AREA / "lib"), str(target)],
                                           capture_output=True, text=True, timeout=5)
                    self.assertEqual(child.returncode, 2 if blocked else 0, child.stderr)
                    if blocked:
                        self.assertIn("userdata lock is held", child.stderr)
                        self.assertEqual((console.read_bytes(), custom.read_bytes()), before)
                    else:
                        self.assertTrue(oh_ports.native_configured_bytes(console.read_bytes()))

    def test_native_guard_holds_existing_lock_through_writes_without_creating_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for path in (root, root / "tmp"):
                path.mkdir(exist_ok=True)
                before = list(path.iterdir())
                with oh_ports._native_stopped(root):
                    self.assertEqual(list(path.iterdir()), before)
            lock = root / "tmp/lock"
            lock.touch()
            check = "import fcntl,sys; f=open(sys.argv[1], 'r+b'); fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)"
            with oh_ports._native_stopped(root):
                child = subprocess.run([sys.executable, "-c", check, str(lock)], capture_output=True, timeout=5)
                self.assertNotEqual(child.returncode, 0)
            child = subprocess.run([sys.executable, "-c", check, str(lock)], capture_output=True, timeout=5)
            self.assertEqual(child.returncode, 0, child.stderr)

    def test_native_guard_rejects_symlinks_and_nonregular_or_linked_lock_files(self):
        for invalid in ("userdata-link", "tmp-link", "lock-link", "directory", "fifo", "hardlink"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                userdata = root / "userdata"
                userdata.mkdir()
                outside = root / "outside"
                outside.mkdir()
                (outside / "lock").touch()
                if invalid == "userdata-link":
                    (root / "linked").symlink_to(userdata, target_is_directory=True)
                    userdata = root / "linked"
                elif invalid == "tmp-link":
                    (userdata / "tmp").symlink_to(outside, target_is_directory=True)
                else:
                    (userdata / "tmp").mkdir()
                    lock = userdata / "tmp/lock"
                    if invalid == "lock-link":
                        lock.symlink_to(outside / "lock")
                    elif invalid == "directory":
                        lock.mkdir()
                    elif invalid == "fifo":
                        os.mkfifo(lock)
                    else:
                        os.link(outside / "lock", lock)
                with self.assertRaises((OSError, ValueError)):
                    with oh_ports._native_stopped(userdata):
                        self.fail("invalid native lock path admitted")

    def test_listener_setup_refuses_each_actual_listener_before_writing(self):
        ports = (14040, oh_ports.KARAF_PORT, oh_ports.SHUTDOWN_PORT)
        for occupied in ports:
            def listener(address, **kwargs):
                if address[1] == occupied:  # noqa: B023 (called in this iteration)
                    return mock.MagicMock()
                raise ConnectionRefusedError()

            with self.subTest(port=occupied), \
                    mock.patch.object(oh_ports.socket, "create_connection", side_effect=listener), \
                    mock.patch.object(oh_ports, "configure_native") as configure, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
                with self.assertRaises(SystemExit) as stopped:
                    oh_ports.main(["/configured/thermite/userdata", "--http-port", "14040"])
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn(f"port {occupied} answers", errors.getvalue())
                configure.assert_not_called()

    def test_shutdown_config_requires_both_positive_fixed_port_and_loopback(self):
        for content in (None, b"", b"karaf.shutdown.port=0\nkaraf.shutdown.host=127.0.0.1\n",
                        b"karaf.shutdown.port=-1\nkaraf.shutdown.host=127.0.0.1\n",
                        f"karaf.shutdown.port={oh_ports.SHUTDOWN_PORT}\nkaraf.shutdown.host=0.0.0.0\n".encode(),
                        f"karaf.shutdown.port={oh_ports.SHUTDOWN_PORT}\n".encode()):
            with self.subTest(content=content):
                self.assertFalse(oh_ports.shutdown_configured_bytes(content))
        for port in (0, -1, True, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                oh_ports.shutdown_properties("", port)

    def test_shutdown_writer_preserves_unrelated_continued_values_and_physical_newlines(self):
        preserved = ("# comment ending in a backslash\\\r\n"
                     "other=keep\\\r\n\tkaraf.shutdown.port=100\\\r\n  !still the same value\r\n"
                     "karaf.pid.file=${karaf.data}/tmp/karaf.pid\r\n")
        managed = "karaf.shutdown.port=12\\\n 345\nkaraf.shutdown.host=0.0.\\\n 0.0\n"
        expected = oh_ports.shutdown_properties("", oh_ports.SHUTDOWN_PORT)
        result = oh_ports.shutdown_properties(preserved + managed, oh_ports.SHUTDOWN_PORT)
        self.assertEqual(result, preserved + expected)
        self.assertTrue(oh_ports.shutdown_configured_bytes(result.encode()))
        self.assertEqual(oh_ports.shutdown_properties(result, oh_ports.SHUTDOWN_PORT), result)
        with tempfile.TemporaryDirectory() as temporary:
            userdata = Path(temporary)
            path = userdata / oh_ports.CUSTOM_PROPERTIES
            path.parent.mkdir()
            path.write_bytes((preserved + managed).encode())
            oh_ports.configure_shutdown(userdata, oh_ports.SHUTDOWN_PORT)
            self.assertEqual(path.read_bytes(), result.encode())

    def test_shutdown_reader_counts_logical_entries_and_managed_continuations(self):
        port = str(oh_ports.SHUTDOWN_PORT)
        host = "karaf.shutdown.host=127.0.0.1\n"
        for count in (1, 2, 3, 4):
            for ending in ("\n", "\r", "\r\n"):
                with self.subTest(backslashes=count, ending=repr(ending)):
                    first = "other=keep" + "\\" * count + ending
                    managed = "karaf.shutdown.port=" + port + ending
                    text = first + managed + host
                    self.assertEqual(oh_ports.shutdown_configured_bytes(text.encode()), count % 2 == 0)
                    result = oh_ports.shutdown_properties(text, oh_ports.SHUTDOWN_PORT)
                    self.assertTrue(result.startswith(first + (managed if count % 2 else "")))
                    self.assertTrue(oh_ports.shutdown_configured_bytes(result.encode()))
                    self.assertEqual(oh_ports.shutdown_properties(result, oh_ports.SHUTDOWN_PORT), result)
        continued = "karaf.shutdown.po\\\n rt=" + port[:2] + "\\\r\n\t" + port[2:] + "\n" + host
        self.assertTrue(oh_ports.shutdown_configured_bytes(continued.encode()))
        self.assertEqual(oh_ports.shutdown_properties(continued, oh_ports.SHUTDOWN_PORT),
                         oh_ports.shutdown_properties("", oh_ports.SHUTDOWN_PORT))
        for tail in ("karaf.shutdown.port\n", "karaf.shutdown.port=" + port + " \n"):
            self.assertFalse(oh_ports.shutdown_configured_bytes(("karaf.shutdown.port=" + port + "\n" + tail + host).encode()))

    def test_shutdown_overrides_have_an_idempotent_standalone_eof_boundary(self):
        configured = oh_ports.shutdown_properties("", oh_ports.SHUTDOWN_PORT)
        for original, separator in (("other=keep\\", "\n\n"), ("other=keep\\\n", "\n"),
                                    ("other=keep\\\r", "\n\n"), ("other=keep\\\r\n", "\n"),
                                    ("other=keep\\\\", "\n"), ("# comment\\", "\n"),
                                    ("! comment\\\n", ""), ("other=keep\n", "")):
            with self.subTest(original=repr(original)):
                result = oh_ports.shutdown_properties(original, oh_ports.SHUTDOWN_PORT)
                self.assertEqual(result, original + separator + configured)
                self.assertTrue(oh_ports.shutdown_configured_bytes(result.encode()))
                self.assertEqual(oh_ports.shutdown_properties(result, oh_ports.SHUTDOWN_PORT), result)

    def test_ambiguous_escaped_keys_fail_closed_without_modifying_native_files(self):
        configured = oh_ports.shutdown_properties("", oh_ports.SHUTDOWN_PORT)
        for text in ("karaf\\.shutdown.port=100\n", r"karaf.shutdown.po\u0072t=100" + "\n",
                     r"other\:key=value" + "\n", "\\\n"):
            with self.subTest(text=text):
                self.assertFalse(oh_ports.shutdown_configured_bytes((text + configured).encode()))
                with self.assertRaisesRegex(ValueError, "manual review"):
                    oh_ports.shutdown_properties(text + configured, oh_ports.SHUTDOWN_PORT)
        with tempfile.TemporaryDirectory() as temporary:
            userdata = Path(temporary)
            console = userdata / oh_ports.SHELL_CFG
            console.parent.mkdir()
            console.write_bytes(b"sshPort=8101\n")
            custom = userdata / oh_ports.CUSTOM_PROPERTIES
            custom.write_bytes(b"other\\:key=value\n")
            before = console.read_bytes(), custom.read_bytes()
            with self.assertRaisesRegex(ValueError, "manual review"):
                oh_ports.configure_native(userdata)
            self.assertEqual((console.read_bytes(), custom.read_bytes()), before)

    def test_native_configuration_reads_both_existing_files_before_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            userdata = Path(temporary)
            path = userdata / oh_ports.SHELL_CFG
            path.parent.mkdir()
            path.write_text("sshPort=8101\n")
            before = path.read_bytes()
            with self.assertRaises(FileNotFoundError):
                oh_ports.configure_native(userdata)
            self.assertEqual(path.read_bytes(), before)

    def test_console_writer_cannot_create_partial_first_install_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            userdata = root / "userdata"
            userdata.mkdir()
            with self.assertRaises(FileNotFoundError):
                oh_ports.configure_native(userdata)
            self.assertEqual(list(userdata.iterdir()), [])
            template = root / "template"
            (template / "etc").mkdir(parents=True)
            (template / oh_logging.RELATIVE).write_text("<Configuration><Loggers><Root/></Loggers></Configuration>")
            (template / oh_logging.SELECTOR).write_bytes(oh_logging.DEFAULT_SELECTOR)
            (template / oh_ports.SHELL_CFG).write_text("sshPort = 8101\nsshHost = 127.0.0.1\n")
            (template / oh_ports.CUSTOM_PROPERTIES).write_text("karaf.pid.file=${karaf.data}/tmp/karaf.pid\n")
            self.assertTrue(oh_logging.initialize(userdata, template, os.getuid(), os.getgid()))
            oh_ports.configure_native(userdata)
            self.assertTrue(oh_logging.ready(userdata))
            self.assertTrue(oh_ports.native_configured_bytes((userdata / oh_ports.SHELL_CFG).read_bytes()))
            self.assertTrue(oh_ports.shutdown_configured_bytes((userdata / oh_ports.CUSTOM_PROPERTIES).read_bytes()))

    STOCK_USERS = ("# openhab = example,_g_:admingroup\n"
                   "openhab = habopen,_g_:admingroup\n"
                   "_g_\\:admingroup = group,admin,manager,viewer,systembundles\n")

    def native(self, temporary, users=STOCK_USERS):
        userdata = Path(temporary) / "userdata"
        (userdata / "etc").mkdir(parents=True)
        (userdata / oh_ports.SHELL_CFG).write_text("sshPort = 8101\nsshHost = 127.0.0.1\n")
        (userdata / oh_ports.CUSTOM_PROPERTIES).write_text("# custom\n")
        if users is not None:
            (userdata / oh_ports.USERS).write_text(users)
        return userdata, Path(temporary) / "keys/karaf-password"

    def test_karaf_keeps_a_password_as_this_digest(self):
        # What Karaf itself wrote for the distribution's password, in a sandbox's userdata.
        self.assertEqual(oh_ports.console_digest(oh_sandbox.KARAF_PASSWORD),
                         "{CRYPT}4F61A0FD056BC0FD8231899EC4D9F9CA06AF0DEC895B2A3B0773F6FBC1C99776{CRYPT}")

    def test_production_console_gets_a_random_password_in_place_of_the_stock_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            userdata, kept = self.native(temporary)
            users = userdata / oh_ports.USERS
            oh_ports.configure_native(userdata, console_password=kept)
            self.assertEqual(kept.stat().st_mode & 0o777, 0o600)
            self.assertEqual([path.name for path in kept.parent.iterdir()], [kept.name])
            password = kept.read_text()
            self.assertRegex(password, r"\A[0-9a-f]{48}\n\Z")
            first = users.read_text()
            self.assertEqual(first, self.STOCK_USERS.replace(
                "openhab = habopen,", f"openhab = {oh_ports.console_digest(password.strip())},"))
            # Neither the distribution's password nor the new one is in userdata.
            self.assertNotIn(oh_sandbox.KARAF_PASSWORD, first.split("\n", 1)[1])
            self.assertNotIn(password.strip(), first)
            # A rerun keeps the password and the file that already holds its digest.
            before = users.stat().st_ino
            oh_ports.configure_native(userdata, console_password=kept)
            self.assertEqual((kept.read_text(), users.read_text(), users.stat().st_ino), (password, first, before))
            # Userdata initialized again, or as Karaf rewrote the stock password, gets the same one.
            for stock in (self.STOCK_USERS, self.STOCK_USERS.replace(
                    "= habopen,", f"= {oh_ports.console_digest(oh_sandbox.KARAF_PASSWORD)},")):
                users.write_text(stock)
                oh_ports.configure_native(userdata, console_password=kept)
                self.assertEqual((kept.read_text(), users.read_text()), (password, first))

    def test_only_a_named_password_file_changes_the_console_account(self):
        with tempfile.TemporaryDirectory() as temporary:
            userdata, kept = self.native(temporary)
            oh_ports.configure_native(userdata)
            self.assertEqual((userdata / oh_ports.USERS).read_text(), self.STOCK_USERS)
            self.assertFalse(kept.parent.exists())
        with tempfile.TemporaryDirectory() as temporary:
            # No account file, no account: the password the manifest names is still made.
            userdata, kept = self.native(temporary, users=None)
            oh_ports.configure_native(userdata, console_password=kept)
            self.assertRegex(kept.read_text(), r"\A[0-9a-f]{48}\n\Z")
            self.assertFalse((userdata / oh_ports.USERS).exists())

    def test_console_password_file_that_others_read_or_that_holds_none_changes_nothing(self):
        for mode, content, problem in ((0o640, "a" * 48, "alone"), (0o600, "short\n", "no console password"),
                                       (0o600, "with space " * 3, "no console password")):
            with self.subTest(mode=mode, content=content), tempfile.TemporaryDirectory() as temporary:
                userdata, kept = self.native(temporary)
                kept.parent.mkdir()
                kept.write_text(content)
                kept.chmod(mode)
                before = {path.name: path.read_bytes() for path in (userdata / "etc").iterdir()}
                with self.assertRaisesRegex(ValueError, problem):
                    oh_ports.configure_native(userdata, console_password=kept)
                self.assertEqual({path.name: path.read_bytes() for path in (userdata / "etc").iterdir()}, before)
                self.assertEqual(kept.read_text(), content)
        with tempfile.TemporaryDirectory() as temporary:
            userdata, kept = self.native(temporary)
            kept.parent.mkdir(mode=0o777)
            kept.parent.chmod(0o777)
            with self.assertRaisesRegex(ValueError, "writable by no one else"):
                oh_ports.configure_native(userdata, console_password=kept)
            self.assertFalse(kept.exists())

    def test_helper_passes_the_console_password_file_only_when_named(self):
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(oh_ports.socket, "create_connection", side_effect=ConnectionRefusedError()), \
                mock.patch.object(oh_ports, "configure_native") as configure:
            userdata = Path(temporary)
            self.assertEqual(oh_ports.main([str(userdata), "--uid", "9001", "--gid", "9001",
                                            "--console-password", "/etc/thermite/karaf-password"]), 0)
        configure.assert_called_once_with(userdata, anchored=True, uid=9001, gid=9001,
                                          console_password=Path("/etc/thermite/karaf-password"))

    def test_installer_sets_console_before_start_or_restart(self):
        host = oh_public.demo_host()
        versions = json.loads((AREA / "versions.json").read_text())
        context = steps.Context(AREA, versions, host, "c" * 40, "d" * 64, "example", "192.0.2.5")
        sequence = [type(step) for step in (*changeover.preparation(context), *changeover.switching(context, None))]
        self.assertLess(sequence.index(steps.NativePreparation), sequence.index(steps.Deploy))
        self.assertLess(sequence.index(steps.NativePreparation), sequence.index(steps.Services))
        system = mock.Mock()
        system.unit.return_value.active = "inactive"
        with mock.patch.object(steps.ownership, "inspect", return_value=steps.ownership.Owned()):
            commands = [action.argv for action in steps.NativePreparation(context).actions(system)]
        logging = next(i for i, argv in enumerate(commands) if any(word.endswith("/oh_logging.py") for word in argv))
        listeners = next(i for i, argv in enumerate(commands) if any(word.endswith("/oh_ports.py") for word in argv))
        receipt = next(i for i, argv in enumerate(commands) if "--receipt" in argv)
        self.assertLess(logging, listeners)
        self.assertLess(listeners, receipt)
        # The same root command gives the console its own password, root's alone.
        self.assertEqual(commands[listeners][-2:], ("--console-password", "/etc/thermite/karaf-password"))
        self.assertEqual(steps.NativeListeners(context).actions(system)[-1].argv[-2:], commands[listeners][-2:])
        items = {str(item.path): item.cls for item in steps.NativePreparation(context).desired(system)}
        self.assertEqual(items["/etc/thermite/karaf-password"], "file")
        self.assertTrue(engine.allowed(context.installation.root, "/etc/thermite/karaf-password", "file"))
        configured = (f"sshPort = {oh_ports.KARAF_PORT}\nsshHost = 127.0.0.1\n").encode()
        system.read_bytes.side_effect = lambda path: configured if path.name == oh_ports.SHELL_CFG.name else oh_ports.shutdown_properties("", oh_ports.SHUTDOWN_PORT).encode()
        self.assertTrue(steps.NativeListeners(context).check(system).done)


class Consumers(unittest.TestCase):
    def test_generated_services_use_the_allocation_and_preserve_addresses(self):
        host = oh_public.demo_host()
        services = oh_metrics.services(host)
        for service, name in zip(services, ("prometheus", "node_exporter", "blackbox", "exporter", "grafana"), strict=True):
            expected_host = "0.0.0.0" if name == "grafana" else "127.0.0.1"
            self.assertEqual(service.listen, f"{expected_host}:{oh_ports.DEFAULTS[name]}")
        generated = oh_render.render(House(oh_public.demo()))
        self.assertIn(f"org.openhab.lsp:port={oh_ports.LSP_PORT}", generated["services/runtime.cfg"])
        self.assertEqual(oh_atv.LISTEN, "127.0.0.1:13606")
        self.assertEqual(exporter.OPENHAB, oh_ports.NATIVE_URL)
        self.assertIn("lib/oh_ports.py", oh_metrics.EXPORTER_APP)
        self.assertIn("lib/oh_ports.py", oh_deploy.ATV_APP)

    def test_sandbox_and_boot_check_remain_loopback_and_separate(self):
        sandbox = oh_sandbox.sandbox_instance()
        boot = oh_sandbox.boot_check_instance()
        self.assertEqual((sandbox.http_port, sandbox.https_port, sandbox.ssh_port), (13616, 13617, 13618))
        self.assertEqual((boot.http_port, boot.https_port, boot.ssh_port), (13619, 13620, 13621))
        self.assertEqual((sandbox.shutdown_port, boot.shutdown_port), (13625, 13626))
        self.assertEqual(sandbox.http_address, "127.0.0.1")
        self.assertEqual(boot.http_address, "127.0.0.1")
        self.assertIn("org.openhab.core.model.lsp", oh_sandbox.FEATURES_PROCESSING)

    def test_docs_preview_uses_the_allocated_default(self):
        with mock.patch.object(docs, "cmd_serve", return_value=0) as serve:
            self.assertEqual(docs.main(["serve"]), 0)
        self.assertEqual(serve.call_args.args[0].port, oh_ports.DOCS_PORT)

    def test_access_loader_rejects_collision_before_composition(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o700)
            for name in ("token", "contract"):
                path = root / name
                path.write_text("{}")
                path.chmod(0o600)
            config = {"version": CONFIG_VERSION, "state": str(root), "contract_file": str(root / "contract"),
                      "runtime_url": oh_ports.NATIVE_URL, "runtime_token_file": str(root / "token"),
                      "allowed_hosts": ["example.test"], "listen": ["127.0.0.1"], "port": oh_ports.HTTP_PORT,
                      "tls_cert": str(root / "cert"), "tls_key": str(root / "key"), "timezone": "UTC", "guest_http": None}
            path = root / "config.json"
            path.write_text(json.dumps(config)); path.chmod(0o600)
            with self.assertRaises(AccessError):
                load_config(path, tls=False)
            config["port"] = oh_ports.ACCESS_PORT
            path.write_text(json.dumps(config))
            self.assertEqual(load_config(path, tls=False)["port"], oh_ports.ACCESS_PORT)
