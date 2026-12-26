"""Usage trend of each quota window: when it runs out at the current pace, and its chart.

Only confirmed readings count. Nothing is guessed when the window length, its
reset time or a steady rise is missing. No GTK, network or provider access here.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from .accounts import fingerprint
from .core.models import ProviderUsage, UsageWindow

logger = logging.getLogger("codexbar-linux")

SLOTS = (("session", "primary"), ("weekly", "secondary"), ("tertiary", "tertiary"))
MIN_LOOKBACK = timedelta(minutes=30)
MIN_RISE = 3  # percentage points; less is indistinguishable from rounding
RESET_DROP = 2
NOTICE_FROM_PERCENT = 25
MIN_CHART_POINTS = 3


@dataclass(frozen=True)
class Point:
    at: datetime
    percent: int
    resets_at: datetime
    minutes: int
    identity: Optional[str] = None

    @property
    def length(self) -> timedelta:
        return timedelta(minutes=self.minutes)

    @property
    def start(self) -> datetime:
        return self.resets_at - self.length


@dataclass(frozen=True)
class Forecast:
    """The current pace carried on until the reset."""

    resets_at: datetime
    length: timedelta
    at_reset: int  # 100 when the window runs out before it resets
    runs_out_at: Optional[datetime] = None

    @property
    def spare(self) -> timedelta:
        """How long the window would stay exhausted."""
        return self.resets_at - self.runs_out_at if self.runs_out_at else timedelta(0)


def _aware(value) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _point(at, percent, resets_at, minutes, identity) -> Optional[Point]:
    if not (_aware(at) and _aware(resets_at)) or resets_at <= at:
        return None
    if type(percent) is not int or not 0 <= percent <= 100:
        return None
    # A year is longer than any real window; more would overflow date arithmetic.
    if type(minutes) is not int or not 0 < minutes <= 527_040:
        return None
    return Point(at, percent, resets_at, minutes, identity)


def _append(points: list[Point], new: Point) -> None:
    """Add one reading, starting over when it belongs to another window or account."""
    if points:
        last = points[-1]
        if new.at <= last.at:
            return
        if new.identity is None and last.identity:
            new = replace(new, identity=last.identity)  # one unnamed reading hides no switch
        if (
            new.minutes != last.minutes
            or (new.identity and last.identity and new.identity != last.identity)
            or last.percent - new.percent >= RESET_DROP
            or abs(new.resets_at - last.resets_at) > new.length / 4
        ):
            points.clear()
    if len(points) >= 2 and points[-1].percent == points[-2].percent == new.percent:
        points.pop()  # a flat stretch needs only its two ends
    points.append(new)
    if points[0].at < new.start:
        points[:] = [point for point in points if point.at >= new.start] or [new]


def _parse_time(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


class UsageTrends:
    """Readings of the current window per account and slot.

    Written by the refresh thread and read by GTK: each series is an immutable
    tuple that is replaced whole.
    """

    def __init__(self) -> None:
        self._series: dict[str, tuple[Point, ...]] = {}

    def load(self, path: Path) -> None:
        """Rebuild the series from history.jsonl; unusable lines are skipped."""
        building: dict[str, list[Point]] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        self._load_line(json.loads(line), building)
                    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
                        continue
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                logger.warning("History not read: %s", exc)
        self._series = {key: tuple(points) for key, points in building.items()}

    @staticmethod
    def _load_line(entry: dict, building: dict[str, list[Point]]) -> None:
        for item in entry["providers"]:
            if item.get("error") or not isinstance(item.get("provider"), str):
                continue
            at = _parse_time(item.get("updated_at"))
            account = item.get("account")
            key = f"{item['provider']}@{account}" if account else item["provider"]
            for slot, field in SLOTS:
                window = item.get(field)
                if not isinstance(window, dict):
                    continue
                point = _point(
                    at, window.get("used_percent"), _parse_time(window.get("resets_at")),
                    window.get("window_minutes"), item.get("identity"),
                )
                if point:
                    _append(building.setdefault(f"{key}:{slot}", []), point)

    def add(self, usages: Iterable[ProviderUsage]) -> None:
        for usage in usages:
            if usage.error:
                continue
            for slot, field in SLOTS:
                window: Optional[UsageWindow] = getattr(usage, field)
                point = window and _point(
                    usage.updated_at, window.used_percent, window.resets_at,
                    window.window_minutes, fingerprint(usage.identity),
                )
                if not point:
                    continue
                key = f"{usage.key}:{slot}"
                points = list(self._series.get(key, ()))
                _append(points, point)
                self._series[key] = tuple(points)

    def points(self, key: str, slot: str, now: Optional[datetime] = None) -> tuple[Point, ...]:
        """Readings of the window that is still running; none once it has reset."""
        points = self._series.get(f"{key}:{slot}", ())
        now = now or datetime.now(timezone.utc)
        return points if points and points[-1].resets_at > now else ()

    def forecast(self, key: str, slot: str, now: Optional[datetime] = None) -> Optional[Forecast]:
        now = now or datetime.now(timezone.utc)
        return forecast(self.points(key, slot, now), now)


def _percent_at(points: tuple[Point, ...], moment: datetime) -> float:
    """Usage at *moment*, on the straight line between the readings around it."""
    before = points[0]
    for point in points:
        if point.at >= moment:
            span = (point.at - before.at).total_seconds()
            done = (moment - before.at).total_seconds() / span if span else 1
            return before.percent + (point.percent - before.percent) * done
        before = point
    return before.percent


def forecast(points: tuple[Point, ...], now: datetime) -> Optional[Forecast]:
    """Carry the recent pace on; None unless usage is clearly rising."""
    if len(points) < 2:
        return None
    last = points[-1]
    if last.percent >= 100:
        return None
    lookback = max(MIN_LOOKBACK, last.length / 5)
    since = max(points[0].at, last.at - lookback)
    span = last.at - since
    rise = last.percent - _percent_at(points, since)
    if span < lookback / 4 or rise < MIN_RISE:
        return None
    left = span * ((100 - last.percent) / rise)
    if last.at + left < last.resets_at:
        return Forecast(last.resets_at, last.length, 100, max(last.at + left, now))
    at_reset = last.percent + rise * ((last.resets_at - last.at) / span)
    return Forecast(last.resets_at, last.length, min(99, round(at_reset)))


def is_worth_a_notice(forecast: Optional[Forecast], percent: int) -> bool:
    """Early enough in the reset cycle to act on, and not a guess from a barely used window."""
    return bool(
        forecast and forecast.runs_out_at
        and percent >= NOTICE_FROM_PERCENT
        and forecast.spare >= forecast.length / 20
    )


def same_window(resets_at, forecast: Forecast) -> bool:
    """Is a remembered reset time (ISO text) the one of this forecast's window?"""
    known = _parse_time(resets_at)
    return _aware(known) and abs(known - forecast.resets_at) < forecast.length / 2


def clock_text(moment: datetime, now: datetime, round_to: int = 1) -> str:
    """Local '16:00', or 'Thu 16:00' on another day, rounded to *round_to* minutes."""
    local = moment.astimezone()
    if round_to > 1:
        extra = timedelta(minutes=local.minute % round_to, seconds=local.second, microseconds=local.microsecond)
        local -= extra
        if extra * 2 >= timedelta(minutes=round_to):
            local += timedelta(minutes=round_to)
    today = now.astimezone().date()
    if local.date() == today:
        return local.strftime("%H:%M")
    return local.strftime("%a %H:%M" if abs((local.date() - today).days) < 7 else "%d %b %H:%M")


def runs_out_text(forecast: Optional[Forecast], now: Optional[datetime] = None) -> str:
    """'runs out around 16:00', or nothing when the window lasts until its reset."""
    if forecast is None or forecast.runs_out_at is None:
        return ""
    now = now or datetime.now(timezone.utc)
    # Days ahead, a time to the minute would promise more than the pace can tell.
    far = forecast.runs_out_at - now > timedelta(hours=24)
    return f"runs out around {clock_text(forecast.runs_out_at, now, 60 if far else 5)}"


def forecast_text(forecast: Optional[Forecast], now: Optional[datetime] = None) -> str:
    """One sentence for the Overview."""
    if forecast is None:
        return ""
    return f"At this pace: {runs_out_text(forecast, now) or f'about {forecast.at_reset}% used at the reset'}"


def has_chart(points: tuple[Point, ...]) -> bool:
    """A chart needs a shape: several readings and a visible rise."""
    return len(points) >= MIN_CHART_POINTS and points[-1].percent - points[0].percent >= MIN_RISE


def nearest_point(points: tuple[Point, ...], fraction: float) -> Point:
    """The reading closest to a horizontal position, 0 at the window start and 1 at its reset."""
    last = points[-1]
    moment = last.start + last.length * max(0.0, min(1.0, fraction))
    return min(points, key=lambda point: abs(point.at - moment))


def chart_svg(
    points: tuple[Point, ...],
    forecast: Optional[Forecast],
    colors: dict[str, str],
    width: int,
    height: int,
) -> str:
    """Usage from the start of the window to its reset, 0 to 100%, without text.

    The solid line is what was read and the dashed one is the current pace
    carried on. Labels belong to the caller, which knows the desktop font.
    """
    last = points[-1]
    pad = 6  # room for the end dot
    seconds = last.length.total_seconds()

    def spot(moment: datetime, percent: float) -> tuple[float, float]:
        done = max(0.0, min(1.0, (moment - last.start).total_seconds() / seconds))
        return round(pad + done * (width - 2 * pad), 1), round(height - pad - percent / 100 * (height - 2 * pad), 1)

    line = [spot(point.at, point.percent) for point in points]
    path = " L".join(f"{x} {y}" for x, y in line)
    end_x, end_y = line[-1]
    base = height - pad
    parts = [
        f'<path d="M{pad} {y + 0.5} H{width - pad}" stroke="{colors["border"]}" stroke-width="1"/>'
        for y in (pad, height // 2, base)
    ]
    parts.append(
        f'<path d="M{line[0][0]} {base} L{path} L{end_x} {base} Z" fill="{colors["accent"]}" fill-opacity="0.12"/>'
    )
    if forecast:
        x, y = spot(forecast.runs_out_at or forecast.resets_at, forecast.at_reset)
        color = colors["critical" if forecast.runs_out_at else "muted"]
        parts.append(
            f'<path d="M{end_x} {end_y} L{x} {y}" stroke="{color}" stroke-width="2"'
            ' stroke-dasharray="4 4" stroke-linecap="round" fill="none"/>'
        )
    parts.append(
        f'<path d="M{path}" stroke="{colors["accent"]}" stroke-width="2"'
        ' stroke-linejoin="round" stroke-linecap="round" fill="none"/>'
    )
    parts.append(
        f'<circle cx="{end_x}" cy="{end_y}" r="4" fill="{colors["accent"]}"'
        f' stroke="{colors["surface"]}" stroke-width="2"/>'
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}"'
        f' viewBox="0 0 {width} {height}">{"".join(parts)}</svg>'
    )
