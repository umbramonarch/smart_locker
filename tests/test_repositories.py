"""
File: test_repositories.py
Description: Unit tests for the repository and engine methods that replaced the
             inline SQLAlchemy queries formerly in smart_locker/api/routes.py.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_repositories.py -v
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import event

from smart_locker.database import engine as engine_module
from smart_locker.database.repositories import (
    DeviceRepository,
    TransactionRepository,
    UserRepository,
)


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


def _device(db, pm, slot=1, name=None):
    return DeviceRepository.create(
        db, name=name or pm, device_type="meter", pm_number=pm, locker_slot=slot
    )


class TestCheckDatabaseHealth:
    def test_true_when_database_answers(self, db_session):
        assert engine_module.check_database_health() is True

    def test_false_when_session_fails(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(engine_module, "get_session_factory", boom)
        assert engine_module.check_database_health() is False


class TestUserRepositoryQueries:
    def test_get_active_display_names_lowercases_and_skips_inactive(self, db_session):
        _user(db_session, "Alice Active")
        _user(db_session, "Bob Gone", active=False)
        assert UserRepository.get_active_display_names(db_session) == {"alice active"}

    def test_find_first_active_admin_orders_by_id(self, db_session):
        _user(db_session, "Plain")
        _user(db_session, "Retired Admin", role="admin", active=False)
        first = _user(db_session, "First Admin", role="admin")
        _user(db_session, "Second Admin", role="admin")
        found = UserRepository.find_first_active_admin(db_session)
        assert found is not None and found.id == first.id

    def test_find_first_active_admin_none_without_admin(self, db_session):
        _user(db_session, "Plain")
        assert UserRepository.find_first_active_admin(db_session) is None

    def test_find_other_by_display_name_is_case_insensitive_and_excludes_self(
        self, db_session
    ):
        alice = _user(db_session, "Alice")
        bob = _user(db_session, "Bob")
        assert UserRepository.find_other_by_display_name(db_session, "ALICE", bob.id).id == alice.id
        assert UserRepository.find_other_by_display_name(db_session, "alice", alice.id) is None
        assert UserRepository.find_other_by_display_name(db_session, "Nobody", bob.id) is None

    def test_find_other_by_display_name_includes_inactive_users(self, db_session):
        ghost = _user(db_session, "Ghost", active=False)
        other = _user(db_session, "Other")
        found = UserRepository.find_other_by_display_name(db_session, "ghost", other.id)
        assert found is not None and found.id == ghost.id

    def test_display_name_exists(self, db_session):
        _user(db_session, "Ghost", active=False)
        assert UserRepository.display_name_exists(db_session, "GHOST") is True
        assert UserRepository.display_name_exists(db_session, "Nobody") is False

    def test_has_other_active_admin(self, db_session):
        admin1 = _user(db_session, "Admin1", role="admin")
        assert UserRepository.has_other_active_admin(db_session, admin1.id) is False
        _user(db_session, "Inactive Admin", role="admin", active=False)
        assert UserRepository.has_other_active_admin(db_session, admin1.id) is False
        _user(db_session, "Admin2", role="admin")
        assert UserRepository.has_other_active_admin(db_session, admin1.id) is True


class TestDeviceRepositoryQueries:
    def test_get_all_registered_pms_strips_and_casefolds(self, db_session):
        _device(db_session, "PM-001")
        _device(db_session, "  Wg-77 ", slot=2)
        assert DeviceRepository.get_all_registered_pms(db_session) == {"pm-001", "wg-77"}

    def test_get_all_registered_pms_empty(self, db_session):
        assert DeviceRepository.get_all_registered_pms(db_session) == set()

    def test_list_for_dashboard_orders_by_slot_then_name(self, db_session):
        _device(db_session, "PM-C", slot=2, name="Zeta")
        _device(db_session, "PM-B", slot=1, name="Beta")
        _device(db_session, "PM-A", slot=1, name="Alpha")
        names = [d.name for d in DeviceRepository.list_for_dashboard(db_session)]
        assert names == ["Alpha", "Beta", "Zeta"]

    def test_device_list_queries_eager_load_current_borrower_without_n_plus_1(
        self, db_session
    ):
        users = [_user(db_session, f"Borrower-{i}") for i in range(3)]
        for i in range(15):
            dev = _device(db_session, f"PM-{i + 1:03d}", slot=i + 1, name=f"Dev-{i + 1:02d}")
            DeviceRepository.bind_tag(db_session, dev, f"tag-hmac-{i + 1:03d}")
            DeviceRepository.borrow(db_session, dev, users[i % len(users)].id)
        db_session.flush()

        for query_fn in (
            DeviceRepository.list_kiosk_feed,
            DeviceRepository.list_for_dashboard,
            DeviceRepository.list_all,
        ):
            db_session.expire_all()
            statements: list[str] = []

            def _on_execute(
                _conn, _cursor, statement, _params, _context, _many,
                _stmts: list[str] = statements,
            ):
                _stmts.append(statement)

            event.listen(db_session.bind, "before_cursor_execute", _on_execute)
            try:
                rows = query_fn(db_session)
                borrower_names = [
                    d.current_borrower.display_name
                    for d in rows
                    if d.current_borrower
                ]
            finally:
                event.remove(db_session.bind, "before_cursor_execute", _on_execute)

            assert len(rows) == 15
            assert len(borrower_names) == 15
            assert 1 <= len(statements) <= 2



class TestTransactionRepositoryNewestTimestamp:
    """get_newest_timestamp backs the clock-sync audit floor, including its cutoff."""

    def test_returns_newest_row_without_cutoff(self, db_session):
        user = _user(db_session, "Borrower")
        device = _device(db_session, "PM-001")
        for year in (2026, 2099):
            txn = TransactionRepository.log_borrow(
                db_session, user.id, device.id
            )
            txn.timestamp = datetime(year, 6, 1)
        db_session.flush()

        newest = TransactionRepository.get_newest_timestamp(db_session)
        assert newest is not None
        assert newest.year == 2099

    def test_not_after_cutoff_ignores_future_stamped_rows(self, db_session):
        """A row stamped after the cutoff (a previous bad clock jump) is skipped."""
        user = _user(db_session, "Borrower")
        device = _device(db_session, "PM-001")
        for year in (2026, 2099):
            txn = TransactionRepository.log_borrow(
                db_session, user.id, device.id
            )
            txn.timestamp = datetime(year, 6, 1)
        db_session.flush()

        cutoff = datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp()
        newest = TransactionRepository.get_newest_timestamp(
            db_session, not_after=cutoff
        )
        assert newest is not None
        assert newest.year == 2026

    def test_returns_none_when_no_row_qualifies(self, db_session):
        user = _user(db_session, "Borrower")
        device = _device(db_session, "PM-001")
        txn = TransactionRepository.log_borrow(db_session, user.id, device.id)
        txn.timestamp = datetime(2099, 6, 1)
        db_session.flush()

        cutoff = datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp()
        assert (
            TransactionRepository.get_newest_timestamp(db_session, not_after=cutoff)
            is None
        )

    def test_returns_none_for_an_empty_log(self, db_session):
        assert TransactionRepository.get_newest_timestamp(db_session) is None


class TestTransactionRepositoryRecent:
    def test_get_recent_with_relations_orders_limits_and_loads(self, db_session):
        user = _user(db_session, "Borrower")
        admin = _user(db_session, "Admin", role="admin")
        device = _device(db_session, "PM-001")
        for i in range(3):
            txn = TransactionRepository.log_return(
                db_session, user.id, device.id, notes=f"n{i}", performed_by_id=admin.id
            )
            txn.timestamp = datetime(2026, 1, 1) + timedelta(hours=i)
        db_session.flush()
        db_session.expire_all()

        rows = TransactionRepository.get_recent_with_relations(db_session, limit=2)
        assert [t.notes for t in rows] == ["n2", "n1"]
        # Relationships were eager-loaded, so they are already in __dict__.
        for t in rows:
            assert {"user", "device", "performed_by"} <= set(t.__dict__)
            assert t.user.display_name == "Borrower"
            assert t.device.pm_number == "PM-001"
            assert t.performed_by.display_name == "Admin"

    def test_get_recent_with_relations_default_limit_returns_all(self, db_session):
        user = _user(db_session, "Borrower")
        device = _device(db_session, "PM-001")
        TransactionRepository.log_borrow(db_session, user.id, device.id)
        assert len(TransactionRepository.get_recent_with_relations(db_session)) == 1
