"""Time formatting and parsing: ISO stamps, human durations, "3 minutes ago".

The corpus had 128 functions that touched ``datetime``/``strftime`` across 32 apps,
and most of the repeats were the same three: an ISO timestamp for a log line, a
``"1h 2m"`` label for a progress panel, and a relative age for a file listing.
``strftime("%Y-%m-%d %H:%M:%S")`` was spelled at least four different ways, two of
them wrong for sorting.

Nothing here touches the filesystem or the clock unless asked to; the functions that
do (``now_iso``, ``file_age``, ``ago``) take the current time from ``time.time()`` so
they are easy to reason about.
"""
from __future__ import annotations

import datetime as _dt
import os
import time
from pathlib import Path

__all__ = ["now_iso", "parse_iso", "human_duration", "parse_duration", "ago",
           "file_age", "format_clock"]

_DURATION_PART = None       # compiled lazily; keeps import cheap


def now_iso(*, utc: bool = True) -> str:
    """An ISO-8601 timestamp that sorts lexicographically (``2026-10-30T11:20:00+00:00``).

    >>> len(now_iso())
    25
    """
    moment = _dt.datetime.now(_dt.timezone.utc if utc else None)
    return moment.isoformat(timespec="seconds")


def parse_iso(value: str | None) -> _dt.datetime | None:
    """Parse an ISO-8601 string (with or without ``Z``); None if it is not one.

    >>> parse_iso("2026-10-30T11:20:00Z").year
    2026
    >>> parse_iso("not a date") is None
    True
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return _dt.datetime.fromisoformat(text)
    except ValueError:
        return None


def _human(seconds: float, *, short: bool) -> str:
    seconds = abs(float(seconds))
    if seconds == 0:
        return "0s"
    if seconds < 1:
        milliseconds = int(round(seconds * 1000))
        return f"{milliseconds}ms" if short else f"{milliseconds} ms"
    if seconds < 60:
        if short:
            return f"{seconds:.1f}s" if seconds < 10 else f"{int(round(seconds))}s"
        if seconds < 10:
            return "1 second" if round(seconds, 1) == 1.0 else f"{seconds:.1f} seconds"
        whole = int(round(seconds))
        return "1 second" if whole == 1 else f"{whole} seconds"
    parts: list[str] = []
    for unit, size, label in (("d", 86400, "day"), ("h", 3600, "hour"),
                              ("m", 60, "minute"), ("s", 1, "second")):
        if seconds >= size or (unit == "s" and not parts):
            count = int(seconds // size)
            seconds -= count * size
            if short:
                parts.append(f"{count}{unit}")
            else:
                parts.append(f"{count} {label}{'s' if count != 1 else ''}")
            if len(parts) == 2:
                break
    return ("" if short else " ").join(parts) if parts else "0s"


def human_duration(seconds: float, *, short: bool = False) -> str:
    """A compact human duration: ``"1h 2m"``, ``"3.4s"``, ``"2 days"``.

    At most two units are shown — a progress panel has no room for
    ``"0 days 0 hours 3 minutes 12 seconds"``.  ``short=True`` gives ``1h2m`` and
    ``340ms`` for tight UI.

    >>> human_duration(3725)
    '1 hour 2 minutes'
    >>> human_duration(3725, short=True)
    '1h2m'
    >>> human_duration(0.25)
    '250 ms'
    """
    return _human(seconds, short=short)


def parse_duration(text: str | float | int) -> float:
    """Parse ``"1h30m"``, ``"90s"``, ``"250ms"``, ``"2d"`` into seconds.

    A bare number is taken as seconds.  Raises ``ValueError`` on anything else, so a
    typo in a settings field is reported instead of silently becoming zero.

    >>> parse_duration("1h30m")
    5400.0
    >>> parse_duration("250ms")
    0.25
    >>> parse_duration(45)
    45.0
    """
    global _DURATION_PART
    if isinstance(text, (int, float)):
        return float(text)
    raw = str(text).strip().lower().replace(" ", "")
    if not raw:
        raise ValueError("empty duration")
    if raw.replace(".", "", 1).isdigit():
        return float(raw)
    if _DURATION_PART is None:
        import re
        _DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d|w)")
    units = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    total = 0.0
    position = 0
    for match in _DURATION_PART.finditer(raw):
        if match.start() != position:
            raise ValueError(f"cannot parse duration {text!r}")
        total += float(match.group(1)) * units[match.group(2)]
        position = match.end()
    if position != len(raw):
        raise ValueError(f"cannot parse duration {text!r}")
    return total


def ago(when: float | _dt.datetime | str | None, *, now: float | None = None) -> str:
    """A relative label for a timestamp: ``"3 minutes ago"``, ``"just now"``.

    Future timestamps read ``"in 2 hours"``; accepts an epoch float, a datetime or an
    ISO string, and returns ``""`` for anything unparseable.

    >>> ago(1_000_000, now=1_000_030)
    '30 seconds ago'
    >>> ago(1_000_060, now=1_000_000)
    'in 1 minute'
    """
    moment: float | None
    if isinstance(when, (int, float)):
        moment = float(when)
    elif isinstance(when, _dt.datetime):
        moment = when.timestamp()
    else:
        parsed = parse_iso(when)
        moment = parsed.timestamp() if parsed else None
    if moment is None:
        return ""
    delta = (time.time() if now is None else now) - moment
    if abs(delta) < 5:
        return "just now"
    label = human_duration(abs(delta), short=False)
    return f"in {label}" if delta < 0 else f"{label} ago"


def file_age(path: str | os.PathLike) -> float | None:
    """Seconds since ``path`` was modified, or None if it does not exist."""
    try:
        return max(0.0, time.time() - Path(path).expanduser().stat().st_mtime)
    except OSError:
        return None


def format_clock(seconds: float, *, show_hours: bool | None = None) -> str:
    """``m:ss`` (or ``h:mm:ss``) for a media duration; negative clamps to zero.

    >>> format_clock(75)
    '1:15'
    >>> format_clock(3725)
    '1:02:05'
    """
    total = max(0, int(round(float(seconds))))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours or (show_hours and total >= 600):
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
