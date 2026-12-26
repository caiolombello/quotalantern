"""Decide which one-time alerts are due. Pure logic: no GTK, storage or network."""

from __future__ import annotations

from typing import Any, Iterable

from .core.models import ProviderUsage


def new_expired_sign_ins(
    usages: Iterable[ProviderUsage], alerted: Any
) -> tuple[list[ProviderUsage], list[str]]:
    """Return the expired sign-ins not announced yet and the updated announced list.

    A provider is announced once and becomes eligible again only after a good
    reading, so network errors in between do not repeat the alert.
    """
    known = {name for name in alerted if isinstance(name, str)} if isinstance(alerted, list) else set()
    due = []
    for usage in usages:
        if not usage.error:
            known.discard(usage.provider)
        elif "cookie expired" in usage.error.lower() and usage.provider not in known:
            known.add(usage.provider)
            due.append(usage)
    return due, sorted(known)
