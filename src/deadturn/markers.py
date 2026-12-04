"""Marker rules: the last non-empty line of a final assistant message -> (marker, due). Adapter side."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

DEFAULT_RULES: tuple[tuple[str, str], ...] = (
    (r"^Stop:\s*done\b", "done"),
    (r"^Stop:\s*waiting until (\d\d):(\d\d)", "wait_until"),
    (r"^Stop:\s*(waiting|blocked|needs)\b", "wait"),
)


def last_line(text: str | None) -> str:
    for line in reversed((text or "").splitlines()):
        if line.strip():
            return line.strip()
    return ""


def next_clock(t: float, hh: int, mm: int, tz: dt.tzinfo | None = None) -> float:
    """The first local time HH:MM strictly after t."""
    now = dt.datetime.fromtimestamp(t, tz).astimezone(tz)
    due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if due.timestamp() <= t:
        due += dt.timedelta(days=1)
    return due.timestamp()


def apply_markers(text: str | None, t: float, rules: Any = DEFAULT_RULES, require_marker: bool = False,
                  tz: dt.tzinfo | None = None) -> tuple[str, float | None]:
    """DESIGN 7.2 / 8.1. No rule matched: `done`, or `none` under require_marker."""
    line = last_line(text)
    for pattern, marker in rules:
        m = re.search(pattern, line)
        if not m:
            continue
        if marker == "wait_until":
            try:
                return "wait_until", next_clock(t, int(m.group(1)), int(m.group(2)), tz)
            except (IndexError, ValueError, TypeError):
                return "wait", None
        return marker, None
    return ("none" if require_marker else "done"), None
