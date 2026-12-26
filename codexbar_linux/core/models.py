"""Shared data models for all providers."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass
class UsageWindow:
    used_percent: int
    window_minutes: Optional[int] = None
    reset_description: str = ""
    resets_at: Optional[datetime] = None


@dataclass
class ProviderUsage:
    provider: str
    source: str
    version: Optional[str] = None
    account_email: Optional[str] = None
    login_method: Optional[str] = None
    primary: Optional[UsageWindow] = None
    secondary: Optional[UsageWindow] = None
    tertiary: Optional[UsageWindow] = None
    credits_remaining: Optional[int] = None
    balance_usd: Optional[float] = None
    updated_at: Optional[datetime] = None
    error: Optional[str] = None
    # Tells whether the same account is still signed in. Never a token or key.
    identity: Optional[str] = None
    # Empty for the main account; set in one place, codexbar._stamped.
    account_id: str = ""
    account_name: str = ""

    @property
    def key(self) -> str:
        """Unique per account. The main account keeps the plain provider id."""
        return f"{self.provider}@{self.account_id}" if self.account_id else self.provider
