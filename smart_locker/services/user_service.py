"""
File: user_service.py
Description: User management service with public and admin views. Handles user
             enrollment (encrypting card UID, computing HMAC), public user info
             retrieval, admin-only decrypted card UID access, and the dashboard
             admin operations (list, rename, role change, deactivate).
Project: smart_locker/services
Notes: The encryption and HMAC keys are injected at construction time. Only
       admin-role users can access decrypted card UIDs via get_admin_user_info().
       Admin operations are static, raise UserServiceError subclasses, and own
       their commit/rollback; the API layer only maps them to HTTP statuses.
"""

import logging
import threading
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from smart_locker.database.models import DeviceStatus, User, UserRole
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.security.encryption import decrypt, encrypt
from smart_locker.security.hashing import compute_uid_hmac
from smart_locker.services.locker_service import USER_STATE_LOCK

logger = logging.getLogger(__name__)

MAX_DISPLAY_NAME_LENGTH = 100

# One-process invariant: last-active-admin checks in the role/remove paths
# must not interleave — concurrent thread-pool requests could both pass the
# "another active admin exists" check and leave zero admins.
_admin_user_lock = threading.RLock()


class UserServiceError(Exception):
    """Base class for refusals raised by the admin user operations."""


class InvalidDisplayName(UserServiceError):
    """Display name is empty or longer than 100 characters after trimming."""


class UserNotFound(UserServiceError):
    """No user exists with the requested ID."""


class DuplicateDisplayName(UserServiceError):
    """Another user already holds this display name (case-insensitive)."""


class LastActiveAdmin(UserServiceError):
    """The change would leave the locker without an active admin."""


class ActiveLoanExists(UserServiceError):
    """The user still holds a borrowed device."""


class InvalidReassignTarget(UserServiceError):
    """Reassignment target is invalid (for example, same as the deleted user)."""


def _commit_or_rollback(session: Session) -> None:
    """Flush and commit, rolling back before re-raising on failure."""
    session.flush()
    try:
        session.commit()
    except Exception:
        session.rollback()
        raise


@dataclass
class PublicUserInfo:
    """Public-facing user information returned to non-admin callers.

    Contains only display-safe fields — no encrypted card data or
    security-sensitive information is exposed.
    """

    id: int
    display_name: str
    role: str


@dataclass
class AdminUserInfo:
    """Admin-only user information including the decrypted card UID.

    Returned only to users with the ADMIN role. The ``card_uid`` field
    contains the raw NFC card UID hex string decrypted from AES-256-GCM
    storage, or None for cardless ("pending card") users.
    """

    id: int
    display_name: str
    role: str
    card_uid: str | None  # Decrypted raw UID hex; None for cardless users


class UserService:
    """User management service with role-based access control.

    Handles user enrollment (encrypting card UID with AES-GCM, computing
    HMAC digest for indexed lookup), public user info retrieval, and
    admin-only decrypted card UID access. The encryption and HMAC keys
    are injected at construction time.
    """

    def __init__(self, enc_key: bytes, hmac_key: bytes) -> None:
        self._enc_key = enc_key
        self._hmac_key = hmac_key

    def enroll_user(
        self,
        db_session: Session,
        display_name: str,
        card_uid_hex: str,
        role: str = "user",
    ) -> User:
        """Enroll a user with encrypted card UID and HMAC.

        The UID is canonicalised (upper-cased, surrounding whitespace stripped)
        at this boundary so the *stored ciphertext* matches the HMAC fingerprint
        regardless of how the caller formatted it. ``compute_uid_hmac`` already
        normalises before hashing, so without this an oddly-cased UID would still
        authenticate by HMAC yet decrypt to a different-cased string. The reader
        reports uppercase hex already; this makes every enrollment path (reader,
        ``--uid`` CLI, self-registration) consistent.

        If an existing user already holds this display name, that row is claimed
        instead of creating a new one: a cardless ("pending card") user gets the
        card bound onto the existing row (preserving its id and device loans),
        while a user who already has a card is rejected.

        Args:
            db_session: Active database session.
            display_name: User's display name.
            card_uid_hex: Raw card UID hex string.
            role: "user" or "admin".

        Returns:
            Created (or card-bound) User object.

        Raises:
            ValueError: If the UID HMAC is already bound to a device sticker.
            DuplicateDisplayName: The name belongs to a user who already has a
                card registered.
        """
        card_uid_hex = card_uid_hex.upper().strip()
        uid_hmac = compute_uid_hmac(card_uid_hex, self._hmac_key)
        if DeviceRepository.find_by_tag_hmac(db_session, uid_hmac) is not None:
            logger.warning("Enrollment rejected: UID is already a device tag.")
            raise ValueError("This tag is already bound to a device.")

        existing = UserRepository.find_by_display_name(db_session, display_name)
        if existing is not None:
            if existing.uid_hmac is not None:
                raise DuplicateDisplayName(
                    f"The name '{existing.display_name}' already has a card registered."
                )
            encrypted_uid = encrypt(card_uid_hex, self._enc_key)
            user = UserRepository.bind_card(
                db_session, existing, uid_hmac, encrypted_uid, role=role
            )
            logger.info(
                "Card bound to existing cardless user: %s (role=%s)",
                existing.display_name,
                existing.role.value,
            )
            return user

        encrypted_uid = encrypt(card_uid_hex, self._enc_key)
        user = UserRepository.create(
            db_session,
            display_name=display_name,
            uid_hmac=uid_hmac,
            encrypted_card_uid=encrypted_uid,
            role=role,
        )
        logger.info("Enrolled user: %s (role=%s)", display_name, role)
        return user

    @staticmethod
    def get_public_user_info(db_session: Session, user_id: int) -> PublicUserInfo | None:
        """Get public user info (no card data).

        Returns a safe subset of user fields suitable for display in the
        kiosk UI — no encrypted card UID or HMAC values are included.

        Args:
            db_session: Active database session.
            user_id: ID of the user to look up.

        Returns:
            PublicUserInfo with id, display_name, and role, or None if
            no user exists with the given ID.
        """
        user = UserRepository.find_by_id(db_session, user_id)
        if user is None:
            return None
        return PublicUserInfo(
            id=user.id,
            display_name=user.display_name,
            role=user.role.value,
        )

    def get_admin_user_info(
        self,
        db_session: Session,
        user_id: int,
        requesting_user: User,
    ) -> AdminUserInfo | None:
        """Get admin user info with decrypted card UID.

        Args:
            db_session: Active database session.
            user_id: ID of the user to look up.
            requesting_user: The user making the request (must be admin).

        Returns:
            AdminUserInfo with decrypted card UID, or None.
        """
        if requesting_user.role != UserRole.ADMIN:
            logger.warning(
                "Non-admin user %s (id=%d) attempted admin info access.",
                requesting_user.display_name,
                requesting_user.id,
            )
            return None

        user = UserRepository.find_by_id(db_session, user_id)
        if user is None:
            return None

        decrypted_uid = (
            decrypt(user.encrypted_card_uid, self._enc_key)
            if user.encrypted_card_uid
            else None
        )

        return AdminUserInfo(
            id=user.id,
            display_name=user.display_name,
            role=user.role.value,
            card_uid=decrypted_uid,
        )

    @staticmethod
    def list_users_for_admin(session: Session) -> list[User]:
        """Return all users (active and inactive) ordered by display name.

        Args:
            session: Active database session.

        Returns:
            List of User rows for the dashboard users table.
        """
        return UserRepository.list_all(session)

    @staticmethod
    def find_first_active_admin(session: Session) -> User | None:
        """Return the first active admin, used to open the kiosk admin panel.

        Args:
            session: Active database session.

        Returns:
            The active admin with the lowest ID, or None.
        """
        return UserRepository.find_first_active_admin(session)

    @staticmethod
    def get_active_admin_names(session: Session) -> list[str]:
        """Return display names of all active admin users, sorted alphabetically.

        Args:
            session: Active database session.

        Returns:
            Sorted list of active admin display names.
        """
        return [
            u.display_name
            for u in UserRepository.list_all(session)
            if u.is_active and u.role == UserRole.ADMIN
        ]

    @staticmethod
    def get_available_registrants(session: Session) -> list[str]:
        """Return registrant names available for self-registration.

        Excludes only active users who already have an NFC card bound. Active
        cardless ("pending card") users are appended so they can claim their row
        at the kiosk, deduplicated case-insensitively against the registrants.

        Args:
            session: Active database session.

        Returns:
            Registrant display names (repository order) plus cardless active
            user names not already listed.
        """
        registered_lower = UserRepository.get_active_display_names(session)
        seen: set[str] = set()
        names: list[str] = []
        for r in RegistrantRepository.get_all(session):
            low = r.display_name.lower()
            if low not in registered_lower and low not in seen:
                seen.add(low)
                names.append(r.display_name)
        for cardless_name in UserRepository.get_cardless_active_display_names(session):
            low = cardless_name.lower()
            if low not in registered_lower and low not in seen:
                seen.add(low)
                names.append(cardless_name)
        return names

    @staticmethod
    def validate_display_name(display_name: str) -> str:
        """Trim a display name and enforce the 1..100 character rule.

        Args:
            display_name: Raw name from the request.

        Returns:
            The trimmed name.

        Raises:
            InvalidDisplayName: Name is empty or longer than 100 characters.
        """
        name = display_name.strip()
        if not name or len(name) > MAX_DISPLAY_NAME_LENGTH:
            raise InvalidDisplayName("Display name must be 1–100 characters.")
        return name

    @staticmethod
    def validate_new_user_display_name(session: Session, display_name: str) -> str:
        """Validate the name for a new enrollment against all existing users.

        A name held by a user who already has a card is rejected — active or
        not. A name held only by a cardless ("pending card") user is allowed
        and the existing row's canonical display name is returned so dashboard
        enrollment claims that row instead of creating a duplicate.

        Args:
            session: Active database session.
            display_name: Raw name from the request.

        Returns:
            The trimmed name (or the existing cardless user's display name).

        Raises:
            InvalidDisplayName: Name is empty or longer than 100 characters.
            DuplicateDisplayName: A user with a card already has this name.
        """
        name = UserService.validate_display_name(display_name)
        existing = UserRepository.find_by_display_name(session, name)
        if existing is not None and existing.uid_hmac is not None:
            raise DuplicateDisplayName(f"The name '{name}' is already used.")
        if existing is not None and existing.uid_hmac is None:
            return existing.display_name
        return name

    @staticmethod
    def rename_user(session: Session, user_id: int, display_name: str) -> str:
        """Rename one user and schedule Location write-back after commit.

        SQLite commits first so a workbook outage cannot fail the rename; a
        borrowed unit's Location cell picks up the new name on the scheduled
        write.

        Args:
            session: Active database session.
            user_id: Primary key of the user.
            display_name: New display name (trimmed; 1..100 chars).

        Returns:
            The trimmed name that was stored.

        Raises:
            InvalidDisplayName: Name is empty or longer than 100 characters.
            UserNotFound: No user has this ID.
            DuplicateDisplayName: Another user holds the name (any case).
        """
        name = UserService.validate_display_name(display_name)

        user = UserRepository.find_by_id(session, user_id)
        if user is None:
            raise UserNotFound("User not found.")

        if UserRepository.find_other_by_display_name(session, name, user_id) is not None:
            raise DuplicateDisplayName(
                f"The name '{name}' is already used by another user."
            )

        user.display_name = name
        TransactionRepository.update_user_name_snapshot(session, user_id, name)
        _commit_or_rollback(session)

        from smart_locker.sync.location_writeback import schedule_write_location

        schedule_write_location()
        return name

    @staticmethod
    def set_user_role(session: Session, user_id: int, role: UserRole) -> bool:
        """Change a user's role, refusing to demote the last active admin.

        The check and commit run under ``_admin_user_lock`` so a concurrent
        role/remove request cannot interleave with the last-admin check.

        Args:
            session: Active database session.
            user_id: Primary key of the user.
            role: New role.

        Returns:
            True if the role changed, False if the user already had it.

        Raises:
            UserNotFound: No user has this ID.
            LastActiveAdmin: The user is the only active admin.
        """
        with _admin_user_lock:
            user = UserRepository.find_by_id(session, user_id)
            if user is None:
                raise UserNotFound("User not found.")

            if user.role == role:
                return False

            if (
                user.role == UserRole.ADMIN
                and role == UserRole.USER
                and user.is_active
                and not UserRepository.has_other_active_admin(session, user_id)
            ):
                raise LastActiveAdmin("Cannot demote the last active admin.")

            user.role = role
            _commit_or_rollback(session)
            return True

    @staticmethod
    def deactivate_user(session: Session, user_id: int) -> bool:
        """Soft-remove a user (``is_active=False``), keeping every SQL row.

        The check and commit run under ``_admin_user_lock`` and
        ``USER_STATE_LOCK`` so the no-outstanding-loan guard stays atomic with
        a kiosk borrow.

        Args:
            session: Active database session.
            user_id: Primary key of the user.

        Returns:
            True if the user was deactivated, False if already inactive.

        Raises:
            UserNotFound: No user has this ID.
            LastActiveAdmin: The user is the only active admin.
            ActiveLoanExists: The user still holds a borrowed device.
        """
        with _admin_user_lock, USER_STATE_LOCK:
            user = UserRepository.find_by_id(session, user_id)
            if user is None:
                raise UserNotFound("User not found.")

            if not user.is_active:
                return False

            if (
                user.role == UserRole.ADMIN
                and not UserRepository.has_other_active_admin(session, user_id)
            ):
                raise LastActiveAdmin("Cannot remove the last active admin.")

            if DeviceRepository.count_borrowed_by_user(session, user_id) > 0:
                raise ActiveLoanExists("Return borrowed devices first.")

            user.is_active = False
            _commit_or_rollback(session)
            return True

    @staticmethod
    def reactivate_user(session: Session, user_id: int) -> bool:
        """Reactivate a soft-removed user (``is_active=True``).

        Args:
            session: Active database session.
            user_id: Primary key of the user.

        Returns:
            True if the user was reactivated, False if already active.

        Raises:
            UserNotFound: No user has this ID.
            DuplicateDisplayName: Another active user holds the same name.
        """
        with _admin_user_lock, USER_STATE_LOCK:
            user = UserRepository.find_by_id(session, user_id)
            if user is None:
                raise UserNotFound("User not found.")

            if user.is_active:
                return False

            other = UserRepository.find_other_by_display_name(
                session, user.display_name, user_id
            )
            if other is not None and other.is_active:
                raise DuplicateDisplayName(
                    f"The name '{user.display_name}' is already used by another active user."
                )

            user.is_active = True
            _commit_or_rollback(session)
            return True

    @staticmethod
    def _resolve_reassign_target(
        session: Session,
        user: User,
        reassign_to_user_id: int | None,
    ) -> User | None:
        """Resolve explicit or duplicate-name reassignment target user.

        Explicit targets must exist and be active. The automatic duplicate-
        name merge only picks an active row — an inactive same-name user is
        never handed the deleted user's loans or history.
        """
        if reassign_to_user_id is not None:
            if reassign_to_user_id == user.id:
                raise InvalidReassignTarget(
                    "Cannot reassign a user to themselves."
                )
            target_user = UserRepository.find_by_id(
                session, reassign_to_user_id
            )
            if target_user is None:
                raise UserNotFound("Reassignment target user not found.")
            if not target_user.is_active:
                raise InvalidReassignTarget(
                    "Cannot reassign to an inactive user; reactivate them first."
                )
            return target_user
        other = UserRepository.find_other_by_display_name(
            session, user.display_name, user.id
        )
        if other is not None and not other.is_active:
            # Deleting this user must never dump active loans onto a
            # deactivated row — fall through to return-to-locker instead.
            return None
        return other

    @staticmethod
    def _reassign_or_return_devices(
        session: Session,
        user: User,
        target_user: User | None,
    ) -> list[dict[str, Any]]:
        """Reassign or return devices and update transaction logs for deletion."""
        devices = DeviceRepository.find_all_by_borrower(session, user.id)
        affected_devices: list[dict[str, Any]] = []

        if target_user is not None:
            for device in devices:
                # Admin merge/reassignment intentionally skips max_borrows()
                # (matching owner_edit.set_owner) so duplicate cleanup is
                # never blocked by the kiosk self-borrow limit.
                device.current_borrower_id = target_user.id
                affected_devices.append(
                    {
                        "device_id": device.id,
                        "pm_number": device.pm_number,
                        "status": device.status.value,
                        "owner": target_user.display_name,
                    }
                )
            TransactionRepository.reassign_user_transactions(
                session, user.id, target_user
            )
        else:
            for device in devices:
                if device.status == DeviceStatus.BORROWED:
                    TransactionRepository.log_return(
                        session,
                        user_id=None,
                        device_id=device.id,
                        notes="returned to locker (user deleted)",
                        user_name_snapshot=user.display_name,
                    )
                    DeviceRepository.return_device(session, device)
                else:
                    # Maintenance (or similar) keeps its status; only the
                    # borrower link is cleared.
                    device.current_borrower_id = None
                    session.flush()
                affected_devices.append(
                    {
                        "device_id": device.id,
                        "pm_number": device.pm_number,
                        "status": device.status.value,
                        "owner": "",
                    }
                )
            TransactionRepository.detach_user_transactions(
                session, user.id, user.display_name
            )
        return affected_devices

    @staticmethod
    def delete_user_permanently(
        session: Session,
        user_id: int,
        reassign_to_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Permanently delete a user row, merging or detaching loans and history.

        Args:
            session: Active database session.
            user_id: Primary key of the user to delete.
            reassign_to_user_id: Optional target user ID to receive loans and
                transaction history. When None, automatically merges into
                another active user with the same case-insensitive display
                name if one exists, or returns borrowed devices to the locker
                and snapshots transaction history.

        Returns:
            Dict with ``id``, ``display_name``, ``deleted``,
            ``reassigned_to_user_id``, and ``affected_devices``.

        Raises:
            UserNotFound: User or explicit reassignment target does not exist.
            LastActiveAdmin: User is the only active admin.
            InvalidReassignTarget: Target user ID equals ``user_id`` or
                points to an inactive user.
        """
        with _admin_user_lock, USER_STATE_LOCK:
            user = UserRepository.find_by_id(session, user_id)
            if user is None:
                raise UserNotFound("User not found.")

            if (
                user.role == UserRole.ADMIN
                and user.is_active
                and not UserRepository.has_other_active_admin(session, user_id)
            ):
                raise LastActiveAdmin("Cannot delete the last active admin.")

            target_user = UserService._resolve_reassign_target(
                session, user, reassign_to_user_id
            )
            affected_devices = UserService._reassign_or_return_devices(
                session, user, target_user
            )

            deleted_name = user.display_name
            reassigned_to_id = (
                target_user.id if target_user is not None else None
            )

            session.flush()
            session.expire(user)
            session.delete(user)
            _commit_or_rollback(session)

        if affected_devices:
            from smart_locker.sync.location_writeback import (
                schedule_write_location,
            )

            schedule_write_location()

        return {
            "id": user_id,
            "display_name": deleted_name,
            "deleted": True,
            "reassigned_to_user_id": reassigned_to_id,
            "affected_devices": affected_devices,
        }
