"""GTK tray icon using the cross-desktop AppIndicator protocol.

Plasma consumes it through StatusNotifier over D-Bus; GNOME consumes it through
its AppIndicator host. Rich UI lives in the Dashboard window.
"""

from __future__ import annotations

import logging
import os
import subprocess
import webbrowser
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib, Gtk

from .gtk_runtime import load_appindicator

_, AppIndicator3 = load_appindicator()

from . import __version__
from .config import AppConfig
from .core.models import ProviderUsage, UsageWindow
from .dashboard import DashboardWindow
from .forecast import SLOTS, UsageTrends, clock_text, runs_out_text
from .mute import INDEFINITELY, Mute, next_morning
from .providers import PROVIDER_BY_ID
from . import gtk_style
from . import ui_common as ui
from .presentation import (
    APP_NAME,
    detail_rows,
    format_next_reset,
    menu_rows,
    reading_badge,
    reset_view,
    tray_reading,
    window_row,
)
from .codex_resets import SITE_URL
from .icons import bar_svg, ensure_gauge_icon, gauge_svg

logger = logging.getLogger("codexbar-linux")

# Menu rows carry a small meter, ring or bar per Settings (exported to the
# tray host as PNG icon-data); hosts scale it to their menu icon size, so
# render at 2x for HiDPI.
MENU_ICON_PIXELS = 32
_GAUGE_STATE = {"ok": "ok", "warn": "warning", "crit": "critical"}


class TrayApp:
    def __init__(
        self,
        icon_paths: dict[str, str],
        on_refresh: Callable[..., None],
        on_refresh_provider: Callable[[str], None],
        on_quit: Callable[[], None],
        open_urls: dict[str, str] | None = None,
        get_config: Optional[Callable[[], AppConfig]] = None,
        on_config_saved: Optional[Callable[[AppConfig], None]] = None,
        icon_theme: str = "dark",
        trends: Optional[UsageTrends] = None,
        mute: Optional[Mute] = None,
    ):
        self.icon_paths = icon_paths
        self.icon_theme = icon_theme
        self.trends = trends or UsageTrends()
        self.mute = mute
        self.on_refresh = on_refresh
        self.on_refresh_provider = on_refresh_provider
        self.on_quit = on_quit
        self.open_urls = open_urls or {}
        self.get_config = get_config
        self.on_config_saved = on_config_saved
        self.indicator: Optional[AppIndicator3.Indicator] = None
        self.menu: Optional[Gtk.Menu] = None
        self._countdown_tag: int = 0
        self._last_usages: list[ProviderUsage] = []
        self._last_next_reset: str = ""
        self._last_updated_at: Optional[datetime] = None
        self._refreshing = False
        self._dashboard: Optional[DashboardWindow] = None
        self._codex_resets = None
        self._overview_item: Optional[Gtk.MenuItem] = None

    def _cfg(self) -> AppConfig:
        if self.get_config:
            return self.get_config()
        return AppConfig()

    def _build_menu(self, usages: list[ProviderUsage], next_reset: str = "") -> Gtk.Menu:
        menu = Gtk.Menu()
        cfg = self._cfg()

        # Ring context first: what the icon shows, its source and age, coverage.
        # The full ring policy and segment list live in the title/tooltip.
        reading = tray_reading(
            usages, warn_at=cfg.threshold_warning, crit_at=cfg.threshold_critical,
            fresh_for=cfg.fresh_seconds,
        )
        rows = menu_rows(reading)
        header = self._build_header_label(usages, next_reset, cfg, confirmed=reading.percent is not None)
        if header:
            # Next reset before the coverage warning, which stays last.
            rows.insert(len(rows) - 1 if reading.unconfirmed else len(rows), header)
        for row in rows:
            self._plain_row(menu, row)
        menu.append(Gtk.SeparatorMenuItem())

        overview = Gtk.MenuItem(label="Open Overview…")
        overview.connect("activate", lambda *_: self.open_dashboard())
        menu.append(overview)
        self._overview_item = overview
        refresh = Gtk.MenuItem(label="Refreshing…" if self._refreshing else "Refresh Now")
        refresh.set_sensitive(not self._refreshing)
        refresh.connect("activate", lambda *_: self._trigger_refresh())
        menu.append(refresh)
        menu.append(Gtk.SeparatorMenuItem())

        buckets = ui.classify_usages(
            usages,
            hide_offline=cfg.hide_offline,
            warn_at=cfg.threshold_warning,
            crit_at=cfg.threshold_critical,
        )

        # Most urgent first; each row states its own condition in words, so
        # no section titles are needed.
        any_item = False
        for key in ("critical", "active", "errors", "offline"):
            for usage in buckets[key]:
                any_item = True
                menu.append(self._provider_item(usage, cfg))

        if not any_item:
            self._plain_row(menu, "No providers to show — enable some in Settings")

        view = reset_view(getattr(self, "_codex_resets", None))
        if view is not None:
            menu.append(Gtk.SeparatorMenuItem())
            menu.append(self._codex_resets_item(view))

        menu.append(Gtk.SeparatorMenuItem())
        if getattr(self, "mute", None) is not None:
            menu.append(self._mute_item())
        settings = Gtk.MenuItem(label="Settings…")
        settings.connect("activate", lambda *_: self._open_settings())
        menu.append(settings)
        logs = Gtk.MenuItem(label="Open Logs")
        logs.connect("activate", lambda *_: self._open_logs())
        menu.append(logs)
        about = Gtk.MenuItem(label=f"About {APP_NAME}")
        about.connect("activate", lambda *_: self._show_about())
        menu.append(about)

        menu.append(Gtk.SeparatorMenuItem())
        quit_it = Gtk.MenuItem(label=f"Quit {APP_NAME}")
        quit_it.connect("activate", lambda *_: self.on_quit())
        menu.append(quit_it)

        menu.show_all()
        return menu

    def _mute_item(self) -> Gtk.MenuItem:
        """Silence notifications for a while; the row itself says when they are off."""
        now = datetime.now(timezone.utc)
        muted = self.mute.text(now)
        item = Gtk.MenuItem(label=muted or "Mute Alerts")
        submenu = Gtk.Menu()
        morning = next_morning(now)
        choices = [
            ("For 1 Hour", lambda: datetime.now(timezone.utc) + timedelta(hours=1)),
            ("For 4 Hours", lambda: datetime.now(timezone.utc) + timedelta(hours=4)),
            (f"Until {clock_text(morning, now)}", lambda: morning),
            ("Until I Turn Them On", lambda: INDEFINITELY),
        ]
        if muted:
            choices.insert(0, ("Turn Alerts On", lambda: None))
        for label, until in choices:
            choice = Gtk.MenuItem(label=label)
            choice.connect("activate", lambda *_, u=until: self._set_mute(u()))
            submenu.append(choice)
        item.set_submenu(submenu)
        return item

    def _set_mute(self, until: Optional[datetime]) -> None:
        self.mute.until(until)
        self._set_menu(self._last_usages, self._last_next_reset)

    def _set_menu(self, usages: list[ProviderUsage], next_reset: str = "") -> None:
        """Install a fresh menu; middle-click on the tray item opens the Overview."""
        if self.indicator is None:
            return
        middle_click = hasattr(self.indicator, "set_secondary_activate_target")
        if middle_click:
            # Release the old menu's item first; the binding warns when its
            # target is no longer inside the menu being installed.
            self.indicator.set_secondary_activate_target(None)
        self.menu = self._build_menu(usages, next_reset)
        self.indicator.set_menu(self.menu)
        overview = getattr(self, "_overview_item", None)
        if middle_click and overview is not None:
            self.indicator.set_secondary_activate_target(overview)

    def _trigger_refresh(self) -> None:
        self._refreshing = True
        self._set_menu(self._last_usages, self._last_next_reset)
        self.on_refresh()

    def _build_header_label(
        self,
        usages: list[ProviderUsage],
        next_reset: str,
        cfg: AppConfig,
        confirmed: bool = False,
    ) -> str:
        parts: list[str] = []
        # The ring rows above already name the most-used window; only the
        # opt-in headroom heuristic adds something here.
        if cfg.label_mode == "recommend":
            best_name, best_window, best_pct = ui.recommendation(usages, max_age_seconds=cfg.fresh_seconds)
            if best_name:
                parts.append(f"Most headroom: {best_name} {best_window} ({best_pct}%)")

        if next_reset:
            parts.append(format_next_reset(next_reset))
        # A confirmed reading already shows "Updated: …" one row above.
        if self._last_updated_at and not confirmed:
            age = datetime.now(timezone.utc) - self._last_updated_at
            parts.append(f"Last check {ui.human_age(age)}")
        return "  ·  ".join(parts)

    def _meter_pixbuf(self, pct, state, style="gauge"):
        """Small ring or bar as a pixbuf, or None when the SVG loader is unavailable."""
        theme = getattr(self, "icon_theme", "dark")
        cache = self.__dict__.setdefault("_meter_pixbufs", {})
        key = (pct, state, theme, style)
        if key not in cache:
            if len(cache) > 256:
                cache.clear()
            try:
                svg = bar_svg(pct, state, theme) if style == "bars" else gauge_svg(pct, state, theme, style="plain")
                loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
                loader.set_size(MENU_ICON_PIXELS, MENU_ICON_PIXELS)
                loader.write(svg.encode("utf-8"))
                loader.close()
                cache[key] = loader.get_pixbuf()
            except Exception:
                logger.debug("Menu ring icons unavailable; using text markers", exc_info=True)
                cache[key] = None
        return cache[key]

    def _meter_item(self, label: str, ring, style: str, marker: str = "") -> tuple[Gtk.MenuItem, bool]:
        """(item, has_icon): a meter icon row, or plain text with a marker when icons are unavailable."""
        pixbuf = self._meter_pixbuf(*ring, style) if ring else None
        if ring is None and self._meter_pixbuf(None, "unknown", style) is not None:
            marker = ""  # icons work: rows without a meter (costs, offline) stay unmarked
        if pixbuf is not None:
            # Properties at construction: the setters are deprecated, the
            # widget itself is what DBusMenu exports as icon-data.
            item = Gtk.ImageMenuItem(
                label=label, image=Gtk.Image.new_from_pixbuf(pixbuf), always_show_image=True
            )
            return item, True
        return Gtk.MenuItem(label=f"{marker}  {label}" if marker else label), False

    @staticmethod
    def _neutral_ring(badge: str):
        return (None, "stale") if badge.startswith("◷") else (None, "unknown")

    def _provider_item(self, usage: ProviderUsage, cfg: AppConfig) -> Gtk.MenuItem:
        level = ui.status_level(
            usage, warn_at=cfg.threshold_warning, crit_at=cfg.threshold_critical
        )
        emoji = ui.status_emoji(level)
        name = ui.usage_name(usage)
        badge_kind, badge = reading_badge(usage, fresh_for=cfg.fresh_seconds)
        confirmed = ui.has_usage_data(usage) and badge_kind == "ok"
        if ui.has_usage_data(usage) and badge_kind in ("stale", "neutral"):
            emoji = "⚪"  # color only for confirmed readings

        ring = None
        if level == "soft":
            label = f"{name} — not connected"
        elif level == "error":
            label = f"{name} — error"
            ring = (None, "unknown")
        elif ui.has_usage_data(usage):
            pct = ui.worst_usage_pct(usage)
            label = f"{name} — {pct}%"
            if confirmed:
                ring = (pct, _GAUGE_STATE.get(level, "ok"))
                if level == "crit":
                    label += " · at the limit"
            else:
                ring = self._neutral_ring(badge)
                label += f" · {badge}"
        elif ui.monetary_label(usage):
            label = f"{name} — {ui.monetary_label(usage)}"  # costs never get a ring
        else:
            label = f"{name} — quota unknown"
            ring = (None, "unknown")

        item, _ = self._meter_item(label, ring, cfg.meter_style, emoji)
        submenu = Gtk.Menu()

        if usage.error:
            if level == "soft":
                status = Gtk.MenuItem(label=f"Status: {ui.short_error(usage.error, 100)}")
                status.set_sensitive(False)
                submenu.append(status)
                tip = Gtk.MenuItem(label="Tip: hide offline in Settings, or disable provider")
                tip.set_sensitive(False)
                submenu.append(tip)
            else:
                err_item = Gtk.MenuItem(label=f"⚠ {ui.short_error(usage.error)}")
                err_item.set_sensitive(False)
                submenu.append(err_item)
                spec = PROVIDER_BY_ID.get(usage.provider)
                if spec and spec.auth_hint:
                    fix = Gtk.MenuItem(label=f"Fix: {spec.auth_hint}")
                    fix.set_sensitive(False)
                    submenu.append(fix)

        if usage.account_email:
            self._plain_row(submenu, f"Account: {usage.account_email}")
        if usage.login_method:
            self._plain_row(submenu, f"Plan: {usage.login_method}")
        cost_text = ui.monetary_label(usage)
        if cost_text:
            self._plain_row(submenu, cost_text)
        if usage.credits_remaining is not None:
            self._plain_row(submenu, f"Credits: {usage.credits_remaining}")

        for (slot, field), window_name in zip(SLOTS, ("Session", "Weekly", "Extra")):
            window = getattr(usage, field)
            if window:
                if confirmed:
                    window_level = "crit" if window.used_percent >= cfg.threshold_critical else "warn" if window.used_percent >= cfg.threshold_warning else "ok"
                    ring = (window.used_percent, _GAUGE_STATE[window_level])
                else:
                    ring = self._neutral_ring(badge)
                submenu.append(self._window_item(window_name, window, ring, cfg.meter_style))
                trends = getattr(self, "trends", None)
                pace = runs_out_text(trends.forecast(usage.key, slot)) if trends and confirmed else ""
                if pace:
                    self._plain_row(submenu, f"At this pace, {window_name} {pace}")

        for detail in detail_rows(usage, fresh_for=cfg.fresh_seconds):
            self._plain_row(submenu, detail, sensitive=False)

        self._append_refresh_provider_item(submenu, usage)
        self._append_open_item(submenu, usage.provider)

        item.set_submenu(submenu)
        return item

    def _codex_resets_item(self, view) -> Gtk.MenuItem:
        """Global announcements from codex-resets.com, attributed and kept apart from quotas."""
        item = Gtk.MenuItem(label=view.headline)
        submenu = Gtk.Menu()
        for line in view.lines:
            self._plain_row(submenu, line)
        if view.announcement_url != SITE_URL:
            announcement = Gtk.MenuItem(label="Open Announcement ↗")
            announcement.connect("activate", lambda *_, u=view.announcement_url: webbrowser.open(u))
            submenu.append(announcement)
        site = Gtk.MenuItem(label="Open codex-resets.com ↗")
        site.connect("activate", lambda *_: webbrowser.open(SITE_URL))
        submenu.append(site)
        item.set_submenu(submenu)
        return item

    def set_codex_resets(self, snapshot) -> bool:
        """Receive Codex Resets data on the GTK thread; None hides it."""
        if snapshot is not None and not self._cfg().codex_resets_enabled:
            snapshot = None
        self._codex_resets = snapshot
        self._set_menu(self._last_usages, self._last_next_reset)
        if self._dashboard is not None:
            self._dashboard.set_codex_resets(snapshot)
        return False

    def _window_item(self, name: str, window: UsageWindow, ring=None, style: str = "gauge") -> Gtk.MenuItem:
        item, has_icon = self._meter_item(window_row(name, window), ring, style)
        if has_icon:
            # Hosts grey out icons of disabled rows; keep the ring in color and
            # let the row open the Overview for the full picture.
            item.connect("activate", lambda *_: self.open_dashboard())
        else:
            item.set_sensitive(False)
        return item

    def _plain_row(self, menu: Gtk.Menu, text: str, sensitive: bool = False) -> None:
        item = Gtk.MenuItem(label=text)
        item.set_sensitive(sensitive)
        menu.append(item)

    def _append_open_item(self, menu: Gtk.Menu, provider: str) -> None:
        url = self.open_urls.get(provider) or (
            PROVIDER_BY_ID[provider].open_url if provider in PROVIDER_BY_ID else None
        )
        if not url:
            return
        item = Gtk.MenuItem(label="Open Usage Page ↗")
        item.connect("activate", lambda *_: webbrowser.open(url))
        menu.append(item)

    def _append_refresh_provider_item(self, menu: Gtk.Menu, usage: ProviderUsage) -> None:
        label = ui.usage_name(usage)
        menu.append(Gtk.SeparatorMenuItem())
        item = Gtk.MenuItem(label=f"Refresh {label}")
        item.connect("activate", lambda *_: self.on_refresh_provider(usage.key))
        menu.append(item)

    def open_dashboard(self) -> None:
        if self._dashboard is None:
            self._dashboard = DashboardWindow(
                on_refresh=self.on_refresh,
                on_refresh_provider=self.on_refresh_provider,
                get_config=self._cfg,
                open_urls=self.open_urls,
                on_open_settings=self._open_settings,
                theme=self.icon_theme,
                trends=self.trends,
            )
        self._dashboard.open_urls = self.open_urls
        self._dashboard.set_codex_resets(getattr(self, "_codex_resets", None))
        self._dashboard.update(
            self._last_usages,
            self._last_next_reset,
            self._last_updated_at,
        )
        self._dashboard.present()

    def _open_settings(self) -> None:
        if not self.get_config or not self.on_config_saved:
            path = os.path.expanduser("~/.config/codexbar-linux/config.json")
            if os.path.exists(path):
                webbrowser.open(f"file://{path}")
            else:
                logger.warning("Settings unavailable")
            return
        from .settings_dialog import SettingsDialog

        parent = None
        if self._dashboard is not None and self._dashboard._window is not None:
            if self._dashboard._window.get_visible():
                parent = self._dashboard._window
        SettingsDialog(
            parent=parent,
            config=self.get_config(),
            on_saved=self._on_settings_saved,
            # A new key or sign-in must be read even if a refresh is under way.
            on_refresh=lambda: self.on_refresh(queue=True),
            theme=self.icon_theme,
        ).present()

    def _on_settings_saved(self, cfg: AppConfig) -> None:
        if self.on_config_saved:
            self.on_config_saved(cfg)
        # Rebuild menu, ring and label immediately with the new preferences
        # (hide offline, label mode, warning/critical levels).
        if self.indicator is not None:
            self._set_menu(self._last_usages, self._last_next_reset)
            self._apply_status_icon()
        if self._dashboard is not None:
            self._dashboard.update(
                self._last_usages, self._last_next_reset, self._last_updated_at
            )

    def _open_logs(self) -> None:
        log_dir = os.path.expanduser("~/.local/share/codexbar-linux/log")
        if os.path.exists(log_dir):
            subprocess.Popen(
                ["xdg-open", log_dir],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            logger.warning("Log directory not found: %s", log_dir)

    def _show_about(self) -> None:
        dialog = Gtk.AboutDialog()
        dialog.set_program_name(APP_NAME)
        dialog.set_version(__version__)
        dialog.set_comments(
            "AI usage, quotas, resets and costs in your Linux tray.\n"
            "Every reading shows its source and age; unknown is never zero."
        )
        dialog.set_license_type(Gtk.License.MIT_X11)
        dialog.set_website("https://caiolombello.github.io/quotalantern/")
        dialog.set_website_label("Website")
        dialog.set_copyright("Independent project · third-party notices in NOTICE")
        icon = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "icon.svg")
        try:
            dialog.set_logo(GdkPixbuf.Pixbuf.new_from_file_at_size(icon, 96, 96))
        except (GLib.Error, TypeError):
            logger.debug("About logo unavailable", exc_info=True)
        dialog.run()
        dialog.destroy()

    def _tray_label(self, usages: list[ProviderUsage], cfg: AppConfig, fallback: str) -> str:
        """Panel label (shown by GNOME, ignored by Plasma): the ring's own label
        unless the opt-in headroom heuristic has a qualified answer."""
        if cfg.label_mode == "recommend":
            best_name, _, best_pct = ui.recommendation(usages, max_age_seconds=cfg.fresh_seconds)
            if best_name:
                return f"{best_name} {best_pct}%"
        return fallback

    def set_theme(self, theme: str) -> None:
        """Redraw everything on screen for a desktop that switched to light or dark."""
        self.icon_theme = theme
        gtk_style.install_css(theme)
        if self.indicator is not None:
            self._set_menu(self._last_usages, self._last_next_reset)
            self._apply_status_icon()
        if self._dashboard is not None:
            self._dashboard.set_theme(theme)

    def _start_countdown(self) -> None:
        if self._countdown_tag:
            GLib.source_remove(self._countdown_tag)
        self._countdown_tag = GLib.timeout_add(60_000, self._on_countdown_tick)

    def _on_countdown_tick(self) -> bool:
        if self.indicator is None:
            return False
        self._set_menu(self._last_usages, self._last_next_reset)
        self._apply_status_icon()
        if self._dashboard is not None:
            self._dashboard.update(
                self._last_usages, self._last_next_reset, self._last_updated_at
            )
        return True

    def _stop_countdown(self) -> None:
        if self._countdown_tag:
            GLib.source_remove(self._countdown_tag)
            self._countdown_tag = 0

    def _apply_status_icon(self) -> None:
        cfg = self._cfg()
        reading = tray_reading(
            self._last_usages, warn_at=cfg.threshold_warning, crit_at=cfg.threshold_critical,
            fresh_for=cfg.fresh_seconds,
        )
        directory = os.path.dirname(self.icon_paths["neutral"])
        # Several providers: one segment each, so one exhausted service does
        # not paint the whole ring as if everything were at the limit.
        segments = [(s.percent, s.state) for s in reading.segments] if reading.segmented else None
        icon_path = ensure_gauge_icon(
            directory, reading.percent, reading.state, self.icon_theme, segments=segments
        )
        if self.indicator is not None and icon_path and os.path.exists(icon_path):
            description = APP_NAME + " — " + reading.description
            self.indicator.set_icon_full(icon_path, description)
            # New bindings expose a dedicated tooltip. Older ones export the
            # full context through Title/IconAccessibleDesc and the tray menu.
            self.indicator.set_title(description)
            if self.indicator.find_property("tooltip-body") is not None:
                self.indicator.set_property("tooltip-title", APP_NAME + " — " + reading.label)
                self.indicator.set_property("tooltip-body", reading.description)
            label = self._tray_label(self._last_usages, cfg, reading.label)
            self.indicator.set_label(label, label)

    def update(
        self,
        usages: list[ProviderUsage],
        next_reset: str = "",
        updated_at: Optional[datetime] = None,
    ) -> None:
        if self.indicator is None:
            return
        self._refreshing = False
        self._last_usages = usages
        self._last_next_reset = next_reset
        self._last_updated_at = updated_at or datetime.now(timezone.utc)

        self._set_menu(usages, next_reset)
        self._apply_status_icon()
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)

        if self._dashboard is not None:
            self._dashboard.update(usages, next_reset, self._last_updated_at)

    def run(self) -> None:
        import signal

        signal.signal(signal.SIGINT, signal.SIG_DFL)

        icon_path = self.icon_paths.get("neutral", "")
        if not icon_path or not os.path.exists(icon_path):
            icon_path = "applications-system"

        self.indicator = AppIndicator3.Indicator.new(
            "codexbar-linux",
            icon_path,
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_title(APP_NAME)
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_icon_full(icon_path, APP_NAME)

        self._set_menu([], "")
        self._start_countdown()

        cfg = self._cfg()
        if cfg.open_dashboard_on_start:

            def _open_once() -> bool:
                self.open_dashboard()
                return False

            GLib.idle_add(_open_once)

        Gtk.main()

    def quit(self) -> None:
        self._stop_countdown()
        Gtk.main_quit()
