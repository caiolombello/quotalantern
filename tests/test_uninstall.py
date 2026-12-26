"""Uninstalling, always in a temporary HOME made by the real installer."""
import contextlib
import io
import os
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codexbar_linux import launcher, orla_export, uninstall as un

INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install_local.py"


class UninstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.processes = ""

        def run(command, **_kwargs):
            output = '{"appindicator_backend":"AppIndicator3"}' if "-c" in command else self.processes
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

        environ = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")} | {"HOME": str(self.home)}
        for patch in (mock.patch("pathlib.Path.home", return_value=self.home),
                      mock.patch("subprocess.run", side_effect=run),
                      mock.patch.dict(os.environ, environ, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.script("--enable-autostart")
        self.base = self.home / ".local/share/codexbar-linux"
        self.config = self.home / ".config/codexbar-linux/config.json"
        for name in ("history.jsonl", "cursor_cookie", "accounts/codex-work/auth.json", "icons/quota-ok.svg"):
            path = self.base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")

    def script(self, *arguments):
        with mock.patch("sys.argv", [str(INSTALLER), *arguments]), contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(INSTALLER), run_name="__main__")

    def files(self):
        return {str(p.relative_to(self.home)) for p in self.home.rglob("*") if not p.is_dir() or p.is_symlink()}

    def run_uninstall(self, **options):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return un.uninstall(**options)

    def test_removes_the_app_and_keeps_the_data(self):
        self.assertIn(".local/bin/quotalantern", self.files())
        self.assertEqual(self.run_uninstall(), 0)
        self.assertEqual(self.files(), {
            ".config/codexbar-linux/config.json",
            ".local/share/codexbar-linux/.instance.lock",
            ".local/share/codexbar-linux/history.jsonl",
            ".local/share/codexbar-linux/cursor_cookie",
            ".local/share/codexbar-linux/accounts/codex-work/auth.json",
        })
        self.assertFalse((self.base / "releases").exists() or (self.base / "migration-backups").exists())
        self.script()  # and it can be installed again
        self.assertIn(".local/bin/quotalantern", self.files())

    def test_works_from_the_downloaded_package_too(self):
        with self.assertRaises(SystemExit) as stop:
            self.script("--uninstall")
        self.assertEqual(stop.exception.code, 0)
        self.assertNotIn(".local/bin/codexbar-linux", self.files())

    def test_dry_run_changes_nothing(self):
        before = self.files()
        for purge in (False, True):
            self.assertEqual(self.run_uninstall(dry_run=True, purge=purge), 0)
            self.assertIn("Would remove:", self.out.getvalue())
        self.assertEqual(self.files(), before)

    def test_what_the_installer_did_not_create_stays(self):
        (self.home / ".local/bin/quotalantern").write_text("#!/bin/sh\necho mine\n")
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "file").write_text("mine")
        (self.base / "releases/1.0.0-0123456789ab").symlink_to(outside)
        (self.base / "releases/notes").mkdir()
        (self.base / "releases/notes/file").write_text("mine")
        self.assertEqual(self.run_uninstall(), 0)
        self.assertEqual((self.home / ".local/bin/quotalantern").read_text(), "#!/bin/sh\necho mine\n")
        self.assertTrue((outside / "file").exists() and (self.base / "releases/notes/file").exists())
        self.assertTrue((self.base / "releases/1.0.0-0123456789ab").is_symlink())
        self.assertEqual(self.out.getvalue().count("left alone"), 3)

    def test_refuses_while_the_app_runs(self):
        before = self.files() | {".local/share/codexbar-linux/.instance.lock"}
        with launcher.instance_lock():
            self.assertEqual(self.run_uninstall(purge=True, assume_yes=True), 1)
        self.processes = f" {os.getpid()} python3 python3 -m codexbar_linux.launcher --uninstall\n 1 python3 python3 -m codexbar_linux\n"
        self.assertEqual(self.run_uninstall(purge=True, assume_yes=True), 1)
        self.assertIn("is running", self.err.getvalue())
        self.assertEqual(self.files(), before)
        self.processes = self.processes.splitlines()[0]
        self.assertEqual(self.run_uninstall(), 0)

    def test_purge_needs_a_yes_and_then_leaves_nothing(self):
        for answer in ("", "y", EOFError()):
            with mock.patch("builtins.input", side_effect=[answer]):
                self.assertEqual(self.run_uninstall(purge=True), 1)
        self.assertTrue(self.config.exists() and (self.base / "cursor_cookie").exists())
        with mock.patch("builtins.input", return_value="yes"):
            self.assertEqual(self.run_uninstall(purge=True), 0)
        self.assertEqual(self.files(), set())
        self.assertEqual(self.run_uninstall(purge=True), 0)
        self.assertIn("not installed", self.out.getvalue())

    def test_purge_of_a_linked_folder_says_where_the_files_stay(self):
        elsewhere = self.home / "disk"
        self.config.parent.rename(elsewhere)
        self.config.parent.symlink_to(elsewhere)
        self.assertEqual(self.run_uninstall(purge=True, assume_yes=True), 0)
        self.assertTrue((elsewhere / "config.json").exists())
        self.assertIn(str(elsewhere), self.out.getvalue())

    def test_orla_export_goes_but_its_permission_stays_until_purged(self):
        paths = orla_export.Paths.system()
        orla_export.command("enable")
        export = paths.state_home / "quotalantern/exports" / orla_export.EXPORT_NAME
        export.parent.mkdir(parents=True)
        for folder in (export.parent, export.parent.parent):
            folder.chmod(0o700)
        export.write_text("{}")
        self.assertEqual(self.run_uninstall(), 0)
        self.assertFalse(export.exists())
        self.assertTrue(orla_export.status()["enabled"])
        self.assertEqual(self.run_uninstall(purge=True, assume_yes=True), 0)
        self.assertFalse(orla_export.status()["enabled"])

    def test_options_need_uninstall(self):
        from codexbar_linux.__main__ import parse_arguments

        with mock.patch("sys.argv", ["quotalantern", "--purge"]), contextlib.redirect_stderr(io.StringIO()), \
             self.assertRaises(SystemExit) as stop:
            parse_arguments()
        self.assertEqual(stop.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
