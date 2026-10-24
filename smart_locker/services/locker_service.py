"""
File: locker_service.py
Description: Borrow/return business logic for the Smart Locker system. Enforces
             per-user borrow limits, device availability checks, ownership rules,
             admin return-on-behalf, and unattended idle return with full
             transaction logging. After a successful location change, writes
             Location back into the catalog Excel (best-effort).
Project: smart_locker/services
Notes: The borrow limit is configured via MAX_BORROWS in config/settings.py
       (default 15). Admins can return any device on behalf of the original
       borrower. Idle sticker taps use return_unattended (no work card).
       Excel write-back never raises; SQLite remains the locker source of truth.
"""

import logging
import threading
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import max_borrows
from smart_locker.auth.session_manager import UserSession
from smart_locker.database.models import Device, DeviceStatus, User, UserRole
from smart_locker.database.repositories import DeviceRepository, TransactionRepository, UserRepository
from smart_locker.services.calibration import calibration_fields

logger = logging.getLogger(__name__)

# The dashboard can deactivate a user while the NFC bridge is processing a
# borrow.  Keep that check-and-write sequence atomic within this single-worker
# appliance process; the dashboard removal route takes this same lock.
USER_STATE_LOCK = threading.RLock()


@dataclass(frozen=True)
class LoanOutcome:
    """Outcome of a borrow/transfer attempt.

    ``reason`` is a short kiosk-safe refusal clause (no device name, no
    digests) that the API layer appends to its ``Could not … {name}`` line;
    empty means the generic message — e.g. the id did not resolve. Truthy
    when the loan succeeded so bool-style callers keep working.
    """

    success: bool
    reason: str = ""
    calibration_warning: str | None = None
    calibration_state: str | None = None
    device: Device | None = field(default=None, compare=False)

    def __bool__(self) -> bool:
        return self.success


BorrowResult = LoanOutcome


def _write_location(db_session: Session) -> None:
    """Commit SQLite, then enqueue Location write-back. Never blocks on Excel."""
    db_session.flush()
    try:
        db_session.commit()
    except Exception:
        logger.exception("Commit before Location write-back failed.")
        db_session.rollback()
        raise
    from smart_locker.sync.location_writeback import schedule_write_location

    schedule_write_location()


def _find_device_fresh(db_session: Session, device_id: int) -> Device | None:
    """Re-read the device row while the caller holds ``USER_STATE_LOCK``.

    ``DeviceRepository.find_by_id`` is ``session.get``, which returns the
    identity-map instance the tap router already loaded with
    ``find_by_tag_hmac`` before this lock was acquired — with no re-read.
    A dashboard owner edit or device deletion that committed while this
    thread waited on the lock must be visible before the loan state
    changes (wrong RETURN attribution, or a ``StaleDataError`` flush
    against a deleted row), so the row is re-selected here with
    ``populate_existing``.

    Unlike ``Session.refresh``, this never expires the shared instance:
    when the row exists the same object's columns are overwritten in
    place, and when the row is gone the lookup simply returns ``None``,
    leaving the instance's loaded attributes readable. That matters
    because the tap router still holds this object and reads
    ``id`` / ``name`` / ``pm_number`` / ``locker_slot`` from it after the
    service call to build its SSE payload — a ``refresh`` on a deleted
    row expires the instance first and would make every one of those
    attribute reads raise ``ObjectDeletedError``.

    Args:
        db_session: Active database session.
        device_id: Device primary key.

    Returns:
        The device instance with fresh column values, or None when the
        row no longer exists.
    """
    return db_session.execute(
        select(Device)
        .where(Device.id == device_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


class LockerService:
    """Business logic for device borrow and return operations.

    Enforces per-user borrow limits (MAX_BORROWS from config), device
    availability checks, ownership rules for returns, admin
    return-on-behalf, and unattended return from the idle kiosk. All
    operations are logged to the transaction audit trail.
    """

    @staticmethod
    def borrow_device(
        db_session: Session,
        user_session: UserSession,
        device_id: int,
        notes: str | None = None,
    ) -> LoanOutcome:
        """Borrow a device for the current user.

        Args:
            db_session: Active database session.
            user_session: Current authenticated user session.
            device_id: ID of device to borrow.
            notes: Optional notes for the transaction.

        Returns:
            LoanOutcome — truthy on success (carrying calibration warning/state
            and device); ``reason`` says why a refusal happened (maintenance,
            borrow limit, …).
        """
        with USER_STATE_LOCK:
            return LockerService._borrow_device_locked(
                db_session, user_session, device_id, notes
            )

    @staticmethod
    def _borrow_device_locked(
        db_session: Session,
        user_session: UserSession,
        device_id: int,
        notes: str | None = None,
    ) -> LoanOutcome:
        """Borrow while ``USER_STATE_LOCK`` prevents concurrent removal."""
        if user_session.is_expired:
            logger.warning("Borrow attempted with expired session.")
            return LoanOutcome(False, "session expired — tap your card again")

        # The session keeps a user snapshot. Re-read it so a removal that
        # completed before this locked operation cannot create a new loan.
        # The device is re-read too: the tap router loaded it before the
        # lock, and session.get would return that stale identity-map row.
        user = db_session.get(User, user_session.user.id)
        if user is None or not user.is_active:
            logger.warning(
                "Borrow refused for inactive or missing user id=%d.",
                user_session.user.id,
            )
            return LoanOutcome(False, "user is no longer active")

        device = _find_device_fresh(db_session, device_id)
        if device is None:
            logger.warning("Borrow failed: device %d not found.", device_id)
            return LoanOutcome(False)

        if device.status != DeviceStatus.AVAILABLE:
            reason = (
                "in maintenance"
                if device.status == DeviceStatus.MAINTENANCE
                else "already borrowed"
            )
            logger.warning(
                "Borrow failed: device %d (%s) is %s.",
                device_id,
                device.name,
                device.status.value,
            )
            return LoanOutcome(False, reason, device=device)

        limit = max_borrows()
        borrowed_count = DeviceRepository.count_borrowed_by_user(db_session, user.id)
        if borrowed_count >= limit:
            logger.warning(
                "Borrow failed: %s has reached the borrow limit (%d/%d).",
                user.display_name,
                borrowed_count,
                limit,
            )
            return LoanOutcome(
                False, f"borrow limit reached ({borrowed_count}/{limit})", device=device
            )

        cal = calibration_fields(device.calibration_due)
        cal_state = cal["calibration_state"]
        cal_warn = cal["calibration_warning"]

        effective_notes = notes
        if cal_state in ("due", "overdue") and cal_warn:
            effective_notes = (
                f"{effective_notes}; {cal_warn}"
                if effective_notes
                else cal_warn
            )

        DeviceRepository.borrow(db_session, device, user.id)
        TransactionRepository.log_borrow(
            db_session, user.id, device_id, effective_notes
        )
        user_session.touch()
        _write_location(db_session)

        if cal_warn:
            logger.info(
                "%s borrowed %s (device=%d) [calibration warning: %s]",
                user.display_name,
                device.name,
                device_id,
                cal_warn,
            )
        else:
            logger.info(
                "%s borrowed %s (device=%d)",
                user.display_name,
                device.name,
                device_id,
            )
        return LoanOutcome(
            True,
            calibration_warning=cal_warn,
            calibration_state=cal_state,
            device=device,
        )

    @staticmethod
    def return_device(
        db_session: Session,
        user_session: UserSession,
        device_id: int,
        notes: str | None = None,
        *,
        allow_other_borrower: bool = False,
    ) -> tuple[bool, str]:
        """Return a borrowed device.

        The recorded borrower, an admin, or — with ``allow_other_borrower``
        — any logged-in colleague (two-step Return → Borrow flow) may
        return it. When someone other than the recorded borrower returns
        the device, the original borrower stays on the transaction log and
        ``performed_by_id`` records who physically returned it.

        Args:
            db_session: Active database session.
            user_session: Current authenticated user session.
            device_id: ID of device to return.
            notes: Optional notes for the transaction.
            allow_other_borrower: When True, a non-admin user may return a
                device currently borrowed by someone else.

        Returns:
            Tuple of (success, kiosk-safe message). The message is a full
            sentence ready for the SSE overlay or API response.
        """
        with USER_STATE_LOCK:
            if user_session.is_expired:
                logger.warning("Return attempted with expired session.")
                return False, "Session expired — tap your card again."

            device = _find_device_fresh(db_session, device_id)
            if device is None:
                logger.warning("Return failed: device %d not found.", device_id)
                return False, "Device not found."

            if device.status != DeviceStatus.BORROWED:
                logger.warning(
                    "Return failed: device %d (%s) is not borrowed.",
                    device_id,
                    device.name,
                )
                return False, f"{device.name} is not borrowed."

            user = user_session.user
            if device.current_borrower_id != user.id:
                if user.role != UserRole.ADMIN and not allow_other_borrower:
                    logger.warning(
                        "Return failed: device %d is borrowed by user %d, not %d.",
                        device_id,
                        device.current_borrower_id,
                        user.id,
                    )
                    return (
                        False,
                        "Only the current borrower or an admin can return this device.",
                    )

                # Return on behalf of the original borrower: they stay on the
                # transaction log; performed_by records who returned it.
                original_borrower_id = device.current_borrower_id
                if original_borrower_id is None:
                    logger.warning(
                        "Return failed: device %d (%s) has no borrower.",
                        device_id,
                        device.name,
                    )
                    return False, f"{device.name} has no recorded borrower."

                DeviceRepository.return_device(db_session, device)
                TransactionRepository.log_return(
                    db_session,
                    user_id=original_borrower_id,
                    device_id=device_id,
                    notes=notes,
                    performed_by_id=user.id,
                )
                user_session.touch()
                _write_location(db_session)
                logger.info(
                    "%s returned %s (device=%d) on behalf of user %d",
                    user.display_name,
                    device.name,
                    device_id,
                    original_borrower_id,
                )
                return True, f"{device.name} returned."

            DeviceRepository.return_device(db_session, device)
            TransactionRepository.log_return(db_session, user.id, device_id, notes)
            user_session.touch()
            _write_location(db_session)

            logger.info(
                "%s returned %s (device=%d)",
                user.display_name,
                device.name,
                device_id,
            )
            return True, f"{device.name} returned."

    @staticmethod
    def check_transfer(
        db_session: Session,
        user_session: UserSession,
        device: Device | None,
    ) -> LoanOutcome:
        """Preflight a direct transfer: truthy when it may proceed.

        The kiosk NFC flow no longer transfers in one step — it uses the
        two-step Return → Borrow flow (``tap_router._auto_intent``: first
        tap returns the device, next tap borrows it). This preflight (and
        ``transfer_device`` below) is retained for the direct
        ``POST /api/devices/{id}/transfer`` API endpoint, which atomically
        returns the device for the original borrower and borrows it for
        the session user.

        Runs the same refusal ladder as ``transfer_device`` in the same order
        — expired session, missing device, not borrowed, already held, no
        recorded borrower, borrow limit — so an API caller can refuse
        without mutating anything.

        Args:
            db_session: Active database session.
            user_session: Current authenticated user session.
            device: Already-loaded device row, or None when the id missed.

        Returns:
            LoanOutcome — truthy when the transfer may proceed; ``reason``
            says why a refusal happened.
        """
        if user_session.is_expired:
            logger.warning("Transfer attempted with expired session.")
            return LoanOutcome(False, "session expired — tap your card again")

        if device is None:
            logger.warning("Transfer failed: device not found.")
            return LoanOutcome(False)

        if device.status != DeviceStatus.BORROWED:
            logger.warning(
                "Transfer failed: device %d (%s) is not borrowed.",
                device.id,
                device.name,
            )
            return LoanOutcome(False, "not borrowed", device=device)

        user = user_session.user
        if device.current_borrower_id == user.id:
            logger.warning(
                "Transfer failed: device %d is already held by %s.",
                device.id,
                user.display_name,
            )
            return LoanOutcome(False, "already held by you", device=device)

        if device.current_borrower_id is None:
            logger.warning(
                "Transfer failed: device %d has no recorded borrower.",
                device.id,
            )
            return LoanOutcome(False, device=device)

        limit = max_borrows()
        new_borrowed_count = DeviceRepository.count_borrowed_by_user(
            db_session, user.id
        )
        if new_borrowed_count >= limit:
            logger.warning(
                "Transfer failed: %s has reached the borrow limit (%d/%d).",
                user.display_name,
                new_borrowed_count,
                limit,
            )
            return LoanOutcome(
                False,
                f"borrow limit reached ({new_borrowed_count}/{limit})",
                device=device,
            )

        cal = calibration_fields(device.calibration_due)
        return LoanOutcome(
            True,
            calibration_warning=cal["calibration_warning"],
            calibration_state=cal["calibration_state"],
            device=device,
        )

    @staticmethod
    def transfer_device(
        db_session: Session,
        user_session: UserSession,
        device_id: int,
        notes: str | None = None,
    ) -> LoanOutcome:
        """Transfer responsibility for a borrowed device to the current user.

        Records a return for the original borrower and a borrow for the new
        user, so the audit trail is preserved. The device stays borrowed;
        only current_borrower_id changes. Enforces the new user's borrow
        limit and attaches calibration warning metadata on the outcome.

        The kiosk NFC flow uses the two-step Return → Borrow flow and no
        longer calls this; it is retained for the direct
        ``POST /api/devices/{id}/transfer`` API endpoint.

        Args:
            db_session: Active database session.
            user_session: Current authenticated user session.
            device_id: ID of the device to transfer.
            notes: Optional notes for the transaction.

        Returns:
            LoanOutcome — truthy on success; ``reason`` says why a refusal
            happened.
        """
        with USER_STATE_LOCK:
            return LockerService._transfer_device_locked(
                db_session, user_session, device_id, notes
            )

    @staticmethod
    def _transfer_device_locked(
        db_session: Session,
        user_session: UserSession,
        device_id: int,
        notes: str | None = None,
    ) -> LoanOutcome:
        """Transfer while ``USER_STATE_LOCK`` prevents concurrent removal."""
        user = db_session.get(User, user_session.user.id)
        if user is None or not user.is_active:
            logger.warning(
                "Transfer refused for inactive or missing user id=%d.",
                user_session.user.id,
            )
            return LoanOutcome(False, "user is no longer active")

        device = _find_device_fresh(db_session, device_id)
        outcome = LockerService.check_transfer(db_session, user_session, device)
        if not outcome:
            return outcome
        if device is None or device.current_borrower_id is None:
            return LoanOutcome(False)

        original_borrower_id = device.current_borrower_id
        original_borrower = (
            device.current_borrower
            if "current_borrower" in device.__dict__ and device.current_borrower is not None
            else UserRepository.find_by_id(db_session, original_borrower_id)
        )
        original_name = original_borrower.display_name if original_borrower else "unknown"

        borrow_notes = (
            notes
            if notes is not None
            else f"transferred from {original_name}"
        )
        if (
            outcome.calibration_state in ("due", "overdue")
            and outcome.calibration_warning
        ):
            borrow_notes = (
                f"{borrow_notes}; {outcome.calibration_warning}"
                if borrow_notes
                else outcome.calibration_warning
            )

        DeviceRepository.return_device(db_session, device)
        TransactionRepository.log_return(
            db_session,
            user_id=original_borrower_id,
            device_id=device_id,
            notes=f"transferred to {user.display_name}",
        )
        DeviceRepository.borrow(db_session, device, user.id)
        TransactionRepository.log_borrow(
            db_session,
            user.id,
            device_id,
            notes=borrow_notes,
        )
        user_session.touch()
        _write_location(db_session)

        if outcome.calibration_warning:
            logger.info(
                "%s transferred %s (device=%d) from user %d [calibration warning: %s]",
                user.display_name,
                device.name,
                device_id,
                original_borrower_id,
                outcome.calibration_warning,
            )
        else:
            logger.info(
                "%s transferred %s (device=%d) from user %d",
                user.display_name,
                device.name,
                device_id,
                original_borrower_id,
            )
        return LoanOutcome(
            True,
            calibration_warning=outcome.calibration_warning,
            calibration_state=outcome.calibration_state,
            device=device,
        )

    @staticmethod
    def return_unattended(db_session: Session, device_id: int) -> bool:
        """Return a borrowed device without a work-card session.

        Used when a borrowed device sticker is tapped on the idle kiosk.
        The original borrower stays on the transaction log; notes record
        that no card was presented.

        Args:
            db_session: Active database session.
            device_id: ID of the device to return.

        Returns:
            True if return succeeded, False otherwise.
        """
        with USER_STATE_LOCK:
            device = _find_device_fresh(db_session, device_id)
            if device is None:
                logger.warning(
                    "Unattended return failed: device %d not found.", device_id
                )
                return False

            if device.status != DeviceStatus.BORROWED:
                logger.warning(
                    "Unattended return failed: device %d (%s) is not borrowed.",
                    device_id,
                    device.name,
                )
                return False

            original_borrower_id = device.current_borrower_id
            if original_borrower_id is None:
                logger.warning(
                    "Unattended return failed: device %d (%s) has no borrower.",
                    device_id,
                    device.name,
                )
                return False

            DeviceRepository.return_device(db_session, device)
            TransactionRepository.log_return(
                db_session,
                user_id=original_borrower_id,
                device_id=device_id,
                notes="returned at kiosk without card",
            )
            _write_location(db_session)
            logger.info(
                "Unattended return of %s (device=%d) for user %d",
                device.name,
                device_id,
                original_borrower_id,
            )
            return True

    @staticmethod
    def get_available_devices(db_session: Session) -> list[Device]:
        """Return all devices with AVAILABLE status.

        Args:
            db_session: Active database session.

        Returns:
            List of available Device objects.
        """
        return DeviceRepository.get_available_devices(db_session)

    @staticmethod
    def get_user_borrowed_devices(db_session: Session, user_id: int) -> list[Device]:
        """Return all devices currently borrowed by a specific user.

        Args:
            db_session: Active database session.
            user_id: ID of the borrower.

        Returns:
            List of Device objects borrowed by the user.
        """
        return DeviceRepository.get_borrowed_by_user(db_session, user_id)
