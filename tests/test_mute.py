"""Muting alerts: how long it lasts and what survives a restart."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from codexbar_linux import mute, state


class MuteTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name) / "data"
        patch = mock.patch.object(state, "STATE_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)
        self.now = datetime.now(timezone.utc)

    def test_mute_ends_by_itself_and_survives_a_restart(self):
        mute.Mute().until(self.now + timedelta(hours=1))
        again = mute.Mute()
        self.assertTrue(again.active())
        self.assertTrue(again.text().startswith("Alerts muted until "))
        self.assertFalse(again.active(self.now + timedelta(hours=1, seconds=1)))
        self.assertEqual(again.text(self.now + timedelta(hours=2)), "")
        self.assertEqual((self.dir / "mute.json").stat().st_mode & 0o777, 0o600)

    def test_mute_without_an_end_and_back_on(self):
        mute.Mute().until(mute.INDEFINITELY)
        again = mute.Mute()
        self.assertEqual(again.text(), "Alerts muted")
        self.assertTrue(again.active(self.now + timedelta(days=9000)))
        again.until(None)
        self.assertFalse(again.active() or mute.Mute().active())
        self.assertFalse((self.dir / "mute.json").exists())

    def test_unusable_file_means_alerts_are_on(self):
        self.dir.mkdir()
        for text in ("", "[]", "3", '{"until": 5}', '{"until": "soon"}', '{"until": "2090-01-01T00:00:00"}'):
            (self.dir / "mute.json").write_text(text)
            self.assertFalse(mute.Mute().active(), text)

    def test_unwritable_folder_still_mutes_this_session(self):
        control = mute.Mute()
        with mock.patch.object(state, "write_private", side_effect=OSError("full")), self.assertLogs("codexbar-linux"):
            control.until(self.now + timedelta(hours=1))
        self.assertTrue(control.active())

    def test_next_morning_is_the_next_eight_o_clock(self):
        day = datetime(2026, 5, 6, 1, 30).astimezone()
        self.assertEqual(mute.next_morning(day).replace(tzinfo=None), datetime(2026, 5, 6, 8))
        self.assertEqual(mute.next_morning(day.replace(hour=8)).replace(tzinfo=None), datetime(2026, 5, 7, 8))


if __name__ == "__main__":
    unittest.main()
