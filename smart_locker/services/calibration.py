"""
File: calibration.py
Description: Calibration due-date state for the catalog. Pure date math: a
             badge ("due soon") inside the warning window, and a warning
             notification on the due date and after (loans are not blocked).
             A return is never blocked.
Project: smart_locker/services
Notes: ``Device.calibration_due`` is a ``date``; JSON rows carry an ISO
       string. Both are accepted — an unparseable value counts as no date.
"""

import logging
from datetime import date, datetime
from typing import Any, Literal

from config.settings import calibration_warn_days
from smart_locker.domain.dates import parse_calibration_due
from smart_locker.services.time_sync import today_local

logger = logging.getLogger(__name__)

CalibrationState = Literal["ok", "due_soon", "due", "overdue"]


def _today() -> date:
    """The reference date (browser-synced clock) — the patch point tests freeze."""
    return today_local()


def _as_date(due: date | datetime | str | None) -> date | None:
    """Normalise a calibration due value to ``date``.

    Args:
        due: ``date``, ``datetime`` (``.date()`` applied), ISO string
            (``date.fromisoformat``), or None.

    Returns:
        The due date, or None when absent or unparseable.
    """
    return parse_calibration_due(due)


def _evaluate(
    due: date | datetime | str | None,
    today: date | None = None,
    warn_days: int | None = None,
) -> tuple[date | None, int | None, CalibrationState | None, str | None]:
    """Single-pass calibration evaluation resolving date, days left, state, and warning.

    Args:
        due: Calibration due value (date/datetime/ISO string) or None.
        today: Reference date; defaults to the synced today (``_today()``).
        warn_days: Pre-fetched due-soon warning window in days; defaults to
            ``calibration_warn_days()``.

    Returns:
        tuple: ``(d, n, state, warning)``.
    """
    ref_today = today or _today()
    d = _as_date(due)
    if d is None:
        return (None, None, None, None)

    n = (d - ref_today).days
    if n < 0:
        state: CalibrationState = "overdue"
        warning = f"Warning: Calibration is overdue by {-n} day(s) (due {d.isoformat()})."
    elif n == 0:
        state = "due"
        warning = f"Warning: Calibration is due today ({d.isoformat()})."
    else:
        threshold = calibration_warn_days() if warn_days is None else warn_days
        if n <= threshold:
            state = "due_soon"
            warning = f"Note: Calibration is due in {n} day(s) ({d.isoformat()})."
        else:
            state = "ok"
            warning = None

    return (d, n, state, warning)


def calibration_snapshot() -> tuple[date, int]:
    """Snapshot ``(today, warn_days)`` once for batch feed serialization.

    Returns:
        tuple: ``(_today(), calibration_warn_days())``.
    """
    return (_today(), calibration_warn_days())


def days_left(
    due: date | datetime | str | None,
    today: date | None = None,
) -> int | None:
    """Days until the calibration date (negative when overdue).

    Args:
        due: Calibration due value (date/datetime/ISO string) or None.
        today: Reference date; defaults to the synced today (``_today()``).

    Returns:
        ``(due - today).days``, or None when there is no usable date.
    """
    _, n, _, _ = _evaluate(due, today)
    return n


def calibration_state(
    due: date | datetime | str | None,
    today: date | None = None,
) -> CalibrationState | None:
    """Classify a calibration date against the warn window.

    Args:
        due: Calibration due value (date/datetime/ISO string) or None.
        today: Reference date; defaults to the synced today (``_today()``).

    Returns:
        ``"overdue"`` when due < today, ``"due"`` when due == today,
        ``"due_soon"`` when due is within ``calibration_warn_days()``,
        ``"ok"`` beyond that, or None when there is no usable date.
    """
    _, _, state, _ = _evaluate(due, today)
    return state


def calibration_warning_message(
    due: date | datetime | str | None,
    today: date | None = None,
) -> str | None:
    """Warning or note message when calibration is due, overdue, or due soon, else None.

    Args:
        due: Calibration due value (date/datetime/ISO string) or None.
        today: Reference date; defaults to the synced today (``_today()``).

    Returns:
        A warning or note string, or None when calibration is ok or unset.
    """
    _, _, _, warning = _evaluate(due, today)
    return warning


def borrow_block_reason(
    due: date | datetime | str | None,
    today: date | None = None,
) -> str | None:
    """Compatibility shim for legacy calibration borrow checks (always None).

    Calibration due or overdue no longer refuses a borrow or transfer; warnings
    are emitted via ``calibration_warning_message`` instead.

    Args:
        due: Calibration due value (date/datetime/ISO string) or None.
        today: Reference date; defaults to the synced today (``_today()``).

    Returns:
        Always None.
    """
    return None


def calibration_fields(
    due: date | datetime | str | None,
    today: date | None = None,
    warn_days: int | None = None,
) -> dict[str, Any]:
    """API payload fields for one device's calibration state.

    Args:
        due: Calibration due value (date/datetime/ISO string) or None.
        today: Reference date; defaults to the synced today (``_today()``).
        warn_days: Pre-fetched due-soon warning window in days; defaults to
            ``calibration_warn_days()``.

    Returns:
        dict: ``{"calibration_state": ..., "calibration_days_left": ..., "calibration_warning": ...}``.
    """
    _, n, state, warning = _evaluate(due, today, warn_days)
    return {
        "calibration_state": state,
        "calibration_days_left": n,
        "calibration_warning": warning,
    }


# Legacy alias. ``calibration_info(due, today=None)`` defaults ``today`` to
# ``_today()`` (the browser-synced date) via ``_evaluate`` when today is None.
calibration_info = calibration_fields

