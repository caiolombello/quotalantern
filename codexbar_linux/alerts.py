"""Decide which one-time alerts are due. Pure logic: no GTK, storage or network."""

from __future__ import annotations

from typing import Any, Iterable

from .core.models import ProviderUsage


_EXPIRED = (
    "cookie expired",
    "session expired",
    "expired or revoked",
    "expired and refresh failed",
    "needs to reconnect after",
)


def is_expired_sign_in(error: Any) -> bool:
    """A sign-in that worked before and now needs the person to sign in again.

    Accounts never connected do not count, nor sessions the official tool
    renews by itself the next time it is used.
    """
    return isinstance(error, str) and any(text in error.lower() for text in _EXPIRED)


def new_expired_sign_ins(
    usages: Iterable[ProviderUsage], alerted: Any
) -> tuple[list[ProviderUsage], list[str]]:
    """Return the expired sign-ins not announced yet and the updated announced list.

    An account is announced once and becomes eligible again only after a good
    reading, so network errors in between do not repeat the alert.
    """
    known = {name for name in alerted if isinstance(name, str)} if isinstance(alerted, list) else set()
    due = []
    for usage in usages:
        if not usage.error:
            known.discard(usage.key)
        elif is_expired_sign_in(usage.error) and usage.key not in known:
            known.add(usage.key)
            due.append(usage)
    return due, sorted(known)
