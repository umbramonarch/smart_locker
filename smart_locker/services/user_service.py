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

from sqlalchemy.orm import Session

from smart_locker.database.models import User, UserRole
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    UserRepository,
)
from smart_locker.security.encryption import encrypt, decrypt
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
    storage.
    """

    id: int
    display_name: str
    role: str
    card_uid: str  # Decrypted raw UID hex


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
        """Enroll a new user with encrypted card UID and HMAC.

        The UID is canonicalised (upper-cased, surrounding whitespace stripped)
        at this boundary so the *stored ciphertext* matches the HMAC fingerprint
        regardless of how the caller formatted it. ``compute_uid_hmac`` already
        normalises before hashing, so without this an oddly-cased UID would still
        authenticate by HMAC yet decrypt to a different-cased string. The reader
        reports uppercase hex already; this makes every enrollment path (reader,
        ``--uid`` CLI, self-registration) consistent.

        Args:
            db_session: Active database session.
            display_name: User's display name.
            card_uid_hex: Raw card UID hex string.
            role: "user" or "admin".

        Returns:
            Created User object.

        Raises:
            ValueError: If the UID HMAC is already bound to a device sticker.
        """
        card_uid_hex = card_uid_hex.upper().strip()
        uid_hmac = compute_uid_hmac(card_uid_hex, self._hmac_key)
        if DeviceRepository.find_by_tag_hmac(db_session, uid_hmac) is not None:
            logger.warning("Enrollment rejected: UID is already a device tag.")
            raise ValueError("This tag is already bound to a device.")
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

        decrypted_uid = decrypt(user.encrypted_card_uid, self._enc_key)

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
    def get_available_registrants(session: Session) -> list[str]:
        """Return registrant names that have no active user yet.

        Args:
            session: Active database session.

        Returns:
            Registrant display names, in repository order, excluding any name
            already held by an active user (case-insensitive).
        """
        registered_lower = UserRepository.get_active_display_names(session)
        return [
            r.display_name
            for r in RegistrantRepository.get_all(session)
            if r.display_name.lower() not in registered_lower
        ]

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

        Args:
            session: Active database session.
            display_name: Raw name from the request.

        Returns:
            The trimmed name.

        Raises:
            InvalidDisplayName: Name is empty or longer than 100 characters.
            DuplicateDisplayName: Any user, active or not, already has it.
        """
        name = UserService.validate_display_name(display_name)
        if UserRepository.display_name_exists(session, name):
            raise DuplicateDisplayName(f"The name '{name}' is already used.")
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
