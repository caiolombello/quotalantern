"""Settings → Accounts, with synthetic keys, folders and a fake OAuth module."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk
except (ImportError, ValueError):
    settings_dialog = None
else:
    from codexbar_linux import accounts, settings_dialog
    from codexbar_linux.accounts import Account


@unittest.skipIf(settings_dialog is None, "GTK bindings unavailable")
class AccountsPageTests(unittest.TestCase):
    def setUp(self):
        if not Gtk.init_check()[0]:
            self.skipTest("GTK display unavailable")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.sessions = set()
        self.finished = threading.Event()

        def finish(_attempt, cancel=None, location=None):
            self.finished.wait(2)
            self.sessions.add(location)

        self.auth = SimpleNamespace(
            OAuthError=type("OAuthError", (Exception,), {}),
            login_status=lambda location=None: "connected" if location in self.sessions else "disconnected",
            begin_login=mock.Mock(return_value=SimpleNamespace(
                verification_url="https://opencode.ai/test-verification", user_code="TEST-CODE")),
            finish_login=mock.Mock(side_effect=finish),
            disconnect=mock.Mock(side_effect=lambda location=None: self.sessions.discard(location)),
        )
        self.save = mock.Mock()
        for patch in (
            mock.patch.object(settings_dialog, "opencode_auth", self.auth),
            mock.patch.object(settings_dialog.subprocess, "Popen"),
            mock.patch.object(settings_dialog, "save_config", self.save),
            mock.patch.object(accounts, "ACCOUNTS_DIR", self.home / "accounts"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.saved, self.refresh = mock.Mock(), mock.Mock()

    def open(self, *existing):
        self.config = settings_dialog.AppConfig(accounts=list(existing))
        view = settings_dialog.SettingsDialog(None, self.config, self.saved, self.refresh)
        self.addCleanup(view.dialog.destroy)
        self.addCleanup(self.finished.set)
        return view

    def fill(self, page, provider, name, path="", secret="", workspace=""):
        page.provider.set_active_id(provider)
        page.name.set_text(name)
        page.path.set_text(path)
        page.secret.set_text(secret)
        page.workspace.set_text(workspace)

    def press(self, view, response):
        view._on_response(view.dialog, response)

    def pump(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            while GLib.MainContext.default().pending():
                GLib.MainContext.default().iteration(False)
            if predicate():
                return
            time.sleep(0.005)
        self.fail("The interaction did not complete")

    def files(self):
        root = self.home / "accounts"
        return [path for path in root.rglob("*") if path.is_file()] if root.exists() else []

    def test_each_provider_shows_only_its_own_fields(self):
        page = self.open().accounts
        for provider, shown in {
            "codex": {"path"}, "zen": {"workspace", "secret"}, "glm": {"secret"}, "opencode-go": set(),
        }.items():
            page.provider.set_active_id(provider)
            visible = {key for key, (_, control) in page._rows.items() if control.get_visible()}
            self.assertEqual(visible, shown | {"provider", "name"}, provider)

    def test_save_gives_the_app_a_new_list_and_leaves_the_live_config_alone(self):
        view = self.open()
        self.fill(view.accounts, "codex", "Work", path=str(self.home / "codex-work"))
        self.assertTrue(view.accounts.submit())
        self.assertEqual(self.config.accounts, [])
        self.press(view, Gtk.ResponseType.OK)
        cfg = self.saved.call_args.args[0]
        self.assertEqual([account.name for account in cfg.accounts], ["Work"])
        self.assertNotEqual(cfg.accounts, self.config.accounts)
        self.refresh.assert_not_called()  # the app refreshes by itself when accounts change

    def test_other_settings_keep_the_accounts(self):
        existing = Account("codex", "work-1", "Work", path=str(self.home / "work"))
        view = self.open(existing)
        view.hide_offline.set_active(True)
        self.assertEqual(view._collect().accounts, [existing])

    def test_pasted_key_is_written_only_after_the_settings_are_saved(self):
        view = self.open()
        self.fill(view.accounts, "glm", "Work", secret="synthetic-key")
        self.assertTrue(view.accounts.submit())
        self.assertEqual(self.files(), [])
        with mock.patch.object(settings_dialog.logger, "error"):
            self.save.side_effect = OSError(28, "No space left on device")
            self.press(view, Gtk.ResponseType.OK)
        self.assertEqual(self.files(), [])
        self.save.side_effect = None
        self.press(view, Gtk.ResponseType.OK)
        account = self.saved.call_args.args[0].accounts[0]
        self.assertEqual(accounts.read_secret(account), "synthetic-key")
        self.assertEqual(account.location.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("synthetic-key", repr(self.save.call_args_list))

    def test_cancel_leaves_no_key_behind(self):
        view = self.open()
        self.fill(view.accounts, "cursor", "Work", secret="synthetic-cookie")
        self.assertTrue(view.accounts.submit())
        self.press(view, Gtk.ResponseType.CANCEL)
        self.assertEqual(self.files(), [])
        self.saved.assert_not_called()

    def test_replacing_only_a_key_asks_for_a_refresh(self):
        existing = Account("glm", "work-1", "Work")
        accounts.write_secret(existing, "old-key")
        view = self.open(existing)
        view.accounts._edit(existing)
        self.assertEqual(view.accounts.secret.get_text(), "")
        view.accounts.secret.set_text("new-key")
        self.press(view, Gtk.ResponseType.OK)
        self.assertEqual(self.saved.call_args.args[0].accounts, [existing])
        self.assertEqual(accounts.read_secret(existing), "new-key")
        self.refresh.assert_called_once_with()

    def test_failed_key_write_says_so_and_can_be_saved_again(self):
        view = self.open()
        self.fill(view.accounts, "glm", "Work", secret="synthetic-key")
        with mock.patch.object(accounts, "write_secret", side_effect=OSError(28, "No space left on device")), \
             mock.patch.object(settings_dialog.logger, "error"), \
             mock.patch.object(view, "_show_save_error") as shown:
            self.press(view, Gtk.ResponseType.OK)
        shown.assert_called_once()
        self.assertTrue(view.dialog.get_visible())
        self.press(view, Gtk.ResponseType.OK)
        self.assertEqual(accounts.read_secret(self.saved.call_args.args[0].accounts[0]), "synthetic-key")
        self.refresh.assert_called_once_with()

    def test_removed_account_loses_its_key_only_on_save(self):
        existing = Account("glm", "work-1", "Work")
        accounts.write_secret(existing, "synthetic-key")
        view = self.open(existing)
        view.accounts.remove(existing)
        self.press(view, Gtk.ResponseType.CANCEL)
        self.assertEqual(accounts.read_secret(existing), "synthetic-key")
        view = self.open(existing)
        view.accounts.remove(existing)
        self.press(view, Gtk.ResponseType.OK)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.saved.call_args.args[0].accounts, [])

    def test_removing_a_folder_account_never_touches_its_folder(self):
        login = self.home / "work" / "auth.json"
        login.parent.mkdir()
        login.write_text("{}")
        existing = Account("codex", "work-1", "Work", path=str(login.parent))
        view = self.open(existing)
        view.accounts.remove(existing)
        self.press(view, Gtk.ResponseType.OK)
        self.assertTrue(login.exists())

    def test_invalid_entries_stay_in_the_form(self):
        existing = Account("codex", "work-1", "Work", path=str(self.home / "work"))
        view = self.open(existing)
        page = view.accounts
        for name, path, reason in (
            ("", "/tmp/other", "name"), ("work", "/tmp/other", "same name"),
            ("Other", "", "folder"), ("Other", str(self.home / "work"), "already uses"),
            ("Other", "/tmp/\0", "cannot be used"),
        ):
            with self.subTest(reason=reason):
                page._edit(None)
                page.provider.set_active_id("codex")
                with mock.patch.object(page.path, "get_text", return_value=path):
                    page.name.set_text(name)
                    self.assertFalse(page.submit())
                self.assertIn(reason, page._error.get_text())
        self.fill(page, "glm", "Work")
        self.assertFalse(page.submit())
        self.assertIn("Paste the api key", page._error.get_text())
        self.assertEqual(page.accounts, [existing])

    def test_save_with_an_unfinished_form_shows_the_problem_instead_of_dropping_it(self):
        view = self.open()
        self.fill(view.accounts, "codex", "Work")
        self.press(view, Gtk.ResponseType.OK)
        self.save.assert_not_called()
        self.assertEqual(view._stack.get_visible_child_name(), "accounts")
        self.assertIn("folder", view.accounts._error.get_text())

    def test_rename_keeps_the_account_id(self):
        existing = Account("codex", "work-1", "Work", path=str(self.home / "work"))
        view = self.open(existing)
        view.accounts._edit(existing)
        self.assertFalse(view.accounts.provider.get_sensitive())
        view.accounts.name.set_text("Company")
        self.assertTrue(view.accounts.submit())
        self.assertEqual([(a.id, a.name) for a in view.accounts.accounts], [("work-1", "Company")])

    def sign_in(self, view, account):
        view.accounts.sign_in(account)
        self.pump(lambda: "TEST-CODE" in view.accounts._message.get_text())

    def test_sign_in_belongs_to_the_account_and_survives_save(self):
        view = self.open()
        self.fill(view.accounts, "opencode-go", "Work")
        self.assertTrue(view.accounts.submit())
        account = view.accounts.accounts[0]
        self.sign_in(view, account)
        self.finished.set()
        self.pump(lambda: view.accounts._attempt is None)
        self.assertEqual(self.sessions, {account.location})
        self.press(view, Gtk.ResponseType.OK)
        self.assertEqual(self.sessions, {account.location})

    def test_cancel_removes_the_session_of_an_account_never_saved(self):
        view = self.open()
        self.fill(view.accounts, "opencode-go", "Work")
        view.accounts.submit()
        account = view.accounts.accounts[0]
        self.sign_in(view, account)
        self.finished.set()
        self.pump(lambda: view.accounts._attempt is None)
        self.press(view, Gtk.ResponseType.CANCEL)
        self.assertEqual(self.sessions, set())

    def test_sign_in_that_ends_after_cancel_is_removed_too(self):
        view = self.open()
        self.fill(view.accounts, "opencode-go", "Work")
        view.accounts.submit()
        account = view.accounts.accounts[0]
        self.sign_in(view, account)
        self.press(view, Gtk.ResponseType.CANCEL)
        self.assertTrue(self.auth.finish_login.call_args.kwargs["cancel"].is_set())
        self.auth.disconnect.reset_mock()
        self.finished.set()
        self.pump(lambda: self.auth.disconnect.called)
        self.assertEqual(self.sessions, set())

    def test_removing_a_saved_sign_in_account_disconnects_it_on_save(self):
        existing = Account("opencode-go", "work-1", "Work")
        self.sessions.add(existing.location)
        view = self.open(existing)
        view.accounts.remove(existing)
        self.auth.disconnect.assert_not_called()
        self.press(view, Gtk.ResponseType.OK)
        self.assertEqual(self.sessions, set())


if __name__ == "__main__":
    unittest.main()
