"""Local configuration for codexbar-linux."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from .accounts import Account, account_to_dict, parse_accounts

logger = logging.getLogger("codexbar-linux")

CONFIG_DIR = Path.home() / ".config/codexbar-linux"
CONFIG_PATH = CONFIG_DIR / "config.json"

# Subscription/plan providers ON by default; API cost providers OFF.
DEFAULT_ENABLED_PROVIDERS: list[str] = [
    "codex",
    "claude",
    "gemini",
    "grok",
    "kiro",
    "opencode-go",
    "zen",
    "cursor",
    "glm",
]

METER_STYLES = ("gauge", "bars")
REFRESH_RANGE = (30, 86400)  # seconds, as offered in Settings
FRESH_SECONDS = 600  # a reading older than this is not current, unless refreshes are rarer

DEFAULT_OPEN_URLS: dict[str, str] = {
    "codex": "https://chatgpt.com/codex/settings/usage",
    "claude": "https://claude.ai/settings/usage",
    "claude-api": "https://console.anthropic.com/settings/usage",
    "gemini": "https://aistudio.google.com/",
    "gemini-api": "https://aistudio.google.com/app/apikey",
    "grok": "https://grok.com/?_s=usage",
    "kiro": "https://app.kiro.dev/settings/account",
    "openai-api": "https://platform.openai.com/settings/organization/billing/overview",
    "opencode-go": "https://opencode.ai/console/",
    "zen": "https://opencode.ai/",
    "cursor": "https://cursor.com/dashboard",
    "glm": "https://z.ai/",
}


@dataclass
class AppConfig:
    refresh_interval_seconds: int = 300
    threshold_info: int = 70
    threshold_warning: int = 85
    threshold_critical: int = 95
    reset_drop_percent: int = 50
    recovery_below_percent: int = 50
    enabled_providers: list[str] = field(default_factory=lambda: list(DEFAULT_ENABLED_PROVIDERS))
    glm_region: str = "global"  # global | bigmodel-cn
    # UI preferences
    hide_offline: bool = False
    label_mode: str = "bottleneck"  # bottleneck | recommend
    meter_style: str = "gauge"  # gauge | bars — tray menu row meters
    open_dashboard_on_start: bool = False
    # Third-party global reset announcements (codex-resets.com); opt-in.
    codex_resets_enabled: bool = False
    codex_resets_hint_alerts: bool = True  # AI-forecast hints also notify
    # Warn when a window is about to run out before its reset at the current pace.
    forecast_alerts: bool = True
    open_urls: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_OPEN_URLS))
    # Extra accounts only; the main account of each provider needs no entry.
    accounts: list[Account] = field(default_factory=list)

    @property
    def fresh_seconds(self) -> int:
        """How long a reading stays current: it must outlive one refresh cycle."""
        return max(FRESH_SECONDS, self.refresh_interval_seconds + 120)

    def is_enabled(self, provider_id: str) -> bool:
        return provider_id in self.enabled_providers


def _bounded_int(value: Any, default: int, lower: int, upper: int) -> int:
    """Integer kept inside the range Settings offers; anything else is the default."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value[:9])
    if type(value) is not int or value <= 0:
        return default
    return max(lower, min(upper, value))


def _keep_invalid_config() -> None:
    """Copy an unusable settings file aside so saving Settings cannot erase it."""
    try:
        backup = CONFIG_PATH.with_name("config.invalid.json")
        backup.unlink(missing_ok=True)
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(CONFIG_PATH.read_bytes())
        logger.warning("Using default settings; the invalid file was copied to %s", backup)
    except OSError as exc:
        logger.warning("Using default settings; could not copy the invalid file: %s", exc)


def _ensure_private_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CONFIG_DIR.chmod(0o700)


def load_config() -> AppConfig:
    if not CONFIG_PATH.exists():
        cfg = AppConfig()
        try:
            ensure_config_file(cfg)
        except OSError:
            logger.debug("Could not create default config at %s", CONFIG_PATH)
        return cfg

    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("settings must be a JSON object")
    except OSError as exc:
        logger.warning("Failed to read config %s: %s", CONFIG_PATH, exc)
        return AppConfig()
    except ValueError as exc:
        logger.warning("Invalid config %s: %s", CONFIG_PATH, exc)
        _keep_invalid_config()
        return AppConfig()

    cfg = AppConfig()
    cfg.refresh_interval_seconds = _bounded_int(
        data.get("refresh_interval_seconds"), cfg.refresh_interval_seconds, *REFRESH_RANGE
    )
    for name in ("threshold_info", "threshold_warning", "threshold_critical",
                 "reset_drop_percent", "recovery_below_percent"):
        setattr(cfg, name, _bounded_int(data.get(name), getattr(cfg, name), 1, 100))
    if not cfg.threshold_info <= cfg.threshold_warning < cfg.threshold_critical:
        logger.warning("Alert levels are out of order in %s; using the default levels", CONFIG_PATH)
        default = AppConfig()
        cfg.threshold_info = default.threshold_info
        cfg.threshold_warning = default.threshold_warning
        cfg.threshold_critical = default.threshold_critical

    enabled = data.get("enabled_providers")
    if isinstance(enabled, list) and all(isinstance(x, str) for x in enabled):
        cfg.enabled_providers = list(dict.fromkeys(enabled))

    region = data.get("glm_region")
    if region in ("global", "bigmodel-cn"):
        cfg.glm_region = region

    if isinstance(data.get("hide_offline"), bool):
        cfg.hide_offline = data["hide_offline"]
    label_mode = data.get("label_mode")
    if label_mode in ("bottleneck", "recommend"):
        cfg.label_mode = label_mode
    meter_style = data.get("meter_style")
    if meter_style in METER_STYLES:
        cfg.meter_style = meter_style
    if isinstance(data.get("open_dashboard_on_start"), bool):
        cfg.open_dashboard_on_start = data["open_dashboard_on_start"]
    if isinstance(data.get("codex_resets_enabled"), bool):
        cfg.codex_resets_enabled = data["codex_resets_enabled"]
    if isinstance(data.get("codex_resets_hint_alerts"), bool):
        cfg.codex_resets_hint_alerts = data["codex_resets_hint_alerts"]
    if isinstance(data.get("forecast_alerts"), bool):
        cfg.forecast_alerts = data["forecast_alerts"]

    if isinstance(data.get("open_urls"), dict):
        for key, value in data["open_urls"].items():
            if isinstance(key, str) and isinstance(value, str) and value.strip():
                cfg.open_urls[key] = value.strip()

    cfg.accounts = parse_accounts(data.get("accounts"))
    return cfg


def save_config(cfg: AppConfig) -> None:
    _ensure_private_config_dir()
    payload = {
        "refresh_interval_seconds": cfg.refresh_interval_seconds,
        "threshold_info": cfg.threshold_info,
        "threshold_warning": cfg.threshold_warning,
        "threshold_critical": cfg.threshold_critical,
        "reset_drop_percent": cfg.reset_drop_percent,
        "recovery_below_percent": cfg.recovery_below_percent,
        "enabled_providers": list(cfg.enabled_providers),
        "glm_region": cfg.glm_region,
        "hide_offline": cfg.hide_offline,
        "label_mode": cfg.label_mode,
        "meter_style": cfg.meter_style,
        "open_dashboard_on_start": cfg.open_dashboard_on_start,
        "codex_resets_enabled": cfg.codex_resets_enabled,
        "codex_resets_hint_alerts": cfg.codex_resets_hint_alerts,
        "forecast_alerts": cfg.forecast_alerts,
        "open_urls": dict(cfg.open_urls),
        "accounts": [account_to_dict(account) for account in cfg.accounts],
    }
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(text)
    tmp.chmod(0o600)
    tmp.replace(CONFIG_PATH)
    CONFIG_PATH.chmod(0o600)


def ensure_config_file(cfg: Optional[AppConfig] = None) -> Path:
    if CONFIG_PATH.exists():
        return CONFIG_PATH
    save_config(cfg or AppConfig())
    return CONFIG_PATH


def config_to_dict(cfg: AppConfig) -> dict[str, Any]:
    return asdict(cfg)
