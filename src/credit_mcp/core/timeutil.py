"""Timestamps: ISO-8601 UTC with a ``Z`` suffix and millisecond precision (CONTRACTS "Conventions")."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_ts(value: object) -> datetime | None:
    """Parse an ISO timestamp (``Z`` or offset, any fractional precision). Returns None on failure."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_HMS = re.compile(r"^\s*(?:(\d+)[-:])?(\d+):(\d+)(?::(\d+))?\s*$")


def parse_hms(value: object) -> float | None:
    """Parse ``HH:MM:SS`` / ``MM:SS`` / ``D-HH:MM:SS`` / ``D:HH:MM:SS`` durations into seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d, _, s = s.partition("-")
        try:
            days = int(d)
        except ValueError:
            return None
    parts = s.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 4:
        days += int(nums[0])
        nums = nums[1:]
    total = 0.0
    for n in nums:
        total = total * 60 + n
    return days * 86400 + total


def num(value: object) -> float | None:
    """A number or a numeric string as a float; None for anything else (bools included)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def fmt_hms(seconds: float | None, with_seconds: bool = False) -> str | None:
    if seconds is None:
        return None
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if with_seconds else f"{h:02d}:{m:02d}"


def age_s(then: datetime | None, now: datetime) -> float | None:
    if then is None:
        return None
    return (now - then).total_seconds()


__all__ = ["Clock", "utcnow", "iso", "parse_ts", "parse_hms", "fmt_hms", "age_s", "timedelta", "timezone"]
