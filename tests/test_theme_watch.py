"""Following the desktop between light and dark, with the bus and the desktop tools faked."""
import unittest
from unittest import mock

from codexbar_linux import desktop

try:
    from codexbar_linux import theme_watch
except (ImportError, ValueError):
    theme_watch = None


class CurrentThemeTests(unittest.TestCase):
    @mock.patch.object(desktop, "_command_output", return_value=None)
    def test_silence_is_not_mistaken_for_light(self, _output):
        self.assertIsNone(desktop.current_theme({"XDG_CURRENT_DESKTOP": "GNOME"}))
        self.assertEqual(desktop.detect_desktop_theme({"XDG_CURRENT_DESKTOP": "GNOME"}), "light")

    @mock.patch.object(desktop, "_command_output", return_value="default")
    def test_default_scheme_is_light(self, _output):
        self.assertEqual(desktop.current_theme({"XDG_CURRENT_DESKTOP": "GNOME"}), "light")

    def test_only_a_valid_override_fixes_the_theme(self):
        self.assertTrue(desktop.theme_is_forced({"CODEXBAR_THEME": " Dark "}))
        self.assertFalse(desktop.theme_is_forced({"CODEXBAR_THEME": "auto"}))
        self.assertFalse(desktop.theme_is_forced({}))


@unittest.skipIf(theme_watch is None, "GTK bindings unavailable")
class ThemeWatchTests(unittest.TestCase):
    def setUp(self):
        for name in ("GLib", "Gio", "threading.Thread"):
            patch = mock.patch.object(theme_watch, name) if "." not in name else \
                mock.patch.object(theme_watch.threading, "Thread")
            setattr(self, name.split(".")[-1], patch.start())
            self.addCleanup(patch.stop)
        self.GLib.Error = RuntimeError
        self.GLib.timeout_add.side_effect = [11, 12, 13]
        self.GLib.idle_add.side_effect = lambda call, *args: call(*args)
        forced = mock.patch.object(theme_watch, "theme_is_forced", return_value=False)
        self.forced = forced.start()
        self.addCleanup(forced.stop)
        self.changed = mock.Mock()
        self.watch = theme_watch.ThemeWatch("dark", self.changed)

    def signal(self, namespace, key):
        parameters = mock.Mock()
        parameters.unpack.return_value = (namespace, key, 1)
        self.watch._on_setting(None, None, None, None, None, parameters)

    def test_a_burst_of_signals_is_one_look_away_from_the_gtk_thread(self):
        self.signal("org.kde.kdeglobals.General", "ColorScheme")
        self.signal("org.kde.kdeglobals.Colors:View", "BackgroundNormal")
        self.signal("org.freedesktop.appearance", "color-scheme")
        self.assertEqual([c.args[0] for c in self.GLib.source_remove.call_args_list], [11, 12])
        self.assertFalse(self.watch._settled())
        self.Thread.assert_called_once_with(target=self.watch.check, daemon=True)

    def test_other_settings_are_ignored(self):
        self.signal("org.freedesktop.appearance", "accent-color")
        self.signal("org.gnome.desktop.interface", "font-name")
        self.GLib.timeout_add.assert_not_called()

    def test_only_a_real_change_is_reported(self):
        for theme in ("dark", None, "light", "light"):
            with mock.patch.object(theme_watch, "current_theme", return_value=theme):
                self.watch.check()
        self.changed.assert_called_once_with("light")

    def test_a_fixed_theme_is_never_watched(self):
        self.forced.return_value = True
        self.watch.start()
        with mock.patch.object(theme_watch, "current_theme", return_value="light"):
            self.watch.check()
        self.Gio.bus_get_sync.assert_not_called()
        self.changed.assert_not_called()

    def test_no_session_bus_is_not_fatal_and_stop_undoes_start(self):
        self.Gio.bus_get_sync.side_effect = RuntimeError("no bus")
        self.watch.start()
        self.watch.stop()
        self.Gio.bus_get_sync.side_effect = None
        bus = self.Gio.bus_get_sync.return_value
        bus.signal_subscribe.return_value = 5
        self.watch.start()
        self.signal("org.freedesktop.appearance", "color-scheme")
        self.watch.stop()
        bus.signal_unsubscribe.assert_called_once_with(5)
        self.GLib.source_remove.assert_called_once_with(11)


if __name__ == "__main__":
    unittest.main()
