"""Calendar date parsing, validation, and exact calendar age computation.

Design policy:
- All dates across patients, conditions, medications, and observations are
  normalized to ISO-8601 calendar dates (`YYYY-MM-DD`).
- For timestamp columns (e.g. `2012-05-06T08:57:56Z`), we validate the time
  component and preserve the literal calendar date as written in the source
  files (no local timezone conversion), per the clinical cohort specification.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

from clinical_platform.config import MAX_PLAUSIBLE_DATE, MIN_PLAUSIBLE_DATE

_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|([+-])(\d{2}):?(\d{2}))?$"
)


@dataclass(frozen=True, slots=True)
class DateParseResult:
    """Result of parsing and validating a date or timestamp field."""

    value: date | None
    error_code: str | None = None
    reason: str | None = None
    was_timestamp: bool = False


@lru_cache(maxsize=65536)
def parse_calendar_date(raw: str | None, *, required: bool = True) -> DateParseResult:
    """Parse a raw date/timestamp string into a validated calendar date."""
    if raw is None:
        text = ""
    else:
        text = raw.strip()

    if not text:
        if required:
            return DateParseResult(None, "MISSING_REQUIRED_DATE", "Required date field is blank")
        return DateParseResult(None, None, None, False)

    was_timestamp = False
    match = _DATE_ONLY_RE.match(text)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    else:
        ts_match = _ISO_TS_RE.match(text)
        if not ts_match:
            return DateParseResult(
                None,
                "MALFORMED_DATE",
                "Value does not match ISO-8601 date or timestamp format",
            )
        was_timestamp = True
        year, month, day = int(ts_match.group(1)), int(ts_match.group(2)), int(ts_match.group(3))
        hour, minute, second = int(ts_match.group(4)), int(ts_match.group(5)), int(ts_match.group(6))
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return DateParseResult(
                None,
                "INVALID_TIMESTAMP",
                "Timestamp contains an out-of-range clock time",
                was_timestamp=True,
            )
        if ts_match.group(7) is not None:
            tz_hour, tz_min = int(ts_match.group(8)), int(ts_match.group(9))
            if tz_hour > 14 or tz_min > 59 or (tz_hour == 14 and tz_min > 0):
                return DateParseResult(
                    None,
                    "INVALID_TIMESTAMP",
                    "Timestamp contains an invalid UTC timezone offset",
                    was_timestamp=True,
                )

    try:
        parsed = date(year, month, day)
    except ValueError:
        return DateParseResult(
            None,
            "INVALID_CALENDAR_DATE",
            "Date components do not form a valid Gregorian calendar date",
            was_timestamp=was_timestamp,
        )

    if parsed < MIN_PLAUSIBLE_DATE or parsed > MAX_PLAUSIBLE_DATE:
        return DateParseResult(
            None,
            "IMPLAUSIBLE_DATE",
            f"Date falls outside plausible clinical bounds ({MIN_PLAUSIBLE_DATE}..{MAX_PLAUSIBLE_DATE})",
            was_timestamp=was_timestamp,
        )

    return DateParseResult(parsed, None, None, was_timestamp=was_timestamp)


def exact_age_years(birth_date: date, event_date: date) -> int:
    """Compute exact completed calendar years between birth_date and event_date."""
    return (
        event_date.year
        - birth_date.year
        - ((event_date.month, event_date.day) < (birth_date.month, birth_date.day))
    )
