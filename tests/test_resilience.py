"""Circuit breaker and last-known-good cache behavior, without network."""
import unittest
from datetime import datetime, timezone
from unittest import mock

from codexbar_linux import codexbar, ui_common
from codexbar_linux.core.models import ProviderUsage, UsageWindow
from codexbar_linux.core.resilience import CircuitBreaker, CircuitBreakerOpen


def good():
    return [ProviderUsage(provider="codex", source="oauth", primary=UsageWindow(used_percent=10),
                          updated_at=datetime.now(timezone.utc))]


def failed(message):
    return lambda: [ProviderUsage(provider="codex", source="oauth", error=message)]


class CircuitTests(unittest.TestCase):
    def setUp(self):
        self.calls = 0
        self.fetcher = good
        for patch in (
            mock.patch.dict(codexbar._CIRCUITS, clear=True),
            mock.patch.dict(codexbar._CACHE, clear=True),
            mock.patch.dict(codexbar.PROVIDERS, {"codex": self.fetch}),
            mock.patch.object(codexbar.logger, "error"),
            mock.patch.object(codexbar.logger, "exception"),
            mock.patch.object(codexbar.logger, "warning"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def fetch(self):
        self.calls += 1
        return self.fetcher()

    def raising(self, exc):
        def run():
            raise exc
        return run

    def run_times(self, count, **kwargs):
        return [codexbar.fetch_provider("codex", **kwargs) for _ in range(count)]

    def test_returned_errors_open_the_circuit_at_the_threshold(self):
        self.fetcher = failed("OpenAI usage endpoint HTTP 503")
        self.run_times(5)
        self.assertEqual(self.calls, 3)

    def test_raised_errors_count_once_each(self):
        for exc in (RuntimeError("boom"), ValueError("boom")):
            with self.subTest(exc=type(exc).__name__):
                codexbar._CIRCUITS.clear()
                self.calls = 0
                self.fetcher = self.raising(exc)
                self.run_times(5)
                self.assertEqual(self.calls, 3)

    def test_empty_responses_open_the_circuit(self):
        self.fetcher = lambda: []
        self.run_times(5)
        self.assertEqual(self.calls, 3)

    def test_sign_in_problems_never_open_the_circuit(self):
        for message in ("No access token found in ~/.codex/auth.json", "Admin API key missing",
                        "Kiro not logged in. Run: kiro-cli login"):
            with self.subTest(message=message):
                self.calls = 0
                self.fetcher = failed(message)
                usage = self.run_times(5)[-1]
                self.assertEqual(self.calls, 5)
                self.assertEqual(usage.error, message)

    def test_success_between_failures_resets_the_count(self):
        for fetcher in (failed("HTTP 500"), failed("HTTP 500"), good, failed("HTTP 500"), failed("HTTP 500")):
            self.fetcher = fetcher
            self.run_times(1)
        self.assertFalse(codexbar._CIRCUITS["codex"].is_open)

    def test_open_circuit_keeps_last_reading_and_the_real_reason(self):
        self.run_times(1)
        self.fetcher = failed("OpenAI usage endpoint HTTP 503")
        usage = self.run_times(4)[-1]
        self.assertEqual(self.calls, 4)
        self.assertEqual(usage.primary.used_percent, 10)
        self.assertTrue(ui_common.is_stale(usage.error))
        self.assertIn("HTTP 503", usage.error)
        self.assertNotIn("Circuit breaker", usage.error)

    def test_open_circuit_without_a_cached_reading_is_a_problem_not_a_sign_in(self):
        self.fetcher = failed("OpenAI usage endpoint HTTP 503")
        usage = self.run_times(4)[-1]
        self.assertIn("HTTP 503", usage.error)
        self.assertTrue(ui_common.is_hard_error(usage))

    def test_manual_refresh_ignores_the_pause_and_closes_on_success(self):
        self.fetcher = failed("HTTP 500")
        self.run_times(3)
        self.fetcher = good
        usage = codexbar.fetch_all(enabled=["codex"], force=True)[0]
        self.assertIsNone(usage.error)
        self.assertFalse(codexbar._CIRCUITS["codex"].is_open)

    def test_breaker_half_opens_after_the_timeout(self):
        breaker = CircuitBreaker("x", threshold=1, timeout=30)
        with mock.patch("codexbar_linux.core.resilience.time.monotonic", side_effect=[100.0, 110.0, 131.0]):
            breaker.record_failure("down")
            with self.assertRaises(CircuitBreakerOpen):
                breaker.before_call()
            breaker.before_call()


class ClassificationTests(unittest.TestCase):
    def test_signed_out_codex_is_not_connected(self):
        self.assertTrue(ui_common.is_soft_status("No access token found in ~/.codex/auth.json"))

    def test_antigravity_timeout_is_not_a_sign_in_problem(self):
        message = "Antigravity CLI (agy) did not answer within 30s"
        self.assertFalse(ui_common.is_soft_status(message))
        self.assertFalse(codexbar._is_auth_or_config_error(message))


if __name__ == "__main__":
    unittest.main()
