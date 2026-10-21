# =============================================================================
# File: smart_locker/domain/dates.py
# Description: Pure date parsing helpers for catalog cells and calibration values.
# Project: smart_locker
# Notes: Domain layer. No imports from database, sync, services, or api.
# =============================================================================

from datetime import date, datetime
from typing import Any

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
