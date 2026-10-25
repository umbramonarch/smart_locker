"""
File: owner_edit.py
Description: SQLite-first owner/borrower editing for locker devices and
             Excel-only Location editing for non-locker catalog PMs.
             Locker PMs update SQLite first (auto-creating a cardless user
             when needed and logging borrow/return transactions) and mirror
             Location to the catalog Excel.
Project: smart_locker/services
Notes: Used by both POST /api/dashboard/owner and
       POST /api/admin/devices/{device_id}/owner.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from config.settings import in_locker_token
from smart_locker.database.models import Device, DeviceStatus
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.services.calibration import calibration_fields
from smart_locker.services.locker_service import USER_STATE_LOCK
from smart_locker.sync.location_writeback import (
    discard_pending_cleared_pm,
    schedule_write_location,
    write_location_value,
)
from smart_locker.sync.source_import import is_in_locker_location

logger = logging.getLogger(__name__)


class OwnerEditError(Exception):
    """Base for owner-edit failures the API maps to HTTP errors."""


class CatalogUnavailable(OwnerEditError):
    """Source Excel is missing, locked, or unreadable."""


class UnknownPm(OwnerEditError):
    """The PM is not a row in the catalog Excel."""


class InvalidOwnerRequest(OwnerEditError):
    """PM number was empty or owner name was invalid."""


class LockerOwned(OwnerEditError):
    """Kept for backwards import compatibility; locker PMs are now supported."""


@dataclass(frozen=True)
class OwnerEditResult:
    """Outcome of one dashboard or admin owner change."""

    pm_number: str
    owner: str
    locker: bool
    device_id: int | None = None
    status: str | None = None


def _is_return_to_locker(name: str) -> bool:
    """Return True when ``name`` clears the borrower and marks the device available."""
    if not name:
        return True
    if name.lower() in {"available", "in locker"}:
        return True
    return is_in_locker_location(name)


def owner_choices(session: Session) -> list[str]:
    """Names for the dashboard and kiosk admin owner dropdown.

    Registered users, then registrant names. In-locker tokens (such as
    ``Locker``) are excluded because the UI provides a dedicated
    mark-available / return-to-locker action.
    Case-insensitive duplicates keep the first spelling.

    Args:
        session: Active database session.

    Returns:
        Display names suitable for a ``<datalist>`` or owner picker.
    """
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        text = (raw or "").strip()
        if not text or _is_return_to_locker(text):
            return
        key = text.lower()
        if key in seen:
            return
        seen.add(key)
        names.append(text)

    for user in UserRepository.list_all(session):
        if user.is_active:
            _add(user.display_name)
    for registrant in RegistrantRepository.get_all(session):
        _add(registrant.display_name)
    return names


def _apply_locker_owner_sqlite(
    session: Session,
    device: Device,
    name: str,
    *,
    performed_by_id: int | None = None,
) -> tuple[str, str]:
    """Mutate and commit SQLite state for a locker device owner change.

    Returns:
        tuple[str, str]: ``(effective_owner, excel_location)``.
    """
    with USER_STATE_LOCK:
        session.refresh(device)
        if _is_return_to_locker(name):
            if (
                device.status == DeviceStatus.BORROWED
                and device.current_borrower_id is not None
            ):
                TransactionRepository.log_return(
                    session,
                    device.current_borrower_id,
                    device.id,
                    notes="returned to locker via admin",
                    performed_by_id=performed_by_id,
                )
            DeviceRepository.return_device(session, device)
            effective_owner = ""
            excel_location = in_locker_token()
        else:
            user = UserRepository.find_by_display_name(session, name)
            if user is None:
                user = UserRepository.create(
                    session,
                    display_name=name,
                    uid_hmac=None,
                    encrypted_card_uid=None,
                    role="user",
                )
            elif not user.is_active:
                if user.uid_hmac is not None:
                    raise InvalidOwnerRequest(
                        f"User '{user.display_name}' was removed; reactivate or permanently delete them in Dashboard Admin first."
                    )
                user.is_active = True
                session.flush()

            if (
                device.status != DeviceStatus.BORROWED
                or device.current_borrower_id != user.id
            ):
                if (
                    device.status == DeviceStatus.BORROWED
                    and device.current_borrower_id is not None
                    and device.current_borrower_id != user.id
                ):
                    TransactionRepository.log_return(
                        session,
                        device.current_borrower_id,
                        device.id,
                        notes="owner changed via admin",
                        performed_by_id=performed_by_id,
                    )
                cal = calibration_fields(device.calibration_due)
                cal_state = cal["calibration_state"]
                cal_warn = cal["calibration_warning"]
                borrow_notes = "assigned via admin"
                if cal_state in ("due", "overdue") and cal_warn:
                    borrow_notes = f"{borrow_notes}; {cal_warn}"
                DeviceRepository.borrow(session, device, user.id)
                TransactionRepository.log_borrow(
                    session,
                    user.id,
                    device.id,
                    notes=borrow_notes,
                    performed_by_id=performed_by_id,
                )
            effective_owner = user.display_name
            excel_location = user.display_name

        session.flush()
        try:
            session.commit()
        except Exception:
            session.rollback()
            raise

    return effective_owner, excel_location


def _mirror_locker_location(
    source_path: str | Path,
    pm_number: str,
    excel_location: str,
) -> None:
    """Mirror a committed locker Location to Excel with scheduled retry fallback."""
    path = (
        Path(source_path)
        if source_path and str(source_path).strip()
        else None
    )
    if path is not None:
        written = write_location_value(path, pm_number, excel_location)
        if written.error:
            logger.warning(
                "Locker owner SQLite committed for %s, but Excel write-back reported %s; scheduling retry.",
                pm_number,
                written.error,
            )
            schedule_write_location()
    else:
        schedule_write_location()


def _set_locker_device_owner(
    session: Session,
    source_path: str | Path,
    device: Device,
    name: str,
    *,
    performed_by_id: int | None = None,
) -> OwnerEditResult:
    """Update SQLite owner for a locker device and mirror Location to Excel."""
    effective_owner, excel_location = _apply_locker_owner_sqlite(
        session,
        device,
        name,
        performed_by_id=performed_by_id,
    )
    _mirror_locker_location(source_path, device.pm_number, excel_location)

    logger.info(
        "Locker owner updated: %s -> %s (status=%s).",
        device.pm_number,
        effective_owner or in_locker_token(),
        device.status.value,
    )
    return OwnerEditResult(
        pm_number=device.pm_number,
        owner=effective_owner,
        locker=True,
        device_id=device.id,
        status=device.status.value,
    )


def set_owner(
    session: Session,
    source_path: str | Path,
    pm_number: str,
    owner: str,
    *,
    performed_by_id: int | None = None,
) -> OwnerEditResult:
    """Change owner / Location for a locker device (SQLite-first) or catalog PM (Excel).

    Args:
        session: Active database session.
        source_path: Path to ``device-list.xlsx``.
        pm_number: Equipment number to match in SQLite and/or Excel.
        owner: New owner / location text (registered user, registrant, free text,
               or blank / ``"Locker"`` to return a locker device to available).
        performed_by_id: Optional admin user id performing the change.

    Returns:
        OwnerEditResult (``locker=True`` for locker devices, ``False`` for catalog-only).

    Raises:
        InvalidOwnerRequest: Empty PM number or owner name over 100 characters.
        CatalogUnavailable: Non-locker PM when workbook is missing, locked, or unreadable.
        UnknownPm: Non-locker PM is not in the catalog sheet.
    """
    pm = (pm_number or "").strip()
    if not pm:
        raise InvalidOwnerRequest("PM number is required.")
    name = (owner or "").strip()
    if len(name) > 100:
        raise InvalidOwnerRequest(
            "Owner name must be 100 characters or fewer."
        )

    device = DeviceRepository.find_by_pm(session, pm)
    if device is not None:
        return _set_locker_device_owner(
            session,
            source_path,
            device,
            name,
            performed_by_id=performed_by_id,
        )

    path = Path(source_path) if source_path else None
    if path is None or not str(source_path).strip():
        raise CatalogUnavailable("Catalog Excel is not configured.")

    written = write_location_value(path, pm, name)
    if written.error:
        raise CatalogUnavailable(
            "Catalog Excel is not available."
            if written.error in ("missing", "unconfigured", "unavailable")
            else f"Catalog Excel could not be written ({written.error})."
        )
    if written.skipped and written.written == 0 and written.unchanged == 0:
        raise UnknownPm(f"{pm} is not in the catalog Excel.")

    # write_location_value already dropped any queued deleted-device clear
    # for this PM under the writer lock on success; repeat it here as a
    # no-op safety net so the stale clear can never overwrite the new owner
    # on a later scheduled write-back.
    discard_pending_cleared_pm(pm)

    logger.info("Dashboard owner: %s → %s.", pm, name)
    return OwnerEditResult(pm_number=pm, owner=name, locker=False)
