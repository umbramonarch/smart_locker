"""
File: test_user_service.py
Description: Unit tests for the admin user operations in UserService (list,
             rename, role change, deactivate, registrants, first admin).
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_user_service.py -v
"""

import pytest

from smart_locker.database.models import DeviceStatus, UserRole
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    UserRepository,
)
from smart_locker.services import user_service
from smart_locker.services.locker_service import USER_STATE_LOCK
from smart_locker.services.user_service import (
    ActiveLoanExists,
    DuplicateDisplayName,
    InvalidDisplayName,
    LastActiveAdmin,
    UserNotFound,
    UserService,
)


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
