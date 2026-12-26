"""Refresh cycle behavior with GTK, tray, storage and providers replaced."""
import importlib
import json
import sys
import types
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import mock

from codexbar_linux.accounts import Account
from codexbar_linux.alerts import is_expired_sign_in, new_expired_sign_ins
from codexbar_linux.config import AppConfig
from codexbar_linux.core.models import ProviderUsage, UsageWindow
from codexbar_linux.forecast import UsageTrends

EXPIRED = "Zen auth cookie expired or invalid"


def usage(provider="codex", pct=10, error=None):
    window = None if error else UsageWindow(used_percent=pct)
    return ProviderUsage(provider=provider, source="test", primary=window, error=error,
                         updated_at=datetime.now(timezone.utc))


class RefreshTests(unittest.TestCase):
    def setUp(self):
        gi, repo = types.ModuleType("gi"), types.ModuleType("gi.repository")
        gi.require_version = mock.Mock()
        gi.repository = repo
        repo.Notify = mock.Mock()
        repo.GLib = mock.Mock()
        repo.GLib.idle_add.side_effect = lambda func, *args: func(*args)
        tray = types.ModuleType("codexbar_linux.tray")
        tray.TrayApp = mock.Mock()
        previous = sys.modules.pop("codexbar_linux.app", None)
        theme_watch = types.ModuleType("codexbar_linux.theme_watch")
        theme_watch.ThemeWatch = mock.Mock()
        stubs = {"gi": gi, "gi.repository": repo, "codexbar_linux.tray": tray,
                 "codexbar_linux.theme_watch": theme_watch}
        with mock.patch.dict(sys.modules, stubs):
            self.module = importlib.import_module("codexbar_linux.app")
        sys.modules.pop("codexbar_linux.app", None)
        if previous:
            sys.modules["codexbar_linux.app"] = previous
        self.notify = repo.Notify
        app = self.app = object.__new__(self.module.CodexBarLinuxApp)
        app.config = AppConfig(enabled_providers=["codex", "zen"])
        app._state, app._usages, app._updated_at = {"windows": {}}, [], None
        app._refresh_lock = self.module.threading.Lock()
        app._reset_feed, app.tray = mock.Mock(), mock.Mock()
        app._trends, app._history_loaded = UsageTrends(), True
        app._mute = mock.Mock()
        app._mute.active.return_value = False
        self.fetch_all = self.patch("fetch_all", return_value=[usage()])
        self.fetch_provider = self.patch("fetch_provider")
        self.append_history = self.patch("append_history")
        self.save_state = self.patch("save_state")
        self.patch("logger")
        self.patch("orla_export").ExportError = RuntimeError
        self.popen = mock.patch.object(self.module.subprocess, "Popen").start()
        self.addCleanup(mock.patch.stopall)

    def patch(self, name, **kwargs):
        return mock.patch.object(self.module, name, **kwargs).start()

    def shown(self):
        return self.app.tray.update.call_args.args

    def test_full_disk_still_updates_the_menu_and_notifies(self):
        self.append_history.side_effect = OSError("No space left on device")
        self.save_state.side_effect = OSError("No space left on device")
        self.app._state["windows"] = {"codex:session": {"used_percent": 10}}
        self.fetch_all.return_value = [usage(pct=90)]
        self.app.refresh()
        self.assertEqual(self.shown()[0][0].primary.used_percent, 90)
        self.assertTrue(self.notify.Notification.new.called)

    def test_failed_fetch_keeps_previous_readings_and_their_time(self):
        self.app.refresh()
        first = self.shown()
        self.fetch_all.side_effect = RuntimeError("cannot start new thread")
        self.app.refresh()
        self.assertEqual(self.app.tray.update.call_count, 2)
        self.assertEqual(self.shown(), first)
        self.assertEqual(self.append_history.call_count, 1)

    def test_only_requested_refreshes_are_forced(self):
        self.app.refresh()
        self.assertFalse(self.fetch_all.call_args.kwargs["force"])
        with mock.patch.object(self.module.threading, "Thread") as thread:
            self.app.refresh_async()
        self.assertEqual(thread.call_args.kwargs["kwargs"], {"force": True, "queue": False})
        self.fetch_provider.return_value = usage()
        self.app.refresh_provider("codex")
        self.assertTrue(self.fetch_provider.call_args.kwargs["force"])

    def test_provider_refresh_replaces_only_its_row(self):
        self.app._usages = shown = [usage("codex", 10), usage("zen", 20)]
        self.fetch_provider.return_value = usage("codex", 55)
        self.app.refresh_provider("codex")
        self.assertEqual([u.primary.used_percent for u in self.shown()[0]], [55, 20])
        self.assertEqual(shown[0].primary.used_percent, 10)

    def test_expired_sign_in_is_announced_once(self):
        self.fetch_all.return_value = [usage("zen", error=EXPIRED)]
        for _ in range(3):
            self.app.refresh()
        self.assertEqual(self.notify.Notification.new.call_count, 1)

    def pace(self, *percents, length=300, left=120, identity=None):
        """Readings ten minutes apart, the last one now, in one window."""
        now = datetime.now(timezone.utc)
        for index, pct in enumerate(percents):
            at = now - timedelta(minutes=10 * (len(percents) - 1 - index))
            self.fetch_all.return_value = [ProviderUsage(
                provider="codex", source="test", updated_at=at, identity=identity,
                primary=UsageWindow(used_percent=pct, window_minutes=length,
                                    resets_at=now + timedelta(minutes=left)),
            )]
            self.app.refresh()

    def titles(self):
        return [call.args[0] for call in self.notify.Notification.new.call_args_list]

    def test_running_out_early_is_announced_once_per_window(self):
        self.pace(30, 40, 50, 55, 60)
        self.assertEqual(self.titles(), ["QuotaLantern · Codex Session may run out early"])
        self.assertIn("At this pace it runs out around", self.notify.Notification.new.call_args.args[1])
        self.pace(61, 62)
        self.assertEqual(len(self.titles()), 1)

    def test_a_new_window_can_warn_again(self):
        self.pace(30, 40, 50, 60)
        self.app._state["forecasts"]["codex:session"] = (
            datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        self.pace(62, 64)
        self.assertEqual(len(self.titles()), 2)

    def test_forecast_alerts_can_be_turned_off(self):
        self.app.config.forecast_alerts = False
        self.pace(30, 40, 50, 60)
        self.assertEqual(self.titles(), [])

    def test_another_account_starts_its_own_forecast(self):
        self.pace(30, 40, 50, 60, identity="a")
        self.assertIn("codex:session", self.app._state["forecasts"])
        self.pace(66, identity="b")
        self.assertNotIn("codex:session", self.app._state["forecasts"])
        self.assertEqual(len(self.app._trends.points("codex", "session")), 1)

    def test_muted_alerts_stay_silent_and_do_not_burst_later(self):
        self.app._mute.active.return_value = True
        self.app._state["windows"] = {"codex:session": {"used_percent": 10}}
        self.fetch_all.return_value = [usage(pct=90)]
        self.app.refresh()
        self.app._mute.active.return_value = False
        self.app.refresh()
        self.notify.Notification.new.assert_not_called()

    def test_history_is_read_once_and_a_broken_one_is_not_fatal(self):
        self.app._history_loaded = False
        with mock.patch.object(self.app._trends, "load", side_effect=RuntimeError("bad")) as load:
            self.app.refresh()
            self.app.refresh()
        self.assertEqual(load.call_count, 1)
        self.assertEqual(self.app.tray.update.call_count, 2)

    def test_missing_sound_player_or_notification_server_is_not_fatal(self):
        self.popen.side_effect = FileNotFoundError("canberra-gtk-play")
        self.app._notify("t", "b", sound="message")
        self.notify.Notification.new.return_value.show.side_effect = RuntimeError("timeout")
        self.popen.reset_mock()
        self.app._notify("t", "b", sound="message")
        self.popen.assert_not_called()


    def test_signing_in_to_another_account_is_not_a_reset(self):
        def reading(identity, pct):
            return replace(usage(pct=pct), identity=identity)

        self.fetch_all.return_value = [reading("first", 95)]
        self.app.refresh()
        self.fetch_all.return_value = [reading("second", 2)]
        self.app.refresh()
        self.notify.Notification.new.assert_not_called()
        self.fetch_all.return_value = [reading("second", 92)]
        self.app.refresh()
        self.assertTrue(self.notify.Notification.new.called)
        self.assertNotIn("second", json.dumps(self.app._state))

    def test_same_account_still_announces_its_reset(self):
        for pct in (95, 2):
            self.fetch_all.return_value = [replace(usage(pct=pct), identity="same")]
            self.app.refresh()
        titles = [call.args[0] for call in self.notify.Notification.new.call_args_list]
        self.assertEqual(titles, ["QuotaLantern · Codex Session reset"])

    def test_accounts_alert_and_refresh_separately(self):
        work = Account("codex", "work-1a2b", "Work", path="/srv/work")
        self.app.config.accounts = [work]
        extra = replace(usage(pct=20), account_id=work.id, account_name=work.name)
        self.fetch_all.return_value = [usage(pct=10), extra]
        self.app.refresh()
        self.assertEqual(self.fetch_all.call_args.kwargs["accounts"], [work])
        self.fetch_provider.return_value = replace(extra, primary=UsageWindow(used_percent=95))
        self.app.refresh_provider(work.key)
        self.assertEqual(self.fetch_provider.call_args.kwargs["account"], work)
        self.assertEqual([u.primary.used_percent for u in self.shown()[0]], [10, 95])
        titles = [call.args[0] for call in self.notify.Notification.new.call_args_list]
        self.assertEqual(titles, ["QuotaLantern · Codex · Work Session at 95% (critical)"])

        self.app.config.accounts = []
        self.fetch_all.return_value = [usage(pct=10)]
        self.app.refresh()
        self.assertEqual(list(self.app._state["windows"]), ["codex:session"])
        self.fetch_provider.reset_mock()
        self.app.refresh_provider(work.key)
        self.fetch_provider.assert_not_called()

    def test_changed_accounts_refresh_after_the_one_in_progress(self):
        with mock.patch.object(self.app, "refresh_async") as refresh:
            self.app._timer, self.app._running = None, False
            self.app.apply_config(replace(self.app.config, accounts=[Account("glm", "b", "B")]))
        refresh.assert_called_once_with(queue=True)


class ExpiredSignInTests(unittest.TestCase):
    def test_network_errors_do_not_rearm_but_a_good_reading_does(self):
        due, state = new_expired_sign_ins([usage("zen", error=EXPIRED)], None)
        self.assertEqual((len(due), state), (1, ["zen"]))
        _, state = new_expired_sign_ins([usage("zen", error="network error")], state)
        self.assertEqual(state, ["zen"])
        _, state = new_expired_sign_ins([usage("zen")], state)
        self.assertEqual(state, [])
        due, _ = new_expired_sign_ins([usage("zen", error=EXPIRED)], state)
        self.assertEqual(len(due), 1)


if __name__ == "__main__":
    unittest.main()
