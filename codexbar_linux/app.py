"""Main application logic."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Notify", "0.7")
from gi.repository import GLib, Notify

from .accounts import Account, fingerprint
from .alerts import new_expired_sign_ins
from .codex_resets import ResetFeed, new_announcements
from .codexbar import fetch_all, fetch_provider
from .config import AppConfig, ensure_config_file, load_config
from .core.logging import install_thread_exception_hook, setup_logging
from .core.models import ProviderUsage
from .desktop import detect_desktop_theme
from .forecast import SLOTS, UsageTrends, clock_text, is_worth_a_notice, runs_out_text, same_window
from .icons import ensure_icons
from .mute import Mute
from . import orla_export
from .state import HISTORY_PATH, append_history, load_state, save_state, snapshot
from .theme_watch import ThemeWatch
from .tray import TrayApp
from .ui_common import usage_name

logger = logging.getLogger("codexbar-linux")
APP_ICON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "icon.svg")


class CodexBarLinuxApp:
    def __init__(self, verbose: bool = False):
        setup_logging(verbose=verbose)
        install_thread_exception_hook()

        ensure_config_file()
        self.config: AppConfig = load_config()
        self._state = load_state()
        theme = detect_desktop_theme()
        logger.info("Detected desktop theme: %s", theme)
        logger.info("Enabled providers: %s", ", ".join(self.config.enabled_providers) or "(none)")

        install_dir = os.path.expanduser("~/.local/share/codexbar-linux")
        icon_paths = ensure_icons(install_dir, theme=theme)

        self._trends = UsageTrends()
        self._history_loaded = False
        self._mute = Mute()
        self.tray = TrayApp(
            icon_paths=icon_paths,
            icon_theme=theme,
            on_refresh=self.refresh_async,
            on_refresh_provider=self.refresh_provider_async,
            on_quit=self.quit,
            open_urls=self.config.open_urls,
            get_config=lambda: self.config,
            on_config_saved=self.apply_config,
            trends=self._trends,
            mute=self._mute,
        )
        self._theme_watch = ThemeWatch(theme, self.tray.set_theme)
        self._usages: list[ProviderUsage] = []
        self._updated_at: Optional[datetime] = None
        self._timer: threading.Timer | None = None
        self._running = False
        self._refresh_lock = threading.Lock()
        self._reset_feed = ResetFeed()

        Notify.init("codexbar-linux")

    def apply_config(self, cfg: AppConfig) -> None:
        """Hot-apply settings without restarting the tray."""
        prev_enabled = set(self.config.enabled_providers)
        prev_region = self.config.glm_region
        prev_resets = self.config.codex_resets_enabled
        prev_accounts = self.config.accounts
        self.config = cfg
        self.tray.open_urls = cfg.open_urls
        logger.info(
            "Config applied. Enabled: %s | hide_offline=%s label=%s",
            ", ".join(cfg.enabled_providers),
            cfg.hide_offline,
            cfg.label_mode,
        )
        if self._timer:
            self._timer.cancel()
        if self._running:
            self._schedule_refresh()
        if prev_resets and not cfg.codex_resets_enabled:
            self._reset_feed.clear()
            self.tray.set_codex_resets(None)
        # If providers, the GLM endpoint or announcements changed, refresh so the menu reflects it
        if (
            set(cfg.enabled_providers) != prev_enabled
            or cfg.glm_region != prev_region
            or cfg.codex_resets_enabled != prev_resets
            or cfg.accounts != prev_accounts
        ):
            self.refresh_async(queue=True)

    def _schedule_refresh(self) -> None:
        if not self._running:
            return
        self._timer = threading.Timer(self.config.refresh_interval_seconds, self._bg_refresh)
        self._timer.daemon = True
        self._timer.start()

    def _bg_refresh(self) -> None:
        try:
            self.refresh()
            self._theme_watch.check()
        except Exception:
            logger.exception("Background refresh failed")
        finally:
            self._schedule_refresh()

    def refresh_async(self, queue: bool = False) -> None:
        """Refresh requested by the user: reaches providers even while they are paused."""
        threading.Thread(target=self.refresh, kwargs={"force": True, "queue": queue}, daemon=True).start()

    def refresh_provider_async(self, provider: str) -> None:
        threading.Thread(target=self.refresh_provider, args=(provider,), daemon=True).start()

    def refresh(self, force: bool = False, queue: bool = False) -> None:
        """Refresh every account. *queue* waits for one in progress, which may use old settings."""
        if not self._refresh_lock.acquire(blocking=queue):
            logger.info("Refresh already in progress; skipping")
            return

        logger.info("Refreshing usage data...")
        try:
            self._refresh_locked(force)
        finally:
            self._refresh_lock.release()

    def _check_codex_resets(self) -> None:
        """Opt-in global announcements; throttled inside ResetFeed."""
        if not self.config.codex_resets_enabled or not self._reset_feed.refresh():
            return
        snapshot = self._reset_feed.snapshot()
        notes, seen = new_announcements(
            self._state.get("codex_resets", {}), snapshot.status, hints=self.config.codex_resets_hint_alerts
        )
        self._state["codex_resets"] = seen
        for title, body in notes:
            self._notify(title, body, sound="message")
        GLib.idle_add(self.tray.set_codex_resets, snapshot)

    def _load_history(self) -> None:
        """Earlier readings feed the forecast. Read once, off the GTK thread."""
        if self._history_loaded:
            return
        self._history_loaded = True
        try:
            self._trends.load(HISTORY_PATH)
        except Exception:
            logger.exception("Could not read the usage history; the forecast starts from now")

    def _refresh_locked(self, force: bool = False) -> None:
        self._load_history()
        try:
            self._check_codex_resets()
        except Exception:
            logger.exception("Codex reset announcements failed")
        try:
            usages = fetch_all(
                enabled=self.config.enabled_providers, force=force, accounts=self.config.accounts
            )
        except Exception:
            logger.exception("Failed to fetch usage; keeping the previous readings")
            self._show()
            return
        self._accept(usages)

    def _account(self, key: str) -> Optional[Account]:
        return next((account for account in self.config.accounts if account.key == key), None)

    def refresh_provider(self, key: str) -> None:
        """Refresh one account, named by its key (the provider id for the main one)."""
        provider, _, extra = key.partition("@")
        account = self._account(key)
        if provider not in self.config.enabled_providers or (extra and account is None):
            logger.info("Account %s is not in use; skip refresh", key)
            return
        if not self._refresh_lock.acquire(blocking=False):
            logger.info("Refresh already in progress; skipping %s refresh", key)
            return

        logger.info("Refreshing %s...", key)
        try:
            self._accept(self._with_usage(fetch_provider(provider, force=True, account=account)))
        finally:
            self._refresh_lock.release()

    def _accept(self, usages: list[ProviderUsage]) -> None:
        """Show new readings first; storage or notification problems never hide them."""
        self._load_history()
        self._trends.add(usages)
        self._usages = usages
        self._updated_at = datetime.now(timezone.utc)
        self._show()
        try:
            append_history(snapshot(usages, None))
        except OSError as exc:
            logger.warning("History not saved: %s", exc)
        self._publish_orla(usages)
        try:
            self._check_notifications(usages)
        except Exception:
            logger.exception("Notification check failed")
        try:
            save_state(self._state)
        except OSError as exc:
            logger.warning("State not saved: %s", exc)

    def _show(self) -> None:
        GLib.idle_add(self._update_ui, self._usages, self._next_reset(self._usages), self._updated_at)

    def _publish_orla(self, usages: list[ProviderUsage]) -> None:
        """Opt-in Orla export after a genuine refresh; failures never stop the tray."""
        try:
            orla_export.publish(usages, interval_seconds=self.config.refresh_interval_seconds)
        except orla_export.ExportError as exc:
            logger.warning("Orla export not published: %s", exc.code)
        except Exception:
            logger.exception("Orla export failed unexpectedly")

    def _with_usage(self, usage: ProviderUsage) -> list[ProviderUsage]:
        """Current readings with one account replaced; the shown list is never mutated."""
        if any(current.key == usage.key for current in self._usages):
            return [usage if current.key == usage.key else current for current in self._usages]
        return [*self._usages, usage]

    def _update_ui(
        self,
        usages: list[ProviderUsage],
        next_reset: str,
        updated_at: Optional[datetime] = None,
    ) -> bool:
        self.tray.update(usages, next_reset, updated_at)
        return False

    def _check_notifications(self, usages: list[ProviderUsage]) -> None:
        stored = self._state.setdefault("windows", {})
        self._forget_removed_accounts()
        for key in self._switched_accounts(usages):
            # Another person's numbers are neither a reset nor a new threshold.
            for slot in ("session", "weekly", "tertiary"):
                stored.pop(f"{key}:{slot}", None)
                self._state.setdefault("forecasts", {}).pop(f"{key}:{slot}", None)
        windows = self._window_percentages(usages)
        for key, label, pct, reset in windows:
            prev = stored.get(key, {}).get("used_percent")
            if isinstance(prev, int):
                self._maybe_notify_transition(label, prev, pct, reset)
            stored[key] = {"used_percent": pct, "reset_description": reset}

        self._check_forecasts(usages)

        alerted = self._state.get("expired_sign_ins")
        due, self._state["expired_sign_ins"] = new_expired_sign_ins(usages, alerted)
        for usage in due:
            self._notify(
                f"{usage_name(usage)} sign-in expired",
                usage.error,
                sound="dialog-warning",
            )

    def _check_forecasts(self, usages: list[ProviderUsage]) -> None:
        """Warn once per window that it will run out before its reset."""
        if not self.config.forecast_alerts:
            return
        warned = self._state.setdefault("forecasts", {})
        now = datetime.now(timezone.utc)
        for usage in usages:
            if usage.error:
                continue
            for (slot, field), name in zip(SLOTS, ("Session", "Weekly", "Extra")):
                window = getattr(usage, field)
                forecast = self._trends.forecast(usage.key, slot, now) if window else None
                if not is_worth_a_notice(forecast, window.used_percent if window else 0):
                    continue
                key = f"{usage.key}:{slot}"
                if same_window(warned.get(key), forecast):
                    continue
                warned[key] = forecast.resets_at.isoformat()
                self._notify(
                    f"{usage_name(usage)} {name} may run out early",
                    f"{window.used_percent}% used. At this pace it {runs_out_text(forecast, now)}, "
                    f"before the reset at {clock_text(forecast.resets_at, now)}.",
                    sound="message",
                )

    def _switched_accounts(self, usages: list[ProviderUsage]) -> list[str]:
        """Keys whose signed-in account changed since the last good reading."""
        known = self._state.setdefault("identities", {})
        switched = []
        for usage in usages:
            current = None if usage.error else fingerprint(usage.identity)
            if current is None:
                continue
            if known.get(usage.key, current) != current:
                logger.info("%s is now signed in to another account", usage.key)
                switched.append(usage.key)
            known[usage.key] = current
        return switched

    def _forget_removed_accounts(self) -> None:
        """Drop remembered values of extra accounts that are no longer configured."""
        configured = {account.key for account in self.config.accounts}
        for name in ("windows", "identities", "forecasts"):
            values = self._state.setdefault(name, {})
            for key in [key for key in values if "@" in key and key.split(":")[0] not in configured]:
                del values[key]

    def _maybe_notify_transition(self, label: str, previous: int, current: int, reset: str) -> None:
        thresholds = [
            (self.config.threshold_info, "Info"),
            (self.config.threshold_warning, "Warning"),
            (self.config.threshold_critical, "Critical"),
        ]
        crossed = [item for item in thresholds if previous < item[0] <= current]
        if crossed:
            # One jump over several levels is one notice, about the highest.
            threshold, name = crossed[-1]
            self._notify(
                title=f"{label} at {current}% ({name.lower()})",
                body=f"Crossed your {threshold}% {name.lower()} level · {reset or 'reset time unavailable'}",
                sound="message",
            )

        was_reset = previous - current >= self.config.reset_drop_percent and current <= 10
        if not was_reset and previous >= self.config.threshold_critical and current < self.config.recovery_below_percent:
            self._notify(
                f"{label} available again",
                f"Usage dropped to {current}%.",
                sound="message",
            )

        if was_reset:
            self._notify(
                f"{label} reset",
                f"Usage reset from {previous}% to {current}%.",
                sound="complete",
            )

    def _window_percentages(
        self,
        usages: list[ProviderUsage],
    ) -> list[tuple[str, str, int, str]]:
        windows: list[tuple[str, str, int, str]] = []
        for usage in usages:
            # Keys are stored in state.json; only the shown name may change.
            for slot, name, window in (
                ("session", "Session", usage.primary),
                ("weekly", "Weekly", usage.secondary),
                ("tertiary", "Extra", usage.tertiary),
            ):
                if not window:
                    continue
                key = f"{usage.key}:{slot}"
                label = f"{usage_name(usage)} {name}"
                windows.append((key, label, window.used_percent, window.reset_description))
        return windows

    def _next_reset(self, usages: list[ProviderUsage]) -> str:
        candidates: list[tuple[datetime, str]] = []
        for usage in usages:
            if any(
                window and window.used_percent >= 100
                for window in (usage.primary, usage.secondary, usage.tertiary)
            ):
                continue
            for name, window in (
                ("Session", usage.primary),
                ("Weekly", usage.secondary),
                ("Extra", usage.tertiary),
            ):
                if window and window.resets_at and window.used_percent < 100:
                    label = f"{usage_name(usage)} {name}"
                    desc = window.reset_description or window.resets_at.astimezone().strftime("%H:%M")
                    candidates.append((window.resets_at, f"{label} | {desc}"))
        if candidates:
            candidates.sort(key=lambda item: item[0])
            return candidates[0][1]
        return ""

    def _notify(self, title: str, body: str, sound: Optional[str] = None) -> None:
        if self._mute.active():
            logger.info("Alerts are muted; not shown: %s", title)
            return
        try:
            Notify.Notification.new(f"QuotaLantern · {title}", body, APP_ICON).show()
        except Exception as exc:
            logger.warning("Notification not shown: %s", exc)
            return
        if not sound:
            return
        try:
            subprocess.Popen(
                ["canberra-gtk-play", "-i", sound, "-V", "-10.0"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            logger.debug("Notification sound not played: %s", exc)

    def run(self) -> None:
        self._running = True
        logger.info("Starting codexbar-linux tray app...")
        threading.Thread(target=self.refresh, daemon=True).start()
        self._schedule_refresh()
        self._theme_watch.start()
        self.tray.run()

    def quit(self) -> None:
        self._running = False
        if self._timer:
            self._timer.cancel()
        self._theme_watch.stop()
        Notify.uninit()
        self.tray.quit()
        sys.exit(0)
