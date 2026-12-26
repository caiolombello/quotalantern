"""Follow the desktop when it switches between light and dark.

The desktop portal announces the switch. Desktops without a portal are covered
by ``check``, which the app also calls after each scheduled refresh.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable

from gi.repository import Gio, GLib

from .desktop import current_theme, theme_is_forced

logger = logging.getLogger("codexbar-linux")

# Plasma writes its colour files around the time of the signal, one by one.
SETTLE_MS = 1000


class ThemeWatch:
    def __init__(self, theme: str, on_change: Callable[[str], None]):
        self.theme = theme
        self._on_change = on_change
        self._bus = None
        self._subscription = 0
        self._pending = 0
        self._check_lock = threading.Lock()

    def start(self) -> None:
        """Call on the GTK thread. CODEXBAR_THEME fixes the theme, so nothing is watched."""
        if theme_is_forced():
            return
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._subscription = self._bus.signal_subscribe(
                "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Settings", "SettingChanged",
                "/org/freedesktop/portal/desktop", None, Gio.DBusSignalFlags.NONE, self._on_setting,
            )
        except GLib.Error:
            logger.info("Desktop theme changes are only noticed at each refresh", exc_info=True)

    def stop(self) -> None:
        if self._subscription:
            self._bus.signal_unsubscribe(self._subscription)
            self._subscription = 0
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = 0

    def _on_setting(self, _bus, _sender, _path, _interface, _signal, parameters) -> None:
        namespace, key, _value = parameters.unpack()
        if key not in ("color-scheme", "gtk-theme", "ColorScheme") and not namespace.startswith(
            "org.kde.kdeglobals.Colors"
        ):
            return
        # A switch arrives as a burst of signals; look once, after the last one.
        if self._pending:
            GLib.source_remove(self._pending)
        self._pending = GLib.timeout_add(SETTLE_MS, self._settled)

    def _settled(self) -> bool:
        self._pending = 0
        # Reading the theme runs desktop commands; never on the GTK thread.
        threading.Thread(target=self.check, daemon=True).start()
        return False

    def check(self) -> None:
        """Read the theme now, off the GTK thread, and report it there if it changed."""
        if theme_is_forced():
            return
        with self._check_lock:
            theme = current_theme()
            if theme is None or theme == self.theme:
                return
            self.theme = theme
        logger.info("Desktop theme changed: %s", theme)
        GLib.idle_add(self._report, theme)

    def _report(self, theme: str) -> bool:
        self._on_change(theme)
        return False
