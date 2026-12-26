"""Several accounts per provider: isolation, keys, storage and expiry wording. No network."""
import base64
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from codexbar_linux import accounts, codexbar, config, opencode_auth, orla_export, state, ui_common
from codexbar_linux.accounts import Account
from codexbar_linux.alerts import is_expired_sign_in
from codexbar_linux.core.models import ProviderUsage, UsageWindow
from codexbar_linux.providers import PROVIDER_BY_ID, claude, claude_api, codex, cursor, glm, grok, openai_api, zen

WORK = Account("codex", "work-1a2b", "Work", path="/srv/codex-work")


def reading(provider="codex", pct=10, **fields):
    return ProviderUsage(provider=provider, source="test", primary=UsageWindow(used_percent=pct),
                         updated_at=datetime.now(timezone.utc), **fields)


class Sandbox(unittest.TestCase):
    """A private HOME and accounts directory without inherited account variables."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        for patch in (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
            mock.patch.object(accounts, "ACCOUNTS_DIR", self.home / "accounts"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, path, payload, mode=0o600):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
        path.chmod(mode)


class ParsingTests(Sandbox):
    def test_config_round_trip_keeps_only_usable_accounts(self):
        good = [
            {"provider": "codex", "id": "work-1a2b", "name": "Work", "path": "~/codex-work"},
            {"provider": "zen", "id": "team-1", "name": "Team", "workspace": "wrk_ABC123"},
        ]
        bad = [
            "text", {}, {"provider": "gemini", "id": "x", "name": "X"},
            {"provider": "glm", "id": "../escape", "name": "X"},
            {"provider": "glm", "id": 3, "name": "X"},
            {"provider": "codex", "id": "same-folder", "name": "Other", "path": str(self.home / "codex-work")},
            {"provider": "codex", "id": "same-name", "name": "work", "path": "/srv/other"},
            {"provider": "codex", "id": "main", "name": "Main", "path": "~/.codex"},
            {"provider": "codex", "id": "relative", "name": "Rel", "path": "codex"},
            {"provider": "zen", "id": "no-workspace", "name": "Z"},
        ]
        path = self.home / "config.json"
        path.write_text(json.dumps({"accounts": good + bad}))
        with mock.patch.object(config, "CONFIG_PATH", path), mock.patch.object(config, "CONFIG_DIR", self.home), \
                self.assertLogs("codexbar-linux", "WARNING"):
            loaded = config.load_config()
            self.assertEqual([account.id for account in loaded.accounts], ["work-1a2b", "team-1"])
            config.save_config(loaded)
        self.assertEqual(json.loads(path.read_text())["accounts"], good)

    def test_every_account_kind_is_a_known_provider(self):
        self.assertLessEqual(set(accounts.ACCOUNT_KINDS), set(PROVIDER_BY_ID))

    def test_a_removed_account_never_lends_its_id(self):
        self.assertNotEqual(accounts.new_id("Work", []), accounts.new_id("Work", []))
        for name in ("Trabalho & Cia", "日本", "x" * 80):
            account = Account("glm", accounts.new_id(name, []), accounts.clean_name(name))
            self.assertEqual(accounts.problem(account), "", name)


class SecretFileTests(Sandbox):
    account = Account("glm", "work-1", "Work")

    def test_round_trip_is_private_and_removable(self):
        accounts.write_secret(self.account, " synthetic-key \n")
        self.assertEqual(self.account.location.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.account.location.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(accounts.read_secret(self.account), "synthetic-key")
        accounts.delete_secret(self.account)
        self.assertIsNone(accounts.read_secret(self.account))

    def test_shared_linked_or_multiline_files_are_refused(self):
        target = self.account.location
        self.write(target, "key", 0o644)
        with self.assertLogs("codexbar-linux", "WARNING"):
            self.assertIsNone(accounts.read_secret(self.account))
        self.write(target, "one\ntwo")
        self.assertIsNone(accounts.read_secret(self.account))
        target.unlink()
        self.write(self.home / "elsewhere", "key")
        target.symlink_to(self.home / "elsewhere")
        self.assertIsNone(accounts.read_secret(self.account))
        with self.assertRaises(ValueError):
            accounts.write_secret(self.account, "one\ntwo")


class IsolationTests(Sandbox):
    """An extra account never falls back to what belongs to the main one."""

    def test_key_accounts_ignore_environment_and_main_files(self):
        loaders = {
            "openai-api": (openai_api._load_admin_key, "OPENAI_ADMIN_API_KEY"),
            "claude-api": (claude_api._load_admin_key, "ANTHROPIC_ADMIN_API_KEY"),
            "glm": (glm._load_api_key, "ZAI_API_KEY"),
            "zen": (zen._load_dashboard_cookie, "OPENCODE_AUTH_COOKIE"),
            "cursor": (cursor._load_cookie_header, "CURSOR_COOKIE"),
        }
        for provider, (load, variable) in loaders.items():
            account = Account(provider, "work-1", "Work", workspace="wrk_WORK")
            with self.subTest(provider=provider), mock.patch.dict(os.environ, {variable: "main-secret"}):
                self.assertIsNone(load(account))
                accounts.write_secret(account, "WorkosCursorSessionToken=extra")
                self.assertIn("extra", load(account))
                self.assertNotIn("main-secret", load(account))

    def test_zen_uses_the_workspace_of_the_account(self):
        account = Account("zen", "work-1", "Work", workspace="wrk_WORK")
        with mock.patch.dict(os.environ, {"OPENCODE_GO_WORKSPACE_ID": "wrk_MAIN"}):
            self.assertEqual(zen._workspace_id(account), "wrk_WORK")

    def test_login_folders(self):
        for name, token in (("main", "main-token"), ("work", "work-token")):
            self.write(self.home / name / "auth.json", {"tokens": {"access_token": token}})
        account = Account("codex", "work-1", "Work", path="~/work")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / "main")}):
            self.assertEqual(codex._load_auth_token(), "main-token")
            self.assertEqual(codex._load_auth_token(account), "work-token")

    def test_claude_config_dir_moves_only_the_main_account(self):
        for name in ("main", "work"):
            self.write(self.home / name / ".credentials.json", {"claudeAiOauth": {"accessToken": name}})
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / "main")}):
            self.assertEqual(claude._load_oauth()["accessToken"], "main")
            self.assertEqual(claude._load_oauth(Account("claude", "w", "W", path="~/work"))["accessToken"], "work")

    def test_claude_identity_comes_from_the_same_folder(self):
        self.write(self.home / "work/.claude.json", {"oauthAccount": {"accountUuid": "work-id"}})
        with mock.patch.object(Path, "home", return_value=self.home):
            self.write(self.home / ".claude.json", {"oauthAccount": {"accountUuid": "main-id"}})
            identity = accounts.claude_identity
            self.assertEqual(identity(self.home / "work", {}, False), "work-id")
            self.assertEqual(identity(self.home / ".claude", {}, True), "main-id")
            self.assertEqual(identity(self.home / "work", {"accountUuid": "own"}, False), "own")
            self.assertIsNone(identity(self.home / "none", {}, False))

    def test_opencode_sessions_live_in_separate_folders(self):
        account = Account("opencode-go", "work-1", "Work")
        token = {"access_token": "synthetic", "refresh_token": "synthetic-refresh", "expires_in": 3600,
                 "org_id": "wrk_WORK"}
        response = mock.MagicMock(status=200)
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(token).encode()
        attempt = opencode_auth.DeviceLogin("https://opencode.ai/console/device", "ABCD", "device", 9999999999, 1)
        with mock.patch.object(opencode_auth, "SESSION_DIR", self.home / "main"), \
                mock.patch("urllib.request.OpenerDirector.open", return_value=response), mock.patch("time.sleep"):
            opencode_auth.finish_login(attempt, location=account.location)
            self.assertEqual(opencode_auth.login_status(), "disconnected")
            self.assertEqual(opencode_auth.get_session(account.location).org_id, "wrk_WORK")
            opencode_auth.disconnect(account.location)
            self.assertEqual(opencode_auth.login_status(account.location), "disconnected")


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.failing = set()
        for patch in (
            mock.patch.dict(codexbar._CIRCUITS, clear=True),
            mock.patch.dict(codexbar._CACHE, clear=True),
            mock.patch.dict(codexbar.PROVIDERS, {"codex": self.fetch, "claude": lambda: [reading("claude")]}),
            mock.patch.object(codexbar, "logger"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def fetch(self, account=None):
        key = account.key if account else "codex"
        if key in self.failing:
            return [ProviderUsage(provider="codex", source="test", error="HTTP 503")]
        return [reading(pct=70 if account else 10, account_email="work@example.invalid" if account else None)]

    def test_accounts_follow_their_provider_and_carry_their_name(self):
        usages = codexbar.fetch_all(enabled=["codex", "claude"], accounts=[WORK, Account("glm", "off", "Off")])
        self.assertEqual([usage.key for usage in usages], ["codex", "codex@work-1a2b", "claude"])
        self.assertEqual([ui_common.usage_name(usage) for usage in usages], ["Codex", "Codex · Work", "Claude"])
        self.assertEqual([usage.primary.used_percent for usage in usages], [10, 70, 10])
        self.assertEqual(usages[1].identity, "work@example.invalid")

    def test_one_failing_account_does_not_pause_the_other(self):
        self.failing.add(WORK.key)
        for _ in range(4):
            main, work = codexbar.fetch_all(enabled=["codex"], accounts=[WORK])
        self.assertIsNone(main.error)
        self.assertIn("paused", work.error)
        self.assertEqual(ui_common.usage_name(work), "Codex · Work")
        self.assertIsNone(work.primary)

    def test_last_reading_belongs_to_the_same_folder_only(self):
        codexbar.fetch_provider("codex", account=WORK)
        self.failing.add(WORK.key)
        self.assertEqual(codexbar.fetch_provider("codex", account=WORK).primary.used_percent, 70)
        moved = Account("codex", WORK.id, "Renamed", path="/srv/other")
        self.assertIsNone(codexbar.fetch_provider("codex", account=moved).primary)
        renamed = Account("codex", WORK.id, "Renamed", path=WORK.path)
        self.assertEqual(ui_common.usage_name(codexbar.fetch_provider("codex", account=renamed)), "Codex · Renamed")

    def test_timeout_names_the_account(self):
        with mock.patch.object(codexbar, "wait", side_effect=lambda futures, timeout: (set(), set(futures))):
            usages = codexbar.fetch_all(enabled=["codex"], accounts=[WORK])
        self.assertEqual([usage.key for usage in usages], ["codex", WORK.key])


class OutputTests(unittest.TestCase):
    def test_orla_gets_only_the_main_account(self):
        extra = reading(pct=80, account_id="work-1", account_name="Work")
        for usages in ([reading(pct=10), extra], [extra, reading(pct=10)]):
            providers = orla_export.project(usages, interval_seconds=300)["providers"]
            self.assertEqual([item["windows"][0]["usedPercent"] for item in providers], [10])
        self.assertEqual(orla_export.project([extra], interval_seconds=300)["providers"], [])

    def test_history_stores_a_digest_of_the_identity(self):
        entry = state.provider_to_dict(reading(identity="user@example.invalid", account_id="work-1"))
        self.assertEqual(entry["account"], "work-1")
        self.assertEqual(len(entry["identity"]), 16)
        self.assertEqual(entry["identity"], accounts.fingerprint("USER@example.invalid "))


class ExpiryTests(Sandbox):
    def claude_error(self, expires, refresh):
        def stamp(delta):
            return (datetime.now(timezone.utc) + delta).timestamp() * 1000
        oauth = {"accessToken": "synthetic", "refreshToken": "synthetic", "expiresAt": stamp(expires)}
        if refresh is not None:
            oauth["refreshTokenExpiresAt"] = stamp(refresh)
        self.write(self.home / "claude/.credentials.json", {"claudeAiOauth": oauth})
        error = urllib.error.HTTPError("https://example.invalid", 401, "Unauthorized", {}, io.BytesIO(b""))
        account = Account("claude", "work-1", "Work", path=str(self.home / "claude"))
        with mock.patch.object(claude.urllib.request, "urlopen", side_effect=error):
            return claude.fetch_claude_usage(account)[0].error

    def test_idle_claude_session_is_not_an_expired_sign_in(self):
        hour = timedelta(hours=1)
        for refresh in (hour, None):
            self.assertFalse(is_expired_sign_in(self.claude_error(-hour, refresh)))
        for expires, refresh in ((-hour, -hour), (hour, hour)):
            self.assertTrue(is_expired_sign_in(self.claude_error(expires, refresh)))

    def test_idle_codex_session_is_not_an_expired_sign_in(self):
        def error(expires, **extra):
            claims = json.dumps({"exp": (datetime.now(timezone.utc) + timedelta(hours=expires)).timestamp()})
            token = f"head.{base64.urlsafe_b64encode(claims.encode()).decode().rstrip('=')}.sign"
            self.write(self.home / "codex/auth.json", {"tokens": {"access_token": token, **extra}})
            failure = urllib.error.HTTPError("https://example.invalid", 401, "Unauthorized", {}, io.BytesIO(b""))
            with mock.patch.object(codex.urllib.request, "urlopen", side_effect=failure):
                return codex.fetch_codex_usage(Account("codex", "w", "W", path=str(self.home / "codex")))[0].error
        self.assertFalse(is_expired_sign_in(error(-1, refresh_token="synthetic")))
        self.assertTrue(is_expired_sign_in(error(-1)))
        self.assertTrue(is_expired_sign_in(error(1, refresh_token="synthetic")))

    def test_idle_grok_session_is_not_an_expired_sign_in(self):
        def error(**extra):
            entry = {"key": "synthetic", "expires_at": "2020-01-01T00:00:00Z", **extra}
            self.write(self.home / "grok/auth.json", {"https://auth.x.ai::client": entry})
            return grok.fetch_grok_usage(Account("grok", "w", "W", path=str(self.home / "grok")))[0].error
        self.assertTrue(is_expired_sign_in(error()))
        self.assertFalse(is_expired_sign_in(error(refresh_token="synthetic")))

    def test_only_a_lost_sign_in_counts(self):
        for text in ("Codex session expired. Sign in again: codex login",
                     "Zen auth cookie expired or invalid (showing stale data)",
                     "OpenCode Go session expired or revoked. Reconnect in Settings → Credentials",
                     "OpenCode needs to reconnect after an incomplete refresh.",
                     "Kiro CLI session expired. Run: kiro-cli login",
                     "Gemini OAuth expired and refresh failed. Re-login with gemini CLI"):
            self.assertTrue(is_expired_sign_in(text), text)
        for text in (None, "", "No access token found in ~/.codex/auth.json", "HTTP 503", "Fetch exceeded 45s timeout",
                     "Kiro not logged in. Run: kiro-cli login", "Admin API key missing"):
            self.assertFalse(is_expired_sign_in(text), text)

    def test_sign_in_problems_read_as_soft_and_keep_refreshing(self):
        for text in ("Claude session is idle. Use Claude Code once to renew it",
                     "Claude session expired. Sign in again: claude auth login",
                     "Codex session is idle. Open Codex once to renew it",
                     "Grok session is idle. Use Grok once to renew it",
                     "Codex session expired. Sign in again: codex login",
                     "GLM API key missing for this account. Add it in Settings → Accounts",
                     "Cursor session missing for this account. Add its cookie in Settings → Accounts"):
            self.assertTrue(ui_common.is_soft_status(text), text)
            self.assertTrue(codexbar._is_auth_or_config_error(text), text)


if __name__ == "__main__":
    unittest.main()
