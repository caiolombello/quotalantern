"""High-level usage fetcher with circuit breaker and last-known-good cache."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable, Optional

from .accounts import Account
from .core.models import ProviderUsage
from .core.resilience import CircuitBreaker, CircuitBreakerOpen
from .providers import PROVIDERS, PROVIDER_SPECS

logger = logging.getLogger("codexbar-linux")


@dataclass
class CachedUsage:
    """Wraps a ProviderUsage with cache metadata."""

    usage: ProviderUsage
    fetched_at: datetime
    account: Optional[Account] = None


_CIRCUITS: dict[str, CircuitBreaker] = {
    name: CircuitBreaker(name=name, threshold=3, timeout=300.0) for name in PROVIDERS
}
_CACHE: dict[str, CachedUsage] = {}


def _key(name: str, account: Optional[Account]) -> str:
    return account.key if account else name


def _ensure_circuit(key: str) -> CircuitBreaker:
    circuit = _CIRCUITS.get(key)
    if circuit is None:
        circuit = CircuitBreaker(name=key, threshold=3, timeout=300.0)
        _CIRCUITS[key] = circuit
    return circuit


def _cached(name: str, account: Optional[Account]) -> Optional[CachedUsage]:
    """Last good reading, unless the account now points to another place."""
    cached = _CACHE.get(_key(name, account))
    if cached and account and cached.account:
        same = (cached.account.location, cached.account.workspace) == (account.location, account.workspace)
        return cached if same else None
    return cached


def _stamped(usage: ProviderUsage, account: Optional[Account]) -> ProviderUsage:
    """The only place where a reading learns which account it belongs to."""
    if account:
        usage = replace(usage, account_id=account.id, account_name=account.name)
    return usage if usage.identity else replace(usage, identity=usage.account_email)


def _enabled_names(enabled: Optional[Iterable[str]] = None) -> list[str]:
    if enabled is None:
        return [spec.id for spec in PROVIDER_SPECS if spec.default_enabled]
    known = set(PROVIDERS)
    return [name for name in enabled if name in known]


def _fetch_single(name: str, force: bool = False, account: Optional[Account] = None) -> ProviderUsage:
    """Fetch one account of a provider with circuit breaker and caching.

    *force* is for refreshes the user asked for: they always reach the
    provider, even while automatic refreshes are paused.
    """
    key = _key(name, account)
    circuit = _ensure_circuit(key)
    start = time.monotonic()

    if not force:
        try:
            circuit.before_call()
        except CircuitBreakerOpen as exc:
            logger.warning("%s", exc)
            reason = exc.last_error or "repeated failures"
            return _stale_or_error(name, f"Automatic refresh paused after repeated failures: {reason}", account)

    try:
        results = PROVIDERS[name](account) if account else PROVIDERS[name]()
    except Exception as exc:
        elapsed = time.monotonic() - start
        if isinstance(exc, RuntimeError):
            logger.error("%s provider runtime error after %.1fs: %s", key, elapsed, exc)
        else:
            logger.exception("%s provider unexpected error after %.1fs", key, elapsed)
        message = str(exc) or type(exc).__name__
        circuit.record_failure(message)
        return _stale_or_error(name, message, account)

    if not results:
        message = "Empty response from provider"
        circuit.record_failure(message)
        return _stale_or_error(name, message, account)

    usage = results[0]
    if usage.error:
        # Permanent auth/config errors should not open the circuit — they need
        # a user action, not a cooldown. Network-ish failures still trip it.
        if _is_auth_or_config_error(usage.error):
            circuit.record_success()
            return _stamped(usage, account)
        circuit.record_failure(usage.error)
        return _stale_or_error(name, usage.error, account)

    logger.debug("%s provider fetched successfully in %.1fs", key, time.monotonic() - start)
    circuit.record_success()
    usage = _stamped(usage, account)
    _CACHE[key] = CachedUsage(usage=usage, fetched_at=datetime.now(timezone.utc), account=account)
    return usage


def _is_auth_or_config_error(message: str) -> bool:
    lower = message.lower()
    needles = (
        "not authenticated",
        "no access token",
        "missing",
        "expired",
        "unauthorized",
        "login",
        "cookie",
        "api key",
        "credentials",
        "session",
        "re-login",
        "chmod",
    )
    return any(n in lower for n in needles)


def _stale_or_error(name: str, error_msg: str, account: Optional[Account] = None) -> ProviderUsage:
    """Return cached data if available, otherwise an error ProviderUsage."""
    cached = _cached(name, account)
    if cached:
        usage = replace(cached.usage, updated_at=cached.fetched_at, error=f"{error_msg} (showing stale data)")
    else:
        usage = ProviderUsage(provider=name, source="", error=error_msg)
    return _stamped(usage, account)


def fetch_all(
    total_timeout: float = 45.0,
    enabled: Optional[Iterable[str]] = None,
    force: bool = False,
    accounts: Iterable[Account] = (),
) -> list[ProviderUsage]:
    """Fetch every account of the enabled providers with concurrency and resilience."""
    extras = list(accounts)
    targets: list[tuple[str, Optional[Account]]] = []
    for name in _enabled_names(enabled):
        targets.append((name, None))
        targets.extend((name, account) for account in extras if account.provider == name)
    if not targets:
        return []

    readings: dict[tuple[str, Optional[Account]], ProviderUsage] = {}
    executor = ThreadPoolExecutor(max_workers=min(len(targets), 8))
    try:
        futures = {executor.submit(_fetch_single, name, force, account): (name, account) for name, account in targets}
        done, not_done = wait(futures, timeout=total_timeout)

        for future in not_done:
            name, account = futures[future]
            future.cancel()
            logger.warning("%s fetch exceeded global timeout (%.0fs)", _key(name, account), total_timeout)
            readings[name, account] = _stale_or_error(
                name, f"Fetch exceeded {total_timeout:.0f}s timeout", account
            )

        for future in done:
            name, account = futures[future]
            try:
                readings[name, account] = future.result()
            except Exception as exc:
                logger.exception("%s fetch failed fatally", _key(name, account))
                readings[name, account] = _stale_or_error(name, str(exc), account)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return [readings[target] for target in targets]


def fetch_provider(name: str, force: bool = False, account: Optional[Account] = None) -> ProviderUsage:
    """Fetch a single account with the same circuit breaker/cache path as fetch_all."""
    if name not in PROVIDERS:
        return ProviderUsage(provider=name, source="", error=f"Unknown provider: {name}")
    return _fetch_single(name, force, account)


def provider_status(name: str) -> dict:
    """Debug helper: return circuit + cache status for a provider."""
    circuit = _CIRCUITS.get(name)
    cached = _CACHE.get(name)
    return {
        "circuit": circuit.state if circuit else "unknown",
        "cached": cached is not None,
        "cached_at": cached.fetched_at.isoformat() if cached else None,
    }
