"""Silence notifications for a while. Readings, ring and menu are not affected."""

from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import state
from .forecast import clock_text

logger = logging.getLogger("codexbar-linux")

MORNING = time(8, 0)
INDEFINITELY = datetime.max.replace(tzinfo=timezone.utc)


def next_morning(now: Optional[datetime] = None) -> datetime:
    """The next 08:00 on this computer's clock."""
    local = (now or datetime.now(timezone.utc)).astimezone()
    day = local.date() if local.time() < MORNING else local.date() + timedelta(days=1)
    return datetime.combine(day, MORNING).astimezone()


class Mute:
    """Kept in its own file: state.json belongs to the refresh thread, this to the menu."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or state.STATE_DIR / "mute.json"
        self._until = self._load()

    def _load(self) -> Optional[datetime]:
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))["until"]
            if value == "indefinitely":
                return INDEFINITELY
            until = datetime.fromisoformat(value)
            return until if until.utcoffset() is not None else None
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def active(self, now: Optional[datetime] = None) -> bool:
        return self._until is not None and self._until > (now or datetime.now(timezone.utc))

    def until(self, moment: Optional[datetime]) -> None:
        """Mute until *moment*; None turns alerts back on."""
        self._until = moment
        try:
            if moment is None:
                self._path.unlink(missing_ok=True)
                return
            value = "indefinitely" if moment == INDEFINITELY else moment.astimezone(timezone.utc).isoformat()
            state.ensure_private_state_dir()
            tmp = self._path.with_suffix(".json.tmp")
            state.write_private(tmp, json.dumps({"until": value}) + "\n")
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning("Mute not saved; it lasts until QuotaLantern closes: %s", exc)

    def text(self, now: Optional[datetime] = None) -> str:
        """'Alerts muted until 17:00', or nothing while alerts are on."""
        now = now or datetime.now(timezone.utc)
        if not self.active(now):
            return ""
        return "Alerts muted" if self._until == INDEFINITELY else f"Alerts muted until {clock_text(self._until, now)}"
