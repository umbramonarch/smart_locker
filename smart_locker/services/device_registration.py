"""
File: device_registration.py
Description: Admin Register Device — look up a PM in the catalog Excel,
             assign a unique locker slot, and insert one SQLite row. Sync never
             creates locker devices; this module is the only insert path.
Project: smart_locker/services
Notes: Unknown PM or a missing/locked workbook leaves the database unchanged.
       New rows start AVAILABLE. NFC bind is armed by the API after insert.
       DeviceRegistrationService.register_and_commit commits SQLite, then
       schedules Location write-back.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config.settings import asset_label, max_locker_slot
from smart_locker.database.models import Device, DeviceStatus
from smart_locker.database.repositories import DeviceRepository
from smart_locker.domain.identifiers import pm_match_key
from smart_locker.services.locker_service import USER_STATE_LOCK
from smart_locker.sync.inventory_reader import InventoryReadError, read_inventory
from smart_locker.sync.location_writeback import clear_deleted_device_location
from smart_locker.sync.source_import import CatalogReadError, lookup_catalog_by_pm

logger = logging.getLogger(__name__)


class CatalogUnavailable(Exception):
    """Source Excel is missing, locked, or unreadable (share down)."""


class UnknownPm(Exception):
    """The PM number is not in the catalog spreadsheet."""


class AlreadyRegistered(Exception):
    """This PM is already a locker device."""


class InvalidSlot(Exception):
    """Slot must be an integer >= 1."""


class SourcePathNotConfigured(Exception):
    """`SMART_LOCKER_SOURCE_EXCEL_PATH` is unset, so no catalog can be read."""


class DeviceNotFound(Exception):
    """The requested locker device ID does not exist in SQLite."""


def _cancel_pending_bind_for_device(device_id: int) -> bool:
    """Cancel any armed pending NFC tag bind for ``device_id``.

    Returns:
        True if an armed bind for ``device_id`` was cancelled, False otherwise.
    """
    ctx_mod = sys.modules.get("smart_locker.api.app_context")
    if ctx_mod is not None:
        ctx = getattr(ctx_mod, "context", None)
        lock = getattr(ctx_mod, "pending_state_lock", None)
        assign_fn = getattr(ctx_mod, "assign_pending_tag_bind", None)
        if ctx is not None and lock is not None and callable(assign_fn):
            with lock:
                pending = getattr(ctx, "pending_tag_bind", None)
                if pending is not None and getattr(pending, "device_id", None) == device_id:
                    assign_fn(ctx, None)
                    return True
    return False


def _broadcast_cancelled_bind() -> None:
    """Broadcast ``tag_bind_failed`` when a deleted device had an armed bind."""
    ctx_mod = sys.modules.get("smart_locker.api.app_context")
    if ctx_mod is not None:
        ctx = getattr(ctx_mod, "context", None)
        broadcast_fn = getattr(ctx, "broadcast_sse", None) if ctx is not None else None
        if callable(broadcast_fn):
            broadcast_fn(
                {
                    "event": "tag_bind_failed",
                    "reason": "Device was deleted.",
                }
            )


def _require_valid_slot(locker_slot: int) -> None:
    """Reject a non-positive or out-of-range slot.

    Slots are shared — several devices may sit in one cabinet slot — so this
    only validates the 1..MAX_LOCKER_SLOT range.

    Args:
        locker_slot: Requested cabinet number.

    Raises:
        InvalidSlot: locker_slot is not in 1..MAX_LOCKER_SLOT.
    """
    ceiling = max_locker_slot()
    if not isinstance(locker_slot, int) or locker_slot < 1 or locker_slot > ceiling:
        raise InvalidSlot(f"Slot must be between 1 and {ceiling}.")


def register_locker_device(
    session: Session,
    source_path: str,
    pm_number: str,
    locker_slot: int,
) -> Device:
    """Insert one locker device from the Excel catalog into a free slot.

    Args:
        session: Active database session.
        source_path: Path to ``device-list.xlsx``.
        pm_number: Equipment number to look up.
        locker_slot: Physical cabinet slot (>= 1; slots may be shared).

    Returns:
        The new Device row (AVAILABLE, no tag yet).

    Raises:
        CatalogUnavailable: Workbook missing, locked, or unreadable.
        UnknownPm: PM not in the sheet.
        AlreadyRegistered: PM already in SQLite.
        InvalidSlot: Slot is not in 1..MAX_LOCKER_SLOT.
    """
    pm = (pm_number or "").strip()
    if not pm:
        raise UnknownPm(f"{asset_label()} is empty.")

    existing = DeviceRepository.find_by_pm(session, pm)
    if existing is not None:
        raise AlreadyRegistered(f"{pm} is already in the locker.")

    _require_valid_slot(locker_slot)

    try:
        catalog = lookup_catalog_by_pm(source_path, pm)
    except CatalogReadError as e:
        raise CatalogUnavailable(str(e)) from e

    if catalog is None:
        raise UnknownPm(f"{asset_label()} '{pm}' was not found in the source Excel.")

    serial = catalog.serial_number
    if serial and DeviceRepository.find_by_serial(session, serial) is not None:
        logger.warning("Serial %s already in locker — omitting it for %s.", serial, pm)
        serial = None

    try:
        device = DeviceRepository.create(
            session,
            name=catalog.name,
            device_type=catalog.device_type,
            pm_number=catalog.pm_number,
            serial_number=serial,
            locker_slot=locker_slot,
            manufacturer=catalog.manufacturer,
            model=catalog.model,
            calibration_due=catalog.calibration_due,
            status=DeviceStatus.AVAILABLE.value,
        )
    except IntegrityError as e:
        session.rollback()
        # The only remaining unique keys on devices are pm_number, serial,
        # and tag_hmac — a duplicate PM race reports as already registered,
        # anything else surfaces as-is rather than masquerading as a slot
        # conflict (slots are shared and carry no constraint).
        if DeviceRepository.find_by_pm(session, pm) is not None:
            raise AlreadyRegistered(f"{pm} is already in the locker.") from e
        raise

    if catalog.model:
        for sib in DeviceRepository.find_by_model(session, catalog.model):
            if sib.id != device.id and sib.image_path:
                device.image_path = sib.image_path
                break

    logger.info(
        "Registered locker device %s (pm=%s, slot=%s).",
        device.name, device.pm_number, locker_slot,
    )
    return device


def set_locker_slot(session: Session, device: Device, locker_slot: int) -> Device:
    """Move an existing locker device to a different (possibly shared) slot.

    Args:
        session: Active database session.
        device: Locker device to move.
        locker_slot: New cabinet number.

    Returns:
        The same Device row.

    Raises:
        InvalidSlot: Slot is not in 1..MAX_LOCKER_SLOT.
    """
    _require_valid_slot(locker_slot)
    DeviceRepository.set_locker_slot(session, device, locker_slot)
    session.flush()
    logger.info("Moved %s (pm=%s) to slot %s.", device.name, device.pm_number, locker_slot)
    return device


class DeviceRegistrationService:
    """Catalog-backed device registration used by the admin endpoints."""

    @staticmethod
    def list_registerable_devices(session: Session) -> list[dict[str, str | None]]:
        """List catalog rows that are not yet locker devices.

        Rows whose PM differs from a registered one only by case or
        surrounding whitespace are hidden, matching
        ``DeviceRepository.find_by_pm``'s case-insensitive fallback.

        Args:
            session: Active database session.

        Returns:
            One dict per eligible row (``pm_number``, ``name``,
            ``manufacturer``, ``model``), sorted by name then PM.

        Raises:
            SourcePathNotConfigured: Source Excel path is unset.
            CatalogUnavailable: Workbook missing, locked, or unreadable.
        """
        from config.settings import SOURCE_EXCEL_PATH

        if not SOURCE_EXCEL_PATH:
            raise SourcePathNotConfigured("Source Excel path not configured.")

        try:
            rows = read_inventory(SOURCE_EXCEL_PATH)
        except InventoryReadError as e:
            raise CatalogUnavailable(str(e)) from e

        registered = DeviceRepository.get_all_registered_pms(session)
        return [
            {
                "pm_number": r.pm_number,
                "name": r.name,
                "manufacturer": r.manufacturer,
                "model": r.model,
            }
            for r in sorted(rows, key=lambda r: ((r.name or "").lower(), r.pm_number))
            if r.pm_number and pm_match_key(r.pm_number) not in registered
        ]

    @staticmethod
    def register_and_commit(session: Session, pm_number: str, locker_slot: int) -> Device:
        """Register a catalog device, commit, then schedule Location write-back.

        SQLite commits first so a workbook outage cannot fail the registration.

        Args:
            session: Active database session.
            pm_number: Equipment number to look up in the catalog.
            locker_slot: Physical cabinet slot (1..MAX_LOCKER_SLOT).

        Returns:
            The committed Device row (AVAILABLE, no tag yet).

        Raises:
            SourcePathNotConfigured: Source Excel path is unset.
            CatalogUnavailable: Workbook missing, locked, or unreadable.
            UnknownPm: PM not in the sheet.
            AlreadyRegistered: PM already in SQLite.
            InvalidSlot: Slot is not in 1..MAX_LOCKER_SLOT.
        """
        from config.settings import SOURCE_EXCEL_PATH

        if not SOURCE_EXCEL_PATH:
            raise SourcePathNotConfigured("Source Excel path not configured.")

        device = register_locker_device(session, SOURCE_EXCEL_PATH, pm_number, locker_slot)
        session.flush()
        try:
            session.commit()
        except Exception:
            session.rollback()
            raise

        from smart_locker.sync.location_writeback import schedule_write_location

        schedule_write_location()
        return device

    @staticmethod
    def delete_registered_device(
        db: Session,
        device_id: int,
        performed_by_id: int | None = None,
    ) -> dict[str, Any]:
        """Permanently delete a registered locker device and update Excel Location.

        Acquires ``USER_STATE_LOCK``, cancels any armed pending NFC tag bind
        for ``device_id`` (broadcasting ``tag_bind_failed`` if one was armed),
        detaches transaction logs (backfilling device snapshots and logging a
        synthetic return if currently borrowed), deletes the ``Device`` row
        from SQLite, commits, and best-effort updates the device's
        ``Location`` cell in the catalog Excel (clearing it to ``""`` when
        available, or writing the borrower's display name when the device was
        on loan so the non-locker catalog row retains its holder).

        Args:
            db: Active database session.
            device_id: Primary key ID of the device to delete.
            performed_by_id: Optional admin user ID performing the deletion.

        Returns:
            Dict with ``id``, ``pm_number``, ``name``, and ``locker_slot``
            of the deleted device.

        Raises:
            DeviceNotFound: No device exists with ``device_id``.
        """
        with USER_STATE_LOCK:
            cancelled_bind = _cancel_pending_bind_for_device(device_id)
            deleted = DeviceRepository.delete_device(
                db, device_id, performed_by_id=performed_by_id
            )
            if deleted is None:
                raise DeviceNotFound("Device not found.")
            borrower_name = deleted.pop("borrower_name", None)
            try:
                db.commit()
            except Exception:
                db.rollback()
                raise

        if cancelled_bind:
            _broadcast_cancelled_bind()

        from config.settings import SOURCE_EXCEL_PATH

        clear_deleted_device_location(
            SOURCE_EXCEL_PATH,
            deleted["pm_number"],
            location=borrower_name or "",
        )
        logger.info(
            "Deleted registered locker device %s (id=%d, pm=%s, slot=%s).",
            deleted["name"],
            deleted["id"],
            deleted["pm_number"],
            deleted["locker_slot"],
        )
        return deleted
