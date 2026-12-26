"""Firefox cookie lookup with synthetic databases."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codexbar_linux.providers import cursor


class FirefoxCookieTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home, self.temp = Path(temporary.name) / "home", Path(temporary.name) / "tmp"
        self.temp.mkdir()
        self.db = self.home / ".mozilla/firefox/profile/cookies.sqlite"
        self.db.parent.mkdir(parents=True)
        for patch in (mock.patch.object(cursor.Path, "home", return_value=self.home),
                      mock.patch.object(tempfile, "tempdir", str(self.temp))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_session_is_read_and_the_copy_is_removed(self):
        name = sorted(cursor.SESSION_COOKIE_NAMES)[0]
        with sqlite3.connect(self.db) as con:
            con.execute("CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT)")
            con.execute("INSERT INTO moz_cookies VALUES (?, 'synthetic', '.cursor.com')", (name,))
            con.execute("INSERT INTO moz_cookies VALUES ('other', 'x', 'example.com')")
        con.close()
        self.assertEqual(cursor._firefox_cookie_header(), f"{name}=synthetic")
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_unreadable_database_leaves_no_copy_behind(self):
        self.db.write_bytes(b"not a database, but could hold cookies")
        self.assertIsNone(cursor._firefox_cookie_header())
        self.assertEqual(list(self.temp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
