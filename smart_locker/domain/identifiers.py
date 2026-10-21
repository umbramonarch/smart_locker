# =============================================================================
# File: smart_locker/domain/identifiers.py
# Description: Pure helpers that canonicalise the PM number join key.
# Project: smart_locker
# Notes: Domain layer. No imports from database, sync, services, or api.
# =============================================================================

from typing import Any


def normalize_pm(value: Any) -> str:
    """Canonical PM text: strip, drop Excel ``1001.0`` float tails.

    Args:
        value: Raw Excel or SQLite PM cell.

    Returns:
        Stripped PM string, integer-valued floats without ``.0``.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).strip()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value == int(value):
            return str(int(value))
        return str(value).strip()
    text = str(value).strip()
    if text.endswith(".0"):
        head = text[:-2]
        if head.isdigit() or (head.startswith("-") and head[1:].isdigit()):
            return head
    return text


def pm_match_key(value: Any) -> str:
    """Case-folded join key for Inventory / write-back / import.

    Args:
        value: Raw PM cell or SQLite ``pm_number``.

    Returns:
        ``normalize_pm`` then ``casefold``.
    """
    return normalize_pm(value).casefold()
