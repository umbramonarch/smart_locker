"""
File: test_user_service.py
Description: Unit tests for the admin user operations in UserService (list,
             rename, role change, deactivate, registrants, first admin) plus
             the cardless ("Pending Card") flows of Plan 06: admin info without
             a card, registrant visibility, name validation, in-place card
             claiming during enrollment, and the loan guard on deactivation.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_user_service.py -v
"""

import pytest

from smart_locker.database.models import DeviceStatus, UserRole
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.security.encryption import decrypt
from smart_locker.security.hashing import compute_uid_hmac
from smart_locker.services import user_service
from smart_locker.services.locker_service import USER_STATE_LOCK
from smart_locker.services.user_service import (
    ActiveLoanExists,
    DuplicateDisplayName,
    InvalidDisplayName,
    InvalidReassignTarget,
    LastActiveAdmin,
    UserNotFound,
    UserService,
)

# A raw card UID hex like a reader would report for one physical NFC card.
CARD_UID = "04AABBCCDDEE"


@pytest.fixture()
def scheduled(monkeypatch):
    """Capture Location write-back scheduling instead of touching Excel."""
    calls = []
    monkeypatch.setattr(
        "smart_locker.sync.location_writeback.schedule_write_location",
        lambda: calls.append(True),
    )
    return calls


def _user(db, name, role="user", active=True):
    user = UserRepository.create(
        db,
        display_name=name,
        uid_hmac=f"hmac-{name}",
        encrypted_card_uid=f"enc-{name}",
        role=role,
    )
    user.is_active = active
    db.flush()
    return user


def _cardless(db, name, active=True):
    """Create a cardless ("Pending Card") row like an admin owner edit does."""
    user = UserRepository.create(db, display_name=name)
    user.is_active = active
    db.flush()
    return user


def _borrow(db, user, pm="PM-001"):
    device = DeviceRepository.create(
        db, name=pm, device_type="meter", pm_number=pm, locker_slot=1
    )
    DeviceRepository.borrow(db, device, user.id)
    return device


class TestListAndLookup:
    def test_list_users_for_admin_includes_inactive_sorted(self, db_session):
        _user(db_session, "Zed")
        _user(db_session, "Amy", active=False)
        names = [u.display_name for u in UserService.list_users_for_admin(db_session)]
        assert names == ["Amy", "Zed"]

    def test_find_first_active_admin(self, db_session):
        _user(db_session, "Plain")
        admin = _user(db_session, "Boss", role="admin")
        assert UserService.find_first_active_admin(db_session).id == admin.id

    def test_find_first_active_admin_none(self, db_session):
        assert UserService.find_first_active_admin(db_session) is None

    def test_get_available_registrants_excludes_active_users_only(self, db_session):
        RegistrantRepository.add_names(db_session, {"Alice", "Bob", "Carol"})
        _user(db_session, "alice")
        _user(db_session, "Bob", active=False)
        assert UserService.get_available_registrants(db_session) == ["Bob", "Carol"]


class TestValidateNames:
    @pytest.mark.parametrize("raw", ["", "   ", "x" * 101])
    def test_validate_display_name_rejects_bad_length(self, raw):
        with pytest.raises(InvalidDisplayName):
            UserService.validate_display_name(raw)

    def test_validate_display_name_trims(self):
        assert UserService.validate_display_name("  Ann  ") == "Ann"
        assert UserService.validate_display_name("x" * 100) == "x" * 100

    def test_validate_new_user_display_name_rejects_inactive_duplicate(self, db_session):
        _user(db_session, "Ghost", active=False)
        with pytest.raises(DuplicateDisplayName, match="already used"):
            UserService.validate_new_user_display_name(db_session, " GHOST ")

    def test_validate_new_user_display_name_ok(self, db_session):
        assert UserService.validate_new_user_display_name(db_session, " New ") == "New"


class TestRename:
    def test_rename_commits_and_schedules_writeback(self, db_session, scheduled):
        user = _user(db_session, "Old")
        borrowed = _borrow(db_session, user)
        assert borrowed.status == DeviceStatus.BORROWED

        assert UserService.rename_user(db_session, user.id, "  New Name ") == "New Name"
        assert UserRepository.find_by_id(db_session, user.id).display_name == "New Name"
        assert scheduled == [True]

    def test_rename_unknown_user(self, db_session, scheduled):
        with pytest.raises(UserNotFound):
            UserService.rename_user(db_session, 999, "Anyone")
        assert scheduled == []

    def test_rename_duplicate_is_case_insensitive(self, db_session, scheduled):
        _user(db_session, "Taken")
        user = _user(db_session, "Mine")
        with pytest.raises(DuplicateDisplayName, match="already used by another user"):
            UserService.rename_user(db_session, user.id, "TAKEN")
        assert scheduled == []

    def test_rename_to_own_name_with_different_case_is_allowed(self, db_session, scheduled):
        user = _user(db_session, "mine")
        assert UserService.rename_user(db_session, user.id, "Mine") == "Mine"

    def test_rename_invalid_name(self, db_session, scheduled):
        user = _user(db_session, "Mine")
        with pytest.raises(InvalidDisplayName):
            UserService.rename_user(db_session, user.id, "   ")
        assert scheduled == []


class TestSetUserRole:
    def test_promotes_user(self, db_session):
        user = _user(db_session, "Plain")
        assert UserService.set_user_role(db_session, user.id, UserRole.ADMIN) is True
        assert user.role == UserRole.ADMIN

    def test_same_role_is_noop(self, db_session):
        user = _user(db_session, "Plain")
        assert UserService.set_user_role(db_session, user.id, UserRole.USER) is False

    def test_unknown_user(self, db_session):
        with pytest.raises(UserNotFound):
            UserService.set_user_role(db_session, 999, UserRole.ADMIN)

    def test_last_active_admin_cannot_be_demoted(self, db_session):
        admin = _user(db_session, "Only", role="admin")
        with pytest.raises(LastActiveAdmin, match="demote"):
            UserService.set_user_role(db_session, admin.id, UserRole.USER)
        assert admin.role == UserRole.ADMIN

    def test_admin_can_be_demoted_when_another_active_admin_exists(self, db_session):
        admin = _user(db_session, "A1", role="admin")
        _user(db_session, "A2", role="admin")
        assert UserService.set_user_role(db_session, admin.id, UserRole.USER) is True

    def test_inactive_admin_can_be_demoted(self, db_session):
        admin = _user(db_session, "Retired", role="admin", active=False)
        assert UserService.set_user_role(db_session, admin.id, UserRole.USER) is True

    def test_holds_admin_lock_during_check(self, db_session, monkeypatch):
        held = []
        original = UserRepository.has_other_active_admin

        def spy(session, exclude_user_id):
            held.append(user_service._admin_user_lock._is_owned())
            return original(session, exclude_user_id)

        monkeypatch.setattr(UserRepository, "has_other_active_admin", staticmethod(spy))
        admin = _user(db_session, "A1", role="admin")
        _user(db_session, "A2", role="admin")
        UserService.set_user_role(db_session, admin.id, UserRole.USER)
        assert held == [True]


class TestDeactivateUser:
    def test_deactivates_user(self, db_session):
        user = _user(db_session, "Plain")
        assert UserService.deactivate_user(db_session, user.id) is True
        assert user.is_active is False

    def test_already_inactive_is_noop(self, db_session):
        user = _user(db_session, "Gone", active=False)
        assert UserService.deactivate_user(db_session, user.id) is False

    def test_unknown_user(self, db_session):
        with pytest.raises(UserNotFound):
            UserService.deactivate_user(db_session, 999)

    def test_last_active_admin_refused(self, db_session):
        admin = _user(db_session, "Only", role="admin")
        with pytest.raises(LastActiveAdmin, match="remove"):
            UserService.deactivate_user(db_session, admin.id)
        assert admin.is_active is True

    def test_admin_removable_with_another_admin(self, db_session):
        admin = _user(db_session, "A1", role="admin")
        _user(db_session, "A2", role="admin")
        assert UserService.deactivate_user(db_session, admin.id) is True

    def test_active_loan_blocks_removal(self, db_session):
        user = _user(db_session, "Holder")
        _borrow(db_session, user)
        with pytest.raises(ActiveLoanExists, match="Return borrowed devices first"):
            UserService.deactivate_user(db_session, user.id)
        assert user.is_active is True

    def test_holds_both_locks_during_check(self, db_session, monkeypatch):
        held = []
        original = DeviceRepository.count_borrowed_by_user

        def spy(session, user_id):
            held.append(
                (
                    user_service._admin_user_lock._is_owned(),
                    USER_STATE_LOCK._is_owned(),
                )
            )
            return original(session, user_id)

        monkeypatch.setattr(DeviceRepository, "count_borrowed_by_user", staticmethod(spy))
        user = _user(db_session, "Plain")
        UserService.deactivate_user(db_session, user.id)
        assert held == [(True, True)]


class TestCardlessUsers:
    """Cardless ("Pending Card") rows created by admin owner edits (Plan 06)."""

    def test_admin_info_for_cardless_user_has_no_card_uid(
        self, db_session, enc_key, hmac_key
    ):
        """get_admin_user_info on a cardless row yields card_uid=None, not a crash."""
        cardless = _cardless(db_session, "Vacation Colleague")
        admin = _user(db_session, "Boss", role="admin")
        svc = UserService(enc_key, hmac_key)
        svc.enroll_user(db_session, "Carded User", CARD_UID)

        info = svc.get_admin_user_info(db_session, cardless.id, admin)
        assert info is not None
        assert info.id == cardless.id
        assert info.display_name == "Vacation Colleague"
        assert info.role == UserRole.USER.value
        assert info.card_uid is None

        # Contrast: a card-carrying user still gets the decrypted UID.
        carded = UserRepository.find_by_display_name(db_session, "Carded User")
        assert svc.get_admin_user_info(db_session, carded.id, admin).card_uid == CARD_UID

    def test_get_available_registrants_keeps_active_cardless_users(self, db_session):
        """Cardless rows stay claimable at the kiosk; card-carrying rows do not."""
        RegistrantRepository.add_names(db_session, {"Bob", "Carol"})
        _user(db_session, "carol")                     # active + card -> excluded
        _cardless(db_session, "Dana")                   # cardless, not a registrant -> kept
        _cardless(db_session, "Bob")                    # cardless + registrant -> kept once
        _cardless(db_session, "Dormant", active=False)  # inactive -> excluded

        assert UserService.get_available_registrants(db_session) == ["Bob", "Dana"]

    def test_validate_new_user_display_name_allows_cardless_user(self, db_session):
        """A name held only by a cardless row is allowed; canonical name returns."""
        cardless = _cardless(db_session, "Vacation Colleague")

        name = UserService.validate_new_user_display_name(
            db_session, "  vacation COLLEAGUE  "
        )

        assert name == "Vacation Colleague" == cardless.display_name

    def test_validate_new_user_display_name_rejects_user_with_a_card(self, db_session):
        """A name held by a card-carrying user is refused."""
        _user(db_session, "Carded")

        with pytest.raises(DuplicateDisplayName, match="already used"):
            UserService.validate_new_user_display_name(db_session, "CARDED")

    def test_enroll_user_claims_cardless_row_in_place(
        self, db_session, enc_key, hmac_key
    ):
        """Enrollment binds the card onto the existing row, keeping id and loans."""
        cardless = _cardless(db_session, "Vacation Colleague")
        borrowed = _borrow(db_session, cardless)
        original_id = cardless.id
        svc = UserService(enc_key, hmac_key)

        user = svc.enroll_user(db_session, "Vacation Colleague", CARD_UID)

        assert user.id == original_id
        assert user.is_active is True
        assert user.uid_hmac == compute_uid_hmac(CARD_UID, hmac_key)
        assert decrypt(user.encrypted_card_uid, enc_key) == CARD_UID
        # The row was claimed, not duplicated.
        assert len(UserRepository.list_all(db_session)) == 1
        assert (
            UserRepository.find_by_uid_hmac(
                db_session, compute_uid_hmac(CARD_UID, hmac_key)
            ).id
            == original_id
        )

        # The admin-assigned loan still points at the same (now card-bound) row.
        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, borrowed.id)
        assert device.current_borrower_id == original_id
        assert device.status == DeviceStatus.BORROWED

    def test_enroll_user_rejects_user_who_already_has_a_card(
        self, db_session, enc_key, hmac_key
    ):
        """A second card never duplicates a card-carrying user's row."""
        _user(db_session, "Carded")
        svc = UserService(enc_key, hmac_key)

        with pytest.raises(DuplicateDisplayName, match="already has a card registered"):
            svc.enroll_user(db_session, "Carded", CARD_UID)

        assert len(UserRepository.list_all(db_session)) == 1

    def test_enroll_user_as_admin_upgrades_cardless_user_role(
        self, db_session, enc_key, hmac_key
    ):
        """Claiming a cardless user with role='admin' upgrades their role."""
        cardless = _cardless(db_session, "Admin Colleague")
        assert cardless.role == UserRole.USER
        svc = UserService(enc_key, hmac_key)

        user = svc.enroll_user(
            db_session, "Admin Colleague", CARD_UID, role="admin"
        )

        assert user.id == cardless.id
        assert user.role == UserRole.ADMIN

    def test_deactivate_cardless_user_with_active_loan_refused(self, db_session):
        """A pending-card holder's assigned device blocks soft removal."""
        cardless = _cardless(db_session, "Vacation Colleague")
        _borrow(db_session, cardless)

        with pytest.raises(ActiveLoanExists, match="Return borrowed devices first"):
            UserService.deactivate_user(db_session, cardless.id)

        assert cardless.is_active is True


class TestReactivateUser:
    """Reactivation of soft-removed users (Plan 07)."""

    def test_reactivates_inactive_user(self, db_session):
        user = _user(db_session, "Removed User", active=False)
        assert UserService.reactivate_user(db_session, user.id) is True
        assert UserRepository.find_by_id(db_session, user.id).is_active is True

    def test_already_active_is_noop(self, db_session):
        user = _user(db_session, "Active User", active=True)
        assert UserService.reactivate_user(db_session, user.id) is False
        assert user.is_active is True

    def test_unknown_user_raises(self, db_session):
        with pytest.raises(UserNotFound):
            UserService.reactivate_user(db_session, 9999)

    def test_duplicate_active_display_name_refused(self, db_session):
        inactive = _user(db_session, "Sam", active=False)
        _cardless(db_session, "sam", active=True)
        with pytest.raises(DuplicateDisplayName, match="already used by another active user"):
            UserService.reactivate_user(db_session, inactive.id)
        assert inactive.is_active is False

    def test_duplicate_inactive_display_name_allowed(self, db_session):
        inactive1 = _user(db_session, "Sam", active=False)
        _cardless(db_session, "sam", active=False)
        assert UserService.reactivate_user(db_session, inactive1.id) is True
        assert inactive1.is_active is True


class TestDeleteUserPermanently:
    """Permanent user deletion, loan return/reassignment, and history snapshots (Plan 07)."""

    def test_delete_standalone_user_returns_borrowed_device_and_snapshots_transactions(
        self, db_session, scheduled
    ):
        admin = _user(db_session, "Admin", role="admin")
        victim = _user(db_session, "Ghost Person")
        device = _borrow(db_session, victim, pm="PM-701")
        tx_borrow = TransactionRepository.log_borrow(
            db_session, victim.id, device.id, performed_by_id=admin.id
        )
        # Also log a transaction performed by victim to verify performed_by_id is detached
        other_dev = _borrow(db_session, admin, pm="PM-702")
        tx_perf = TransactionRepository.log_borrow(
            db_session, admin.id, other_dev.id, performed_by_id=victim.id
        )
        db_session.commit()

        outcome = UserService.delete_user_permanently(db_session, victim.id)

        assert outcome["id"] == victim.id
        assert outcome["display_name"] == "Ghost Person"
        assert outcome["deleted"] is True
        assert outcome["reassigned_to_user_id"] is None
        assert outcome["affected_devices"] == [
            {
                "device_id": device.id,
                "pm_number": "PM-701",
                "status": DeviceStatus.AVAILABLE.value,
                "owner": "",
            }
        ]
        assert scheduled == [True]

        db_session.expire_all()
        assert UserRepository.find_by_id(db_session, victim.id) is None

        refreshed_dev = DeviceRepository.find_by_id(db_session, device.id)
        assert refreshed_dev.status == DeviceStatus.AVAILABLE
        assert refreshed_dev.current_borrower_id is None

        history = TransactionRepository.get_device_history(db_session, device.id)
        assert len(history) == 2
        for tx in history:
            assert tx.user_id is None
            assert tx.user_name_snapshot == "Ghost Person"
        return_tx = next(t for t in history if t.id != tx_borrow.id)
        assert return_tx.notes == "returned to locker (user deleted)"

        perf_history = TransactionRepository.get_device_history(db_session, other_dev.id)
        assert perf_history[0].id == tx_perf.id
        assert perf_history[0].performed_by_id is None

    def test_delete_auto_merges_into_duplicate_display_name_prefers_active_carded(
        self, db_session, scheduled
    ):
        dup_placeholder = _cardless(db_session, "Alex Mercer", active=True)
        real_user = _user(db_session, "alex mercer", active=True)
        device = _borrow(db_session, dup_placeholder, pm="PM-703")
        tx = TransactionRepository.log_borrow(
            db_session, dup_placeholder.id, device.id
        )
        db_session.commit()

        outcome = UserService.delete_user_permanently(
            db_session, dup_placeholder.id
        )

        assert outcome["deleted"] is True
        assert outcome["reassigned_to_user_id"] == real_user.id
        assert outcome["affected_devices"] == [
            {
                "device_id": device.id,
                "pm_number": "PM-703",
                "status": DeviceStatus.BORROWED.value,
                "owner": real_user.display_name,
            }
        ]
        assert scheduled == [True]

        db_session.expire_all()
        assert UserRepository.find_by_id(db_session, dup_placeholder.id) is None
        refreshed_dev = DeviceRepository.find_by_id(db_session, device.id)
        assert refreshed_dev.status == DeviceStatus.BORROWED
        assert refreshed_dev.current_borrower_id == real_user.id

        history = TransactionRepository.get_device_history(db_session, device.id)
        assert len(history) == 1
        assert history[0].id == tx.id
        assert history[0].user_id == real_user.id
        assert history[0].user_name_snapshot == real_user.display_name

    def test_delete_explicit_reassign_to_user_id(self, db_session, scheduled):
        old_user = _user(db_session, "Old Typo")
        target = _user(db_session, "Real Person")
        bystander = _user(db_session, "Bystander")
        device = _borrow(db_session, old_user, pm="PM-704")
        TransactionRepository.log_borrow(db_session, old_user.id, device.id)
        other_dev = _borrow(db_session, bystander, pm="PM-704B")
        tx_perf = TransactionRepository.log_borrow(
            db_session, bystander.id, other_dev.id, performed_by_id=old_user.id
        )
        db_session.commit()

        outcome = UserService.delete_user_permanently(
            db_session, old_user.id, reassign_to_user_id=target.id
        )

        assert outcome["reassigned_to_user_id"] == target.id
        assert scheduled == [True]
        db_session.expire_all()
        assert UserRepository.find_by_id(db_session, old_user.id) is None
        refreshed_dev = DeviceRepository.find_by_id(db_session, device.id)
        assert refreshed_dev.current_borrower_id == target.id
        history = TransactionRepository.get_device_history(db_session, device.id)
        assert history[0].user_id == target.id
        assert history[0].user_name_snapshot == "Real Person"
        # Admin actions performed by the deleted user are cleared to NULL,
        # never credited to the reassignment target person.
        perf_history = TransactionRepository.get_device_history(
            db_session, other_dev.id
        )
        assert perf_history[0].id == tx_perf.id
        assert perf_history[0].performed_by_id is None

    def test_delete_reassign_to_self_raises_invalid_target(self, db_session):
        user = _user(db_session, "Self User")
        with pytest.raises(InvalidReassignTarget, match="themselves"):
            UserService.delete_user_permanently(
                db_session, user.id, reassign_to_user_id=user.id
            )

    def test_delete_reassign_to_unknown_target_raises_not_found(self, db_session):
        user = _user(db_session, "Some User")
        with pytest.raises(UserNotFound, match="Reassignment target"):
            UserService.delete_user_permanently(
                db_session, user.id, reassign_to_user_id=9999
            )

    def test_delete_reassign_to_inactive_target_raises_invalid_target(
        self, db_session
    ):
        user = _user(db_session, "Active Holder")
        inactive_target = _user(db_session, "Sleepy Target", active=False)
        device = _borrow(db_session, user, pm="PM-706")
        TransactionRepository.log_borrow(db_session, user.id, device.id)
        db_session.commit()

        with pytest.raises(InvalidReassignTarget, match="inactive user"):
            UserService.delete_user_permanently(
                db_session, user.id, reassign_to_user_id=inactive_target.id
            )

        # Nothing was mutated by the refused attempt.
        db_session.expire_all()
        assert UserRepository.find_by_id(db_session, user.id) is not None
        refreshed_dev = DeviceRepository.find_by_id(db_session, device.id)
        assert refreshed_dev.current_borrower_id == user.id

    def test_delete_auto_merge_skips_inactive_duplicate_and_returns_device(
        self, db_session, scheduled
    ):
        inactive_dup = _user(db_session, "Twin Name", active=False)
        victim = _user(db_session, "twin name", active=True)
        device = _borrow(db_session, victim, pm="PM-707")
        tx_borrow = TransactionRepository.log_borrow(
            db_session, victim.id, device.id
        )
        db_session.commit()

        outcome = UserService.delete_user_permanently(db_session, victim.id)

        assert outcome["deleted"] is True
        assert outcome["reassigned_to_user_id"] is None
        assert outcome["affected_devices"] == [
            {
                "device_id": device.id,
                "pm_number": "PM-707",
                "status": DeviceStatus.AVAILABLE.value,
                "owner": "",
            }
        ]
        assert scheduled == [True]

        db_session.expire_all()
        assert UserRepository.find_by_id(db_session, victim.id) is None

        # The borrowed device went back to the locker, not to the inactive row.
        refreshed_dev = DeviceRepository.find_by_id(db_session, device.id)
        assert refreshed_dev.status == DeviceStatus.AVAILABLE
        assert refreshed_dev.current_borrower_id is None
        assert DeviceRepository.count_borrowed_by_user(
            db_session, inactive_dup.id
        ) == 0

        # Transaction history is snapshotted under the deleted name.
        history = TransactionRepository.get_device_history(db_session, device.id)
        assert len(history) == 2
        for tx in history:
            assert tx.user_id is None
            assert tx.user_name_snapshot == "twin name"
        return_tx = next(t for t in history if t.id != tx_borrow.id)
        assert return_tx.notes == "returned to locker (user deleted)"

    def test_delete_unknown_user_raises_not_found(self, db_session):
        with pytest.raises(UserNotFound, match="User not found"):
            UserService.delete_user_permanently(db_session, 9999)

    def test_delete_last_active_admin_refused(self, db_session):
        admin = _user(db_session, "Only Admin", role="admin")
        with pytest.raises(LastActiveAdmin, match="Cannot delete the last active admin"):
            UserService.delete_user_permanently(db_session, admin.id)
        assert UserRepository.find_by_id(db_session, admin.id) is not None

    def test_delete_admin_allowed_when_another_active_admin_exists_or_inactive(
        self, db_session
    ):
        a1 = _user(db_session, "Admin 1", role="admin")
        a2 = _user(db_session, "Admin 2", role="admin")
        inactive_admin = _user(db_session, "Retired Admin", role="admin", active=False)
        db_session.commit()

        UserService.delete_user_permanently(db_session, inactive_admin.id)
        assert UserRepository.find_by_id(db_session, inactive_admin.id) is None

        UserService.delete_user_permanently(db_session, a1.id)
        assert UserRepository.find_by_id(db_session, a1.id) is None
        assert UserRepository.find_by_id(db_session, a2.id) is not None

    def test_delete_frees_name_and_card_uid_for_rename_and_enroll(
        self, db_session, enc_key, hmac_key, scheduled
    ):
        svc = UserService(enc_key, hmac_key)
        enrolled = svc.enroll_user(db_session, "Reclaimed Name", CARD_UID)
        other = _user(db_session, "Other Person")
        db_session.commit()

        UserService.delete_user_permanently(db_session, enrolled.id)

        # Another user can now be renamed to the deleted user's name
        assert (
            UserService.rename_user(db_session, other.id, "Reclaimed Name")
            == "Reclaimed Name"
        )
        # And the deleted card UID can be enrolled again
        re_enrolled = svc.enroll_user(db_session, "Brand New", CARD_UID)
        assert re_enrolled.id is not None

