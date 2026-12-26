"""Usage trends, the forecast drawn from them and the chart. No GTK, no network."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

from codexbar_linux import forecast as fc
from codexbar_linux.core.models import ProviderUsage, UsageWindow
from codexbar_linux.gtk_style import palette
from codexbar_linux.state import snapshot

NOW = datetime(2026, 5, 6, 12, 0, tzinfo=timezone.utc)


def reading(minutes_ago, pct, left=120, length=300, identity="a", **extra):
    """A Codex session reading; *left* is counted from NOW."""
    return ProviderUsage(
        provider="codex", source="test", identity=identity, updated_at=NOW - timedelta(minutes=minutes_ago),
        primary=UsageWindow(used_percent=pct, window_minutes=length, resets_at=NOW + timedelta(minutes=left)),
        **extra,
    )


def trends(*readings):
    result = fc.UsageTrends()
    for item in readings:
        result.add([item])
    return result


class ForecastTests(unittest.TestCase):
    def predict(self, *readings):
        return trends(*readings).forecast("codex", "session", NOW)

    def test_steady_rise_gives_the_time_it_runs_out(self):
        result = self.predict(reading(60, 40), reading(0, 70))
        self.assertEqual(result.runs_out_at, NOW + timedelta(minutes=60))
        self.assertEqual(result.spare, timedelta(minutes=60))
        self.assertTrue(fc.is_worth_a_notice(result, 70))

    def test_slow_rise_tells_the_usage_at_the_reset(self):
        result = self.predict(reading(60, 40), reading(0, 50))
        self.assertEqual((result.runs_out_at, result.at_reset), (None, 70))
        self.assertFalse(fc.is_worth_a_notice(result, 50))
        self.assertEqual(fc.runs_out_text(result, NOW), "")
        self.assertEqual(fc.forecast_text(result, NOW), "At this pace: about 70% used at the reset")

    def test_only_the_recent_pace_counts(self):
        # Fast in the morning, idle for the last hour: nothing is running out.
        self.assertIsNone(self.predict(reading(170, 5), reading(100, 70), reading(65, 80), reading(0, 80)))
        # Idle before, fast in the last hour: the idle time must not hide it.
        result = self.predict(reading(170, 10), reading(60, 10), reading(0, 70))
        self.assertEqual(result.runs_out_at, NOW + timedelta(minutes=30))

    def test_no_guess_without_enough_evidence(self):
        self.assertIsNone(self.predict(reading(0, 50)))
        self.assertIsNone(self.predict(reading(5, 40), reading(0, 60)))  # too short
        self.assertIsNone(self.predict(reading(60, 58), reading(0, 60)))  # within rounding
        self.assertIsNone(self.predict(reading(60, 90), reading(0, 100)))  # already out
        for broken in (
            UsageWindow(used_percent=60, window_minutes=300),
            UsageWindow(used_percent=60, resets_at=NOW + timedelta(hours=1)),
            UsageWindow(used_percent=60, window_minutes=300, resets_at=datetime(2026, 5, 6, 13)),
        ):
            first = reading(60, 20)
            first.primary = UsageWindow(20, broken.window_minutes, resets_at=broken.resets_at)
            second = reading(0, 60)
            second.primary = broken
            self.assertIsNone(self.predict(first, second))

    def test_barely_used_or_just_in_time_is_not_worth_a_notice(self):
        early = self.predict(reading(60, 0), reading(0, 20))
        self.assertFalse(fc.is_worth_a_notice(early, 20))
        tight = self.predict(reading(60, 40), reading(0, 60, left=125))
        self.assertIsNotNone(tight.runs_out_at)
        self.assertFalse(fc.is_worth_a_notice(tight, 60))

    def test_failed_and_repeated_readings_are_ignored(self):
        series = trends(reading(60, 40), reading(30, 90, error="HTTP 503 (showing stale data)"),
                        reading(0, 60), reading(0, 60))
        self.assertEqual([p.percent for p in series.points("codex", "session", NOW)], [40, 60])

    def test_series_restarts_on_reset_account_or_window_change(self):
        for second in (
            reading(10, 5),
            reading(10, 60, identity="b"),
            reading(10, 60, left=300),
            reading(10, 60, length=10080),
        ):
            series = trends(reading(60, 50), second)
            self.assertEqual(len(series.points("codex", "session", NOW)), 1, second)
        kept = trends(reading(60, 50), reading(30, 49), reading(20, 51, identity=None), reading(10, 52))
        self.assertEqual(len(kept.points("codex", "session", NOW)), 4)
        switched = trends(reading(60, 50), reading(30, 51, identity=None), reading(10, 52, identity="b"))
        self.assertEqual(len(switched.points("codex", "session", NOW)), 1)

    def test_flat_stretches_and_old_readings_do_not_pile_up(self):
        series = trends(*(reading(179 - m, 10) for m in range(170)), reading(1, 30))
        self.assertEqual([p.percent for p in series.points("codex", "session", NOW)], [10, 10, 30])
        # A window that slides forward leaves its first readings behind.
        slid = trends(*(reading(300 - 10 * i, 1 + i, left=10 * i - 100) for i in range(31)))
        points = slid.points("codex", "session", NOW)
        self.assertEqual(points[0].at, points[-1].start)
        self.assertEqual(len(points), 11)

    def test_a_finished_window_has_no_forecast_or_chart(self):
        series = trends(reading(60, 40), reading(0, 70))
        later = NOW + timedelta(hours=3)
        self.assertEqual(series.points("codex", "session", later), ())
        self.assertIsNone(series.forecast("codex", "session", later))

    def test_accounts_are_kept_apart(self):
        series = trends(reading(60, 10), reading(60, 80, account_id="work"), reading(0, 20))
        self.assertEqual(len(series.points("codex@work", "session", NOW)), 1)
        self.assertEqual(len(series.points("codex", "session", NOW)), 2)

    def test_history_gives_the_same_series_and_skips_bad_lines(self):
        readings = [reading(60, 40), reading(30, 50), reading(0, 70),
                    reading(20, 5, account_id="work"), reading(10, 99, error="HTTP 500")]
        lines = [json.dumps(snapshot([item], None)) for item in readings]
        lines[1:1] = ["", "{", "[]", "null", '{"providers": 3}', '{"providers": [7]}',
                      '{"providers": [{"provider": "codex", "updated_at": 5, "primary": {"used_percent": "x"}}]}',
                      "[" * 100_000]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.jsonl"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            loaded = fc.UsageTrends()
            loaded.load(path)
            missing = fc.UsageTrends()
            missing.load(Path(folder) / "none")
        live = trends(*readings)
        for key in ("codex", "codex@work"):
            self.assertEqual(loaded.points(key, "session", NOW), live.points(key, "session", NOW))
        self.assertEqual(missing.points("codex", "session", NOW), ())

    def test_same_window_survives_small_shifts_of_the_reset(self):
        result = self.predict(reading(60, 40), reading(0, 70))
        self.assertTrue(fc.same_window((result.resets_at + timedelta(minutes=3)).isoformat(), result))
        self.assertFalse(fc.same_window((result.resets_at - timedelta(hours=5)).isoformat(), result))
        for bad in (None, 5, "soon", "2026-05-06T10:00:00"):
            self.assertFalse(fc.same_window(bad, result))


class TextTests(unittest.TestCase):
    def test_times_are_rounded_and_name_another_day(self):
        local = NOW.astimezone().replace(hour=10, minute=0)
        self.assertEqual(fc.clock_text(local.replace(hour=16, minute=2, second=40), local, 5), "16:05")
        self.assertEqual(fc.clock_text(local.replace(hour=16, minute=2, second=10), local, 5), "16:00")
        self.assertEqual(fc.clock_text(local + timedelta(days=2), local), (local + timedelta(days=2)).strftime("%a 10:00"))
        self.assertEqual(fc.clock_text(local + timedelta(days=20), local), (local + timedelta(days=20)).strftime("%d %b 10:00"))


class ChartTests(unittest.TestCase):
    def setUp(self):
        self.series = trends(reading(170, 0), reading(90, 20), reading(60, 40), reading(0, 70))
        self.points = self.series.points("codex", "session", NOW)

    def test_chart_needs_a_shape(self):
        self.assertTrue(fc.has_chart(self.points))
        self.assertFalse(fc.has_chart(self.points[:2]))
        self.assertFalse(fc.has_chart(()))

    def test_chart_is_valid_svg_without_text_and_inside_its_box(self):
        for prediction in (self.series.forecast("codex", "session", NOW), None):
            for theme in ("dark", "light"):
                root = ElementTree.fromstring(fc.chart_svg(self.points, prediction, palette(theme), 480, 56))
                self.assertFalse([e for e in root.iter() if e.tag.endswith("text")])
                dashed = [e for e in root.iter() if e.get("stroke-dasharray")]
                self.assertEqual(len(dashed), 1 if prediction else 0)
                dot = next(e for e in root.iter() if e.tag.endswith("circle"))
                self.assertTrue(0 < float(dot.get("cx")) < 480 and 0 < float(dot.get("cy")) < 56)

    def test_nearest_reading_under_the_pointer(self):
        self.assertEqual(fc.nearest_point(self.points, 0).percent, 0)
        self.assertEqual(fc.nearest_point(self.points, 0.6).percent, 70)
        self.assertEqual(fc.nearest_point(self.points, 9).percent, 70)


if __name__ == "__main__":
    unittest.main()
