#!/usr/bin/env python3
"""Tests of ones_radius_sync.py against a fake ONES. Run: python3 -m unittest -v"""

import contextlib
import http.server
import io
import json
import logging
import os
import stat
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

import ones_radius_sync as sync

FABRIC = "fab1"
TOKEN = "test-token"
SECRET = "sh4red-secret"
PASSWORD = 'p"ss\\word'


def export(*mappings):
    return {
        "vendor": {"name": "Nvidia", "id": 5703, "attribute": "Nvidia-VRF-Name",
                   "attributeId": 2, "type": "string"},
        "clients": [
            {"hostname": "leaf1", "nasIpAddress": "10.0.0.1", "nasIdentifier": "leaf1"},
            {"hostname": "leaf2", "nasIpAddress": "10.0.0.2", "nasIdentifier": "leaf2"},
        ],
        "portMappings": [
            {"nasIdentifier": leaf, "nasPortId": port, "vrfName": "Vrf" + tenant,
             "tenantName": tenant, "serverName": "gpu-" + port}
            for leaf, port, tenant in mappings
        ],
    }


class FakeOnes(http.server.BaseHTTPRequestHandler):
    """Serves one export with an ETag, honours If-None-Match, and records what it was asked."""

    export = None
    status = 200
    requests = []

    def do_GET(self):
        cls = type(self)
        cls.requests.append({"path": self.path, "headers": dict(self.headers)})
        if cls.status != 200:
            self._reply(cls.status, {"status": "error", "message": "broken"})
            return
        etag = '"{}"'.format(abs(hash(json.dumps(cls.export, sort_keys=True))))
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        self._reply(200, {"status": "success", "data": cls.export}, etag)

    def _reply(self, status, body, etag=None):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class SyncTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        logging.disable(logging.CRITICAL)
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOnes)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:{}".format(cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeOnes.export = export(("leaf1", "swp1", "red"))
        FakeOnes.status = 200
        FakeOnes.requests = []
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.out = Path(self.directory.name)
        self.restarts = self.out / "restarts"
        self.env = {"ONES_TOKEN": TOKEN, "DOT1X_SHARED_SECRET": SECRET,
                    "DOT1X_PASSWORD": PASSWORD, "DOT1X_IDENTITY": "fabric_user"}

    def run_sync(self, *extra):
        argv = ["--ones-url", self.url, "--fabric", FABRIC, "--output-dir", str(self.out),
                "--restart-command", "sh -c 'echo x >> {}'".format(self.restarts)] + list(extra)
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            return sync.main(argv)
        finally:
            os.environ.clear()
            os.environ.update(old)

    def read(self, name):
        return (self.out / name).read_text()

    def restart_count(self):
        return len(self.restarts.read_text().splitlines()) if self.restarts.exists() else 0

    # ------------------------------------------------------------------ happy path

    def test_writes_the_three_files_and_restarts(self):
        self.assertEqual(self.run_sync(), 0)

        self.assertIn("VENDOR Nvidia 5703\nBEGIN-VENDOR Nvidia\n"
                      "ATTRIBUTE Nvidia-VRF-Name 2 string\nEND-VENDOR Nvidia\n",
                      self.read("dictionary.nvidia"))
        self.assertIn('client leaf2 {\n    ipaddr = 10.0.0.2\n    secret = "sh4red-secret"\n'
                      '    shortname = leaf2\n}\n', self.read("clients-fab1.conf"))
        self.assertIn('fabric_user NAS-Identifier == "leaf1", NAS-Port-Id == "swp1", '
                      'Cleartext-Password := "p\\"ss\\\\word"\n'
                      '        Nvidia-VRF-Name := "Vrfred"\n', self.read("authorize-fab1"))
        self.assertEqual(self.restart_count(), 1)

    def test_files_are_not_world_readable(self):
        self.run_sync()
        for name in ("clients-fab1.conf", "authorize-fab1"):
            self.assertEqual(stat.S_IMODE((self.out / name).stat().st_mode) & 0o007, 0, name)

    def test_sends_the_token_and_never_the_local_secrets(self):
        self.run_sync()
        sent = json.dumps(FakeOnes.requests)
        self.assertIn("Bearer " + TOKEN, sent)
        self.assertNotIn(SECRET, sent)
        self.assertNotIn("ss\\\\word", sent)
        self.assertEqual(FakeOnes.requests[0]["path"], "/fabrics/fab1/dot1x/radius-export")

    def test_unchanged_export_is_304_and_does_not_restart(self):
        self.run_sync()
        self.run_sync()

        self.assertIn("If-None-Match", FakeOnes.requests[1]["headers"])
        self.assertEqual(self.restart_count(), 1)

    def test_allocation_and_release_are_followed(self):
        self.run_sync()
        FakeOnes.export = export(("leaf1", "swp1", "red"), ("leaf2", "swp2", "blue"))
        self.run_sync()
        self.assertIn('NAS-Identifier == "leaf2", NAS-Port-Id == "swp2"',
                      self.read("authorize-fab1"))

        FakeOnes.export = export()
        self.run_sync()
        self.assertNotIn("NAS-Port-Id", self.read("authorize-fab1"))
        self.assertEqual(self.restart_count(), 3)

    def test_unchanged_export_still_repairs_a_changed_file(self):
        self.run_sync()
        (self.out / "authorize-fab1").write_text("DEFAULT Auth-Type := Accept\n")

        self.run_sync()

        self.assertNotIn("DEFAULT", self.read("authorize-fab1"))
        self.assertEqual(self.restart_count(), 2)

    def test_a_new_local_password_is_written_without_a_change_in_ones(self):
        self.run_sync()
        self.env["DOT1X_PASSWORD"] = "rotated"

        self.run_sync()

        self.assertIn('Cleartext-Password := "rotated"', self.read("authorize-fab1"))
        self.assertEqual(self.restart_count(), 2)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_sync("--dry-run"), 0)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [])

    # ------------------------------------------------------------------ failures keep the files

    def test_ones_down_keeps_the_files(self):
        self.run_sync()
        before = self.read("authorize-fab1")
        FakeOnes.status = 500

        self.assertEqual(self.run_sync(), 1)

        self.assertEqual(self.read("authorize-fab1"), before)
        self.assertEqual(self.restart_count(), 1)

    def test_an_unsafe_name_refuses_the_whole_export(self):
        self.run_sync()
        before = self.read("authorize-fab1")
        bad = export(("leaf1", "swp1", "red"), ("leaf2", "swp2", "blue"))
        bad["portMappings"][1]["nasPortId"] = 'swp2"\nDEFAULT Auth-Type := Accept'
        FakeOnes.export = bad

        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.read("authorize-fab1"), before)

    def test_a_port_mapped_twice_is_refused(self):
        FakeOnes.export = export(("leaf1", "swp1", "red"), ("leaf1", "swp1", "blue"))
        self.assertEqual(self.run_sync(), 1)
        self.assertFalse((self.out / "authorize-fab1").exists())

    def test_a_client_without_an_address_is_refused(self):
        bad = export()
        bad["clients"][0]["nasIpAddress"] = None
        FakeOnes.export = bad
        self.assertEqual(self.run_sync(), 1)

    def test_a_failed_restart_is_retried_on_the_next_run(self):
        flag = self.out / "fail"
        flag.write_text("")
        command = "sh -c 'test ! -e {} && echo x >> {}'".format(flag, self.restarts)

        self.assertEqual(self.run_sync("--restart-command", command), 1)
        self.assertTrue((self.out / "authorize-fab1").exists())
        flag.unlink()
        self.assertEqual(self.run_sync("--restart-command", command), 0)

        self.assertEqual(self.restart_count(), 1)

    def test_the_deprecated_reload_command_alias_still_restarts(self):
        """--reload-command is kept only so existing callers keep working; it restarts."""
        alias = self.out / "alias"
        argv = ["--ones-url", self.url, "--fabric", FABRIC, "--output-dir", str(self.out),
                "--reload-command", "sh -c 'echo x >> {}'".format(alias)]
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            self.assertEqual(sync.main(argv), 0)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(len(alias.read_text().splitlines()), 1)

    def test_secrets_that_freeradius_would_expand_are_refused(self):
        for bad in ("a${b}", "a%{b}", "a\nb", ""):
            self.env["DOT1X_PASSWORD"] = bad
            self.assertEqual(self.run_sync(), 2, repr(bad))
        self.assertFalse((self.out / "authorize-fab1").exists())

    def test_missing_output_directory(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_sync("--output-dir", str(self.out / "nope")), 2)


class RaddbTest(SyncTest):
    """The same script given --raddb-dir, where it also owns the three $INCLUDE lines.

    It inherits every test above: wiring the includes must not change what is generated.
    """

    STOCK_AUTHORIZE = "DEFAULT Auth-Type := Reject\n"

    def setUp(self):
        super().setUp()
        self.raddb = Path(self.directory.name) / "raddb"
        (self.raddb / "mods-config" / "files").mkdir(parents=True)
        (self.raddb / "dictionary").write_text("$INCLUDE /usr/share/freeradius/dictionary\n")
        (self.raddb / "clients.conf").write_text("client localhost {\n}\n")
        (self.raddb / "mods-config" / "files" / "authorize").write_text(self.STOCK_AUTHORIZE)
        self.out = self.raddb / "ones-dot1x"
        self.out.mkdir()
        self.restarts = self.out / "restarts"

    def run_sync(self, *extra):
        return super().run_sync("--raddb-dir", str(self.raddb), *extra)

    def includes(self, name):
        path = {"dictionary": self.raddb / "dictionary",
                "clients": self.raddb / "clients.conf",
                "authorize": self.raddb / "mods-config" / "files" / "authorize"}[name]
        return path.read_text().splitlines()

    # ------------------------------------------------------------------ the includes

    def test_all_three_includes_are_written(self):
        self.assertEqual(self.run_sync(), 0)

        self.assertIn("$INCLUDE ones-dot1x/dictionary.nvidia", self.includes("dictionary"))
        self.assertIn("$INCLUDE ones-dot1x/clients-fab1.conf", self.includes("clients"))
        self.assertEqual(self.includes("authorize")[0],
                         "$INCLUDE /etc/raddb/ones-dot1x/authorize-fab1")

    def test_the_authorize_include_is_the_first_line_and_the_container_path(self):
        """Below the stock DEFAULT entry it would never be reached, and the path is resolved
        inside the container, not against the file's own directory."""
        self.run_sync()
        self.assertEqual(self.includes("authorize"),
                         ["$INCLUDE /etc/raddb/ones-dot1x/authorize-fab1",
                          self.STOCK_AUTHORIZE.strip()])

    def test_a_container_mounted_elsewhere(self):
        self.run_sync("--container-raddb", "/etc/freeradius/3.0")
        self.assertEqual(self.includes("authorize")[0],
                         "$INCLUDE /etc/freeradius/3.0/ones-dot1x/authorize-fab1")

    def test_the_includes_are_written_once(self):
        self.run_sync()
        self.run_sync()
        for name in ("dictionary", "clients", "authorize"):
            self.assertEqual(sum(1 for line in self.includes(name) if "ones-dot1x" in line), 1)

    def test_an_include_pushed_off_line_one_is_put_back(self):
        self.run_sync()
        path = self.raddb / "mods-config" / "files" / "authorize"
        path.write_text("DEFAULT Auth-Type := Reject\n" + path.read_text())

        self.run_sync()

        self.assertEqual(self.includes("authorize")[0],
                         "$INCLUDE /etc/raddb/ones-dot1x/authorize-fab1")

    def test_another_fabric_keeps_its_include(self):
        """One server can serve two fabrics. Only this fabric's line is this run's business."""
        clients = self.raddb / "clients.conf"
        clients.write_text(clients.read_text() + "$INCLUDE ones-dot1x/clients-other.conf\n")

        self.run_sync()

        self.assertIn("$INCLUDE ones-dot1x/clients-other.conf", self.includes("clients"))

    def test_wiring_alone_restarts_the_server(self):
        """The files can be right while nothing reads them — that still needs a restart."""
        self.run_sync()
        clients = self.raddb / "clients.conf"
        clients.write_text(clients.read_text().replace(
            "$INCLUDE ones-dot1x/clients-fab1.conf\n", ""))

        self.run_sync()

        self.assertIn("$INCLUDE ones-dot1x/clients-fab1.conf", self.includes("clients"))
        self.assertEqual(self.restart_count(), 2)

    def test_output_dir_defaults_to_the_generated_directory(self):
        argv = ["--ones-url", self.url, "--fabric", FABRIC, "--raddb-dir", str(self.raddb)]
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            self.assertEqual(sync.main(argv), 0)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertTrue((self.raddb / "ones-dot1x" / "authorize-fab1").exists())

    def test_a_tree_that_is_not_freeradius_is_refused(self):
        (self.raddb / "clients.conf").unlink()
        self.assertEqual(self.run_sync(), 1)

    # ------------------------------------------------------------------ the check and rollback

    def test_a_failed_check_puts_every_file_back_and_does_not_restart(self):
        self.run_sync()
        before = (self.read("authorize-fab1"), self.includes("clients"))
        FakeOnes.export = export(("leaf1", "swp1", "blue"))

        self.assertEqual(self.run_sync("--check-command", "false"), 1)

        self.assertEqual(self.read("authorize-fab1"), before[0])
        self.assertEqual(self.includes("clients"), before[1])
        self.assertEqual(self.restart_count(), 1)

    def test_a_failed_check_removes_a_file_this_run_created(self):
        self.assertEqual(self.run_sync("--check-command", "false"), 1)
        self.assertFalse((self.out / "authorize-fab1").exists())
        self.assertNotIn("$INCLUDE ones-dot1x/clients-fab1.conf", self.includes("clients"))

    def test_a_passing_check_lets_the_restart_happen(self):
        self.assertEqual(self.run_sync("--check-command", "true"), 0)
        self.assertEqual(self.restart_count(), 1)

    def test_the_check_is_skipped_when_nothing_changed(self):
        self.run_sync()
        self.assertEqual(self.run_sync("--check-command", "false"), 0)

    # ------------------------------------------------------------------ the file mode

    def test_the_file_mode_can_be_widened_for_a_container(self):
        self.run_sync("--file-mode", "0644")
        self.assertEqual(stat.S_IMODE((self.out / "authorize-fab1").stat().st_mode), 0o644)

    def test_the_include_files_keep_their_own_mode(self):
        os.chmod(str(self.raddb / "clients.conf"), 0o600)
        self.run_sync("--file-mode", "0644")
        self.assertEqual(stat.S_IMODE((self.raddb / "clients.conf").stat().st_mode), 0o600)

    # ------------------------------------------------------------------ --clean and --status

    def clean(self, *extra):
        return sync.main(["--clean", "--raddb-dir", str(self.raddb)] + list(extra))

    def test_clean_removes_every_fabric_but_keeps_the_dictionary(self):
        self.run_sync()
        (self.out / "clients-other.conf").write_text("# another fabric\n")
        clients = self.raddb / "clients.conf"
        clients.write_text(clients.read_text() + "$INCLUDE ones-dot1x/clients-other.conf\n")

        self.assertEqual(self.clean(), 0)

        self.assertEqual(sorted(p.name for p in self.out.iterdir() if p.is_file()),
                         ["dictionary.nvidia", "restarts"])
        self.assertIn("$INCLUDE ones-dot1x/dictionary.nvidia", self.includes("dictionary"))
        self.assertNotIn("ones-dot1x", "".join(self.includes("clients")))
        self.assertEqual(self.includes("authorize"), [self.STOCK_AUTHORIZE.strip()])

    def test_clean_writes_a_dictionary_when_there_is_none(self):
        """Before any fabric is configured there is no export to render it from."""
        self.assertEqual(self.clean(), 0)
        self.assertIn("ATTRIBUTE Nvidia-VRF-Name 2 string",
                      (self.out / "dictionary.nvidia").read_text())
        self.assertIn("$INCLUDE ones-dot1x/dictionary.nvidia", self.includes("dictionary"))

    def test_clean_removes_the_includes_before_the_files(self):
        """A dangling $INCLUDE is fatal at startup, and the container restarts on its own."""
        self.run_sync()
        order = []
        real_unlink = Path.unlink

        def watched(path, *args, **kwargs):
            order.append(("removed file", path.name))
            return real_unlink(path, *args, **kwargs)

        real_write = sync._write_lines

        def watched_write(path, lines):
            order.append(("rewrote include", path.name))
            return real_write(path, lines)

        with unittest.mock.patch.object(Path, "unlink", watched), \
                unittest.mock.patch.object(sync, "_write_lines", watched_write):
            self.clean()

        self.assertEqual(order[0][0], "rewrote include")
        self.assertIn(("removed file", "authorize-fab1"), order)

    def test_clean_is_idempotent_and_honours_dry_run(self):
        self.run_sync()
        self.assertEqual(self.clean("--dry-run"), 0)
        self.assertTrue((self.out / "authorize-fab1").exists())
        self.assertEqual(self.clean(), 0)
        self.assertEqual(self.clean(), 0)

    def test_clean_rolls_back_when_the_check_fails(self):
        self.run_sync()
        before = self.read("authorize-fab1")

        self.assertEqual(self.clean("--check-command", "false"), 1)

        self.assertEqual(self.read("authorize-fab1"), before)
        self.assertIn("$INCLUDE ones-dot1x/clients-fab1.conf", self.includes("clients"))

    def status(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sync.main(["--status", "--raddb-dir", str(self.raddb)] + list(extra))
        return code, out.getvalue()

    def test_status_is_quiet_when_the_wiring_is_right(self):
        self.run_sync()
        code, text = self.status("--fabric", FABRIC)
        self.assertEqual(code, 0, text)
        self.assertIn("no problems found", text)
        self.assertIn("1 rule(s)", text)

    def test_status_names_a_dangling_include(self):
        self.run_sync()
        (self.out / "authorize-fab1").unlink()
        code, text = self.status("--fabric", FABRIC)
        self.assertEqual(code, 1)
        self.assertIn("FreeRADIUS will not start", text)

    def test_status_names_an_authorize_include_that_is_not_first(self):
        self.run_sync()
        path = self.raddb / "mods-config" / "files" / "authorize"
        path.write_text("DEFAULT Auth-Type := Reject\n" + path.read_text())
        code, text = self.status("--fabric", FABRIC)
        self.assertEqual(code, 1)
        self.assertIn("will match first", text)

    def test_status_names_a_file_nothing_includes(self):
        self.run_sync()
        clients = self.raddb / "clients.conf"
        clients.write_text(clients.read_text().replace(
            "$INCLUDE ones-dot1x/clients-fab1.conf\n", ""))
        code, text = self.status("--fabric", FABRIC)
        self.assertEqual(code, 1)
        self.assertIn("it authorizes nothing", text)

    def test_status_of_a_clean_server_is_not_a_fault(self):
        self.clean()
        code, text = self.status()
        self.assertEqual(code, 0, text)


if __name__ == "__main__":
    unittest.main()
