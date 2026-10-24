# =============================================================================
# File: smart_locker/domain/dates.py
# Description: Pure date helpers — sheet-cell date parsing, calibration due
#              date normalisation, and the process-wide UTC clock hook.
# Project: smart_locker
# Notes: Domain layer. No imports from database, sync, services, or api.
#        The clock hook lets lower layers (database SQLAlchemy row defaults)
#        read the browser-synced clock registered by services.time_sync
#        without database ever importing services.
# =============================================================================

from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

# --- Process-wide UTC clock hook -------------------------------------------
# None = plain system clock. services.time_sync installs its offset-corrected
# now_utc() here at import time so the database layer follows the synced time.
_utc_clock: Callable[[], datetime] | None = None


def set_utc_clock(clock: Callable[[], datetime] | None) -> None:
    """Install or clear the process-wide UTC clock provider.

    ``services.time_sync`` registers its synced ``now_utc()`` here so the
    database layer (which must not import services) reads the browser-synced
    clock through :func:`utc_now`. Passing ``None`` restores the plain
    system clock.

    Args:
        clock: Zero-argument callable returning a timezone-aware UTC
            datetime, or None to fall back to ``datetime.now(timezone.utc)``.
    """
    global _utc_clock
    _utc_clock = clock


def utc_now() -> datetime:
    """Return the current UTC time as a timezone-aware datetime.

    Uses the installed clock provider when one is registered (the
    browser-synced clock), otherwise the plain system clock.

    Returns:
        datetime: Current UTC time, timezone-aware.
    """
    if _utc_clock is not None:
        return _utc_clock()
    return datetime.now(timezone.utc)


# --- Sheet date parsing ------------------------------------------------------

_SHEET_DATE_FORMATS = ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y")


def parse_date(value: Any) -> date | None:
    """Parse a date from an Excel cell value (datetime object or string).

    Handles native ``datetime``/``date`` objects (common in openpyxl) and
    string values in DD.MM.YYYY, YYYY-MM-DD, or DD/MM/YYYY format.

    Args:
        value: Cell value from openpyxl — may be datetime, date, str, or None.

    Returns:
        A ``date`` object, or None if the value is empty or unparseable.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in _SHEET_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_calibration_due(value: date | datetime | str | None) -> date | None:
    """Normalise a calibration due value to ``date``.

    Args:
        value: ``date``, ``datetime`` (``.date()`` applied), ISO string, a
            sheet-style string (DD.MM.YYYY, DD/MM/YYYY), or None.

    Returns:
        The due date, or None when absent or unparseable.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
        return parse_date(text)
    return None
