"""Settings and history limits, always inside a temporary directory."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from codexbar_linux import __main__, __version__, config, presentation, state
from codexbar_linux.core.models import ProviderUsage, UsageWindow


class TemporaryStorage(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for target, name, value in (
            (config, "CONFIG_DIR", self.root), (config, "CONFIG_PATH", self.root / "config.json"),
            (state, "STATE_DIR", self.root), (state, "STATE_PATH", self.root / "state.json"),
            (state, "HISTORY_PATH", self.root / "history.jsonl"),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)


class HistoryTests(TemporaryStorage):
    def test_full_history_is_trimmed_only_after_the_slack(self):
        with mock.patch.multiple(state, MAX_HISTORY_LINES=10, HISTORY_SLACK_LINES=5), \
             mock.patch.object(state, "write_private", wraps=state.write_private) as rewrite:
            for number in range(15):
                state.append_history({"n": number})
            rewrite.assert_not_called()
            state.append_history({"n": 15})
            self.assertEqual(rewrite.call_count, 1)
        kept = [json.loads(line)["n"] for line in state.HISTORY_PATH.read_text().splitlines()]
        self.assertEqual(kept, list(range(6, 16)))
        self.assertEqual(state.HISTORY_PATH.stat().st_mode & 0o777, 0o600)

    def test_snapshot_includes_the_balance(self):
        row = state.provider_to_dict(ProviderUsage(provider="zen", source="web", balance_usd=12.5))
        self.assertEqual(row["balance_usd"], 12.5)

    def test_unusable_state_starts_clean(self):
        for text in ("[]", "null", '{"windows": []}', '{"windows": {"codex:session": 3}}', "{", b"\xff\xfe"):
            with self.subTest(text=text):
                state.STATE_PATH.write_bytes(text if isinstance(text, bytes) else text.encode())
                self.assertEqual(state.load_state()["windows"], {})


class ConfigTests(TemporaryStorage):
    def load(self, **values):
        config.CONFIG_PATH.write_text(json.dumps(values))
        return config.load_config()

    def test_numbers_stay_in_the_range_settings_offers(self):
        self.assertEqual(self.load(refresh_interval_seconds=1).refresh_interval_seconds, 30)
        self.assertEqual(self.load(refresh_interval_seconds=10**9).refresh_interval_seconds, 86400)
        self.assertEqual(self.load(refresh_interval_seconds="120").refresh_interval_seconds, 120)
        for value in (True, 0, -5, "²", 1.5, None):
            self.assertEqual(self.load(refresh_interval_seconds=value).refresh_interval_seconds, 300)
        self.assertEqual(self.load(reset_drop_percent=500).reset_drop_percent, 100)

    def test_out_of_order_levels_fall_back_together(self):
        with self.assertLogs("codexbar-linux", level="WARNING"):
            cfg = self.load(threshold_info=99, threshold_warning=80, threshold_critical=70)
        self.assertEqual((cfg.threshold_info, cfg.threshold_warning, cfg.threshold_critical), (70, 85, 95))

    def test_invalid_file_is_kept_before_defaults_can_replace_it(self):
        for content in (b'{"refresh_interval_seconds": 60,}', b"[]", b"\xff\xfe"):
            with self.subTest(content=content), self.assertLogs("codexbar-linux", level="WARNING"):
                config.CONFIG_PATH.write_bytes(content)
                config.save_config(config.load_config())
                backup = self.root / "config.invalid.json"
                self.assertEqual(backup.read_bytes(), content)
                self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_saved_settings_round_trip(self):
        cfg = config.AppConfig(refresh_interval_seconds=900, enabled_providers=["claude"], hide_offline=True, forecast_alerts=False)
        config.save_config(cfg)
        self.assertEqual(config.load_config(), cfg)


class FreshnessTests(unittest.TestCase):
    def test_readings_outlive_a_long_refresh_interval(self):
        now = datetime.now(timezone.utc)
        usage = ProviderUsage(provider="codex", source="oauth", primary=UsageWindow(used_percent=40),
                              updated_at=now - timedelta(minutes=45))
        hourly = config.AppConfig(refresh_interval_seconds=3600).fresh_seconds
        self.assertEqual(presentation.reading_badge(usage, now)[1], "◷ Older")
        self.assertEqual(presentation.reading_badge(usage, now, hourly)[1], "✓ Fresh")
        self.assertIsNone(presentation.tray_reading([usage], now).percent)
        self.assertEqual(presentation.tray_reading([usage], now, fresh_for=hourly).percent, 40)
        self.assertEqual(config.AppConfig().fresh_seconds, 600)


class VersionTests(unittest.TestCase):
    def test_version_option(self):
        with mock.patch("sys.stdout") as out, self.assertRaises(SystemExit) as stopped:
            __main__.argument_parser().parse_args(["--version"])
        self.assertEqual(stopped.exception.code, 0)
        self.assertIn(__version__, "".join(call.args[0] for call in out.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
