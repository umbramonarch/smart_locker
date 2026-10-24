"""
File: repositories.py
Description: Data access layer using the repository pattern. Provides CRUD
             operations for User, Device, TransactionLog, and Registrant
             models with SQLAlchemy query construction and flush-based
             persistence. The RegistrantRepository manages the list of
             approved names for self-service NFC card registration.
Project: smart_locker/database
Notes: All write operations call session.flush() to assign IDs immediately
       but leave final commit/rollback to the caller or context manager.
"""

import logging
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from smart_locker.database.models import (
    Device,
    DeviceStatus,
    Registrant,
    TransactionLog,
    TransactionType,
    User,
    UserRole,
)
from smart_locker.domain.identifiers import pm_match_key

logger = logging.getLogger(__name__)


class UserRepository:
    """Data access layer for User entities.

    Provides indexed HMAC-based card lookup, primary key lookup, user
    creation with flush-based ID assignment, and listing.
    """

    @staticmethod
    def find_by_uid_hmac(session: Session, uid_hmac: str | None) -> User | None:
        """O(1) indexed lookup by HMAC of card UID.

        Args:
            session: Active database session.
            uid_hmac: HMAC-SHA256 digest of the card UID, or None (cardless).

        Returns:
            User object or None if no card carries this HMAC.
        """
        if not uid_hmac:
            return None
        stmt = select(User).where(User.uid_hmac == uid_hmac)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def find_by_id(session: Session, user_id: int) -> User | None:
        """Look up a user by primary key.

        Args:
            session: Active database session.
            user_id: User's primary key ID.

        Returns:
            User object or None if not found.
        """
        return session.get(User, user_id)

    @staticmethod
    def create(
        session: Session,
        display_name: str,
        uid_hmac: str | None = None,
        encrypted_card_uid: str | None = None,
        role: str = "user",
    ) -> User:
        """Create and persist a new user.

        ``uid_hmac``/``encrypted_card_uid`` may be None to create a cardless
        ("pending card") user — later claimed via :meth:`bind_card` when the
        person taps their physical NFC card.

        Args:
            session: Active database session.
            display_name: User's display name.
            uid_hmac: HMAC-SHA256 digest of the card UID; None for cardless.
            encrypted_card_uid: AES-256-GCM encrypted card UID; None for cardless.
            role: User role — "user" or "admin".

        Returns:
            Created User object with assigned ID.
        """
        from smart_locker.database.models import UserRole

        user = User(
            display_name=display_name,
            uid_hmac=uid_hmac,
            encrypted_card_uid=encrypted_card_uid,
            role=UserRole(role),
        )
        session.add(user)
        session.flush()
        logger.info("Created user: %s (id=%d)", display_name, user.id)
        return user

    @staticmethod
    def bind_card(
        session: Session,
        user: User,
        uid_hmac: str,
        encrypted_card_uid: str,
        role: str | None = None,
    ) -> User:
        """Bind physical NFC card credentials onto an existing (cardless) user row.

        Preserves ``user.id`` so all ``devices.current_borrower_id`` foreign keys
        already pointing to this user remain intact.

        Args:
            session: Active database session.
            user: Existing User row to update.
            uid_hmac: HMAC-SHA256 digest of the card UID.
            encrypted_card_uid: AES-256-GCM encrypted card UID.
            role: Optional role ("user" or "admin") to apply when claiming the row.

        Returns:
            The updated User object.
        """
        user.uid_hmac = uid_hmac
        user.encrypted_card_uid = encrypted_card_uid
        user.is_active = True
        if role is not None and (
            UserRole(role) == UserRole.ADMIN or user.role != UserRole.ADMIN
        ):
            user.role = UserRole(role)
        session.flush()
        logger.info("Bound card to existing user: %s (id=%d)", user.display_name, user.id)
        return user

    @staticmethod
    def find_by_display_name(session: Session, name: str) -> User | None:
        """Case-insensitive lookup by display name.

        Used by the source import to match borrower names from the
        "Location" column to registered users.

        Args:
            session: Active database session.
            name: Display name to search for (compared case-insensitively).

        Returns:
            User object or None if no match.
        """
        stmt = select(User).where(func.lower(User.display_name) == name.strip().lower())
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_all(session: Session) -> list[User]:
        """Return all users ordered by display name.

        Args:
            session: Active database session.

        Returns:
            List of all User objects.
        """
        stmt = select(User).order_by(User.display_name)
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def get_active_display_names(session: Session) -> set[str]:
        """Return lowercased names of active users who already have a card.

        Cardless users (``uid_hmac IS NULL``) are excluded so they remain
        available for self-registration at the kiosk.

        Args:
            session: Active database session.

        Returns:
            Set of ``display_name.lower()`` for active users with a bound card.
        """
        stmt = select(User.display_name).where(
            User.is_active.is_(True), User.uid_hmac.is_not(None)
        )
        return {name.lower() for name in session.execute(stmt).scalars()}

    @staticmethod
    def get_cardless_active_display_names(session: Session) -> list[str]:
        """Return display names of active users who do not have a card bound yet."""
        stmt = (
            select(User.display_name)
            .where(User.is_active.is_(True), User.uid_hmac.is_(None))
            .order_by(User.display_name)
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def find_first_active_admin(session: Session) -> User | None:
        """Return the active admin with the lowest ID.

        Args:
            session: Active database session.

        Returns:
            The first active ``UserRole.ADMIN`` user, or None if none exists.
        """
        stmt = (
            select(User)
            .where(User.role == UserRole.ADMIN, User.is_active.is_(True))
            .order_by(User.id)
            .limit(1)
        )
        return session.execute(stmt).scalars().first()

    @staticmethod
    def find_other_by_display_name(
        session: Session, display_name: str, exclude_user_id: int
    ) -> User | None:
        """Case-insensitive lookup of a different user with the same name.

        Active and inactive users both count. When multiple rows match, an
        active card-carrying user is preferred first, then lowest ID.

        Args:
            session: Active database session.
            display_name: Name to look for (compared case-insensitively).
            exclude_user_id: ID of the user that must be ignored.

        Returns:
            A matching user other than ``exclude_user_id``, or None.
        """
        stmt = (
            select(User)
            .where(
                func.lower(User.display_name) == display_name.strip().lower(),
                User.id != exclude_user_id,
            )
            .order_by(
                User.is_active.desc(),
                User.uid_hmac.is_not(None).desc(),
                User.id.asc(),
            )
        )
        return session.execute(stmt).scalars().first()

    @staticmethod
    def display_name_exists(session: Session, display_name: str) -> bool:
        """Check whether any user (active or not) already has this name.

        Args:
            session: Active database session.
            display_name: Name to look for (compared case-insensitively).

        Returns:
            True if a user with that display name exists.
        """
        stmt = select(User).where(
            func.lower(User.display_name) == display_name.lower()
        )
        return session.execute(stmt).scalars().first() is not None

    @staticmethod
    def has_other_active_admin(session: Session, exclude_user_id: int) -> bool:
        """Check whether an active admin other than the given user exists.

        Args:
            session: Active database session.
            exclude_user_id: ID of the admin being demoted or removed.

        Returns:
            True if at least one other active admin remains.
        """
        stmt = select(User).where(
            User.role == UserRole.ADMIN,
            User.is_active,
            User.id != exclude_user_id,
        )
        return session.execute(stmt).scalars().first() is not None


class DeviceRepository:
    """Data access layer for Device entities.

    Provides lookup by ID and PM number, availability and borrower queries,
    borrow/return state transitions, metadata updates from source imports,
    device creation with full field support, and permanent device deletion.
    """

    @staticmethod
    def find_by_id(session: Session, device_id: int) -> Device | None:
        """Look up a device by primary key.

        Args:
            session: Active database session.
            device_id: Device's primary key ID.

        Returns:
            Device object or None if not found.
        """
        return session.get(Device, device_id)

    @staticmethod
    def get_available_devices(session: Session) -> list[Device]:
        """Return all devices with AVAILABLE status.

        Args:
            session: Active database session.

        Returns:
            List of available Device objects.
        """
        stmt = select(Device).where(Device.status == DeviceStatus.AVAILABLE)
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def get_borrowed_by_user(session: Session, user_id: int) -> list[Device]:
        """Return all devices currently borrowed by a specific user.

        Args:
            session: Active database session.
            user_id: ID of the borrower.

        Returns:
            List of Device objects borrowed by the user.
        """
        stmt = select(Device).where(
            Device.status == DeviceStatus.BORROWED,
            Device.current_borrower_id == user_id,
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def find_all_by_borrower(session: Session, user_id: int) -> list[Device]:
        """Return all devices whose ``current_borrower_id`` equals ``user_id``."""
        stmt = select(Device).where(Device.current_borrower_id == user_id)
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def borrow(session: Session, device: Device, user_id: int) -> None:
        """Mark a device as borrowed by the given user.

        Args:
            session: Active database session.
            device: Device object to borrow.
            user_id: ID of the borrowing user.
        """
        device.status = DeviceStatus.BORROWED
        device.current_borrower_id = user_id
        session.flush()

    @staticmethod
    def return_device(session: Session, device: Device) -> None:
        """Mark a device as available and clear the borrower.

        Args:
            session: Active database session.
            device: Device object to return.
        """
        device.status = DeviceStatus.AVAILABLE
        device.current_borrower_id = None
        session.flush()

    @staticmethod
    def count_borrowed_by_user(session: Session, user_id: int) -> int:
        """Count how many devices a user currently has borrowed.

        Args:
            session: Active database session.
            user_id: ID of the user.

        Returns:
            Number of devices currently borrowed by the user.
        """
        stmt = select(func.count()).select_from(Device).where(
            Device.status == DeviceStatus.BORROWED,
            Device.current_borrower_id == user_id,
        )
        return session.execute(stmt).scalar_one()

    @staticmethod
    def count_borrowed_by_users(session: Session) -> dict[int, int]:
        """Return a mapping of ``{user_id: borrowed_device_count}`` in one query.

        Args:
            session: Active database session.

        Returns:
            Dict mapping borrower user_id to active BORROWED device count.
        """
        stmt = (
            select(Device.current_borrower_id, func.count())
            .where(
                Device.status == DeviceStatus.BORROWED,
                Device.current_borrower_id.is_not(None),
            )
            .group_by(Device.current_borrower_id)
        )
        return {
            int(uid): int(cnt)
            for uid, cnt in session.execute(stmt).all()
            if uid is not None
        }

    @staticmethod
    def create(
        session: Session,
        name: str,
        device_type: str,
        pm_number: str,
        serial_number: str | None = None,
        locker_slot: int | None = None,
        description: str | None = None,
        image_path: str | None = None,
        manufacturer: str | None = None,
        model: str | None = None,
        barcode: str | None = None,
        calibration_due: date | None = None,
        status: str | None = None,
        current_borrower_id: int | None = None,
    ) -> Device:
        """Create and persist a new device.

        Args:
            session: Active database session.
            name: Display name for the device.
            device_type: Category (e.g., "Oscilloscope", "Multimeter").
            pm_number: Unique PM/equipment number (business key).
            serial_number: Manufacturer serial number (optional, unique).
            locker_slot: Physical locker slot number (optional).
            description: Short description of the device (optional).
            image_path: Path to device photo relative to frontend/images/ (optional).
            manufacturer: Device manufacturer name (optional).
            model: Model/type designation (optional).
            barcode: Unused leftover column (optional). Not imported or shown.
            calibration_due: Next calibration date (optional).
            status: Device status string (AVAILABLE, BORROWED, MAINTENANCE).
                Defaults to AVAILABLE if not provided.
            current_borrower_id: User ID of the current borrower when importing
                a device that is already checked out (optional).

        Returns:
            Created Device object with assigned ID.
        """
        device = Device(
            name=name,
            device_type=device_type,
            pm_number=pm_number,
            serial_number=serial_number,
            locker_slot=locker_slot,
            description=description,
            image_path=image_path,
            manufacturer=manufacturer,
            model=model,
            barcode=barcode,
            calibration_due=calibration_due,
        )
        # Apply optional status and borrower (used by source import when
        # the "Location" column indicates a device is checked out)
        if status is not None:
            device.status = DeviceStatus(status)
        if current_borrower_id is not None:
            device.current_borrower_id = current_borrower_id
        session.add(device)
        session.flush()
        logger.info("Created device: %s (id=%d, pm=%s)", name, device.id, pm_number)
        return device

    @staticmethod
    def find_by_pm(session: Session, pm_number: str) -> Device | None:
        """Look up a device by its PM number (unique business key).

        Args:
            session: Active database session.
            pm_number: Join-key string (unique business key).

        Returns:
            Device object or None if not found.
        """
        want = (pm_number or "").strip()
        if not want:
            return None
        found = session.execute(
            select(Device).where(Device.pm_number == want)
        ).scalar_one_or_none()
        if found is not None:
            return found
        key = pm_match_key(want)
        return session.execute(
            select(Device).where(func.lower(Device.pm_number) == key)
        ).scalar_one_or_none()

    @staticmethod
    def find_all_by_slot(session: Session, locker_slot: int) -> list[Device]:
        """Look up every locker device in a physical slot.

        Slots are shared — several devices may sit in one cabinet slot — so
        this returns a list, never a single row.

        Args:
            session: Active database session.
            locker_slot: Cabinet slot number.

        Returns:
            List of Device objects in the slot (may be empty).
        """
        stmt = select(Device).where(Device.locker_slot == locker_slot)
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def find_by_serial(session: Session, serial_number: str) -> Device | None:
        """Look up a device by manufacturer serial number.

        Args:
            session: Active database session.
            serial_number: Serial string as stored on the device.

        Returns:
            Device object or None if not found.
        """
        stmt = select(Device).where(Device.serial_number == serial_number)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def set_locker_slot(session: Session, device: Device, locker_slot: int) -> None:
        """Set the physical cabinet slot on a locker device.

        Args:
            session: Active database session.
            device: Device row to update.
            locker_slot: Cabinet slot number (>= 1).
        """
        device.locker_slot = locker_slot
        session.flush()

    @staticmethod
    def find_by_tag_hmac(session: Session, tag_hmac: str) -> Device | None:
        """Look up a device by the HMAC of its NFC sticker UID.

        Args:
            session: Active database session.
            tag_hmac: HMAC-SHA256 digest of the sticker UID.

        Returns:
            Device object or None if no sticker is bound to that digest.
        """
        stmt = select(Device).where(Device.tag_hmac == tag_hmac)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def bind_tag(session: Session, device: Device, tag_hmac: str) -> None:
        """Set or replace the NFC sticker HMAC on a device.

        Args:
            session: Active database session.
            device: Device row to bind.
            tag_hmac: HMAC-SHA256 digest of the sticker UID.
        """
        device.tag_hmac = tag_hmac
        session.flush()

    @staticmethod
    def unbind_tag(session: Session, device: Device) -> None:
        """Clear the NFC sticker HMAC on a device.

        Args:
            session: Active database session.
            device: Device row to unbind.
        """
        device.tag_hmac = None
        session.flush()

    @staticmethod
    def update_metadata(session: Session, device: Device, **kwargs: Any) -> bool:
        """Update source-managed metadata fields on a device.

        Only updates fields that differ from the current value. Restricted
        to the ALLOWED set — slot, image, description, tag_hmac, status, and
        current_borrower_id are never overwritten by source imports (locker
        borrow state and tag bindings are locker-local).

        Args:
            session: Active database session.
            device: Device object to update.
            **kwargs: Field name/value pairs to update.

        Returns:
            True if any field was changed, False if all values matched.
        """
        ALLOWED = {
            "name", "device_type", "serial_number", "manufacturer",
            "model", "calibration_due",
        }
        changed = False
        snapshot_changed = False
        for key, value in kwargs.items():
            if key not in ALLOWED:
                continue
            if getattr(device, key) != value:
                setattr(device, key, value)
                changed = True
                if key in ("name", "pm_number"):
                    snapshot_changed = True
        if changed:
            if snapshot_changed and device.id is not None:
                TransactionRepository.update_device_snapshots(
                    session, device.id, device.pm_number, device.name
                )
            session.flush()
            logger.info("Updated device metadata: %s (pm=%s)", device.name, device.pm_number)
        return changed

    @staticmethod
    def delete_device(
        session: Session,
        device_id: int,
        performed_by_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Permanently delete a device row, preserving transaction history.

        If the device is currently borrowed, logs a synthetic return
        transaction noting that the unit was removed from the locker database
        while borrowed by the holder (recording ``performed_by_id`` when an
        admin session is present) before detaching all transaction log rows
        (backfilling ``device_pm_snapshot`` and ``device_name_snapshot`` and
        setting ``device_id = None``) and deleting the ``Device`` row.

        Args:
            session: Active database session.
            device_id: Primary key ID of the device to delete.
            performed_by_id: Optional admin user ID performing the deletion.

        Returns:
            Dict with ``id``, ``pm_number``, ``name``, ``locker_slot``, and
            ``borrower_name`` (``None`` when not borrowed) of the deleted
            device, or ``None`` if not found.
        """
        device = session.get(Device, device_id)
        if device is None:
            return None

        borrower_name: str | None = None
        if (
            device.status == DeviceStatus.BORROWED
            and device.current_borrower_id is not None
        ):
            borrower = device.current_borrower or session.get(
                User, device.current_borrower_id
            )
            if borrower is not None and (borrower.display_name or "").strip():
                borrower_name = borrower.display_name.strip()
            notes = (
                f"removed from locker database while borrowed by {borrower_name}"
                if borrower_name
                else "removed from locker database while borrowed"
            )
            TransactionRepository.log_return(
                session,
                user_id=device.current_borrower_id,
                device_id=device.id,
                notes=notes,
                performed_by_id=performed_by_id,
                user_name_snapshot=borrower_name,
                device_pm_snapshot=device.pm_number,
                device_name_snapshot=device.name,
            )
            DeviceRepository.return_device(session, device)

        meta: dict[str, Any] = {
            "id": device.id,
            "pm_number": device.pm_number,
            "name": device.name,
            "locker_slot": device.locker_slot,
            "borrower_name": borrower_name,
        }

        TransactionRepository.detach_device_transactions(
            session, device.id, device.pm_number, device.name
        )
        session.flush()
        session.expire(device)
        session.delete(device)
        session.flush()
        logger.info(
            "Deleted device: %s (id=%d, pm=%s)",
            meta["name"],
            meta["id"],
            meta["pm_number"],
        )
        return meta

    @staticmethod
    def find_by_model(session: Session, model: str) -> list[Device]:
        """Find all devices matching a model (case-insensitive).

        Used by the photo watcher to assign one image to every device that
        shares the same model string (e.g. all "87V" units).

        Args:
            session: Active database session.
            model: Model string to match (compared case-insensitively).

        Returns:
            List of matching Device objects (may be empty).
        """
        stmt = select(Device).where(func.lower(Device.model) == model.strip().lower())
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def list_kiosk_feed(session: Session) -> list[Device]:
        """Locker rows the kiosk borrow/return grids should show.

        A unit needs a bound sticker to appear — with one exception: a
        borrowed row stays listed even without a tag, so an unbind cannot
        strand a unit mid-loan (it must remain returnable).

        Args:
            session: Active database session.

        Returns:
            Devices ordered by locker slot then name.
        """
        stmt = (
            select(Device)
            .options(selectinload(Device.current_borrower))
            .where(
                Device.locker_slot.is_not(None),
                or_(
                    Device.tag_hmac.is_not(None),
                    Device.status == DeviceStatus.BORROWED,
                ),
            )
            .order_by(Device.locker_slot, Device.name)
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def list_all(session: Session) -> list[Device]:
        """Return all devices ordered by name.

        Args:
            session: Active database session.

        Returns:
            List of all Device objects.
        """
        stmt = (
            select(Device)
            .options(selectinload(Device.current_borrower))
            .order_by(Device.name)
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def list_for_dashboard(session: Session) -> list[Device]:
        """Return every locker device for the dashboard, in cabinet order.

        Args:
            session: Active database session.

        Returns:
            Devices ordered by locker slot then name.
        """
        stmt = (
            select(Device)
            .options(selectinload(Device.current_borrower))
            .order_by(Device.locker_slot, Device.name)
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def get_all_registered_pms(session: Session) -> set[str]:
        """Return the normalised PM match keys of all registered devices.

        Values are normalised via ``pm_match_key`` to match ``find_by_pm``'s
        case-insensitive fallback and inventory matching.

        Args:
            session: Active database session.

        Returns:
            Set of ``pm_match_key(pm_number)``; empty PMs are skipped.
        """
        stmt = select(Device.pm_number)
        return {
            pm_match_key(pm_number)
            for pm_number in session.execute(stmt).scalars()
            if pm_number
        }

    @staticmethod
    def get_locker_location_map(session: Session) -> dict[str, str]:
        """Return ``{pm_match_key(pm_number): location_text}`` for active locker rows.

        Used by the dashboard Inventory endpoint to overlay live SQLite borrower
        or in-locker state onto catalog rows without waiting for background Excel
        write-back. Maintenance rows are omitted so their Excel Location cell is
        preserved unchanged.

        Args:
            session: Active database session.

        Returns:
            Dict mapping normalized PM key to borrower display name or in-locker token.
        """
        from config.settings import in_locker_token

        token = in_locker_token()
        stmt = (
            select(Device)
            .options(selectinload(Device.current_borrower))
            .where(Device.status != DeviceStatus.MAINTENANCE)
        )
        out: dict[str, str] = {}
        for d in session.execute(stmt).scalars().all():
            key = pm_match_key(d.pm_number)
            if not key:
                continue
            if d.status == DeviceStatus.BORROWED and d.current_borrower is not None:
                out[key] = d.current_borrower.display_name
            else:
                out[key] = token
        return out


class TransactionRepository:
    """Data access layer for TransactionLog audit records.

    Provides borrow/return logging with optional admin-on-behalf tracking,
    and history queries by user or device with descending timestamp order.
    """

    @staticmethod
    def log_borrow(
        session: Session,
        user_id: int | None,
        device_id: int | None,
        notes: str | None = None,
        performed_by_id: int | None = None,
        user_name_snapshot: str | None = None,
        device_pm_snapshot: str | None = None,
        device_name_snapshot: str | None = None,
    ) -> TransactionLog:
        """Record a borrow transaction, optionally with admin performer.

        Args:
            session: Active database session.
            user_id: ID of the borrowing user (or None if detached).
            device_id: ID of the borrowed device (or None if detached).
            notes: Optional notes for the transaction.
            performed_by_id: ID of the admin who assigned the loan on behalf
                of the borrower (None if self-borrow).
            user_name_snapshot: Optional snapshot of borrower display name.
            device_pm_snapshot: Optional snapshot of device PM number.
            device_name_snapshot: Optional snapshot of device display name.

        Returns:
            Created TransactionLog entry.
        """
        if user_name_snapshot is None and user_id is not None:
            user = session.get(User, user_id)
            user_name_snapshot = user.display_name if user is not None else None
        if (
            device_pm_snapshot is None or device_name_snapshot is None
        ) and device_id is not None:
            device = session.get(Device, device_id)
            if device is not None:
                if device_pm_snapshot is None:
                    device_pm_snapshot = device.pm_number
                if device_name_snapshot is None:
                    device_name_snapshot = device.name
        txn = TransactionLog(
            user_id=user_id,
            user_name_snapshot=user_name_snapshot,
            device_id=device_id,
            device_pm_snapshot=device_pm_snapshot,
            device_name_snapshot=device_name_snapshot,
            transaction_type=TransactionType.BORROW,
            notes=notes,
            performed_by_id=performed_by_id,
        )
        session.add(txn)
        session.flush()
        if performed_by_id is not None:
            logger.info(
                "Logged BORROW: user=%s device=%s (admin=%d)",
                user_id,
                device_id,
                performed_by_id,
            )
        else:
            logger.info("Logged BORROW: user=%s device=%s", user_id, device_id)
        return txn

    @staticmethod
    def log_return(
        session: Session,
        user_id: int | None,
        device_id: int | None,
        notes: str | None = None,
        performed_by_id: int | None = None,
        user_name_snapshot: str | None = None,
        device_pm_snapshot: str | None = None,
        device_name_snapshot: str | None = None,
    ) -> TransactionLog:
        """Record a return transaction, optionally with admin performer.

        Args:
            session: Active database session.
            user_id: ID of the original borrower (or None if detached/deleted).
            device_id: ID of the returned device (or None if detached/deleted).
            notes: Optional notes for the transaction.
            performed_by_id: ID of the admin who performed the return on
                behalf of the borrower (None if self-return).
            user_name_snapshot: Optional snapshot of borrower display name.
            device_pm_snapshot: Optional snapshot of device PM number.
            device_name_snapshot: Optional snapshot of device display name.

        Returns:
            Created TransactionLog entry.
        """
        if user_name_snapshot is None and user_id is not None:
            user = session.get(User, user_id)
            user_name_snapshot = user.display_name if user is not None else None
        if (
            device_pm_snapshot is None or device_name_snapshot is None
        ) and device_id is not None:
            device = session.get(Device, device_id)
            if device is not None:
                if device_pm_snapshot is None:
                    device_pm_snapshot = device.pm_number
                if device_name_snapshot is None:
                    device_name_snapshot = device.name
        txn = TransactionLog(
            user_id=user_id,
            user_name_snapshot=user_name_snapshot,
            device_id=device_id,
            device_pm_snapshot=device_pm_snapshot,
            device_name_snapshot=device_name_snapshot,
            transaction_type=TransactionType.RETURN,
            notes=notes,
            performed_by_id=performed_by_id,
        )
        session.add(txn)
        session.flush()
        if performed_by_id is not None:
            logger.info(
                "Logged RETURN: user=%s device=%s (admin=%d)",
                user_id,
                device_id,
                performed_by_id,
            )
        else:
            logger.info("Logged RETURN: user=%s device=%s", user_id, device_id)
        return txn

    @staticmethod
    def reassign_user_transactions(
        session: Session, from_user_id: int, to_user: User
    ) -> None:
        """Bulk-reassign borrower transaction log references to another user.

        Updates ``TransactionLog.user_id`` and ``user_name_snapshot`` to
        ``to_user`` and clears ``TransactionLog.performed_by_id`` to ``None``
        so historical admin actions performed by the deleted user are never
        credited to a different person (Plan 07 Step 2.2 items 3–4).

        Args:
            session: Active database session.
            from_user_id: ID of the user being deleted.
            to_user: Surviving User entity receiving the transaction history.
        """
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.user_id == from_user_id)
            .values(
                user_id=to_user.id,
                user_name_snapshot=to_user.display_name,
            )
        )
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.performed_by_id == from_user_id)
            .values(performed_by_id=None)
        )
        session.flush()

    @staticmethod
    def update_user_name_snapshot(
        session: Session, user_id: int, display_name: str
    ) -> None:
        """Keep ``user_name_snapshot`` in sync when a live user is renamed."""
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.user_id == user_id)
            .values(user_name_snapshot=display_name)
        )
        session.flush()

    @staticmethod
    def detach_user_transactions(
        session: Session, user_id: int, display_name: str
    ) -> None:
        """Snapshot display name and null out user FKs on transaction logs.

        Args:
            session: Active database session.
            user_id: ID of the user being deleted.
            display_name: Display name to preserve in ``user_name_snapshot``.
        """
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.user_id == user_id)
            .values(user_name_snapshot=display_name, user_id=None)
        )
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.performed_by_id == user_id)
            .values(performed_by_id=None)
        )
        session.flush()

    @staticmethod
    def update_device_snapshots(
        session: Session, device_id: int, pm_number: str, device_name: str
    ) -> None:
        """Keep device snapshots in sync when device metadata is updated."""
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.device_id == device_id)
            .values(
                device_pm_snapshot=pm_number,
                device_name_snapshot=device_name,
            )
        )
        session.flush()

    @staticmethod
    def detach_device_transactions(
        session: Session, device_id: int, pm_number: str, device_name: str
    ) -> None:
        """Snapshot device PM/name and null out ``device_id`` on transaction logs.

        Args:
            session: Active database session.
            device_id: ID of the device being deleted.
            pm_number: PM number to preserve in ``device_pm_snapshot``.
            device_name: Device name to preserve in ``device_name_snapshot``.
        """
        session.execute(
            update(TransactionLog)
            .where(TransactionLog.device_id == device_id)
            .values(
                device_pm_snapshot=pm_number,
                device_name_snapshot=device_name,
                device_id=None,
            )
        )
        session.flush()

    @staticmethod
    def get_user_history(
        session: Session, user_id: int
    ) -> list[TransactionLog]:
        """Return all transactions for a user, most recent first.

        Args:
            session: Active database session.
            user_id: ID of the user.

        Returns:
            List of TransactionLog entries ordered by timestamp descending.
        """
        stmt = (
            select(TransactionLog)
            .where(TransactionLog.user_id == user_id)
            .order_by(TransactionLog.timestamp.desc())
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def get_recent_with_relations(
        session: Session, limit: int = 500
    ) -> list[TransactionLog]:
        """Return the newest transactions with related rows eagerly loaded.

        Uses ``selectinload(TransactionLog.user)``,
        ``selectinload(TransactionLog.device)`` and
        ``selectinload(TransactionLog.performed_by)`` so callers can read the
        relationships without per-row lazy loads.

        Args:
            session: Active database session.
            limit: Maximum number of rows to return.

        Returns:
            TransactionLog entries ordered by timestamp descending.
        """
        stmt = (
            select(TransactionLog)
            .options(
                selectinload(TransactionLog.user),
                selectinload(TransactionLog.device),
                selectinload(TransactionLog.performed_by),
            )
            .order_by(TransactionLog.timestamp.desc())
            .limit(limit)
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def get_device_history(
        session: Session, device_id: int
    ) -> list[TransactionLog]:
        """Return all transactions for a device, most recent first.

        Args:
            session: Active database session.
            device_id: ID of the device.

        Returns:
            List of TransactionLog entries ordered by timestamp descending.
        """
        stmt = (
            select(TransactionLog)
            .where(TransactionLog.device_id == device_id)
            .order_by(TransactionLog.timestamp.desc())
        )
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def get_newest_timestamp(
        session: Session, not_after: float | None = None
    ) -> datetime | None:
        """Return the timestamp of the newest transaction, or None.

        Used as the backdating floor for LAN clock synchronization: the OS
        clock must never be moved earlier than the newest recorded activity,
        otherwise overdue calibration badges and new transaction timestamps
        would be rewritten against a clock that predates the audit trail.

        Args:
            session: Active database session.
            not_after: Optional cutoff in epoch seconds. Rows stamped later
                than the cutoff are ignored. The clock-sync floor passes the
                current effective clock here, because a row stamped in the
                future of the clock was mis-stamped by a previous bad clock
                jump and must never become the floor (it would otherwise pin
                the appliance in the future after the first correction).

        Returns:
            The newest ``TransactionLog.timestamp`` at or before the cutoff,
            or None when no row qualifies. SQLite returns it naive (UTC);
            callers must attach a timezone before comparing with epoch
            seconds.
        """
        stmt = select(TransactionLog.timestamp)
        if not_after is not None:
            stmt = stmt.where(
                TransactionLog.timestamp
                <= datetime.fromtimestamp(not_after, tz=timezone.utc)
            )
        stmt = stmt.order_by(TransactionLog.timestamp.desc()).limit(1)
        return session.execute(stmt).scalars().first()


class RegistrantRepository:
    """Data access layer for Registrant entities.

    Manages the approved-names list used by the self-service registration
    screen. Names originate from the "Location" column of the
    source Excel and are synced into the ``registrants`` table
    during each source import (add new names, delete names that left
    Location). The repository provides methods for retrieving the sorted
    name list, replacing the list from Excel, bulk-adding names
    (skipping duplicates), and case-insensitive name lookup.
    """

    @staticmethod
    def get_all(session: Session) -> list[Registrant]:
        """Return all registrant names sorted alphabetically.

        Used by the ``GET /api/registrants`` endpoint to populate the
        self-service registration name list on the kiosk UI.

        Args:
            session: Active database session.

        Returns:
            List of Registrant objects ordered by display_name ascending.
        """
        stmt = select(Registrant).order_by(Registrant.display_name)
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def sync_names(session: Session, names: set[str]) -> int:
        """Replace the registrant list with the current Excel Location names.

        Adds names that are not already present (case-insensitive) and
        deletes rows whose display name is no longer in ``names``. Callers
        that could not read a Location column should skip this method so
        an import without that column does not wipe the list.

        Args:
            session: Active database session.
            names: Person names currently in Excel Location (not in-locker
                tokens). An empty set removes every registrant row.

        Returns:
            Number of newly inserted registrant names.
        """
        wanted = {n.strip() for n in names if n and str(n).strip()}
        wanted_lower = {n.lower() for n in wanted}
        existing = list(session.execute(select(Registrant)).scalars().all())
        removed = 0
        for row in existing:
            if row.display_name.lower() not in wanted_lower:
                session.delete(row)
                removed += 1
        if removed:
            session.flush()
            logger.info(
                "Removed %d registrant name(s) no longer in Location.", removed
            )
        return RegistrantRepository.add_names(session, wanted)

    @staticmethod
    def add_names(session: Session, names: set[str]) -> int:
        """Bulk-add new registrant names, skipping any that already exist.

        Performs a case-insensitive check for each name against the existing
        registrants table. Only names not already present are inserted. This
        makes the operation safe to call repeatedly (idempotent) — successive
        source imports will not create duplicate rows.

        Args:
            session: Active database session.
            names: Set of person name strings to add.

        Returns:
            Number of newly inserted registrant names.
        """
        # Fetch existing names once for efficient deduplication
        existing = {
            r.display_name.lower()
            for r in session.execute(select(Registrant)).scalars().all()
        }

        added = 0
        for name in sorted(names):
            # Skip names that are empty or already exist (case-insensitive)
            stripped = name.strip()
            if not stripped or stripped.lower() in existing:
                continue
            session.add(Registrant(display_name=stripped))
            existing.add(stripped.lower())
            added += 1

        if added > 0:
            session.flush()
            logger.info("Added %d new registrant name(s).", added)

        return added

    @staticmethod
    def find_by_name(session: Session, name: str) -> Registrant | None:
        """Case-insensitive lookup of a registrant by display name.

        Used by the ``POST /api/register`` endpoint to validate that the
        selected name exists in the approved registrants list before
        allowing self-service registration.

        Args:
            session: Active database session.
            name: Display name to search for (compared case-insensitively).

        Returns:
            Registrant object or None if no match.
        """
        stmt = select(Registrant).where(
            func.lower(Registrant.display_name) == name.strip().lower()
        )
        return session.execute(stmt).scalar_one_or_none()
