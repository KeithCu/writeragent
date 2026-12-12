# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Pure helpers for Calc date/time LLM wire contract (gate, preserve, elapsed, format runs).

No UNO imports — unit-testable. See docs/calc/date-time-handling.md.
Duration parse is integer H/M/S day-serial arithmetic; emit is a thin hours-may-exceed-24 formatter
so the wire stays ``PT30H`` rather than ``P1DT6H``.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, TypeAlias

# Per-cell format decision before/after S25 empty resolve.
# ``"empty"`` is input-only; resolved rows use None for an unbridged hole.
FormatDecision: TypeAlias = tuple[str, int | None] | str | None
ApplyRun: TypeAlias = tuple[int, int, int]  # c0, c1, key (inclusive, relative)
ApplyRect: TypeAlias = tuple[int, int, int, int, int]  # r0, r1, c0, c1, key

# Bracketed elapsed unit: one letter repeated ([H], [HH], [HHH], [MM], localized [TT]).
# Color/modifier brackets ([RED], [NatNum1]) mix letters, so they do not match.
_ELAPSED_BRACKET_RE = re.compile(r"\[([A-Za-z])\1*\]")

_DATE_PART = r"([0-9]{4})-(0?[1-9]|1[0-2])-(0?[1-9]|[12][0-9]|3[01])"
_TIME_PART = r"([01][0-9]|2[0-3]):([0-5][0-9])(?::([0-5][0-9]))?"
_DATE_RE = re.compile(rf"^{_DATE_PART}$")
_TIME_RE = re.compile(rf"^{_TIME_PART}$")
_DATETIME_RE = re.compile(rf"^{_DATE_PART}[T ]{_TIME_PART}$")
# Strict time-only duration: PT + integer H/M/S (ASCII, <=6 digits each); no Y/M/W/D, fractions, sign.
_DURATION_RE = re.compile(r"^PT(?=[0-9]{1,6}[HMS])(?:([0-9]{1,6})H)?(?:([0-9]{1,6})M)?(?:([0-9]{1,6})S)?$")

_NUMBER_FORMAT_DEFINED = 1
_NUMBER_FORMAT_DATE = 2
_NUMBER_FORMAT_TIME = 4


def format_category_from_type(format_type: Any) -> str | None:
    """Map a UNO NumberFormat.Type to the date/time category exposed to tools."""
    try:
        base_type = int(format_type) & ~_NUMBER_FORMAT_DEFINED
    except (TypeError, ValueError):
        return None
    if base_type == (_NUMBER_FORMAT_DATE | _NUMBER_FORMAT_TIME):
        return "datetime"
    if base_type == _NUMBER_FORMAT_DATE:
        return "date"
    if base_type == _NUMBER_FORMAT_TIME:
        return "time"
    return None


def iso8601_from_serial(value: float, category: str, null_date: Any) -> str:
    """Convert a Calc day serial to ISO 8601 using the document's configured epoch."""
    base = datetime.datetime(int(null_date.Year), int(null_date.Month), int(null_date.Day))
    # Round to whole seconds so IEEE float noise does not leak as microseconds.
    converted = base + datetime.timedelta(seconds=round(float(value) * 86400.0))
    if category == "date":
        return converted.date().isoformat()
    if category == "time":
        # Clock times only. Elapsed formats (serials >= 1.0 under [HH]:…) are classified
        # as "duration" before this helper and emit via iso_duration_from_serial.
        # Calc TIME vs datetime edit/display heuristic:
        # https://lists.freedesktop.org/archives/libreoffice/2018-July/080606.html
        return converted.time().isoformat()
    if category == "datetime":
        return converted.isoformat(timespec="seconds")
    raise ValueError(f"Unsupported date/time format category: {category}")


def iso_duration_from_serial(serial: float) -> str:
    """Emit compact ``PTnHnMnS`` with hours allowed to exceed 24 (not ``P1DT6H``).

    Negative serials are out of scope for the wire contract (gate rejects ``-PT…``);
    raise rather than silently emitting a positive duration.
    """
    value = float(serial)
    if value < 0:
        raise ValueError(f"negative duration serial is out of scope: {serial!r}")
    total = round(value * 86400.0)
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = ["PT"]
    if hours:
        parts.append(f"{hours}H")
    if minutes:
        parts.append(f"{minutes}M")
    if seconds or not (hours or minutes):
        parts.append(f"{seconds}S")
    return "".join(parts)


def is_elapsed_format_string(format_string: object) -> bool:
    """True when FormatString uses a bracketed elapsed time unit (any locale letters)."""
    if not isinstance(format_string, str):
        return False
    return _ELAPSED_BRACKET_RE.search(format_string) is not None


def match_iso_temporal(text: str) -> str | None:
    """Return ``date`` / ``time`` / ``datetime`` if *text* matches the strict ISO gate.

    Shape filter only — calendar validity is left to Calc. Evaluate datetime
    before date before time so a T/space datetime is never classified as date.
    """
    val = text.strip()
    if _DATETIME_RE.match(val):
        return "datetime"
    if _DATE_RE.match(val):
        return "date"
    if _TIME_RE.match(val):
        return "time"
    return None


def parse_iso_temporal(text: str) -> datetime.date | datetime.datetime | datetime.time | None:
    """Parse a gated ISO date, time, or datetime string (including unpadded month/day).

    Returns ``None`` when *text* misses the gate or fails calendar validation
    (for example ``2026-02-30``).
    """
    val = text.strip()
    try:
        matched = _DATETIME_RE.match(val)
        if matched is not None:
            year, month, day, hour, minute, second = matched.groups()
            return datetime.datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
        matched = _DATE_RE.match(val)
        if matched is not None:
            year, month, day = matched.groups()
            return datetime.date(int(year), int(month), int(day))
        matched = _TIME_RE.match(val)
        if matched is not None:
            hour, minute, second = matched.groups()
            return datetime.time(int(hour), int(minute), int(second or 0))
    except ValueError:
        return None
    return None


def is_midnight_serial(serial: float) -> bool:
    """True when *serial* is an exact whole day at read-path one-second precision."""
    return round(float(serial) * 86400.0) % 86400 == 0


def match_iso_duration(text: str) -> bool:
    """True when *text* matches the strict PT duration wire gate (integer H/M/S only)."""
    return _DURATION_RE.match(text.strip()) is not None


def duration_serial_from_iso(text: str) -> float:
    """Parse a gated ``PT…`` string to a Calc day serial (integer H/M/S only)."""
    matched = _DURATION_RE.match(text.strip())
    if matched is None:
        raise ValueError(f"unsupported calendar duration: {text!r}")
    hours = int(matched.group(1) or 0)
    minutes = int(matched.group(2) or 0)
    seconds = int(matched.group(3) or 0)
    return (hours * 3600 + minutes * 60 + seconds) / 86400.0


def time_day_fraction(value: datetime.time | datetime.datetime) -> float:
    return (value.hour * 3600 + value.minute * 60 + value.second + value.microsecond / 1_000_000.0) / 86400.0


def datetime_serial(dt: datetime.date | datetime.datetime, null_dt: datetime.date) -> float:
    if isinstance(dt, datetime.datetime):
        days = (dt.date() - null_dt).days
        return float(days) + time_day_fraction(dt)
    return float((dt - null_dt).days)

_PRESERVE_TEMPORAL_DESTS: dict[str, tuple[str, ...]] = {
    "date": ("date", "datetime"),
    "time": ("time",),
    "duration": ("time",),  # S16: elapsed FormatString is still Type TIME
    "datetime": ("datetime",),
}
_COMPATIBLE_TEMPORAL_DESTS: dict[str, tuple[str, ...]] = {
    "date": ("date",),
    "time": ("time",),
    "duration": ("time",),
    "datetime": ("datetime", "date"),
}


def should_preserve_temporal_format(input_category: str, serial: float, dest_category: str | None) -> bool:
    """M1 preserve predicate: keep destination NumberFormat when category-compatible."""
    if dest_category in _PRESERVE_TEMPORAL_DESTS.get(input_category, ()):
        return True
    # S15: a date format keeps a datetime only when the serial is midnight.
    return input_category == "datetime" and dest_category == "date" and is_midnight_serial(serial)


def is_compatible_temporal_template(input_category: str, template_category: str | None, format_code: object | None = None) -> bool:
    """P1: whether a nearest-above NumberFormat may be inherited for this gated input.

    Stricter than M1 preserve: date does not inherit datetime (detect yields a
    date format so wire stays ``YYYY-MM-DD``); clock time does not inherit
    elapsed ``[HH]:…`` templates (those flip read enrichment to ``duration`` /
    ``PT…``). Duration inputs still accept any TIME template including elapsed.
    """
    # Elapsed FormatString is still UNO Type TIME; clock writes must not inherit it.
    return template_category in _COMPATIBLE_TEMPORAL_DESTS.get(input_category, ()) and not (
        input_category == "time" and is_elapsed_format_string(format_code)
    )


def resolve_s25_row_empties(row: list[FormatDecision]) -> list[FormatDecision]:
    """Join empty cells only when both adjacent non-empty coerced neighbors agree (S25)."""
    resolved: list[FormatDecision] = []
    n = len(row)
    for col_i, dec in enumerate(row):
        if dec != "empty":
            resolved.append(dec)
            continue
        left: FormatDecision = None
        right: FormatDecision = None
        for j in range(col_i - 1, -1, -1):
            if row[j] not in (None, "empty"):
                left = row[j]
                break
        for j in range(col_i + 1, n):
            if row[j] not in (None, "empty"):
                right = row[j]
                break
        if left is not None and left == right:
            resolved.append(left)
        else:
            resolved.append(None)
    return resolved


def horizontal_apply_runs(resolved_row: list[FormatDecision]) -> list[ApplyRun]:
    """Maximal contiguous ``(\"apply\", key)`` spans in a resolved row (relative cols)."""
    runs: list[ApplyRun] = []
    col_i = 0
    n = len(resolved_row)
    while col_i < n:
        dec = resolved_row[col_i]
        if not isinstance(dec, tuple) or dec[0] != "apply" or not isinstance(dec[1], int):
            col_i += 1
            continue
        key = dec[1]
        run_end = col_i
        while run_end + 1 < n and resolved_row[run_end + 1] == ("apply", key):
            run_end += 1
        runs.append((col_i, run_end, key))
        col_i = run_end + 1
    return runs


def merge_vertical_apply_rects(row_runs: list[list[ApplyRun]]) -> list[ApplyRect]:
    """Merge identical ``(c0, c1, key)`` spans across consecutive rows into 2D rects.

    A pending span extends only while the next row has that exact span. Preserve
    gaps, span mismatches, and key changes close the pending rect (S8).
    """
    # span (c0, c1, key) -> start_row
    pending: dict[ApplyRun, int] = {}
    rects: list[ApplyRect] = []

    def _close(span: ApplyRun, end_row: int) -> None:
        r0 = pending.pop(span)
        c0, c1, key = span
        rects.append((r0, end_row, c0, c1, key))

    for r, runs in enumerate(row_runs):
        current = set(runs)
        for span in list(pending):
            if span not in current:
                _close(span, r - 1)
        for span in current:
            if span not in pending:
                pending[span] = r

    last = len(row_runs) - 1
    for span in list(pending):
        _close(span, last)
    return rects


def coalesce_temporal_apply_rects(decisions: list[list[FormatDecision]]) -> list[ApplyRect]:
    """S25-resolve each row, find horizontal apply runs, then vertically merge."""
    resolved_rows = [resolve_s25_row_empties(row) for row in decisions]
    row_runs = [horizontal_apply_runs(r) for r in resolved_rows]
    return merge_vertical_apply_rects(row_runs)
